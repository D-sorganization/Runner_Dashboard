"""Panel image admission and private, per-turn staging (#5663)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image

MAX_IMAGES = 4
MAX_BYTES = 5 * 1024**2
IMAGE_PROVIDERS = frozenset({"claude", "codex"})
_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}


@dataclass(frozen=True)
class PanelImage:
    """The exact bytes checked at admission, never serialized with the request."""

    suffix: str
    data: bytes = field(repr=False)

    def stage(self, scratch: str, index: int) -> str:
        """Write only to the disposable directory for this attempt."""
        path = Path(scratch) / f"image-{index}{self.suffix}"
        with path.open("xb") as target:
            target.write(self.data)
        return str(path)


def _read(root: Path, name: str) -> PanelImage:
    source = Path(name)
    if ".." in source.parts:
        raise ValueError("panel image traversal is forbidden")
    candidate = root / source
    if not candidate.is_relative_to(root):
        raise ValueError("panel image must be under the configured folder")
    path = candidate.resolve(strict=True)
    suffix = path.suffix.lower()
    if not path.is_relative_to(root) or not path.is_file() or suffix not in _FORMATS:
        raise ValueError("invalid panel image path or extension")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("panel image exceeds 5 MiB")
    with Image.open(BytesIO(data), formats=[_FORMATS[suffix]]) as image:
        if image.width * image.height > 25_000_000:
            raise ValueError("panel image exceeds 25 megapixels")
        image.verify()
    with Image.open(BytesIO(data), formats=[_FORMATS[suffix]]) as image:
        image.load()
    return PanelImage(suffix, data)


def admit_images(names: list[str]) -> tuple[PanelImage, ...]:
    """Reject the entire set if any file fails validation."""
    if not names:
        return ()
    folder = os.environ.get("STAFF_PANEL_IMAGE_DIR", "")
    if not Path(folder).is_absolute():
        raise ValueError("panel images require an absolute STAFF_PANEL_IMAGE_DIR")
    try:
        root = Path(folder).resolve(strict=True)
        return tuple(_read(root, name) for name in names)
    except (OSError, RuntimeError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("unreadable or invalid panel image") from exc
