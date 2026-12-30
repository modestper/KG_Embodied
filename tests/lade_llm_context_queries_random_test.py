"""Offline checks for random steps with the original drone/repeat workload."""

import io
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from scripts import lade_llm_context_queries as shared
from scripts.random import lade_llm_context_queries_ray as benchmark


class RecordingSession:
    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, **params):
        self.driver.calls.append(params)
        if self.driver.catalog is not None:
            return iter(self.driver.catalog)
        return iter([dict(params)])


class RecordingDriver:
    def __init__(self, catalog=None):
        self.catalog = catalog
        self.calls = []
        self.session_options = []
        self.closed = False

    def session(self, **kwargs):
        self.session_options.append(kwargs)
        return RecordingSession(self)

    def close(self):
        self.closed = True


class RandomStepQueryTest(unittest.TestCase):
    def test_random_jobs_preserve_ids_repeat_counts_and_context_indices(self):
        drone_ids = ["drone-2", "drone-17", "drone-99"]
        # A sparse catalog must never produce a missing step between entries.
        steps = [(7, 401.25), (101, 452.5), (2300, 634.0)]
        jobs = list(benchmark.iter_random_jobs(drone_ids, 20, steps, seed=42))
        self.assertEqual(jobs, list(benchmark.iter_random_jobs(drone_ids, 20, steps, seed=42)))
        self.assertEqual(Counter(job[0] for job in jobs), dict.fromkeys(drone_ids, 20))
        self.assertEqual([job[0] for job in jobs], drone_ids * 20)
        self.assertEqual([job[1] for job in jobs], list(range(60)))
        self.assertEqual({job[2:] for job in jobs}, set(steps))

    def test_empty_catalog_fails_before_ray_startup(self):
        args = benchmark.parse_args(["--run-id", "offline"])
        with patch.object(benchmark, "load_ray") as load:
            with self.assertRaisesRegex(SystemExit, "没有可随机抽取"):
                benchmark.run_context_benchmark(shared.select_queries("i1"), args, step_choices=[])
        load.assert_not_called()

    def test_catalog_uses_run_and_upper_bounds_and_keeps_matching_times(self):
        args = benchmark.parse_args([
            "--run-id", "offline", "--database", "test-db", "--step-index", "2300", "--time-minute", "700",
        ])
        driver = RecordingDriver([
            {"step_index": 7, "time_minute": 401.0},
            {"step_index": 7, "time_minute": 401.25},
            {"step_index": 2300, "time_minute": 634.0},
        ])
        self.assertEqual(benchmark.fetch_step_choices(driver, args), [(7, 401.25), (2300, 634.0)])
        self.assertEqual(driver.calls, [{"run_id": "offline", "max_step_index": 2300, "max_time_minute": 700.0}])
        self.assertEqual(driver.session_options, [{"default_access_mode": "READ", "database": "test-db"}])
        with self.assertRaisesRegex(SystemExit, "找不到可随机抽取"):
            benchmark.fetch_step_choices(RecordingDriver([]), args)

    def test_worker_uses_one_step_per_pack_and_updates_all_time_windows(self):
        args = benchmark.parse_args([
            "--run-id", "offline", "--drone-id", "drone-17", "--step-index", "2300",
            "--time-minute", "700", "--history-steps", "10", "--event-window-minutes", "30",
        ])
        driver = RecordingDriver()
        with patch.object(benchmark, "pin_actor_threads", return_value=1), \
                patch.object(benchmark.os, "sched_getaffinity", return_value={0}):
            worker = benchmark.RayContextWorker(
                0, 0, shared.select_queries("i1,i2,i4"), args,
                driver_factory=lambda *a, **kw: driver,
            )
            first, first_records = worker.execute("drone-17", 0, 2300, 634.0)
            second, second_records = worker.execute("drone-17", 1, 101, 452.5)
            worker.close()
        for context, records, step, minute in (
            (first, first_records, 2300, 634.0), (second, second_records, 101, 452.5),
        ):
            self.assertEqual(context["drone_id"], "drone-17")
            self.assertEqual((context["step_index"], context["time_minute"]), (step, minute))
            self.assertEqual(context["concurrency_mode"], "ray")
            self.assertTrue(all(record["success"] for record in records))
            for record in records:
                self.assertEqual(record["drone_id"], "drone-17")
                self.assertEqual(record["step_index"], step)
                self.assertEqual(record["time_minute"], minute)
                self.assertEqual(record["params"]["step_index"], step)
                self.assertEqual(record["params"]["start_step"], step - 9)
                self.assertEqual(record["params"]["time_minute"], minute)
                self.assertEqual(record["params"]["start_time"], minute - 30)
        self.assertEqual((args.step_index, args.time_minute), (2300, 700.0))
        self.assertTrue(driver.closed)

    def test_explicit_params_cannot_silently_override_random_time(self):
        for name in ("step_index", "start_step", "time_minute", "start_time"):
            with self.subTest(name=name), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                benchmark.parse_args(["--param", f"{name}=1"])

    def test_dry_run_does_not_connect_or_start_ray(self):
        with patch.object(shared, "make_driver") as make_driver, \
                patch.object(benchmark, "load_ray") as load_ray, redirect_stdout(io.StringIO()) as output:
            benchmark.main([
                "--dry-run", "--queries", "all", "--run-id", "offline", "--drone-id", "drone-17",
                "--step-index", "2300", "--time-minute", "634",
            ])
        make_driver.assert_not_called()
        load_ray.assert_not_called()
        self.assertEqual(len(output.getvalue().splitlines()), 57)


if __name__ == "__main__":
    unittest.main()
