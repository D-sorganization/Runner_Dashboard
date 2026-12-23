"""Bounded paginated discovery of published dashboard releases (issue #5292).

The node updater historically read only ``/releases?per_page=15``, so a build
published past position 15 read as "awaiting release". This module walks
provider pages until exhaustion or a bounded page cap and returns only typed
outcomes, so a partial walk can never masquerade as a complete result.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cmp_to_key
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 15
MAX_PAGE_SIZE = 100  # GitHub REST returns at most 100 releases per page
DEFAULT_MAX_PAGES = 8  # 120 releases covers over a year of daily builds
MAX_SAFE_PAGES = 2**31 - 1

_MIN_EPOCH = -62135596800.0  # 0001-01-01T00:00:00Z
_MAX_EPOCH = 253402300800.0  # 9999-12-31T23:59:59Z

REASON_MALFORMED = "MALFORMED_ENTRY"
REASON_INVALID_KEY = "INVALID_COMPARISON_KEY"
REASON_CYCLIC = "CYCLIC_REFERENCE"
REASON_DUPLICATE_TAG = "DUPLICATE_TAG"
REASON_DRAFT = "DRAFT_RELEASE"

FetchPage = Callable[[int, int], Any]
Matches = Callable[[Any], bool]


class DiscoveryValidationError(ValueError):
    """Base for release-discovery input validation failures."""


class InvalidPageNumberError(DiscoveryValidationError):
    """Page number is not a plain positive int."""


class InvalidPageSizeError(DiscoveryValidationError):
    """Page size is not an int in 1..MAX_PAGE_SIZE."""


class InvalidPageCapError(DiscoveryValidationError):
    """Page cap is not an int in 1..MAX_SAFE_PAGES."""


class InvalidComparisonKeyError(DiscoveryValidationError):
    """An ordering key is non-finite, out of range, or of the wrong type."""


class CyclicInputError(DiscoveryValidationError):
    """The input graph contains a self-referential cycle."""


@dataclass(frozen=True)
class SkippedEntry:
    page: int
    index: int
    identifier: str | None
    reason_code: str
    detail: str


@dataclass(frozen=True)
class Build:
    entry: dict[str, Any]
    tag: str
    timestamp: float
    version: tuple[int, ...] | None
    release_id: str
    page: int
    index: int


@dataclass(frozen=True)
class BuildFound:
    build: Build
    pages_walked: int
    skipped_entries: tuple[SkippedEntry, ...] = ()


@dataclass(frozen=True)
class NoBuildMatched:
    pages_walked: int
    skipped_entries: tuple[SkippedEntry, ...] = ()
    criteria: Matches | None = None


@dataclass(frozen=True)
class PageCapExceeded:
    pages_walked: int
    max_pages: int
    partial_matches: tuple[Build, ...] = ()
    skipped_entries: tuple[SkippedEntry, ...] = ()


DiscoveryResult = BuildFound | NoBuildMatched | PageCapExceeded


def _positive_int(value: object, error: type[DiscoveryValidationError], name: str, upper: int) -> int:
    # bool is a subclass of int: reject it before the int check, never treat True as 1.
    if isinstance(value, bool) or not isinstance(value, int):
        raise error(f"{name} must be a plain int, got {type(value).__name__}: {value!r}")
    if value <= 0:
        raise error(f"{name} must be > 0, got {value}")
    if value > upper:
        raise error(f"{name} must be <= {upper}, got {value}")
    return value


def _validate_params(start_page: object, page_size: object, max_pages: object) -> tuple[int, int, int]:
    return (
        _positive_int(start_page, InvalidPageNumberError, "start_page", MAX_SAFE_PAGES),
        _positive_int(page_size, InvalidPageSizeError, "page_size", MAX_PAGE_SIZE),
        _positive_int(max_pages, InvalidPageCapError, "max_pages", MAX_SAFE_PAGES),
    )


def _guard_cycles(root: object) -> None:
    """Raise CyclicInputError when root's container graph revisits an ancestor.

    Iterative ancestor-path DFS on id() so a self-referential release object can
    never leak a RecursionError; a recursion slip counts as cyclic.
    """
    try:
        path: list[tuple[int, Iterator[Any]]] = []
        path_ids: set[int] = set()

        def descend(node: Any) -> None:
            path.append((id(node), iter(_child_nodes(node))))
            path_ids.add(id(node))

        descend(root)
        while path:
            children = path[-1][1]
            try:
                child = next(children)
            except StopIteration:
                path_ids.discard(path.pop()[0])
                continue
            if not _is_traversable(child):
                continue
            if id(child) in path_ids:
                raise CyclicInputError("release input contains a cyclic reference")
            descend(child)
    except RecursionError as exc:
        raise CyclicInputError("release input recursion guard tripped") from exc


def _is_traversable(node: object) -> bool:
    if isinstance(node, (dict, list, tuple, set, frozenset)):
        return True
    if isinstance(node, (str, bytes, int, float, complex, bool, type, datetime)):
        return False
    return hasattr(node, "__dict__")


def _child_nodes(node: Any) -> list[Any]:
    if isinstance(node, dict):
        return list(node.values())
    if isinstance(node, (list, tuple, set, frozenset)):
        return list(node)
    try:
        namespace = vars(node)
    except TypeError:
        return []
    return list(namespace.values()) if isinstance(namespace, dict) else []


def validate_comparison_key(value: object) -> float:
    """Normalize one ordering key to a finite UTC epoch-seconds float."""
    if isinstance(value, bool):
        raise InvalidComparisonKeyError("bool is not a valid comparison key")
    if isinstance(value, int):
        if not _MIN_EPOCH <= value <= _MAX_EPOCH:
            raise InvalidComparisonKeyError(f"epoch out of range: {value}")
        return float(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not _MIN_EPOCH <= value <= _MAX_EPOCH:
            raise InvalidComparisonKeyError(f"non-finite or out-of-range epoch: {value}")
        return value
    if isinstance(value, str):
        return _epoch_from_iso(value)
    raise InvalidComparisonKeyError(f"unsupported comparison key type: {type(value).__name__}")


def _epoch_from_iso(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidComparisonKeyError(f"unparseable timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017 - hub supports Python 3.10
    return parsed.timestamp()


_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")


def _version_from_tag(tag: str) -> tuple[int, ...] | None:
    match = _VERSION_RE.match(tag.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _entry_tag(entry: object) -> str | None:
    if isinstance(entry, dict):
        tag = entry.get("tag_name")
        if isinstance(tag, str):
            return tag
    return None


def _is_draft(entry: object) -> bool:
    """True when a provider entry is flagged as a draft; unknown shapes are not drafts."""
    return isinstance(entry, dict) and bool(entry.get("draft"))


def validate_release_entry(entry: object, *, page: int = 1, index: int = 0) -> Build:
    """Validate and normalize one provider release record.

    Raises CyclicInputError, InvalidComparisonKeyError or DiscoveryValidationError;
    callers walking live pages convert those into SkippedEntry records.
    """
    _guard_cycles(entry)
    if not isinstance(entry, dict):
        raise DiscoveryValidationError(f"release entry must be a mapping, got {type(entry).__name__}")
    tag = entry.get("tag_name")
    if not isinstance(tag, str) or not tag.strip():
        raise DiscoveryValidationError("release entry is missing a non-empty tag_name")
    raw_id = entry.get("id")
    release_id = str(raw_id) if isinstance(raw_id, (int, str)) and not isinstance(raw_id, bool) else ""
    stamp = entry.get("published_at")
    if stamp is None:
        stamp = entry.get("created_at")
    if stamp is None:
        raise DiscoveryValidationError(f"release {tag!r} has no published_at/created_at timestamp")
    timestamp = validate_comparison_key(stamp)
    return Build(
        entry=entry,
        tag=tag,
        timestamp=timestamp,
        version=_version_from_tag(tag),
        release_id=release_id,
        page=page,
        index=index,
    )


def _cmp(x: Any, y: Any) -> int:
    return (x > y) - (x < y)


def _compare_builds(a: Build, b: Build) -> int:
    """Strict total order: timestamp desc, version desc, tag asc, id asc, position asc."""
    primary = _cmp(b.timestamp, a.timestamp)
    if primary:
        return primary
    av, bv = a.version, b.version
    if av is not None and bv is not None:
        width = max(len(av), len(bv))
        padded_a = av + (0,) * (width - len(av))
        padded_b = bv + (0,) * (width - len(bv))
        by_version = _cmp(padded_b, padded_a)
        if by_version:
            return by_version
    elif av is not None or bv is not None:
        return -1 if av is not None else 1
    by_tag = _cmp(a.tag, b.tag)
    if by_tag:
        return by_tag
    by_id = _cmp(a.release_id, b.release_id)
    if by_id:
        return by_id
    return _cmp((a.page, a.index), (b.page, b.index))


_PAGE_KEYS = ("entries", "has_next", "next_page")


def _parse_page_payload(payload: Any) -> tuple[list[Any], bool | None, int | None]:
    if isinstance(payload, list):
        return payload, None, None
    if isinstance(payload, dict) and any(key in payload for key in _PAGE_KEYS):
        entries = payload.get("entries", [])
        if not isinstance(entries, list):
            raise DiscoveryValidationError("page payload 'entries' must be a list")
        has_next = payload.get("has_next")
        if has_next is not None and not isinstance(has_next, bool):
            raise DiscoveryValidationError("page payload 'has_next' must be a bool")
        next_page = payload.get("next_page")
        if next_page is not None:
            next_page = _positive_int(next_page, InvalidPageNumberError, "next_page", MAX_SAFE_PAGES)
        return entries, has_next, next_page
    raise DiscoveryValidationError(
        f"provider page payload must be a list or a page mapping, got {type(payload).__name__}"
    )


def _walk(
    fetch_page: FetchPage,
    matches: Matches,
    start_page: int,
    page_size: int,
    max_pages: int,
) -> tuple[list[Build], int, list[SkippedEntry], bool]:
    found: list[Build] = []
    skipped: list[SkippedEntry] = []
    pages_walked = 0
    page = start_page
    exhausted = False
    while pages_walked < max_pages:
        entries, has_next, next_page = _parse_page_payload(fetch_page(page, page_size))
        pages_walked += 1
        for index, entry in enumerate(entries):
            if _is_draft(entry):
                # A draft ranks on created_at and carries no installable asset, so letting it
                # into the ranking lets it evict the published build that shares its tag.
                skipped.append(
                    SkippedEntry(page, index, _entry_tag(entry), REASON_DRAFT, "draft releases are not published")
                )
                continue
            try:
                build = validate_release_entry(entry, page=page, index=index)
            except CyclicInputError as exc:
                skipped.append(SkippedEntry(page, index, _entry_tag(entry), REASON_CYCLIC, str(exc)))
                continue
            except InvalidComparisonKeyError as exc:
                skipped.append(SkippedEntry(page, index, _entry_tag(entry), REASON_INVALID_KEY, str(exc)))
                continue
            except (DiscoveryValidationError, RecursionError) as exc:
                skipped.append(SkippedEntry(page, index, _entry_tag(entry), REASON_MALFORMED, str(exc)))
                continue
            if matches(build.entry):
                found.append(build)
        if has_next is not None:
            exhausted = not has_next
        elif next_page is not None:
            exhausted = False
        else:
            exhausted = len(entries) < page_size
        if exhausted:
            break
        page = next_page if next_page is not None else page + 1
    ranked = _dedupe_by_tag(sorted(found, key=cmp_to_key(_compare_builds)), skipped)
    return ranked, pages_walked, skipped, exhausted


def _dedupe_by_tag(ordered: list[Build], skipped: list[SkippedEntry]) -> list[Build]:
    kept: list[Build] = []
    seen: set[str] = set()
    for build in ordered:
        if build.tag in seen:
            skipped.append(
                SkippedEntry(
                    build.page,
                    build.index,
                    build.tag,
                    REASON_DUPLICATE_TAG,
                    f"kept a higher-ranked release with tag {build.tag!r}",
                )
            )
            continue
        seen.add(build.tag)
        kept.append(build)
    return kept


def discover_build(
    fetch_page: FetchPage,
    matches: Matches,
    *,
    start_page: object = 1,
    page_size: object = DEFAULT_PAGE_SIZE,
    max_pages: object = DEFAULT_MAX_PAGES,
) -> DiscoveryResult:
    """Return the highest-ranked matching build across provider pages as a typed outcome."""
    checked_start, checked_size, checked_cap = _validate_params(start_page, page_size, max_pages)
    ranked, pages_walked, skipped, exhausted = _walk(fetch_page, matches, checked_start, checked_size, checked_cap)
    skips = tuple(skipped)
    if not exhausted:
        return PageCapExceeded(pages_walked, checked_cap, tuple(ranked), skips)
    if ranked:
        return BuildFound(ranked[0], pages_walked, skips)
    return NoBuildMatched(pages_walked, skips, matches)


def collect_releases(
    fetch_page: FetchPage,
    *,
    start_page: object = 1,
    page_size: object = DEFAULT_PAGE_SIZE,
    max_pages: object = DEFAULT_MAX_PAGES,
) -> list[dict[str, Any]]:
    """All valid releases across pages, deduped by tag and ranked newest-first."""
    checked_start, checked_size, checked_cap = _validate_params(start_page, page_size, max_pages)
    ranked, pages_walked, _skipped, exhausted = _walk(
        fetch_page, lambda _entry: True, checked_start, checked_size, checked_cap
    )
    if not exhausted:
        logger.warning(
            "release discovery stopped at max_pages=%d after %d pages; releases beyond the cap were not inspected",
            checked_cap,
            pages_walked,
        )
    return [build.entry for build in ranked]
