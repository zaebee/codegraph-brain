"""Self-parse calibration for receiver resolution (#414, spec D7/D8).

Counts are measured against the tree at implementation time. They are a ratchet,
not a constant: a change that legitimately moves them updates the numbers in the
same commit, with the new measurement in the message.
"""

from cgis.core.models import VIRTUAL_FILE_PATH, Edge, EdgeType, Node, NodeType
from cgis.storage.sqlite_store import SQLiteStore

# Measured via:
#   uv run cgis ingest src --source-root src --output /tmp/pr2.db
#   sqlite3 /tmp/pr2.db "select count(*) from edges where target like 'self.%';"
#
# Before this PR: 142 placeholder edges, 120 of them two-segment.
# After: 46 and 24. Of the 24 survivors, 13 have a genuinely unannotated
# receiver and 11 are declared as a builtin container (`self._profiles:
# dict[...]` records "dict", spec D1), which names no class. None is a
# resolution failure.
# Fabricated targets that predate this work: a first-party FQN that classify_fqn
# reads as EXTERNAL, minted as a boundary node. They arrive through the ordinary
# call path, not through receiver resolution — this branch's own contribution to
# this set is zero, measured on owner-api as 136 before the guard and 0 after.
# Ratcheted rather than asserted away, so a *new* one fails while these stay
# visible instead of being silently tolerated.
_KNOWN_FABRICATED = frozenset(
    {
        "cgis.cli.app",
        "cgis.guardian.chunker.split_diff_by_file",
        "cgis.guardian.diff_index.split_diff_by_file.items",
        "cgis.guardian.findings.ReviewResult.model_validate_json",
    }
)

#: Re-measured on a fresh self-ingest, 2026-09-17: 54 on `main`, 57 with the three
#: `cgis_overview` store methods added here. All three are `self._conn.execute(...)`
#: on a `sqlite3.Connection`, which rule D1 declines by design — a stdlib receiver
#: has no node to resolve to. The centre was 46 and had drifted 8 low, so the band
#: was measuring less each time something was added to a store method rather than
#: catching a regression.
#:
#: Re-measured 2026-10-02: 66 on `main` (715cd9a), 69 with `cgis.bench` (#543). The
#: three new ones are `self.question.strip`, `self.calls.get` and `self.fields.update`:
#: `str` and `dict` receivers, declined by D1 like the ones above. `main` alone sat
#: 9 above the old centre, one short of the edge.
#:
#: Re-measured 2026-10-18: 78 on `main` (0ac6946), 82 with #632. The four new ones are
#: `self._values.get` (twice), `self._reads.get` and `self._home.setdefault` in
#: `languages/python/_values.HeldValues`: `dict` receivers, declined by D1.
# Re-measured 2026-12-23 on the #786 execution-verifier branch (fresh
# self-ingest, fixture's pipeline): main eb49ce7 held 92; the branch adds
# 3 `self.<attr>` references in the new guard/collector/sandbox and shared
# OpenAI-compatible transport paths (95). Band re-centred on the branch
# measurement; tolerance unchanged.
_EXPECTED_PLACEHOLDERS = 95
_TOLERANCE = 10


def _parent_classes(edges: list[Edge]) -> dict[str, list[str]]:
    """class FQN -> its resolved parents, from EXTENDS edges."""
    parents: dict[str, list[str]] = {}
    for edge in edges:
        if edge.type is EdgeType.EXTENDS:
            parents.setdefault(edge.source, []).append(edge.target)
    return parents


def _owning_class(source_fqn: str, by_id: dict[str, Node]) -> str | None:
    """The nearest enclosing CLASS, mirroring the resolver's own walk.

    `rsplit(".", 1)` is not enough: a call inside a nested function has a source
    like `Cls.method.inner`, and taking one segment off yields `Cls.method`,
    which is in no self_types map — so a check built on it would skip exactly
    the sources whose owner the resolver has to work to find.
    """
    parts = source_fqn.split(".")
    for i in range(len(parts) - 1, 0, -1):
        candidate = ".".join(parts[:i])
        node = by_id.get(candidate)
        if node is not None and node.type is NodeType.CLASS:
            return candidate
    return None


def _has_method(
    class_fqn: str, method: str, by_id: dict[str, Node], parents: dict[str, list[str]]
) -> bool:
    """Direct or inherited, mirroring _method_in_hierarchy.

    Checking only `f"{class_fqn}.{method}"` would treat every inherited method
    as a phantom — blinding the gate to precisely the inheritance path D7 asks
    the resolver to walk.
    """
    seen: set[str] = set()
    stack = [class_fqn]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        if f"{current}.{method}" in by_id:
            return True
        stack.extend(parents.get(current, []))
    return False


def _is_unexplained(
    edge: Edge,
    by_id: dict[str, Node],
    self_types: dict[str, dict[str, str]],
    parents: dict[str, list[str]],
) -> bool:
    """True when this placeholder names a receiver that should have resolved.

    Every `continue` below is a documented reason the resolver declines, so a
    True here means the resolver failed at something it claims to handle.
    """
    parts = edge.target.split(".")
    if not edge.target.startswith("self.") or len(parts) != 3:
        return False
    attr, method = parts[1], parts[2]
    owner = _owning_class(edge.source, by_id)
    if owner is None:
        return False  # not inside a class at all
    declared = self_types.get(owner, {}).get(attr)
    if declared is None:
        return False  # genuinely unannotated — the rule declines to guess (D1)
    if declared not in by_id:
        return False  # a builtin container or third-party type, no node (D1)
    return _has_method(declared, method, by_id, parents)


