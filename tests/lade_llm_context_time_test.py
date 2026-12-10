"""Delivery-time conversion checks without a running database or simulation."""

import argparse
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from scripts import lade_llm_context_queries as shared
from scripts import lade_llm_context_queries_process as process
from scripts import lade_llm_context_queries_ray as ray_entry


class StepDriver:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.session_options = []
        self.closed = False

    def session(self, **kwargs):
        self.session_options.append(kwargs)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, query, **params):
        self.calls.append((query, params))
        return iter(self.rows)

    def close(self):
        self.closed = True


def time_args(**overrides):
    values = dict(run_id="run-a", database=None, step_index=None, time_minute=630.1)
    values.update(overrides)
    return argparse.Namespace(**values)


class ContextTimeTest(unittest.TestCase):
    def test_clock_and_minutes_use_delivery_day_minutes(self):
        for raw, expected in (
            ("10:30", 630), ("10:30:06", 630.1), ("08:00:30", 480.5),
            ("00:00:00", 0), ("630.1", 630.1), ("1500", 1500),
        ):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(shared.parse_simulation_time(raw), expected)

    def test_invalid_or_nonfinite_times_are_rejected(self):
        for raw in ("24:00", "10:60", "10:30:60", "10:3", "-1", "nan", "inf", "abc"):
            with self.subTest(raw=raw), self.assertRaises(argparse.ArgumentTypeError):
                shared.parse_simulation_time(raw)

    def test_conversion_uses_run_scoped_stored_times_and_configured_database(self):
        driver = StepDriver([{"step_index": 2300}])
        args = time_args(database="delivery")
        self.assertEqual(shared.fetch_step_index(driver, args), 2300)
        self.assertEqual(driver.session_options, [{"database": "delivery", "default_access_mode": "READ"}])
        query, params = driver.calls[0]
        self.assertIn("Step {run_id: $run_id}", query)
        self.assertIn("s.time_minute <= $time_minute + $tolerance_minutes", query)
        # Same-time historical steps resolve deterministically to the highest step.
        self.assertIn("ORDER BY s.time_minute DESC, s.step_index DESC", query)
        self.assertIn("LIMIT 1", query)
        self.assertEqual(params["run_id"], "run-a")
        self.assertEqual(params["time_minute"], 630.1)
        self.assertGreater(params["tolerance_minutes"], 0)
        self.assertLess(params["tolerance_minutes"] * 60, 0.001)

    def test_no_step_before_time_fails_instead_of_using_a_future_step(self):
        with self.assertRaisesRegex(SystemExit, "早于第一步"):
            shared.fetch_step_index(StepDriver([]), time_args(time_minute=0))

    def test_invalid_conversion_inputs_fail_without_database_calls(self):
        for overrides in (
            {"run_id": None}, {"time_minute": None}, {"time_minute": -1},
            {"time_minute": float("nan")}, {"time_minute": float("inf")},
        ):
            driver = StepDriver([])
            with self.subTest(overrides=overrides), self.assertRaises(SystemExit):
                shared.fetch_step_index(driver, time_args(**overrides))
            self.assertEqual(driver.session_options, [])

    def test_time_only_resolves_once_and_keeps_requested_event_window(self):
        driver = StepDriver([{"step_index": 2300}])
        args = time_args(history_steps=20, event_window_minutes=30,
                         deadline_horizon_minutes=60, limit=10, param=[])
        queries = shared.select_queries("all")
        shared.resolve_time_args(driver, args, queries)
        self.assertEqual(len(driver.calls), 1)
        for query in queries:
            params = shared.build_params(query, args, "drone-1")
            self.assertEqual(params["step_index"], 2300)
            self.assertEqual(params["start_step"], 2281)
            self.assertEqual(params["time_minute"], 630.1)
            self.assertEqual(params["start_time"], 600.1)

    def test_explicit_step_and_time_keep_existing_behavior(self):
        driver = StepDriver([])
        args = time_args(step_index=2300)
        self.assertFalse(shared.needs_time_resolution(args, shared.select_queries("all")))
        shared.resolve_time_args(driver, args, shared.select_queries("all"))
        self.assertEqual(args.step_index, 2300)
        self.assertEqual(driver.calls, [])

    def test_step_only_still_resolves_delivery_time(self):
        driver = StepDriver([{"time_minute": 630.1}])
        args = time_args(step_index=2300, time_minute=None)
        queries = shared.select_queries("all")
        self.assertTrue(shared.needs_time_resolution(args, queries))
        shared.resolve_time_args(driver, args, queries)
        self.assertEqual(args.time_minute, 630.1)
        self.assertEqual(driver.calls[0][1]["step_index"], 2300)

    def test_time_only_dry_run_requires_explicit_step_without_connecting(self):
        with self.assertRaisesRegex(SystemExit, "时间到 step"):
            shared.print_dry_run(shared.select_queries("i1"), time_args())

    def test_all_entries_accept_clock_or_numeric_time_without_step(self):
        with patch.dict(os.environ, {"KG_STEP_INDEX": "", "KG_TIME_MINUTE": ""}):
            for entry in (shared, process, ray_entry):
                for option, value in (("--time", "10:30:06"), ("--time-minute", "630.1")):
                    with self.subTest(entry=entry.__name__, option=option):
                        args = entry.parse_args([option, value])
                        self.assertIsNone(args.step_index)
                        self.assertAlmostEqual(args.time_minute, 630.1)

    def test_all_entrypoints_convert_before_starting_benchmark(self):
        for entry in (shared, process, ray_entry):
            with self.subTest(entry=entry.__name__), ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"KG_STEP_INDEX": "", "KG_TIME_MINUTE": ""}))
                args = entry.parse_args([
                    "--run-id", "run-a", "--time", "10:30:06", "--queries", "i1",
                    "--drone-id", "drone-1", "--max-workers", "1",
                ])
                driver = StepDriver([{"step_index": 2300}])
                stack.enter_context(patch.object(entry, "parse_args", return_value=args))
                factory = stack.enter_context(patch.object(shared, "make_driver", return_value=driver))
                stack.enter_context(patch.object(shared, "print_summary"))
                stack.enter_context(patch("builtins.print"))
                if entry is ray_entry:
                    stack.enter_context(patch.object(ray_entry, "choose_cpu_ids", return_value=[0]))

                def run(*positional, **kwargs):
                    self.assertEqual(args.step_index, 2300)
                    self.assertEqual(args.time_minute, 630.1)
                    self.assertEqual(len(driver.calls), 1)
                    if entry is not shared:
                        self.assertTrue(driver.closed)
                    return [], [], {"observed_worker_count": 1, "worker_pids": [123],
                                    "started_worker_count": 1}

                benchmark = stack.enter_context(patch.object(entry, "run_context_benchmark", side_effect=run))
                entry.main()
                factory.assert_called_once()
                benchmark.assert_called_once()
                self.assertTrue(driver.closed)


if __name__ == "__main__":
    unittest.main()
