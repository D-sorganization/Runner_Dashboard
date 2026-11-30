"""Obsidian RO-1 (#3505): the authority/provenance contract doc must not drift from the code.

RO-1's deliverable is a *contract*: `docs/operations/obsidian-ro1-authority-provenance.md`
is the artifact slices 2 and 3 (and any later consumer) read to learn which surface is
authoritative and what concurrency guarantees the memory store actually gives. A contract
doc that quietly goes stale is worse than no doc, so these tests bind its load-bearing
claims to the code they describe. Each test measures the code first and only then checks
what the doc says, so prose can never satisfy it on its own.

The issue's own acceptance language this guards:
"characterize actual supersession/CAS semantics without adding write-back" and "Tests must
demonstrate actual behavior, including where generic CAS/tombstones do NOT exist; no
misleading claim that digest or lesson semantics guarantee document sync."

No production behaviour is asserted as desired-but-missing here: every test pins what
current `main` already does. Synthetic stores only, no live fleet data.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytestmark = pytest.mark.unit

DOC_PATH = _ROOT / "docs" / "operations" / "obsidian-ro1-authority-provenance.md"

# A backticked test identifier, optionally qualified by a module: `test_foo` or
# `tests/unit/test_bar.py::test_foo`.
_CITED_TEST_RE = re.compile(r"`(?:[A-Za-z0-9_./-]+\.py::)?(test_[A-Za-z0-9_]+)`")
# A backticked repository path: `backend/memory/store.py`.
_CITED_PATH_RE = re.compile(r"`((?:backend|tests|docs|scripts|config|changes)/[A-Za-z0-9_./-]+)`")
_DEF_TEST_RE = re.compile(r"\bdef (test_[A-Za-z0-9_]+)\s*\(")


def _doc_text() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def _matrix_row(needle: str) -> str:
    """The single authority-matrix row whose surface column contains ``needle``."""
    rows = [ln for ln in _doc_text().splitlines() if ln.startswith("| ") and needle in ln]
    assert len(rows) == 1, f"expected exactly one matrix row containing {needle!r}, found {len(rows)}"
    return rows[0]


def _existing_test_names() -> set[str]:
    names: set[str] = set()
    for path in (_ROOT / "tests").rglob("test_*.py"):
        names.update(_DEF_TEST_RE.findall(path.read_text(encoding="utf-8")))
    return names


def test_ro1_doc_only_cites_contract_tests_that_still_exist() -> None:
    """Every test the matrix points at as its evidence must be collectable.

    The matrix is the doc's audit trail: a row that cites a renamed or deleted test
    silently stops demonstrating anything.
    """
    cited = set(_CITED_TEST_RE.findall(_doc_text()))
    assert cited, "the RO-1 matrix must cite the tests that evidence each row"

    missing = sorted(cited - _existing_test_names())
    assert not missing, f"RO-1 doc cites test functions that no longer exist: {missing}"


def test_ro1_doc_only_cites_repository_paths_that_exist() -> None:
    """Owner-module and evidence paths in the doc must resolve, so the matrix stays checkable."""
    cited = set(_CITED_PATH_RE.findall(_doc_text()))
    assert cited, "the RO-1 matrix must name owner modules by path"

    missing = sorted(p for p in cited if not (_ROOT / p).exists())
    assert not missing, f"RO-1 doc cites paths that are not in the tree: {missing}"


def _store_rejects_a_stale_supersession(db: Path) -> bool:
    """Measure whether ``append()`` actually refuses a second writer racing to supersede.

    Returns True only when the losing write raises ``stale_supersession_conflict`` and its
    row is not left behind — i.e. a real compare-and-swap, not a best-effort link update.
    """
    from memory.models import MemoryEntry
    from memory.store import AssistantMemoryStore, new_entry_id

    store = AssistantMemoryStore(db)

    def entry(**kw: object) -> MemoryEntry:
        base: dict = {
            "id": new_entry_id(),
            "entry_type": "decision",
            "author_principal": "principal:agent-a",
            "source_product": "dashboard",
            "tags": [],
            "body": {"summary": "contract-test fixture"},
            "created_at": "2026-10-29T00:00:00Z",
        }
        base.update(kw)
        return MemoryEntry(**base)  # type: ignore[arg-type]

    original = store.append(entry())
    store.append(entry(supersedes_id=original.id))
    try:
        store.append(entry(supersedes_id=original.id))
    except ValueError as exc:
        return str(exc) == "stale_supersession_conflict"
    return False


def _row_verdict(row: str) -> str:
    """The matrix row's leading bold verdict in its last ("CAS / tombstone?") column.

    Anchored on the bold marker rather than searched across the row, so a historical note
    quoting an older wording can never flip the check it is explaining.
    """
    cells = [c.strip() for c in row.strip().strip("|").split("|")]
    verdict = re.match(r"\*\*(.+?)\*\*", cells[-1])
    assert verdict, f"matrix row must open its CAS column with a bold verdict: {row}"
    return verdict.group(1).lower()


def test_ro1_generic_append_cas_claim_matches_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The matrix row for generic memory entries must agree with what the store does.

    Asserted as an equivalence in both directions: if the store gains or loses the CAS,
    the doc has to move with it.
    """
    monkeypatch.setenv("ASSISTANT_MEMORY_DB", str(tmp_path / "mem.sqlite3"))

    from memory.store import reset_memory_store

    reset_memory_store()
    has_cas = _store_rejects_a_stale_supersession(tmp_path / "mem.sqlite3")

    row = _matrix_row("Memory entries: session_digest / decision / task / transcript")
    verdict = _row_verdict(row)
    doc_says_cas = verdict.startswith("real cas")
    assert "cas" in verdict, f"the CAS column verdict must state a CAS position: {verdict!r}"
    assert has_cas is doc_says_cas, (
        f"store.append() supersession CAS is {'enforced' if has_cas else 'absent'}, "
        f"but the RO-1 matrix row verdict says {verdict!r}"
    )


