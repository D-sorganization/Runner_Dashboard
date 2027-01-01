"""One model-family registry for staff chains, the arm gate and the merge shepherd (#5666).

Rows live once in ``config/model_family_registry.toml``; the arm gate reads its ``author_tokens``
inline from the same file because the guard cannot import the backend (#4359). A missing file
raises ``FileNotFoundError`` (lookups fail closed instead of reading as "no families").
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

REGISTRY_PATH = Path(__file__).resolve().parents[2] / "config" / "model_family_registry.toml"
_SLUG = re.compile(r"[a-z0-9][a-z0-9._/-]*")
_LISTS = ("providers", "model_prefixes", "model_hints", "author_tokens", "identity_tokens")
_KEYS = frozenset({"family", "provider_alias", *_LISTS})


def _slugs(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and _SLUG.fullmatch(v) for v in value):
        raise ValueError(f"{field} must be a list of lowercase slug strings, got {value!r}")
    if len(set(value)) != len(value):
        raise ValueError(f"{field} repeats an entry: {value!r}")
    return tuple(value)


def parse_families(raw: Any) -> tuple[dict[str, Any], ...]:
    """Validate a decoded registry document (Design by Contract); ``ValueError`` on any defect."""
    if not isinstance(raw, Mapping) or set(raw) != {"schema_version", "families"}:
        raise ValueError("registry document must map exactly schema_version and families")
    version = raw["schema_version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ValueError(f"schema_version must be the integer 1, got {version!r}")
    rows = raw["families"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("families must be a non-empty list")
    seen: dict[str, set[str]] = {key: set() for key in ("family", *_LISTS)}
    entries: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _KEYS:
            raise ValueError(f"family row must map exactly {sorted(_KEYS)}, got {row!r}")
        family, alias = row["family"], row["provider_alias"]
        if not isinstance(family, str) or not _SLUG.fullmatch(family) or not isinstance(alias, bool):
            raise ValueError(f"bad family name or provider_alias in {row!r}")
        if family in seen["family"]:
            raise ValueError(f"duplicate family {family!r}")
        seen["family"].add(family)
        entry: dict[str, Any] = {"family": family, "provider_alias": alias}
        for field in _LISTS:
            values = _slugs(row[field], f"{family}.{field}")
            clash = seen[field].intersection(values)
            if clash:
                raise ValueError(f"{field} entries {sorted(clash)!r} name more than one family")
            seen[field].update(values)
            entry[field] = values
        entries.append(entry)
    return tuple(entries)


@lru_cache(maxsize=8)
def load_families(path: Path) -> tuple[dict[str, Any], ...]:
    """Families read from ``path``; raises when the file is absent so lookups fail closed."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"model-family registry missing: {path}") from exc
    return parse_families(tomllib.loads(text))


def provider_family_map() -> dict[str, str]:
    return {p: e["family"] for e in load_families(REGISTRY_PATH) for p in e["providers"]}


def author_token_map() -> dict[str, str]:
    return {t: e["family"] for e in load_families(REGISTRY_PATH) for t in e["author_tokens"]}


def identity_token_map() -> dict[str, str]:
    return {t: e["family"] for e in load_families(REGISTRY_PATH) for t in e["identity_tokens"]}


def model_hint_pairs() -> tuple[tuple[str, str], ...]:
    return tuple((h, e["family"]) for e in load_families(REGISTRY_PATH) for h in e["model_hints"])


def model_prefix_pairs() -> tuple[tuple[tuple[str, ...], str], ...]:
    return tuple((e["model_prefixes"], e["family"]) for e in load_families(REGISTRY_PATH) if e["model_prefixes"])


def provider_alias_families() -> frozenset[str]:
    return frozenset(e["family"] for e in load_families(REGISTRY_PATH) if e["provider_alias"])
