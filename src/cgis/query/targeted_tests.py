"""Graph-backed targeted test selection for Guardian's execution verifier (#786).

Lives under `cgis.query` rather than `cgis.guardian` because the
`surface-storage` architectural edge gate forbids Guardian modules from
calling `cgis.storage` directly; query modules may read the graph store.
"""

from collections.abc import Sequence
from pathlib import Path

import structlog

from cgis.core.models import Edge, Node
from cgis.storage.sqlite_store import SQLiteStore

log = structlog.getLogger(__name__)


def _graph_to_repo_path(path: str, source_root: str) -> str:
    """Turn a graph node's file path into a repository-relative path."""
    root = source_root.strip("/")
    if not root or path == root or path.startswith(f"{root}/"):
        return path
    return f"{root}/{path}"


def _graph_paths_for_changed(changed: Sequence[str], root: str) -> set[str]:
    """Both repo paths and source-root-stripped graph paths for changed files."""
    names = set(changed)
    for path in changed:
        if root and path.startswith(f"{root}/"):
            names.add(path[len(root) + 1 :])
    return names


def _known_repo_path(path: str, source_root: str, known: set[str]) -> str:
    """The repository spelling of a graph node path among `known` candidates.

    A graph may have been ingested from the repository root or from
    `source_root`; trying both spellings keeps test selection correct in either
    layout, including test files that live outside `source_root`.
    """
    mapped = _graph_to_repo_path(path, source_root)
    for candidate in (mapped, path):
        if candidate in known:
            return candidate
    return mapped


def _edge_test_node(edge: Edge, changed_ids: set[str], by_id: dict[str, Node]) -> Node | None:
    """Return a test node on an edge touching a changed node, if any.

    Both endpoints are inspected, so an edge whose two ends are changed (the
    usual "source + its test" PR) still yields its test node.
    """
    for test_id, other_id in ((edge.source, edge.target), (edge.target, edge.source)):
        node = by_id.get(test_id)
        if (
            node is not None
            and node.is_test
            and (other_id in changed_ids or test_id in changed_ids)
        ):
            return node
    return None


def _edge_changed_nodes(edge: Edge, changed_ids: set[str], by_id: dict[str, Node]) -> list[Node]:
    """Changed endpoints of one edge."""
    return [
        by_id[endpoint]
        for endpoint in (edge.source, edge.target)
        if endpoint in by_id and endpoint in changed_ids
    ]


def _graph_linked_edges(
    nodes: list[Node],
    edges: list[Edge],
    changed_graph_names: set[str],
    changed_files: set[str],
    source_root: str,
    discovered_tests: set[str],
) -> dict[str, set[str]]:
    """Walk graph edges and map test files to the changed files they touch."""
    by_id = {node.id: node for node in nodes}
    changed_ids = {node.id for node in nodes if node.file_path in changed_graph_names}
    if not changed_ids:
        return {}
    linked: dict[str, set[str]] = {}
    for edge in edges:
        test_node = _edge_test_node(edge, changed_ids, by_id)
        if test_node is None:
            continue
        test_path = _known_repo_path(test_node.file_path, source_root, discovered_tests)
        if test_path not in discovered_tests:
            continue
        for node in _edge_changed_nodes(edge, changed_ids, by_id):
            linked.setdefault(test_path, set()).add(
                _known_repo_path(node.file_path, source_root, changed_files)
            )
    return linked


def graph_test_links(
    changed: Sequence[str],
    *,
    graph_db: Path | None,
    source_root: str,
    discovered_tests: set[str],
) -> dict[str, set[str]] | None:
    """Tests connected to changed files through graph import/call edges.

    Returns `{test_file: {changed_file, ...}}`, or None when the graph is
    unavailable/unreadable so the caller can fall back to a bounded name scan.
    """
    if graph_db is None or not graph_db.is_file():
        return None
    root = source_root.strip("/")
    changed_graph_names = _graph_paths_for_changed(changed, root)
    try:
        with SQLiteStore(str(graph_db)) as store:
            nodes = store.get_all_nodes()
            edges = store.get_all_edges()
    except Exception:
        log.warning("Test selection could not read graph DB; falling back.", exc_info=True)
        return None
    return _graph_linked_edges(
        nodes,
        edges,
        changed_graph_names,
        set(changed),
        source_root,
        discovered_tests,
    )
