"""Shared delivery-time values and Step lookup used by CLI and manual queries."""

import math
import re


TIME_TOLERANCE_MINUTES = 1e-7
STEP_AT_TIME_QUERY = """
MATCH (s:Step {run_id: $run_id})
WHERE s.time_minute <= $time_minute + $tolerance_minutes
RETURN s.step_index AS step_index, s.time_minute AS time_minute
ORDER BY s.time_minute DESC, s.step_index DESC
LIMIT 1
"""
STEP_AT_INDEX_QUERY = """
MATCH (s:Step {run_id: $run_id, step_index: $step_index})
RETURN s.step_index AS step_index, s.time_minute AS time_minute
ORDER BY s.time_minute DESC
LIMIT 1
"""


def parse_delivery_time(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("配送时间必须是分钟数或 HH:MM[:SS]")
    raw = str(value).strip()
    if ":" in raw:
        match = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::([0-5]\d(?:\.\d+)?))?", raw)
        if not match or int(match[1]) > 23:
            raise ValueError("配送时间格式必须是 HH:MM 或 HH:MM:SS（00:00:00–23:59:59）")
        return int(match[1]) * 60 + int(match[2]) + float(match[3] or 0) / 60
    try:
        minute = float(raw)
    except ValueError:
        raise ValueError("配送时间必须是分钟数或 HH:MM[:SS]") from None
    if not math.isfinite(minute) or minute < 0:
        raise ValueError("配送时间必须是有限的非负分钟数")
    return minute
