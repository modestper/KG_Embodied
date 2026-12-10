import copy
import contextlib
import io
import unittest
from unittest.mock import patch

from scripts.change_neo4j_http_port import DockerError, create_payload, main, parameter_review, replace_container, wait_ready


def container():
    return {
        "Id": "old-id", "Image": "sha256:original", "SizeRw": 1024,
        "State": {"Running": False},
        "Config": {"Image": "neo4j:latest", "Env": ["NEO4J_AUTH=example-secret"],
                   "Cmd": ["neo4j"], "Labels": {}, "Volumes": {"/data": {}, "/logs": {}}},
        "HostConfig": {
            "NetworkMode": "default", "Binds": None, "Mounts": None,
            "RestartPolicy": {"Name": "always", "MaximumRetryCount": 0},
            "Memory": 123456, "PortBindings": {
                "7474/tcp": [{"HostIp": "0.0.0.0", "HostPort": "17474"},
                             {"HostIp": "::", "HostPort": "17474"}],
                "7687/tcp": [{"HostIp": "0.0.0.0", "HostPort": "17687"}],
            },
        },
        "Mounts": [
            {"Type": "volume", "Name": "original-data-volume", "Source": "/docker/volumes/data/_data",
             "Destination": "/data", "RW": True},
            {"Type": "volume", "Name": "original-logs-volume", "Source": "/docker/volumes/logs/_data",
             "Destination": "/logs", "RW": True},
        ],
    }


class FakeDocker:
    def __init__(self, old, fail_start=False, mismatch_mounts=False, missing_network=False):
        self.old = old
        self.fail_start = fail_start
        self.mismatch_mounts = mismatch_mounts
        self.missing_network = missing_network
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path.startswith("/commit?"):
            return {"Id": "sha256:snapshot"}
        if path == "/containers/create?name=lade-neo4j":
            return {"Id": "new-id"}
        if path == "/containers/new-id/json":
            return {
                "Mounts": [] if self.mismatch_mounts else self.old["Mounts"],
                "NetworkSettings": {"Networks": {} if self.missing_network else {"bridge": {}}},
            }
        if path == "/containers/new-id/start" and self.fail_start:
            raise DockerError("port allocated")
        return {}


