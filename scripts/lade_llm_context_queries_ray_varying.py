"""Single-node Ray benchmark that randomly varies (drone_id, step_index) on persistent actors.

Unlike invoking lade_llm_context_queries_ray.py once per step, this runner starts
the local Ray runtime and pinned actors once, preloads the run's valid Step/Drone
catalog from Neo4j, and streams randomly sampled (drone_id, step_index) jobs
continuously across the persistent actors.
"""

import argparse
import copy
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lade_llm_context_queries as shared
from scripts import lade_llm_context_queries_ray as ray_bench


DEFAULT_TOTAL_CONTEXTS = 100
DEFAULT_WORKERS = 1
DEFAULT_POOL_SIZE = 2
DEFAULT_QUERIES = "all"
DEFAULT_DRY_RUN_DRONE_RANGE = "1-100"
DEFAULT_DRY_RUN_STEP_RANGE = "1-10000"


def parse_int_range(raw, flag_name):
    match = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", raw or "")
    if not match:
        raise SystemExit(f"{flag_name} 格式必须为 START-END，例如 1-100，实际为：{raw}")
    start, end = int(match.group(1)), int(match.group(2))
    if start > end:
        raise SystemExit(f"{flag_name} 起始值不能大于结束值：{raw}")
    return start, end


def drone_sort_key(drone_id):
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", drone_id))


def fetch_run_catalog(driver, args):
    session_kwargs = {"default_access_mode": "READ"}
    if args.database:
        session_kwargs["database"] = args.database
    with driver.session(**session_kwargs) as session:
        step_rows = [
            shared.row_to_dict(row)
            for row in session.run(
                """
                MATCH (s:Step {run_id: $run_id})
                WHERE s.step_index IS NOT NULL AND s.time_minute IS NOT NULL
                RETURN s.step_index AS step_index, s.time_minute AS time_minute
                ORDER BY s.step_index ASC
                """,
                run_id=args.run_id,
            )
        ]
        drone_rows = [
            shared.row_to_dict(row)
            for row in session.run(
                """
                MATCH (d:Drone {run_id: $run_id})
                WHERE d.id IS NOT NULL
                RETURN d.id AS drone_id
                """,
                run_id=args.run_id,
            )
        ]
    step_to_time = {int(row["step_index"]): float(row["time_minute"]) for row in step_rows}
    if not step_to_time:
        raise SystemExit(f"在数据库中找不到 run_id={args.run_id} 的有效 Step 节点")
    drone_ids = sorted({str(row["drone_id"]) for row in drone_rows}, key=drone_sort_key)
    if not drone_ids:
        raise SystemExit(f"在数据库中找不到 run_id={args.run_id} 的有效 Drone 节点")
    return drone_ids, step_to_time


def select_candidate_drones(available_drones, *, drone_ids_csv=None, drone_id_list=None, drone_range=None):
    available_set = set(available_drones)
    explicit = []
    explicit.extend(drone_id_list or [])
    explicit.extend(shared.parse_csv(drone_ids_csv))

    if explicit and drone_range:
        raise SystemExit("--drone-ids/--drone-id 与 --drone-range 不能同时指定")

    if explicit:
        deduped = list(dict.fromkeys(explicit))
        missing = [item for item in deduped if item not in available_set]
        if missing:
            preview = ", ".join(missing[:5])
            raise SystemExit(f"指定的无人机 ID 不在当前 run 中：{preview}")
        return deduped

    if drone_range:
        start, end = parse_int_range(drone_range, "--drone-range")
        wanted = [f"drone-{idx}" for idx in range(start, end + 1)]
        matched = [item for item in wanted if item in available_set]
        if not matched:
            raise SystemExit(f"--drone-range {drone_range} 在当前 run 中没有匹配的无人机")
        return matched

    return list(available_drones)


def select_candidate_steps(step_to_time, *, step_range=None):
    if not step_range:
        return dict(step_to_time)
    start, end = parse_int_range(step_range, "--step-range")
    filtered = {step: ts for step, ts in step_to_time.items() if start <= step <= end}
    if not filtered:
        available_min, available_max = min(step_to_time), max(step_to_time)
        raise SystemExit(
            f"--step-range {step_range} 在当前 run 中没有匹配的 Step（库内范围：{available_min}-{available_max}）"
        )
    return filtered


