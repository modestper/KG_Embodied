"""Unit tests for random varying (drone_id, step_index) Ray context runner and bash wrapper."""

import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import lade_llm_context_queries as shared
from scripts import lade_llm_context_queries_ray as ray_bench
from scripts import lade_llm_context_queries_ray_varying as varying


REPO_ROOT = Path(__file__).resolve().parents[1]
BASH_SCRIPT = REPO_ROOT / "scripts" / "run_varying_context_queries.sh"


class RecordingSession:
    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, **params):
        self.calls.append(dict(params))
        return iter([{"drone_id": params.get("drone_id"), "step_index": params.get("step_index")}])


class RecordingDriver:
    def __init__(self, calls):
        self.calls = calls
        self.closed = False

    def session(self, **kwargs):
        return RecordingSession(self.calls)

    def close(self):
        self.closed = True


class VaryingRayContextQueryTest(unittest.TestCase):
    def test_defaults_match_varying_contract(self):
        args = varying.parse_args([])
        self.assertEqual(args.total_contexts, 100)
        self.assertEqual(args.queries, "all")
        self.assertEqual(args.max_workers, 1)
        self.assertEqual(args.max_connection_pool_size, 2)
        self.assertIsNone(args.summary_json)
        self.assertIsNone(args.query_log_jsonl)
        self.assertIsNone(args.context_jsonl)
        self.assertIsNone(args.seed)
        self.assertIsNone(args.drone_range)
        self.assertIsNone(args.step_range)

    def test_range_and_candidate_selection(self):
        available_drones = [f"drone-{i}" for i in range(1, 11)]
        step_map = {step: step * 0.1 + 400.0 for step in range(100, 201)}

        self.assertEqual(varying.select_candidate_drones(available_drones), available_drones)
        self.assertEqual(
            varying.select_candidate_drones(available_drones, drone_range="2-4"),
            ["drone-2", "drone-3", "drone-4"],
        )
        self.assertEqual(
            varying.select_candidate_drones(available_drones, drone_ids_csv="drone-5,drone-2,drone-5"),
            ["drone-5", "drone-2"],
        )
        with self.assertRaisesRegex(SystemExit, "不能同时指定"):
            varying.select_candidate_drones(available_drones, drone_ids_csv="drone-1", drone_range="1-3")
        with self.assertRaisesRegex(SystemExit, "不在当前 run 中"):
            varying.select_candidate_drones(available_drones, drone_ids_csv="drone-99")
        with self.assertRaisesRegex(SystemExit, "起始值不能大于结束值"):
            varying.parse_int_range("10-5", "--drone-range")

        filtered_steps = varying.select_candidate_steps(step_map, step_range="150-155")
        self.assertEqual(sorted(filtered_steps), [150, 151, 152, 153, 154, 155])
        with self.assertRaisesRegex(SystemExit, "没有匹配的 Step"):
            varying.select_candidate_steps(step_map, step_range="500-600")

    def test_sample_jobs_is_reproducible_and_avoids_duplicates_within_pool(self):
        drones = [f"drone-{i}" for i in range(1, 6)]
        step_map = {step: 400.0 + step * 0.1 for step in range(1, 21)}

        jobs_a = varying.sample_jobs(drones, step_map, total_contexts=30, seed=42)
        jobs_b = varying.sample_jobs(drones, step_map, total_contexts=30, seed=42)
        self.assertEqual(jobs_a, jobs_b)
        self.assertEqual(len(jobs_a), 30)
        self.assertEqual([j[3] for j in jobs_a], list(range(30)))
        # Without replacement when total_contexts <= pool_size (100)
        self.assertEqual(len({(j[0], j[1]) for j in jobs_a}), 30)
        for drone_id, step_idx, time_minute, _ in jobs_a:
            self.assertIn(drone_id, drones)
            self.assertEqual(time_minute, step_map[step_idx])

    def test_sample_jobs_cycles_without_adjacent_duplicates_when_exceeding_pool(self):
        drones = ["drone-1", "drone-2"]
        step_map = {10: 410.0, 20: 420.0}  # pool_size = 4
        jobs = varying.sample_jobs(drones, step_map, total_contexts=11, seed=7)
        self.assertEqual(len(jobs), 11)
        pairs = [(j[0], j[1]) for j in jobs]
        self.assertEqual(set(pairs), {("drone-1", 10), ("drone-1", 20), ("drone-2", 10), ("drone-2", 20)})
        for prev, curr in zip(pairs, pairs[1:]):
            self.assertNotEqual(prev, curr)

    def test_worker_execute_switches_step_and_time_per_job_without_mutating_args(self):
        calls = []
        args = varying.parse_args(["--run-id", "test-run", "--history-steps", "10", "--event-window-minutes", "30"])
        queries = shared.select_queries("i1,i2,i4")
        cpu = sorted(os.sched_getaffinity(0))[0]

        with patch.object(ray_bench, "pin_actor_threads", return_value=1), \
                patch("os.sched_getaffinity", return_value={cpu}):
            worker = varying.VaryingRayContextWorker(
                0, cpu, queries, args, driver_factory=lambda *a, **kw: RecordingDriver(calls)
            )
            ctx1, recs1 = worker.execute("drone-3", 500, 450.0, 0)
            ctx2, recs2 = worker.execute("drone-9", 2300, 634.0, 1)
            worker.close()

        self.assertIsNone(args.step_index)
        self.assertIsNone(args.time_minute)
        self.assertEqual((ctx1["drone_id"], ctx1["step_index"], ctx1["time_minute"]), ("drone-3", 500, 450.0))
        self.assertEqual((ctx2["drone_id"], ctx2["step_index"], ctx2["time_minute"]), ("drone-9", 2300, 634.0))
        self.assertEqual(ctx1["concurrency_mode"], "ray_varying")
        self.assertEqual(len(recs1), 3)
        self.assertEqual(len(recs2), 3)
        # Check dynamic start_step / start_time computed per job
        self.assertEqual(calls[1]["step_index"], 500)
        self.assertEqual(calls[1]["start_step"], 491)
        self.assertEqual(calls[2]["time_minute"], 450.0)
        self.assertEqual(calls[2]["start_time"], 420.0)
        self.assertEqual(calls[4]["step_index"], 2300)
        self.assertEqual(calls[4]["start_step"], 2291)
        self.assertEqual(calls[5]["time_minute"], 634.0)
        self.assertEqual(calls[5]["start_time"], 604.0)

    def test_dry_run_skips_ray_and_db_and_respects_output_switches(self):
        buf = io.StringIO()
        with patch.object(ray_bench, "load_ray") as load_ray, \
                patch.object(shared, "make_driver") as make_driver, \
                redirect_stdout(buf):
            varying.main([
                "--dry-run", "--run-id", "offline", "--seed", "123",
                "--drone-range", "1-10", "--step-range", "100-200",
                "--total-contexts", "15", "--queries", "core",
                "--summary-json", "out/summary.json",
            ])
        load_ray.assert_not_called()
        make_driver.assert_not_called()
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "dry_run")
        self.assertEqual(payload["seed"], 123)
        self.assertEqual(payload["total_contexts"], 15)
        self.assertEqual(payload["query_count"], 7)
        self.assertEqual(payload["outputs"]["summary_json"], "out/summary.json")
        self.assertIsNone(payload["outputs"]["query_log_jsonl"])
        self.assertIsNone(payload["outputs"]["context_jsonl"])
        self.assertEqual(len(payload["sample_preview"]), 10)

    def test_bash_wrapper_help_and_validation(self):
        help_res = subprocess.run(
            ["bash", str(BASH_SCRIPT), "--help"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("--total-contexts", help_res.stdout)
        self.assertIn("--summary-json", help_res.stdout)

        bad_res = subprocess.run(
            ["bash", str(BASH_SCRIPT), "--drone-ids", "drone-1", "--drone-range", "1-5"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_res.returncode, 2)
        self.assertIn("不能同时指定", bad_res.stderr)


if __name__ == "__main__":
    unittest.main()
