"""Tests for the health badge generator (scripts/generate_health.py).

The unresolved count must follow the target node's namespace, not the
`raw_call:` prefix that #49 stopped emitting: a virtual STDLIB, EXTERNAL or
UNKNOWN boundary node is not a resolved internal edge (#681). Left as a prefix
check, the report always showed 0 unresolved and a permanently green badge.
"""

import json
import sys
from pathlib import Path

import pytest

from cgis.core.models import Edge, EdgeType, Node, NodeNamespace, NodeType
from cgis.storage.sqlite_store import SQLiteStore

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

import generate_health as health


def _node(node_id: str, namespace: NodeNamespace = NodeNamespace.INTERNAL) -> Node:
    return Node(
        id=node_id,
        type=NodeType.FUNCTION,
        name=node_id.rsplit(".", 1)[-1],
        file_path="m.py",
        start_line=1,
        end_line=2,
        namespace=namespace,
    )


def _edge(source: str, target: str, edge_type: EdgeType = EdgeType.CALLS, suffix: str = "") -> Edge:
    return Edge(
        id=f"{source}->{target}:{edge_type.value}{suffix}",
        source=source,
        target=target,
        type=edge_type,
    )


def _write_db(tmp_path: Path, nodes: list[Node], edges: list[Edge]) -> str:
    db = str(tmp_path / "graph.db")
    with SQLiteStore(db) as store:
        store.save_graph(nodes, edges)
    return db


def _run(
    db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[dict[str, object], str]:
    out = tmp_path / "health_badge.json"
    monkeypatch.setattr(health, "_OUTPUT", out)
    health.generate_health(db=db)
    return json.loads(out.read_text(encoding="utf-8")), capsys.readouterr().out


@pytest.fixture
def mixed_db(tmp_path: Path) -> str:
    """Every target namespace, plus derived and data-key edges `get_edge_stats` drops."""
    nodes = [
        _node("app.a"),
        _node("app.b"),
        _node("json.dumps", NodeNamespace.STDLIB),
        _node("requests.get", NodeNamespace.EXTERNAL),
        _node("mystery.x", NodeNamespace.UNKNOWN),
    ]
    edges = [
        _edge("app.a", "app.b"),  # resolved internal
        _edge("app.a", "json.dumps"),  # stdlib boundary
        _edge("app.b", "requests.get"),  # external boundary
        _edge("app.a", "mystery.x"),  # UNKNOWN boundary
        _edge("app.a", "nowhere.y"),  # dangling target, no node
        _edge("app.b", "raw_call:helper"),  # old prefix, still unresolved
        _edge("app.a", "app.b", EdgeType.DISPATCHES),  # excluded from stats
        _edge("app.a", "key:x", EdgeType.DECLARES_KEY),  # excluded from stats
    ]
    return _write_db(tmp_path, nodes, edges)


def test_unresolved_counts_target_namespace_not_raw_call_prefix(
    mixed_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    badge, printed = _run(mixed_db, tmp_path, monkeypatch, capsys)

    assert "nodes=5 edges=6 unresolved=5" in printed
    assert (badge["message"], badge["color"]) == ("unhealthy", "red")


def _chain_db(tmp_path: Path, resolved: int, unresolved: int) -> str:
    nodes = [_node(f"app.f{i}") for i in range(resolved + 1)]
    edges = [_edge(f"app.f{i}", f"app.f{i + 1}") for i in range(resolved)]
    edges += [_edge("app.f0", f"missing.x{i}") for i in range(unresolved)]
    return _write_db(tmp_path, nodes, edges)


@pytest.mark.parametrize(
    ("resolved", "unresolved", "message", "color"),
    [
        (17, 3, "healthy", "brightgreen"),  # 0.85
        (16, 4, "degraded", "yellow"),  # 0.80
        (6, 4, "unhealthy", "red"),  # 0.60
    ],
)
def test_badge_thresholds_follow_internal_resolved_ratio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    resolved: int,
    unresolved: int,
    message: str,
    color: str,
) -> None:
    db = _chain_db(tmp_path, resolved, unresolved)

    badge, printed = _run(db, tmp_path, monkeypatch, capsys)

    assert f"edges={resolved + unresolved} unresolved={unresolved}" in printed
    assert (badge["message"], badge["color"]) == (message, color)


def test_an_empty_graph_is_healthy_not_a_division_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = _write_db(tmp_path, [_node("app.only")], [])

    badge, printed = _run(db, tmp_path, monkeypatch, capsys)

    assert "edges=0 unresolved=0" in printed
    assert (badge["message"], badge["color"]) == ("healthy", "brightgreen")
