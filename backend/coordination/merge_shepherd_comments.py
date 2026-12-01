"""Bounded backward comment pagination; incomplete reads retain the original veto."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

log = logging.getLogger(__name__)
MAX_COMMENT_PAGES = 20
COMMENTS_PAGE_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(last: 100, before: $after) {
        totalCount
        pageInfo { hasPreviousPage hasNextPage startCursor }
        nodes { id body createdAt author { login } }
      }
    }
  }
}
"""


def _valid_page(block: Mapping[str, Any], total: int) -> bool:
    info = block.get("pageInfo")
    nodes = block.get("nodes")
    return (
        block.get("totalCount") == total
        and isinstance(info, Mapping)
        and type(info.get("hasPreviousPage")) is bool
        and type(info.get("hasNextPage")) is bool
        and isinstance(nodes, list)
        and bool(nodes)
        and all(isinstance(n, Mapping) and isinstance(n.get("id"), str) and n["id"] for n in nodes)
    )


def complete_comments(
    node: Mapping[str, Any], fetch_page: Callable[[int, str], Mapping[str, Any]]
) -> Mapping[str, Any]:
    """Pre: fetch_page returns an older comments connection for this PR and cursor.

    Post: replace only comments, and only after a complete, unique, count-checked
    walk. Missing metadata, cursor loops, page limits and fetch failures preserve
    the original truncated connection so existing eligibility gates fail closed.
    """
    block = node.get("comments")
    if not isinstance(block, Mapping):
        return node
    initial_info = block.get("pageInfo")
    if not isinstance(initial_info, Mapping) or not initial_info.get("hasPreviousPage"):
        return node
    total = block.get("totalCount")
    if type(total) is not int or not _valid_page(block, total) or block["pageInfo"]["hasNextPage"]:
        return node
    comments = list(block["nodes"])
    seen: set[str] = set()
    for _ in range(MAX_COMMENT_PAGES):
        info = block["pageInfo"]
        if not info["hasPreviousPage"]:
            ids = [c["id"] for c in comments]
            if len(ids) == total and len(set(ids)) == total:
                # An older backward page has hasNextPage=True because the newer
                # comments are already in hand. Only the stitched history is complete.
                return {
                    **node,
                    "comments": {
                        **block,
                        "nodes": comments,
                        "pageInfo": {**info, "hasNextPage": False},
                    },
                }
            return node
        cursor = info.get("startCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            return node
        seen.add(cursor)
        try:
            block = fetch_page(int(node["number"]), cursor)
        except (OSError, ValueError) as exc:
            log.warning("merge shepherd comment page unreadable for PR %s: %s", node["number"], exc)
            return node
        if not isinstance(block, Mapping) or not _valid_page(block, total):
            return node
        comments = list(block["nodes"]) + comments
    return node
