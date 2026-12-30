"""Local random bounds, absence of catalog reads, and per-pack time accounting."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from scripts import lade_llm_context_queries as shared
from scripts.random import single_queries_ray as benchmark


class ManualClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class RecordingSession:
    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, **params):
        self.driver.calls.append((cypher, params))
        if cypher == benchmark.STEP_AT_INDEX_QUERY:
            if self.driver.clock:
                self.driver.clock.now += 0.4
            step = params["step_index"]
            return iter([] if step not in self.driver.step_times else [{"time_minute": self.driver.step_times[step]}])
        if self.driver.clock:
            self.driver.clock.now += 0.1
        return iter([dict(params)])


class RecordingDriver:
    def __init__(self, step_times=None, clock=None):
        self.step_times = step_times or {}
        self.clock = clock
        self.calls = []
        self.session_options = []
        self.closed = False

    def session(self, **kwargs):
        self.session_options.append(kwargs)
        return RecordingSession(self)

    def close(self):
        self.closed = True


class RandomAgentStepTest(unittest.TestCase):
    def test_total_rounds_and_seeded_targets_are_generated_within_bounds(self):
        jobs = list(benchmark.iter_random_jobs(2000, 100, 10000, seed=42))
        self.assertEqual(len(jobs), 2000)
        self.assertEqual([job[1] for job in jobs], list(range(2000)))
        self.assertEqual(jobs, list(benchmark.iter_random_jobs(2000, 100, 10000, seed=42)))
        self.assertGreater(len({job[0] for job in jobs}), 1)
        self.assertGreater(len({job[2] for job in jobs}), 1)
        for drone_id, _, step in jobs:
            self.assertTrue(1 <= int(drone_id.removeprefix("drone-")) <= 100)
            self.assertTrue(1 <= step <= 10000)

    def test_ranges_are_inclusive_and_repeated_targets_are_allowed(self):
        jobs = list(benchmark.iter_random_jobs(100, 3, 7, seed=42))
        self.assertEqual({job[0] for job in jobs}, {"drone-1", "drone-2", "drone-3"})
        self.assertEqual({job[2] for job in jobs}, set(range(1, 8)))
        self.assertEqual(list(benchmark.iter_random_jobs(2, 1, 1)), [("drone-1", 0, 1), ("drone-1", 1, 1)])
        for agent_max, step_max in ((0, 7), (3, 0), (-1, 7)):
            with self.subTest(agent_max=agent_max, step_max=step_max), self.assertRaises(SystemExit):
                list(benchmark.iter_random_jobs(1, agent_max, step_max))

    def test_editable_constants_and_cli_overrides_are_used(self):
        with patch.object(benchmark, "MAX_AGENT_ID", 3), patch.object(benchmark, "MAX_STEP_INDEX", 7):
            defaults = benchmark.parse_args([])
        self.assertEqual((defaults.max_agent_id, defaults.step_index), (3, 7))
        args = benchmark.parse_args(["--max-agent-id", "5", "--max-step-index", "9", "--max-workers", "1"])
        self.assertEqual((args.max_agent_id, args.step_index), (5, 9))
        self.assertEqual(args.agent_ids, [])
        self.assertIsNone(args.time_minute)
        self.assertEqual(benchmark.parse_args(["--step-index", "3715"]).step_index, 3715)

    def test_explicit_agent_subset_still_works(self):
        args = benchmark.parse_args(["--drone-ids", "drone-2,drone-17,drone-2"])
        self.assertEqual(args.agent_ids, ["drone-2", "drone-17"])
        jobs = list(benchmark.iter_random_jobs(20, args.max_agent_id, args.step_index, 42, args.agent_ids))
        self.assertEqual({job[0] for job in jobs}, {"drone-2", "drone-17"})
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            benchmark.parse_args(["--max-agent-id", "2", "--drone-ids", "drone-17"])

    def test_main_does_not_read_database_before_starting_benchmark(self):
        summary = {"started_worker_count": 1, "observed_worker_count": 1}
        with patch.object(shared, "make_driver", side_effect=AssertionError("Unexpected startup database read")) as factory, \
                patch.object(benchmark, "choose_cpu_ids", return_value=[0]), \
                patch.object(benchmark, "run_context_benchmark", return_value=([], [], summary)) as run, \
                patch.object(shared, "print_summary"), redirect_stdout(io.StringIO()) as output:
            benchmark.main(["--run-id", "offline", "--repeat", "20", "--max-workers", "1"])
        factory.assert_not_called()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1].repeat, 20)
        self.assertIn("在本地随机生成", output.getvalue())

    def test_lookup_reads_only_selected_step_and_reports_missing_step(self):
        args = benchmark.parse_args(["--run-id", "offline", "--database", "test-db", "--step-index", "2300"])
        driver = RecordingDriver({2300: 634.0})
        self.assertEqual(benchmark.fetch_step_time_minute(driver, args), 634.0)
        self.assertEqual(driver.calls, [(benchmark.STEP_AT_INDEX_QUERY, {"run_id": "offline", "step_index": 2300})])
        self.assertEqual(driver.session_options, [{"default_access_mode": "READ", "database": "test-db"}])
        with self.assertRaisesRegex(RuntimeError, "MAX_STEP_INDEX"):
            benchmark.fetch_step_time_minute(RecordingDriver(), args)

    def test_step_lookup_is_included_in_context_latency_and_time_windows(self):
        args = benchmark.parse_args([
            "--run-id", "offline", "--step-index", "2300", "--history-steps", "10",
            "--event-window-minutes", "30", "--param", "extra=123",
        ])
        clock = ManualClock()
        driver = RecordingDriver({2300: 634.0, 101: 452.5}, clock)
        queries = shared.select_queries("i1,i2,i4") + [shared.ContextQuery(
            "custom-state", "custom_state", "custom", ("state_id",), "lookup by generated state id",
            "MATCH (a:AgentState {id: $state_id}) RETURN a.id",
        )]
        with patch.object(benchmark, "pin_actor_threads", return_value=1), \
                patch.object(benchmark.os, "sched_getaffinity", return_value={0}), \
                patch.object(benchmark.time, "perf_counter", clock):
            worker = benchmark.RayContextWorker(0, 0, queries, args, driver_factory=lambda *a, **kw: driver)
            self.assertEqual(driver.calls, [])
            first, first_records = worker.execute("drone-17", 0, 2300)
            second, second_records = worker.execute("drone-2", 1, 101)
            worker.close()
        for context, records, drone, step, minute, round_number in (
            (first, first_records, "drone-17", 2300, 634.0, 1),
            (second, second_records, "drone-2", 101, 452.5, 2),
        ):
            state_id = f"offline-{step}-{drone}"
            self.assertEqual((context["drone_id"], context["state_id"]), (drone, state_id))
            self.assertEqual(context["state_id_source"], "generated")
            self.assertEqual((context["step_index"], context["time_minute"]), (step, minute))
            self.assertEqual(context["round_number"], round_number)
            self.assertEqual(context["step_time_lookup_count"], 1)
            self.assertEqual(context["step_time_lookup_ms"], 400.0)
            self.assertEqual(context["total_elapsed_ms"], 800.0)
            self.assertEqual(len(records), 4)
            for record in records:
                self.assertTrue(record["success"])
                self.assertEqual(record["elapsed_ms"], 100.0)
                params = record["params"]
                self.assertEqual((params["drone_id"], params["state_id"]), (drone, state_id))
                self.assertEqual((params["step_index"], params["start_step"]), (step, step - 9))
                self.assertEqual((params["time_minute"], params["start_time"]), (minute, minute - 30))
                self.assertEqual(params["extra"], 123)
        self.assertEqual(len(driver.calls), 10)
        self.assertEqual((args.step_index, args.time_minute, dict(args.param)), (2300, None, {"extra": 123}))
        self.assertTrue(driver.closed)

    def test_step_only_queries_do_not_lookup_time_or_read_any_catalog(self):
        args = benchmark.parse_args(["--run-id", "offline"])
        clock = ManualClock()
        driver = RecordingDriver(clock=clock)
        with patch.object(benchmark, "pin_actor_threads", return_value=1), \
                patch.object(benchmark.os, "sched_getaffinity", return_value={0}), \
                patch.object(benchmark.time, "perf_counter", clock):
            worker = benchmark.RayContextWorker(
                0, 0, shared.select_queries("i1"), args, driver_factory=lambda *a, **kw: driver,
            )
            context, records = worker.execute("drone-17", 0, 7)
        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(context["step_time_lookup_count"], 0)
        self.assertEqual(context["total_elapsed_ms"], 100.0)
        self.assertEqual(records[0]["elapsed_ms"], 100.0)
        self.assertIsNone(context["time_minute"])

    def test_params_cannot_override_generated_ids_and_times(self):
        for name in ("run_id", "drone_id", "state_id", "step_index", "start_step", "time_minute", "start_time"):
            with self.subTest(name=name), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                benchmark.parse_args(["--param", f"{name}=1"])

    def test_dry_run_needs_neither_database_nor_ray(self):
        with patch.object(shared, "make_driver") as factory, \
                patch.object(benchmark, "load_ray") as load_ray, redirect_stdout(io.StringIO()) as output:
            benchmark.main([
                "--dry-run", "--queries", "i1,i2,i4", "--run-id", "offline", "--repeat", "20",
                "--max-workers", "1", "--max-agent-id", "100", "--step-index", "3715", "--seed", "42",
            ])
        factory.assert_not_called()
        load_ray.assert_not_called()
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["total_rounds"], payload["total_queries"]), (20, 60))
        self.assertEqual((payload["max_agent_id"], payload["max_step_index"]), (100, 3715))
        self.assertFalse(payload["state_catalog_preloaded"])


if __name__ == "__main__":
    unittest.main()