def sample_jobs(drone_ids, step_to_time, total_contexts, seed):
    if not drone_ids:
        raise SystemExit("候选无人机列表不能为空")
    if not step_to_time:
        raise SystemExit("候选 Step 列表不能为空")
    if total_contexts < 1:
        raise SystemExit("--total-contexts 必须是大于 0 的整数")

    ordered_steps = sorted(step_to_time)
    n_drones = len(drone_ids)
    n_steps = len(ordered_steps)
    pool_size = n_drones * n_steps
    rng = random.Random(seed)

    if total_contexts <= pool_size:
        pair_indices = rng.sample(range(pool_size), total_contexts)
    else:
        pair_indices = []
        while len(pair_indices) < total_contexts:
            cycle = list(range(pool_size))
            rng.shuffle(cycle)
            if pool_size > 1 and pair_indices and cycle[0] == pair_indices[-1]:
                cycle[0], cycle[-1] = cycle[-1], cycle[0]
            pair_indices.extend(cycle)
        pair_indices = pair_indices[:total_contexts]

    jobs = []
    for context_index, pair_index in enumerate(pair_indices):
        drone_idx, step_idx = divmod(pair_index, n_steps)
        drone_id = drone_ids[drone_idx]
        step_index = ordered_steps[step_idx]
        jobs.append((drone_id, step_index, step_to_time[step_index], context_index))
    return jobs


class VaryingRayContextWorker:
    def __init__(self, worker_index, cpu_id, queries, args, driver_factory=None):
        self.worker_index = worker_index
        self.cpu_id = cpu_id
        self.thread_count = ray_bench.pin_actor_threads(cpu_id)
        self.queries = queries
        self.args = args
        self.pid = os.getpid()
        factory = shared.make_driver if driver_factory is None else driver_factory
        self.driver = factory(
            args.uri,
            args.user,
            args.password,
            max_connection_pool_size=args.max_connection_pool_size,
        )

    def ready(self):
        import ray

        self.thread_count = ray_bench.pin_actor_threads(self.cpu_id)
        socket, core = ray_bench.physical_core(self.cpu_id)
        return {
            "worker_index": self.worker_index,
            "worker_pid": self.pid,
            "cpu_id": self.cpu_id,
            "affinity_cpus": sorted(os.sched_getaffinity(0)),
            "physical_socket": socket,
            "physical_core": core,
            "ray_assigned_resources": ray.get_runtime_context().get_assigned_resources(),
            "pinned_thread_count": self.thread_count,
        }

    def execute(self, drone_id, step_index, time_minute, context_index):
        ray_bench.pin_actor_threads(self.cpu_id)
        job_args = copy.copy(self.args)
        job_args.step_index = step_index
        job_args.time_minute = time_minute
        context, records = shared.execute_context(
            self.driver, self.queries, job_args, drone_id, context_index
        )
        metadata = {
            "concurrency_mode": "ray_varying",
            "worker_pid": self.pid,
            "worker_index": self.worker_index,
            "cpu_id": self.cpu_id,
            "affinity_cpus": sorted(os.sched_getaffinity(0)),
        }
        if metadata["affinity_cpus"] != [self.cpu_id]:
            raise RuntimeError("Actor 执行线程的 CPU 绑定发生变化")
        context.update(metadata)
        for record in records:
            record.update(metadata)
        return context, records

    def close(self):
        if self.driver is not None:
            self.driver.close()
            self.driver = None


def validate_jobs_params(queries, args, jobs):
    sample_job = jobs[0]
    probe_args = copy.copy(args)
    probe_args.step_index = sample_job[1]
    probe_args.time_minute = sample_job[2]
    for query in queries:
        shared.build_params(query, probe_args, sample_job[0])


