"""Print a tide table for the recorded PR-traffic snapshot.

python -m lab.ci_tides.report
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from lab.ci_tides.tides import fit, skill

logger = logging.getLogger(__name__)

DATA = Path(__file__).with_name("data") / "pr_hourly.json"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    snap = json.loads(DATA.read_text(encoding="utf-8"))
    counts = [float(c) for c in snap["counts"]]
    start = datetime.fromisoformat(snap["start"])
    model = fit(counts)
    logger.info(
        "snapshot: %d PRs over %d h (%.1f days) from %s",
        snap["n_events"],
        len(counts),
        len(counts) / 24,
        start.isoformat(),
    )
    logger.info("mean %.3f PR/h, trend %+.5f PR/h per day", model.mean, model.trend * 24)
    logger.info("%-4s %8s %10s  %s", "name", "period_h", "amp PR/h", "crest")
    for c in model.constituents:
        crest = start + timedelta(hours=c.phase_h)
        when = crest.strftime("%H:%M UTC") if c.period_h <= 24.5 else crest.strftime("%a %H:%M UTC")
        logger.info("%-4s %8.2f %10.3f  %s", c.name, c.period_h, c.amplitude, when)
    s = skill(counts)
    logger.info(
        "hold-out (last 25%%): rmse tide %.3f | mean %.3f | yesterday %.3f",
        s["rmse_tide"],
        s["rmse_mean"],
        s["rmse_yesterday"],
    )
    logger.info("skill vs mean %+.3f, vs yesterday %+.3f", s["skill_vs_mean"], s["skill_vs_yesterday"])


if __name__ == "__main__":
    main()