def test_self_placeholder_count_is_within_the_calibrated_band(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """Receiver resolution silently regressing shows up here as a rising count."""
    _store, _nodes, edges = root_graph_data
    placeholders = [e for e in edges if e.target.startswith("self.")]
    assert abs(len(placeholders) - _EXPECTED_PLACEHOLDERS) <= _TOLERANCE, (
        f"self.* placeholder edges = {len(placeholders)}, expected "
        f"{_EXPECTED_PLACEHOLDERS}±{_TOLERANCE}. Re-measure with a fresh ingest "
        "before changing this number; the repo-root graph.db is stale."
    )


def test_every_surviving_placeholder_has_a_reason(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """The sharp one: no two-segment placeholder may have a resolvable receiver.

    The count test above passes if resolution breaks for one class and starts
    working for another. This fails the moment a receiver that *is* declared as
    an internal class with that method stops resolving — which is the only way
    receiver resolution can regress without changing the total.
    """
    _store, nodes, edges = root_graph_data
    by_id = {n.id: n for n in nodes}
    self_types = {n.id: (n.metadata.get("self_types") or {}) for n in nodes}
    parents = _parent_classes(edges)

    unexplained = [
        (edge.source, edge.target)
        for edge in edges
        if _is_unexplained(edge, by_id, self_types, parents)
    ]

    assert not unexplained, (
        "these placeholders name a receiver that resolves to a real class with "
        f"that method, so they should have resolved: {unexplained[:10]}"
    )


def test_no_two_segment_placeholder_is_shared_by_several_classes(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """The collision this PR removes, pinned on real code.

    Before: `self._parser.parse` was one graph vertex for PythonExtractor and
    TypeScriptExtractor, whose parsers are for different languages, and
    `self._store.get_all_nodes` merged FingerprintExtractor with
    SemanticUpliftEngine. Three such collisions existed; all three are gone.

    Two segments only, on purpose. A fourth collision at baseline,
    `self._pick_source_root`, has one segment: it is `self.<attr>()`, a call to
    a callable attribute. Resolving that would mean knowing which function was
    passed into the constructor — dataflow, not annotation — so D8 does not
    cover it and this PR must not be judged on it.
    """
    _store, _nodes, edges = root_graph_data
    owners: dict[str, set[str]] = {}
    for edge in edges:
        if edge.target.startswith("self.") and len(edge.target.split(".")) == 3:
            owners.setdefault(edge.target, set()).add(edge.source.rsplit(".", maxsplit=1)[0])
    shared = {t: sorted(o) for t, o in owners.items() if len(o) > 1}
    assert not shared, f"two-segment placeholders still shared by several classes: {shared}"


def test_named_receiver_calls_resolve_to_their_exact_targets(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """Identity, not quantity — the three gates above all pin counts.

    A resolver that sent every receiver call to a *different* class's same-named
    method would keep the totals identical and pass all of them. These pairs are
    real edges in this repository's own graph, one per resolution path:

    - an internal receiver, resolved through self_types to a project method;
    - the same method name reached from two different classes, which is the
      collision that made `self._parser.parse` one vertex before this work;
    - an external receiver, kept by D7's library half rather than dropped.
    """
    _store, _nodes, edges = root_graph_data
    calls = {(e.source, e.target) for e in edges if e.type is EdgeType.CALLS}
    expected = {
        (
            "cgis.resolver.engine.ResolverEngine._resolved_call_edge",
            "cgis.resolver.symbols.SymbolResolver.resolve_self_call",
        ),
        ("cgis.languages.python.extractor.PythonExtractor.parse", "tree_sitter.Parser.parse"),
        (
            "cgis.languages.typescript.extractor.TypeScriptExtractor.parse",
            "tree_sitter.Parser.parse",
        ),
    }
    missing = sorted(expected - calls)
    assert not missing, (
        "these receiver-resolved edges are gone, so resolution regressed for a "
        f"path the counts above cannot see: {missing}"
    )


def test_no_receiver_call_lands_on_a_fabricated_project_node(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """A target under a project root must be a real node, never a minted one.

    classify_fqn judges by root string, so a first-party FQN can classify
    EXTERNAL and D7's library branch would then mint a boundary node for a class
    of ours that does not exist — a confident edge to nothing. On owner-api that
    was 136 edges before the guard.

    A weaker version of this test — "every target has *a* node" — cannot fail at
    all: ResolverEngine._ensure_virtual_node mints one for every call target by
    construction. The question is not whether a node exists but whether it was
    invented.
    """
    _store, nodes, edges = root_graph_data
    real = {n.id for n in nodes if n.file_path != VIRTUAL_FILE_PATH}
    roots = {n.id.split(".", maxsplit=1)[0] for n in nodes if n.file_path != VIRTUAL_FILE_PATH}
    fabricated = {
        e.target
        for e in edges
        if e.type is EdgeType.CALLS
        and e.target not in real
        and any(part in roots for part in e.target.split(".")[:-1])
    }
    unexpected = sorted(fabricated - _KNOWN_FABRICATED)
    assert not unexpected, (
        f"new minted nodes under a project root: {unexpected[:10]}. A receiver "
        "whose path reaches a project root is ours, so a method missing from it "
        "is a phantom and must stay unresolved."
    )
