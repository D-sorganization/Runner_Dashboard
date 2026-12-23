"""The image's frontend stage must contain every out-of-tree file it imports (#5237)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_frontend_stage_copies_imports_from_outside_frontend() -> None:
    stage = (ROOT / "Dockerfile").read_text(encoding="utf-8").split("RUN npm ci && npm run build")[0]
    sources = [*(ROOT / "frontend" / "src").rglob("*.ts"), *(ROOT / "frontend" / "src").rglob("*.tsx")]
    for source in sources:
        if "__tests__" in source.parts or ".test." in source.name:
            continue
        for spec in re.findall(r"""from\s+['"](\.\./[^'"]+\.json)['"]""", source.read_text(encoding="utf-8")):
            target = (source.parent / spec).resolve()
            if target.is_relative_to(ROOT / "frontend"):
                continue
            relative = target.relative_to(ROOT).as_posix()
            assert f"COPY {relative} " in stage, f"{source.name} imports {relative}, not copied into the image"