def test_ro1_doc_states_the_read_authority_boundaries() -> None:
    """RO-1 must state that lease epoch and authority epoch are distinct, and that a
    read-only client is not an authorization grant.

    Both halves are measured in code first: the two fences live in separate modules and
    never read each other's input, and scope resolution ignores role names and permission
    flags entirely.
    """
    from staff import barb_fence, barb_lease_fence

    lease_src = Path(barb_lease_fence.__file__).read_text(encoding="utf-8")
    authority_src = Path(barb_fence.__file__).read_text(encoding="utf-8")
    assert "BARB_AUTHORITY_EPOCH" in authority_src, "the authority epoch fence reads its epoch from config"
    assert "BARB_AUTHORITY_EPOCH" not in lease_src, (
        "the lease fence must not double as the authority fence; they are separate epochs"
    )
    assert barb_lease_fence.EPOCH_HEADER == "x-barb-lease-epoch", "the lease epoch arrives per request, by header"
    assert not hasattr(barb_fence, "EPOCH_HEADER") and not hasattr(barb_lease_fence, "EpochFence"), (
        "neither module re-exports the other's primitive"
    )

    from identity import Principal, principal_has_scope

    reader = Principal(id="lane-a", type="bot", name="A", roles=["code-reviewer"], scopes=["memory.read"])
    bare = Principal(id="lane-b", type="bot", name="B", roles=["code-reviewer"], scopes=[])
    flag_only = Principal(id="lane-c", type="bot", name="C", roles=["code-reviewer"], scopes=["code_read_only"])
    assert principal_has_scope(reader, "memory.read")
    assert not principal_has_scope(bare, "memory.read"), "an unauthenticated local read is not authorized"
    assert not principal_has_scope(flag_only, "memory.read"), "a read-only role flag is not an API scope"

    doc = _doc_text()
    for token in ("x-barb-lease-epoch", "BARB_AUTHORITY_EPOCH", "code_read_only", "memory.read"):
        assert token in doc, f"RO-1 doc must state the authority boundary named by code token {token!r}"


def test_ro1_go_no_go_checklist_has_no_claim_contradicted_by_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slice-2 go/no-go checklist must not carry a checked item that the code refutes.

    The checklist is the gate #3507 was admitted through, so a stale tick is an
    authorization defect, not a typo.
    """
    monkeypatch.setenv("ASSISTANT_MEMORY_DB", str(tmp_path / "mem.sqlite3"))

    from memory.store import reset_memory_store

    reset_memory_store()
    has_cas = _store_rejects_a_stale_supersession(tmp_path / "mem.sqlite3")

    checklist = _doc_text().split("## Go/no-go checklist", 1)
    assert len(checklist) == 2, "the doc must keep its go/no-go checklist section"
    items = re.findall(r"^- \[x\] (.+?)(?=^- \[|\Z)", checklist[1], re.S | re.M)
    assert items, "the checklist must record the characterized contracts"

    for item in items:
        flat = " ".join(item.split()).lower()
        if "supersession" not in flat or "append" not in flat:
            continue
        says_cas = "real cas" in flat
        says_no_cas = re.search(r"\bno cas\b", flat) is not None
        assert says_cas != says_no_cas, f"checklist item states no single CAS position: {flat}"
        assert says_cas is has_cas, f"checked go/no-go item contradicts measured append() behavior: {flat}"