def run_varying_benchmark(queries, args, jobs, *, candidate_drone_count, candidate_step_count,
                          seed, driver_factory=None, cpu_ids=None):
    if not jobs:
        raise SystemExit("抽样任务列表为空")
    validate_jobs_params(queries, args, jobs)
    cpu_ids = ray_bench.choose_cpu_ids(
        args.max_workers,
        args.cpu_ids if cpu_ids is None else ",".join(map(str, cpu_ids)),
    )
    ray = ray_bench.load_ray()
    if ray.is_initialized():
        raise RuntimeError("该入口需要独立本地 Ray runtime；当前 Python 已连接 Ray，请使用独立进程运行")

    total_jobs = len(jobs)
    job_iter = iter(jobs)
    actors, worker_info, contexts, records = [], [], [], []
    cleanup_errors = []
    log_lock = threading.Lock()
    ray_temp_dir = tempfile.mkdtemp(prefix="lade-context-ray-varying-", dir="/tmp")
    wall_start = time.perf_counter()
    query_phase_start = query_phase_end = None
    try:
        pythonpath = os.pathsep.join(filter(None, (str(REPO_ROOT), os.environ.get("PYTHONPATH"))))
        ray.init(
            address="local",
            num_cpus=args.max_workers,
            include_dashboard=False,
            object_store_memory=128 * 1024 * 1024,
            _temp_dir=ray_temp_dir,
            _node_ip_address="127.0.0.1",
            log_to_driver=False,
            runtime_env={
                "env_vars": {
                    "PYTHONPATH": pythonpath,
                    "OMP_NUM_THREADS": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "MKL_NUM_THREADS": "1",
                }
            },
        )
        actor_class = ray.remote(
            num_cpus=1, max_concurrency=1, max_restarts=0, max_task_retries=0
        )(VaryingRayContextWorker)
        for index, cpu in enumerate(cpu_ids):
            actors.append(actor_class.remote(index, cpu, queries, args, driver_factory))
        worker_info = ray.get([actor.ready.remote() for actor in actors], timeout=args.startup_timeout)
        if len({info["worker_pid"] for info in worker_info}) != args.max_workers:
            raise RuntimeError("Ray 未创建预期数量的独立 Actor 进程")
        for cpu, info in zip(cpu_ids, worker_info):
            if info["affinity_cpus"] != [cpu]:
                raise RuntimeError(f"Actor CPU 绑定校验失败：{info}")

        query_phase_start = time.perf_counter()
        pending = {}
        for actor in actors:
            job = next(job_iter, None)
            if job is not None:
                pending[actor.execute.remote(*job)] = actor
        while pending:
            ready, _ = ray.wait(list(pending), num_returns=1)
            ref = ready[0]
            actor = pending.pop(ref)
            context, query_records = ray.get(ref)
            contexts.append(context)
            records.extend(query_records)
            shared.append_jsonl(args.context_jsonl, context, log_lock)
            shared.append_jsonl(args.query_log_jsonl, query_records, log_lock)
            if args.print_context:
                print(json.dumps(context, ensure_ascii=False, indent=2))
            if args.progress_every and len(contexts) % args.progress_every == 0:
                print(f"进度: {len(contexts)}/{total_jobs} contexts", flush=True)
            job = next(job_iter, None)
            if job is not None:
                pending[actor.execute.remote(*job)] = actor
        query_phase_end = time.perf_counter()
    finally:
        close_refs = []
        for actor in actors:
            try:
                close_refs.append(actor.close.remote())
            except Exception as exc:
                cleanup_errors.append(type(exc).__name__)
        if close_refs:
            try:
                ray.get(close_refs, timeout=10)
            except Exception as exc:
                cleanup_errors.append(type(exc).__name__)
        for actor in actors:
            try:
                ray.kill(actor, no_restart=True)
            except Exception as exc:
                cleanup_errors.append(type(exc).__name__)
        try:
            ray.shutdown()
        finally:
            shutil.rmtree(ray_temp_dir, ignore_errors=True)

    wall_end = time.perf_counter()
    wall_ms = (wall_end - wall_start) * 1000
    sampled_drones = {job[0] for job in jobs}
    sampled_steps = [job[1] for job in jobs]
    sampled_pairs = {(job[0], job[1]) for job in jobs}

    summary = shared.summarize(records, contexts, wall_ms)
    summary.update(
        concurrency_mode="ray_varying",
        sampling_mode="random",
        seed=seed,
        total_contexts=total_jobs,
        candidate_drone_count=candidate_drone_count,
        candidate_step_count=candidate_step_count,
        unique_drone_count=len(sampled_drones),
        unique_step_count=len(set(sampled_steps)),
        unique_pair_count=len(sampled_pairs),
        sampled_step_min=min(sampled_steps),
        sampled_step_max=max(sampled_steps),
        drone_range=args.drone_range,
        step_range=args.step_range,
        max_workers=args.max_workers,
        ray_cpus_per_actor=1,
        started_worker_count=len(worker_info),
        worker_info=worker_info,
        cpu_ids=cpu_ids,
        observed_worker_count=len({c["worker_pid"] for c in contexts}),
        worker_pids=sorted({c["worker_pid"] for c in contexts}),
        max_connection_pool_size_per_process=args.max_connection_pool_size,
        cpu_binding="distinct_physical_cores",
        system_cpu_exclusivity=False,
        ray_startup_ms=round((query_phase_start - wall_start) * 1000, 3) if query_phase_start else None,
        query_phase_wall_ms=round((query_phase_end - query_phase_start) * 1000, 3)
        if query_phase_start and query_phase_end
        else None,
        ray_cleanup_ms=round((wall_end - query_phase_end) * 1000, 3) if query_phase_end else None,
        ray_temp_dir_cleaned=not Path(ray_temp_dir).exists(),
        cleanup_errors=cleanup_errors,
    )
    if args.summary_json:
        path = Path(args.summary_json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return contexts, records, summary


def build_dry_run_catalog(args):
    explicit = []
    explicit.extend(args.drone_id or [])
    explicit.extend(shared.parse_csv(args.drone_ids))
    if explicit and args.drone_range:
        raise SystemExit("--drone-ids/--drone-id 与 --drone-range 不能同时指定")
    if explicit:
        drone_ids = list(dict.fromkeys(explicit))
    else:
        start, end = parse_int_range(args.drone_range or DEFAULT_DRY_RUN_DRONE_RANGE, "--drone-range")
        drone_ids = [f"drone-{idx}" for idx in range(start, end + 1)]

    step_start, step_end = parse_int_range(args.step_range or DEFAULT_DRY_RUN_STEP_RANGE, "--step-range")
    step_to_time = {step: float(step) for step in range(step_start, step_end + 1)}
    return drone_ids, step_to_time


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="常驻 Ray Actor 随机变化 (drone_id, step_index) 上下文查询压测。"
    )
    parser.add_argument("--uri", default=os.environ.get("NEO4J_URI", shared.DEFAULT_URI))
    parser.add_argument("--user", default=os.environ.get("NEO4J_USER", shared.DEFAULT_USER))
    parser.add_argument("--password", default=os.environ.get("NEO4J_PASSWORD", shared.DEFAULT_PASSWORD))
    parser.add_argument("--database", default=os.environ.get("NEO4J_DATABASE"))
    parser.add_argument("--run-id", default=os.environ.get("KG_RUN_ID"))
    parser.add_argument("--queries", default=DEFAULT_QUERIES, help="查询包、id、范围或类别，默认 all")
    parser.add_argument("--query-file", type=Path)
    parser.add_argument("--replace-default-queries", action="store_true")
    parser.add_argument("--list-queries", action="store_true")
    parser.add_argument("--drone-id", action="append", default=[], help="显式指定候选 drone id，可重复传入")
    parser.add_argument("--drone-ids", default=None, help="逗号分隔候选 drone id")
    parser.add_argument("--drone-range", default=None, help="候选 drone 编号范围，例如 1-100；未指定时自动从库内读取全部 Drone")
    parser.add_argument("--step-range", default=None, help="候选 step 范围，例如 1-10000；未指定时自动从库内读取全部 Step")
    parser.add_argument("--total-contexts", type=shared.positive_int, default=DEFAULT_TOTAL_CONTEXTS,
                        help="总共执行的随机上下文次数，默认 100")
    parser.add_argument("--seed", type=int, default=None, help="随机种子；未指定时自动生成并输出，便于复现")
    parser.add_argument("--history-steps", type=shared.positive_int, default=20)
    parser.add_argument("--event-window-minutes", type=float, default=30.0)
    parser.add_argument("--deadline-horizon-minutes", type=float, default=60.0)
    shared.add_context_arguments(parser)
    parser.add_argument("--limit", type=shared.positive_int, default=10)
    parser.add_argument("--max-workers", type=shared.positive_int, default=DEFAULT_WORKERS,
                        help="常驻 Actor 进程数，默认 1；每进程绑定不同物理核心")
    parser.add_argument("--cpu-ids", help="指定逻辑 CPU 编号，数量须等于 --max-workers 且属于不同物理核心")
    parser.add_argument("--startup-timeout", type=shared.positive_int, default=180)
    parser.add_argument("--max-connection-pool-size", type=shared.positive_int, default=DEFAULT_POOL_SIZE,
                        help="每个 Actor 的 Neo4j 连接池上限，默认 2")
    parser.add_argument("--param", action="append", type=shared.parse_param, default=[])
    parser.add_argument("--query-log-jsonl", type=Path, default=None, help="逐条查询耗时 JSONL；仅传入时写入")
    parser.add_argument("--context-jsonl", type=Path, default=None, help="LLM 上下文 JSONL；仅传入时写入")
    parser.add_argument("--summary-json", type=Path, default=None, help="跨 step 汇总统计 JSON；仅传入时写入")
    parser.add_argument("--include-cypher", action="store_true")
    parser.add_argument("--print-context", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="预览抽样计划，不启动 Ray、不连接数据库")
    parser.add_argument("--progress-every", type=shared.non_negative_int, default=20)
    args = parser.parse_args(argv)
    # Placeholders mutated per job inside VaryingRayContextWorker.execute
    args.step_index = None
    args.time_minute = None
    return args


