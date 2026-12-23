"""Entry point of the differential test: parity.py <go binaries> <rust binaries> <work dir>."""

import os
import sys

# -I leaves the script's own directory off the path; these are this repository's modules.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mover_cases  # noqa: E402
import watchdog_cases  # noqa: E402
from common import Report  # noqa: E402


def main():
    go, rust, base = (os.path.realpath(a) for a in sys.argv[1:4])
    report = Report()
    for part in (
        watchdog_cases.check_modes,
        watchdog_cases.watchdog_loops,
        watchdog_cases.led_loops,
        mover_cases.single_runs,
        mover_cases.kills,
    ):
        print(f"{part.__name__} ...", flush=True)
        part(report, go, rust, base)
    for group, count in report.counts.items():
        print(f"{count:6}  {group}")
    print(f"{sum(report.counts.values()):6}  compared cases, {len(report.failures)} differences")
    for failure in report.failures[:25]:
        print(failure)
    sys.exit(1 if report.failures else 0)


if __name__ == "__main__":
    main()
