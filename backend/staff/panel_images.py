"""Panel image admission and private, per-turn staging (#5663)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from struct import unpack_from
from zlib import crc32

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
    dimensions = _png_dimensions(data) if suffix == ".png" else _jpeg_dimensions(data)
    if not dimensions or not all(dimensions):
        raise ValueError("invalid panel image format")
    if dimensions[0] * dimensions[1] > 25_000_000:
        raise ValueError("panel image exceeds 25 megapixels")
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
    except (OSError, RuntimeError, SyntaxError) as exc:
        raise ValueError("unreadable or invalid panel image") from exc


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Check the PNG signature, chunk boundaries and checksums without inflating pixels."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        return None
    offset = 8
    has_pixels = False
    while offset + 12 <= len(data):
        size, kind = unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or crc32(data[offset + 4 : end]) != unpack_from(">I", data, end)[0]:
            return None
        if kind == b"IDAT" and size:
            has_pixels = True
        if kind == b"IEND":
            if has_pixels and not size and end + 4 == len(data):
                width, height = unpack_from(">II", data, 16)
                return width, height
            return None
        offset = end + 4
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Require JPEG framing, a sized frame header and a non-empty scan."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    offset = 2
    dimensions = None
    while offset + 4 <= len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        size = int.from_bytes(data[offset + 2 : offset + 4], "big")
        end = offset + 2 + size
        if size < 2 or end >= len(data) - 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            if size < 11 or size != 8 + 3 * data[offset + 9]:
                return None
            height, width = unpack_from(">HH", data, offset + 5)
            dimensions = width, height
        if marker == 0xDA:
            return dimensions if size >= 8 and size == 6 + 2 * data[offset + 4] else None
        offset = end
    return None