def print_varying_summary(summary):
    print(
        f"\n随机抽样统计: seed={summary['seed']} contexts={summary['total_contexts']} "
        f"去重drone={summary['unique_drone_count']}/{summary['candidate_drone_count']} "
        f"去重step={summary['unique_step_count']}/{summary['candidate_step_count']} "
        f"step区间=[{summary['sampled_step_min']}, {summary['sampled_step_max']}] "
        f"去重组合={summary['unique_pair_count']}"
    )
    print(
        f"阶段耗时: ray_startup={summary['ray_startup_ms']}ms "
        f"query_phase={summary['query_phase_wall_ms']}ms "
        f"ray_cleanup={summary['ray_cleanup_ms']}ms"
    )
    shared.print_summary(summary)


def main(argv=None):
    args = parse_args(argv)
    queries = shared.load_queries(args)
    if args.list_queries:
        shared.print_query_list(queries)
        return
    selected = shared.select_queries(args.queries, queries=queries)
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 2**31)

    if args.dry_run:
        drone_ids, step_to_time = build_dry_run_catalog(args)
        jobs = sample_jobs(drone_ids, step_to_time, args.total_contexts, seed)
        preview = {
            "mode": "dry_run",
            "sampling_mode": "random",
            "seed": seed,
            "run_id": args.run_id,
            "uri": args.uri,
            "queries": [q.id for q in selected],
            "query_count": len(selected),
            "max_workers": args.max_workers,
            "max_connection_pool_size": args.max_connection_pool_size,
            "total_contexts": args.total_contexts,
            "candidate_drone_count": len(drone_ids),
            "candidate_step_count": len(step_to_time),
            "unique_drone_count": len({job[0] for job in jobs}),
            "unique_step_count": len({job[1] for job in jobs}),
            "outputs": {
                "summary_json": str(args.summary_json) if args.summary_json else None,
                "query_log_jsonl": str(args.query_log_jsonl) if args.query_log_jsonl else None,
                "context_jsonl": str(args.context_jsonl) if args.context_jsonl else None,
            },
            "sample_preview": [
                {"context_index": job[3], "drone_id": job[0], "step_index": job[1]}
                for job in jobs[:10]
            ],
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return

    if not args.run_id:
        raise SystemExit("需要 --run-id 或 KG_RUN_ID")

    cpu_ids = ray_bench.choose_cpu_ids(args.max_workers, args.cpu_ids)
    driver = shared.make_driver(args.uri, args.user, args.password, max_connection_pool_size=1)
    try:
        all_drones, all_steps = fetch_run_catalog(driver, args)
    finally:
        driver.close()

    max_step = max(all_steps)
    candidate_drones = select_candidate_drones(
        all_drones,
        drone_ids_csv=args.drone_ids,
        drone_id_list=args.drone_id,
        drone_range=args.drone_range,
    )
    candidate_steps = select_candidate_steps(all_steps, step_range=args.step_range)
    jobs = sample_jobs(candidate_drones, candidate_steps, args.total_contexts, seed)

    print(f"连接: {args.uri} user={args.user} database={args.database} run_id={args.run_id}")
    print(
        f"随机抽样: seed={seed} total_contexts={args.total_contexts} "
        f"候选drone={len(candidate_drones)} 候选step={len(candidate_steps)} "
        f"(去重drone={len({j[0] for j in jobs})}, 去重step={len({j[1] for j in jobs})})"
    )
    print(f"Ray 常驻 Actor: {args.max_workers}，查询模板数: {len(selected)}，绑定 CPU: {cpu_ids}")
    if any(job[1] < max_step for job in jobs):
        print(
            f"提示: 抽样包含早于终态 step={max_step} 的历史 step，依赖终态 Task 节点的任务类查询可能返回空。",
            file=sys.stderr,
        )
    for label, path in (
        ("汇总日志", args.summary_json),
        ("查询日志", args.query_log_jsonl),
        ("上下文日志", args.context_jsonl),
    ):
        if path:
            print(f"{label}: {path}")

    _, _, summary = run_varying_benchmark(
        selected,
        args,
        jobs,
        candidate_drone_count=len(candidate_drones),
        candidate_step_count=len(candidate_steps),
        seed=seed,
        cpu_ids=cpu_ids,
    )
    print(
        f"已启动 Actor: {summary['started_worker_count']}，"
        f"有查询返回的 Actor: {summary['observed_worker_count']}"
    )
    print_varying_summary(summary)


if __name__ == "__main__":
    main()
