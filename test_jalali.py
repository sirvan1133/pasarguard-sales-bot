"""Jalali calendar: converter anchors + display formatters.
Run: python3 test_jalali.py

The converter is checked against 132 dates produced independently by the
platform ICU calendar (node Intl, 'en-u-ca-persian'), including Nowruz
boundaries and the leap Esfand of 1403. No real customer data is used.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from sales_common import fmt_jalali_date, fmt_jalali_dt, fmt_jalali_ts, gregorian_to_jalali  # noqa: E402

failed = 0


def check(name, cond, detail=""):
    global failed
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"  [{detail}]"))
    if not cond:
        failed += 1


# 1. converter vs the independent ICU table (132 dates, 2023-2028)
expected = json.loads((HERE / "jalali-expected.json").read_text())
bad = []
for key, want in expected.items():
    y, m, d = (int(x) for x in key.split("-"))
    got = gregorian_to_jalali(y, m, d)
    if list(got) != want:
        bad.append(f"{key}: got {got}, want {want}")
check(f"converter matches ICU table ({len(expected)} dates)", not bad, "; ".join(bad[:3]))

# 2. well-known anchors
check("Nowruz 1405", gregorian_to_jalali(2026, 3, 21) == (1405, 1, 1))
check("2026-12-01 is 1405-09-10", gregorian_to_jalali(2026, 12, 1) == (1405, 9, 10))
check("leap Esfand 1403 has 30 days", gregorian_to_jalali(2025, 3, 20) == (1403, 12, 30))
check("day after leap Esfand is Nowruz", gregorian_to_jalali(2025, 3, 21) == (1404, 1, 1))
check("2024-03-20 is 1403-01-01", gregorian_to_jalali(2024, 3, 20) == (1403, 1, 1))

# 3. formatters keep the old "YYYY-MM-DD HH:MM" shape (Latin digits)
tehran = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc) + timedelta(hours=3, minutes=30)
check("fmt_jalali_dt shape+value", fmt_jalali_dt(tehran) == "1405-09-10 07:30", fmt_jalali_dt(tehran))
check("fmt_jalali_date", fmt_jalali_date(tehran) == "1405-09-10", fmt_jalali_date(tehran))
# 2026-12-01 00:30 UTC == 04:00 Tehran
ts = int(datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc).timestamp())
check("fmt_jalali_ts (epoch -> Tehran Jalali)", fmt_jalali_ts(ts) == "1405-09-10 04:00", fmt_jalali_ts(ts))
check("fmt_jalali_ts(0) is '-'", fmt_jalali_ts(0) == "-")
check("fmt_jalali_ts(None) is '-'", fmt_jalali_ts(None) == "-")

# 4. ordering is preserved: Jalali strings sort the same as the epochs
import random
random.seed(1405)
samples = sorted(random.sample(range(1700000000, 1800000000), 50))
strs = [fmt_jalali_ts(t) for t in samples]
check("Jalali strings keep chronological order", strs == sorted(strs))

# 5. miniapp fmt_ts returns Jalali in the same shape
sys.path.insert(0, str(HERE))
import miniapp_server as ms  # noqa: E402
check("miniapp fmt_ts is Jalali", ms.fmt_ts(ts) == "1405-09-10 04:00", ms.fmt_ts(ts))
check("miniapp fmt_ts(0) is '-'", ms.fmt_ts(0) == "-")

print(f"\n{failed} FAILED" if failed else "\nALL JALALI TESTS PASSED")
sys.exit(1 if failed else 0)
