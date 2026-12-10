"""Create lade-neo4j from stopped neo4j, preserving its database and settings.

Preview: sudo ./run_in_lade.sh python scripts/change_neo4j_http_port.py
Apply:   sudo ./run_in_lade.sh python scripts/change_neo4j_http_port.py --apply
"""

import argparse
import copy
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode


SOURCE_CONTAINER = "neo4j"
TARGET_CONTAINER = "lade-neo4j"
MAX_SNAPSHOT_LAYER_BYTES = 1024 * 1024 * 1024


class DockerError(RuntimeError):
    pass


class DockerConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=180)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


class Docker:
    def request(self, method, path, payload=None):
        connection = DockerConnection()
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            connection.request(method, path, body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            content = response.read()
            value = json.loads(content) if content else {}
            if response.status >= 400:
                raise DockerError(value.get("message", f"Docker HTTP {response.status}"))
            return value
        finally:
            connection.close()


def mount_identity(container):
    return {
        mount["Destination"]: (mount["Type"], mount.get("Name") or mount.get("Source"), mount.get("RW"))
        for mount in container.get("Mounts", [])
    }


def parameter_review(original, payload, *, rebuild=True):
    """Describe effective parameters without exposing credentials or commands."""
    host = payload["HostConfig"]
    environment = dict(entry.split("=", 1) for entry in payload.get("Env") or [] if "=" in entry)
    memory_keys = (
        "NEO4J_server_memory_heap_initial__size", "NEO4J_server_memory_heap_max__size",
        "NEO4J_server_memory_pagecache_size", "HEAP_SIZE",
    )
    memory_environment = {
        key: value if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[bBkKmMgGtT]?[bB]?", value)
        else "<已设置，非标准内存数值，省略原值>"
        for key in memory_keys if (value := environment.get(key)) is not None
    }
    log_config = host.get("LogConfig") or {}
    public_log_options = {"max-size", "max-file", "compress", "mode", "max-buffer-size"}
    return {
        "ContainerName": TARGET_CONTAINER,
        "SourceContainerName": SOURCE_CONTAINER,
        "Rebuild": rebuild,
        "SourceImageID": original["Image"],
        "ImageStrategy": "保留原容器及写层快照，用快照创建替代容器" if rebuild else "现有容器，不重建",
        "NetworkMode": host.get("NetworkMode"),
        "NetworkDisabled": payload.get("NetworkDisabled"),
        "NetworkEndpoints": sorted((payload.get("NetworkingConfig") or {}).get("EndpointsConfig", {})),
        "Hostname": payload.get("Hostname"),
        "PortBindings": host.get("PortBindings"),
        "Mounts": [{key: mount.get(key) for key in ("Type", "Source", "Name", "Destination", "RW", "Propagation")}
                   for mount in original.get("Mounts", [])],
        "Resources": {key: host.get(key) for key in (
            "Memory", "MemoryReservation", "MemorySwap", "MemorySwappiness", "NanoCpus",
            "CpuShares", "CpuQuota", "CpuPeriod", "CpusetCpus", "CpusetMems", "PidsLimit", "ShmSize",
        )},
        "RestartPolicy": host.get("RestartPolicy"),
        "RuntimePermissions": {"User": payload.get("User"), **{key: host.get(key) for key in (
            "Privileged", "ReadonlyRootfs", "SecurityOpt", "CapAdd", "CapDrop", "OomKillDisable", "Ulimits",
        )}},
        "LogDriver": log_config.get("Type"),
        "LogOptions": {key: value if key in public_log_options else "<省略原值>"
                       for key, value in (log_config.get("Config") or {}).items()},
        "DNS": host.get("Dns"),
        "ExtraHosts": host.get("ExtraHosts"),
        "EnvironmentNames": sorted(environment),
        "MemoryEnvironment": memory_environment,
        "JVMOptionEnvironmentPresent": [key for key in ("JAVA_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS")
                                        if key in environment],
        "InheritedStartupFields": [key for key in ("Entrypoint", "Cmd", "WorkingDir") if key in payload],
        "InheritedHostConfigKeys": sorted(host),
        "Notes": ["端口 HostIp 原样继承；空值不代表仅限 127.0.0.1",
                  "资源字段 null 表示该字段未取得，不能自行当作 0",
                  "环境变量仅显示名称和规范的内存数值；启动命令与其他环境变量值均不输出"],
    }


def create_payload(container, http_port):
    state = container.get("State", {})
    if state.get("Running") or state.get("Restarting") or state.get("Paused"):
        raise DockerError("原 neo4j 正在运行，停止修改；本脚本只处理已停止的容器。")
    if not 1 <= http_port <= 65535 or http_port == 17687:
        raise DockerError("HTTP 端口必须为 1–65535，且不能与 Bolt 17687 相同。")
    config = copy.deepcopy(container["Config"])
    host = copy.deepcopy(container["HostConfig"])
    if host.get("NetworkMode", "default") not in ("default", "bridge", ""):
        raise DockerError("原容器使用自定义网络，需要先核对网络配置，本脚本未做修改。")
    if host.get("AutoRemove") or host.get("VolumesFrom") or host.get("Links") or host.get("ContainerIDFile"):
        raise DockerError("原容器存在自动删除、继承挂载、链接或 ID 文件配置，需要单独核对。")
    if any(key.startswith("com.docker.compose.") for key in (config.get("Labels") or {})):
        raise DockerError("原容器由 Compose 管理，应修改原 Compose 配置中的端口。")
    ports = host.get("PortBindings") or {}
    if not ports.get("7474/tcp") or not ports.get("7687/tcp"):
        raise DockerError("原容器缺少预期的 HTTP/Bolt 映射，停止修改。")
    if any(binding.get("HostPort") != "17687" for binding in ports["7687/tcp"]):
        raise DockerError("原 Bolt 映射不是预期的 17687，停止修改。")
    data = next((m for m in container.get("Mounts", []) if m["Destination"] == "/data"), None)
    if not data or data["Type"] not in ("volume", "bind") or not data.get("RW"):
        raise DockerError("未确认 /data 使用可读写的持久化卷或目录，停止修改。")
    writable_layer_bytes = container.get("SizeRw") or 0
    if writable_layer_bytes > MAX_SNAPSHOT_LAYER_BYTES:
        raise DockerError(
            f"容器写层 {writable_layer_bytes / (1024 * 1024):.1f} MiB 超过 1 GiB，"
            "需要先核对快照空间与耗时，未修改容器。"
        )

    # The original container lost its network endpoint. Recreate a bridge
    # attachment explicitly instead of inheriting disabled networking.
    config["NetworkDisabled"] = False
    host["NetworkMode"] = "bridge"
    for binding in ports["7474/tcp"]:
        binding["HostPort"] = str(http_port)
    host["PortBindings"] = ports
    explicit_targets = {mount["Target"] for mount in host.get("Mounts") or []}
    explicit_targets.update((host.get("Tmpfs") or {}).keys())
    for bind in host.get("Binds") or []:
        parts = bind.split(":")
        if len(parts) not in (2, 3):
            raise DockerError("存在非标准 bind mount 格式，需要单独核对。")
        explicit_targets.add(parts[1])
    # Image-created anonymous volumes must be explicitly reused, not replaced.
    mounts = host.get("Mounts") or []
    host["Mounts"] = mounts
    for mount in container.get("Mounts", []):
        target = mount["Destination"]
        if target in explicit_targets:
            continue
        if mount["Type"] not in ("volume", "bind"):
            raise DockerError(f"挂载 {target} 的类型需要单独核对，停止修改。")
        entry = {"Type": mount["Type"], "Source": mount.get("Name") or mount["Source"],
                 "Target": target, "ReadOnly": not mount["RW"]}
        if mount["Type"] == "volume":
            entry["VolumeOptions"] = {"NoCopy": True}
        elif mount.get("Propagation"):
            entry["BindOptions"] = {"Propagation": mount["Propagation"]}
        mounts.append(entry)
    return {
        **config, "Image": container["Image"], "HostConfig": host,
        "NetworkingConfig": {"EndpointsConfig": {"bridge": {}}},
    }


def check_ports(ports):
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                raise DockerError(f"宿主机端口 {port} 已被占用，未修改容器。") from None


def replace_container(docker, original, payload, backup_name):
    original_id = original["Id"]
    created_id = None
    renamed = False
    try:
        # Preserve container-layer config/plugins too; mounted data is reused below.
        image = docker.request("POST", "/commit?" + urlencode({
            "container": original_id, "repo": "neo4j-http-port-backup",
            "tag": backup_name, "pause": "false",
        }))
        payload = copy.deepcopy(payload)
        payload["Image"] = image["Id"]
        docker.request("POST", f"/containers/{original_id}/rename?" + urlencode({"name": backup_name}))
        renamed = True
        # Prevent a daemon restart from launching two containers on the same data.
        docker.request("POST", f"/containers/{original_id}/update", {
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        })
        created = docker.request("POST", f"/containers/create?name={TARGET_CONTAINER}", payload)
        created_id = created["Id"]
        replacement = docker.request("GET", f"/containers/{created_id}/json")
        if mount_identity(replacement) != mount_identity(original):
            raise DockerError("新旧容器挂载不一致，未启动数据库。")
        if "bridge" not in (replacement.get("NetworkSettings", {}).get("Networks") or {}):
            raise DockerError("新容器没有 bridge 网络连接，未启动数据库。")
        docker.request("POST", f"/containers/{created_id}/start")
        print(f"已启动 {TARGET_CONTAINER}；原容器保留为 {backup_name}（自动重启已关闭）。")
    except Exception:
        # Never delete data volumes or force-remove a running container.
        try:
            if created_id:
                docker.request("DELETE", f"/containers/{created_id}?v=false&force=false")
            if renamed:
                docker.request("POST", f"/containers/{original_id}/rename?name={SOURCE_CONTAINER}")
                docker.request("POST", f"/containers/{original_id}/update", {
                    "RestartPolicy": original["HostConfig"].get("RestartPolicy", {"Name": "no"}),
                })
        except Exception:
            print(f"自动恢复未完成，请核对 {SOURCE_CONTAINER}、{TARGET_CONTAINER} 和备份 {backup_name}；数据卷未删除。", file=sys.stderr)
        raise


def wait_ready(docker, http_port, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        container = docker.request("GET", f"/containers/{TARGET_CONTAINER}/json")
        if not container["State"].get("Running"):
            raise DockerError(f"新容器已退出。请运行 sudo docker logs --tail 100 {TARGET_CONTAINER} 查看启动原因；备份仍保留。")
        if "bridge" not in (container.get("NetworkSettings", {}).get("Networks") or {}):
            raise DockerError(f"{TARGET_CONTAINER} 没有 bridge 网络连接，尚未就绪；请保留当前容器和日志继续排查。")
        connection = http.client.HTTPConnection("127.0.0.1", http_port, timeout=2)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            response.read()
            if 200 <= response.status < 400:
                with socket.create_connection(("127.0.0.1", 17687), timeout=2):
                    print(f"就绪：网页 http://127.0.0.1:{http_port}；Bolt bolt://127.0.0.1:17687")
                    return True
        except OSError:
            pass
        finally:
            connection.close()
        time.sleep(2)
    print(f"容器已启动，但等待数据库就绪超时。请查看 sudo docker logs --tail 100 {TARGET_CONTAINER}；未自动停止数据库。")
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="从已停止 neo4j 创建 lade-neo4j，恢复 bridge，HTTP 改为 17575，保留 Bolt 17687 和数据。")
    parser.add_argument("--http-port", type=int, default=17575)
    parser.add_argument("--apply", action="store_true", help="执行修改；默认只预览")
    parser.add_argument("--show-plan", action="store_true", help="只读显示完整参数摘要，隐藏凭据和启动命令值")
    parser.add_argument("--wait-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    if args.wait_seconds < 1:
        parser.error("--wait-seconds 必须大于 0")
    if args.show_plan and args.apply:
        parser.error("--show-plan 仅供只读审核，不能与 --apply 同时使用")
    docker = Docker()
    existing = docker.request("GET", "/containers/json?all=true")
    if any(f"/{TARGET_CONTAINER}" in item.get("Names", []) for item in existing):
        raise DockerError(f"目标容器 {TARGET_CONTAINER} 已存在，停止操作；请先核对其状态，未修改任何容器。")
    original = docker.request("GET", f"/containers/{SOURCE_CONTAINER}/json?size=true")
    bindings = original["HostConfig"].get("PortBindings") or {}
    if not bindings.get("7687/tcp") or any(p.get("HostPort") != "17687" for p in bindings["7687/tcp"]):
        raise DockerError("原 Bolt 映射不是预期的 17687，停止修改。")
    payload = create_payload(original, args.http_port)
    check_ports((args.http_port, 17687))
    data_mount = next(m for m in original["Mounts"] if m["Destination"] == "/data")
    data_sources = {data_mount.get("Name"), data_mount.get("Source")} - {None, ""}
    for running in docker.request("GET", "/containers/json"):
        if any(data_sources.intersection({m.get("Name"), m.get("Source")}) for m in running.get("Mounts", [])):
            raise DockerError("另一个运行容器正在使用相同数据库数据，停止修改。")
    print(f"计划：从 {SOURCE_CONTAINER} 创建 {TARGET_CONTAINER}，HTTP → {args.http_port}，Bolt 保持 17687，恢复 bridge，复用全部现有挂载，保留原容器。")
    print(f"数据库挂载：{data_mount['Source']} → /data；使用原容器镜像内容和配置。")
    if args.show_plan:
        print(json.dumps(parameter_review(original, payload), ensure_ascii=False, indent=2))
    if not args.apply:
        print("仅预览；添加 --apply 执行。")
        return 0
    backup_name = "neo4j-before-http-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    directory = Path(tempfile.mkdtemp(prefix="neo4j-port-backup-"))
    backup_file = directory / "inspect.json"
    descriptor = os.open(backup_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(original, handle)
    print(f"原配置已保存到 {backup_file}（仅当前执行账户可读）。")
    replace_container(docker, original, payload, backup_name)
    return 0 if wait_ready(docker, args.http_port, args.wait_seconds) else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (DockerError, OSError, http.client.HTTPException) as error:
        print(f"未完成：{error}", file=sys.stderr)
        sys.exit(1)