class ChangeNeo4jHttpPortTest(unittest.TestCase):
    def test_parameter_review_does_not_expose_credentials_or_command_values(self):
        old = container()
        old["Config"]["Cmd"] = ["neo4j", "--password=example-secret"]
        old["Config"]["Env"] += ["NEO4J_server_memory_heap_max__size=4G", "JAVA_OPTS=-Dpassword=example-secret"]
        old["HostConfig"]["LogConfig"] = {"Type": "example", "Config": {
            "token": "example-secret", "max-size": "10m",
        }}
        review = parameter_review(old, create_payload(old, 17575))
        self.assertNotIn("example-secret", str(review))
        self.assertIn("NEO4J_AUTH", review["EnvironmentNames"])
        self.assertEqual(review["MemoryEnvironment"], {"NEO4J_server_memory_heap_max__size": "4G"})
        self.assertEqual(review["JVMOptionEnvironmentPresent"], ["JAVA_OPTS"])
        self.assertEqual(review["Resources"]["Memory"], old["HostConfig"]["Memory"])
        self.assertIsNone(review["Resources"]["NanoCpus"])
        self.assertEqual(review["LogOptions"]["token"], "<省略原值>")
        self.assertEqual(review["ContainerName"], "lade-neo4j")
        self.assertEqual(review["SourceContainerName"], "neo4j")

    def test_show_plan_only_reads_docker_state(self):
        old = container()
        old["SizeRw"] = 542785536  # Actual source layer: approximately 517.6 MiB.
        calls = []

        class ReadOnlyDocker:
            def request(self, method, path, payload=None):
                calls.append((method, path))
                if method == "GET" and path == "/containers/neo4j/json?size=true":
                    return old
                if method == "GET" and path in ("/containers/json", "/containers/json?all=true"):
                    return []
                raise AssertionError("Unexpected Docker request")

        with patch("scripts.change_neo4j_http_port.Docker", return_value=ReadOnlyDocker()), \
                patch("scripts.change_neo4j_http_port.check_ports"), patch("builtins.print") as output:
            self.assertEqual(main(["--http-port", "17575", "--show-plan"]), 0)
        self.assertTrue(all(method == "GET" for method, path in calls))
        self.assertNotIn("example-secret", str(output.call_args_list))
        self.assertIn("PortBindings", str(output.call_args_list))

    def test_existing_target_is_rejected_before_any_mutation(self):
        with patch("scripts.change_neo4j_http_port.Docker") as docker:
            docker.return_value.request.return_value = [{"Names": ["/lade-neo4j"], "State": "exited"}]
            with self.assertRaisesRegex(DockerError, "lade-neo4j 已存在"):
                main(["--apply"])
        docker.return_value.request.assert_called_once_with("GET", "/containers/json?all=true")

    def test_matching_source_port_still_previews_new_target(self):
        old = container()
        for binding in old["HostConfig"]["PortBindings"]["7474/tcp"]:
            binding["HostPort"] = "17575"

        def request(method, path, payload=None):
            if method == "GET" and path == "/containers/neo4j/json?size=true":
                return old
            if method == "GET" and path in ("/containers/json", "/containers/json?all=true"):
                return []
            raise AssertionError("Unexpected Docker request")

        with patch("scripts.change_neo4j_http_port.Docker") as docker, \
                patch("scripts.change_neo4j_http_port.check_ports"), patch("builtins.print") as output:
            docker.return_value.request.side_effect = request
            self.assertEqual(main(["--show-plan"]), 0)
        self.assertIn('"ContainerName": "lade-neo4j"', str(output.call_args_list))
        self.assertIn('"Rebuild": true', str(output.call_args_list))

    def test_readiness_uses_target_container(self):
        with patch("scripts.change_neo4j_http_port.Docker") as docker, \
                patch("scripts.change_neo4j_http_port.http.client.HTTPConnection") as connection, \
                patch("scripts.change_neo4j_http_port.socket.create_connection"), patch("builtins.print"):
            docker.return_value.request.return_value = {
                "State": {"Running": True}, "NetworkSettings": {"Networks": {"bridge": {}}},
            }
            connection.return_value.getresponse.return_value.status = 200
            self.assertTrue(wait_ready(docker.return_value, 17575, 5))
        docker.return_value.request.assert_called_once_with("GET", "/containers/lade-neo4j/json")

    def test_show_plan_cannot_apply_changes(self):
        with patch("scripts.change_neo4j_http_port.Docker") as docker, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                main(["--show-plan", "--apply"])
        self.assertEqual(error.exception.code, 2)
        docker.assert_not_called()

    def test_changes_only_http_bindings_and_reuses_anonymous_volumes(self):
        old = container()
        before = copy.deepcopy(old)
        payload = create_payload(old, 17575)
        self.assertEqual(old, before)
        self.assertEqual(payload["Image"], old["Image"])
        for field in ("Env", "Cmd", "Labels", "Volumes"):
            self.assertEqual(payload[field], old["Config"][field])
        host = payload["HostConfig"]
        self.assertEqual(host["Memory"], old["HostConfig"]["Memory"])
        self.assertEqual(host["RestartPolicy"], old["HostConfig"]["RestartPolicy"])
        self.assertEqual(host["PortBindings"]["7687/tcp"], old["HostConfig"]["PortBindings"]["7687/tcp"])
        self.assertEqual(host["PortBindings"]["7474/tcp"],
                         [{"HostIp": "0.0.0.0", "HostPort": "17575"}, {"HostIp": "::", "HostPort": "17575"}])
        self.assertEqual([m["Source"] for m in host["Mounts"]], ["original-data-volume", "original-logs-volume"])
        self.assertTrue(all(m["VolumeOptions"]["NoCopy"] for m in host["Mounts"]))

    def test_preserves_bind_options_without_duplicating_mounts(self):
        old = container()
        old["HostConfig"]["Binds"] = ["/existing/data:/data:rw,Z"]
        old["Mounts"][0] = {"Type": "bind", "Source": "/existing/data", "Destination": "/data", "RW": True}
        payload = create_payload(old, 17575)
        self.assertEqual(payload["HostConfig"]["Binds"], ["/existing/data:/data:rw,Z"])
        self.assertEqual([m["Target"] for m in payload["HostConfig"]["Mounts"]], ["/logs"])

    def test_rebuild_restores_network_for_disconnected_source(self):
        old = container()
        old["Config"]["NetworkDisabled"] = True
        old["Config"]["Hostname"] = "old-neo4j-host"
        old["HostConfig"]["NetworkMode"] = "bridge"
        old["NetworkSettings"] = {"Networks": {}}
        before = copy.deepcopy(old)
        docker = FakeDocker(old)
        with patch("builtins.print"):
            replace_container(docker, old, create_payload(old, 17575), "backup-old")
        create = next(body for method, path, body in docker.calls if path == "/containers/create?name=lade-neo4j")
        self.assertFalse(create["NetworkDisabled"])
        self.assertEqual(create["Hostname"], "old-neo4j-host")
        self.assertEqual(create["HostConfig"]["NetworkMode"], "bridge")
        self.assertEqual(create["NetworkingConfig"], {"EndpointsConfig": {"bridge": {}}})
        self.assertEqual(create["HostConfig"]["PortBindings"]["7687/tcp"], old["HostConfig"]["PortBindings"]["7687/tcp"])
        self.assertEqual(old, before)

    def test_rejects_running_unpersisted_unexpected_or_large_containers(self):
        cases = []
        old = container(); old["State"]["Running"] = True; cases.append(old)
        old = container(); old["Mounts"] = []; cases.append(old)
        old = container(); old["SizeRw"] = 1025 * 1024 * 1024; cases.append(old)
        old = container(); old["HostConfig"]["NetworkMode"] = "custom-network"; cases.append(old)
        old = container(); old["HostConfig"]["PortBindings"]["7687/tcp"][0]["HostPort"] = "17787"; cases.append(old)
        old = container(); old["Config"]["Labels"] = {"com.docker.compose.project": "managed"}; cases.append(old)
        for old in cases:
            with self.subTest(old=old), self.assertRaises(DockerError):
                create_payload(old, 17575)
        for port in (0, 65536, 17687):
            with self.subTest(port=port), self.assertRaises(DockerError):
                create_payload(container(), port)

    def test_success_preserves_original_container_and_snapshots_writable_layer(self):
        old = container()
        docker = FakeDocker(old)
        with patch("builtins.print") as output:
            replace_container(docker, old, create_payload(old, 17575), "backup-old")
        create = next(body for method, path, body in docker.calls if path == "/containers/create?name=lade-neo4j")
        self.assertEqual(create["Image"], "sha256:snapshot")
        update = next(body for method, path, body in docker.calls if path == "/containers/old-id/update")
        self.assertEqual(update["RestartPolicy"]["Name"], "no")
        self.assertFalse(any(method == "DELETE" for method, path, body in docker.calls))
        self.assertNotIn("example-secret", str(output.call_args_list))

    def test_start_failure_removes_only_new_container_without_deleting_volumes(self):
        old = container()
        docker = FakeDocker(old, fail_start=True)
        with self.assertRaisesRegex(DockerError, "port allocated"):
            replace_container(docker, old, create_payload(old, 17575), "backup-old")
        deletes = [(method, path) for method, path, body in docker.calls if method == "DELETE"]
        self.assertEqual(deletes, [("DELETE", "/containers/new-id?v=false&force=false")])
        self.assertEqual(docker.calls[-2][1], "/containers/old-id/rename?name=neo4j")
        self.assertEqual(docker.calls[-1][2]["RestartPolicy"], old["HostConfig"]["RestartPolicy"])

    def test_mount_mismatch_is_rejected_before_starting_database(self):
        old = container()
        docker = FakeDocker(old, mismatch_mounts=True)
        with self.assertRaisesRegex(DockerError, "挂载不一致"):
            replace_container(docker, old, create_payload(old, 17575), "backup-old")
        self.assertFalse(any(path == "/containers/new-id/start" for method, path, body in docker.calls))

    def test_missing_bridge_is_rejected_and_source_is_restored_without_start(self):
        old = container()
        docker = FakeDocker(old, missing_network=True)
        with self.assertRaisesRegex(DockerError, "没有 bridge 网络连接"):
            replace_container(docker, old, create_payload(old, 17575), "backup-old")
        self.assertFalse(any(path == "/containers/new-id/start" for method, path, body in docker.calls))
        self.assertIn(("DELETE", "/containers/new-id?v=false&force=false", None), docker.calls)
        self.assertEqual(docker.calls[-2][1], "/containers/old-id/rename?name=neo4j")
        self.assertEqual(docker.calls[-1][2]["RestartPolicy"], old["HostConfig"]["RestartPolicy"])


if __name__ == "__main__":
    unittest.main()
