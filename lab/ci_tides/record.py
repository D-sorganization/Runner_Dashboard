"""Record a read-only snapshot of PR-creation times, binned hourly (UTC).

Lab experiment only (Mad Scientist, never merged). One read-only
``gh pr list`` call; writes ``data/pr_hourly.json`` next to this file.

    python -m lab.ci_tides.record [--repo OWNER/NAME] [--limit N]
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

DATA = Path(__file__).with_name("data") / "pr_hourly.json"


def bin_hourly(stamps: list[str]) -> dict[str, object]:
    """Bin ISO-8601 UTC stamps into contiguous hourly counts."""
    if not stamps:
        raise ValueError("no timestamps to bin")
    hours = sorted(
        datetime.fromisoformat(s.replace("Z", "+00:00")).replace(minute=0, second=0, microsecond=0) for s in stamps
    )
    start, end = hours[0], hours[-1]
    n = int((end - start) / timedelta(hours=1)) + 1
    counts = [0] * n
    for h in hours:
        counts[int((h - start) / timedelta(hours=1))] += 1
    return {"start": start.astimezone(UTC).isoformat(), "counts": counts}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="D-sorganization/Runner_Dashboard")
    ap.add_argument("--limit", type=int, default=2000)
    args = ap.parse_args()
    out = subprocess.run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            args.repo,
            "--state",
            "all",
            "--limit",
            str(args.limit),
            "--json",
            "createdAt",
            "--jq",
            "[.[].createdAt]",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    stamps = json.loads(out)
    payload = bin_hourly(stamps)
    payload.update({"source": f"gh pr list {args.repo} createdAt", "n_events": len(stamps)})
    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    logger.info("wrote %s: %d events over %d hours", DATA, len(stamps), len(payload["counts"]))


if __name__ == "__main__":
    main()
