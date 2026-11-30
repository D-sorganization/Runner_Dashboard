"""Pin the dequeue mutation to GitHub's GraphQL schema (RD#4799)."""

from scripts import automerge_guard


def test_dequeue_mutation_uses_required_id_input() -> None:
    """DequeuePullRequestInput takes id: ID!, not pullRequestId."""
    mutation = " ".join(automerge_guard.DEQUEUE_MUTATION.split())

    assert "mutation($id: ID!)" in mutation
    assert "dequeuePullRequest(input: {id: $id})" in mutation
    assert "pullRequestId" not in mutation


def test_dequeue_mutation_selects_merge_queue_entry_id() -> None:
    """DequeuePullRequestPayload exposes mergeQueueEntry, not pullRequest."""
    selection = automerge_guard.DEQUEUE_MUTATION.split(") {", maxsplit=2)[-1]

    assert " ".join(selection.split()) == "mergeQueueEntry { id } } }"
