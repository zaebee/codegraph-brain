"""Unit test cases for Resolver."""

from pathlib import Path

import pytest

from cgis.core.models import Edge, EdgeType, Node, NodeNamespace, NodeType
from cgis.core.resolution import ResolutionRules
from cgis.languages.python.extractor import PythonExtractor
from cgis.resolver.engine import ResolverEngine
from cgis.resolver.indices import SymbolIndex
from cgis.resolver.symbols import _c3
from cgis.storage.sqlite_store import SQLiteStore


def _file_node(file_path: str, import_map: dict[str, str]) -> Node:
    """Helper: build a FILE node carrying an import_map."""
    fqn = file_path.replace("/", ".").removesuffix(".py")
    return Node(
        id=fqn,
        type=NodeType.FILE,
        name=file_path.rsplit("/", maxsplit=1)[-1],
        file_path=file_path,
        start_line=1,
        end_line=10,
        metadata={"import_map": import_map},
    )


def test_resolver_resolves_direct_call() -> None:
    """Check: If resolver is able to connect direct function call."""
    # 1. SETUP: Create two nodes and dirty edge
    nodes = [
        Node(
            id="app.main.func_a",
            type=NodeType.FUNCTION,
            name="func_a",
            file_path="main.py",
            start_line=1,
            end_line=5,
            language="python",
        ),
        Node(
            id="app.utils.func_b",
            type=NodeType.FUNCTION,
            name="func_b",
            file_path="utils.py",
            start_line=10,
            end_line=15,
            language="python",
        ),
    ]

    edges = [
        Edge(
            id="edge_1",
            source="app.main.func_a",
            target="raw_call:func_b",  # Dirty target
            type=EdgeType.CALLS,
            confidence=0.5,
        )
    ]

    # 2. ACTION: Run Resolver
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    # 3. ASSERT: Check, that target is "clean"
    target_edge = next(e for e in resolved_edges if e.id == "edge_1")
    assert target_edge.target == "app.utils.func_b"
    expected = 0.5
    assert target_edge.confidence > expected  # Should increase confidence


def test_resolver_resolves_self_call() -> None:
    """Check: if resovler is able to resolve self.method_b inside class."""
    nodes = [
        Node(
            id="app.service.UserService",
            type=NodeType.CLASS,
            name="UserService",
            file_path="service.py",
            start_line=1,
            end_line=20,
            language="python",
        ),
        Node(
            id="app.service.UserService.method_a",
            type=NodeType.METHOD,
            name="method_a",
            file_path="service.py",
            start_line=5,
            end_line=10,
            language="python",
        ),
        Node(
            id="app.service.UserService.method_b",
            type=NodeType.METHOD,
            name="method_b",
            file_path="service.py",
            start_line=12,
            end_line=15,
            language="python",
        ),
    ]

    edges = [
        Edge(
            id="edge_self",
            source="app.service.UserService.method_a",
            target="raw_call:self.method_b",  # Dirty target through self
            type=EdgeType.CALLS,
            confidence=0.5,
        )
    ]

    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    target_edge = next(e for e in resolved_edges if e.id == "edge_self")
    assert target_edge.target == "app.service.UserService.method_b"
    expected = 0.5
    assert target_edge.confidence > expected


def test_resolver_same_file_preferred_over_cross_file() -> None:
    """When two files define the same name, the same-file candidate wins."""
    nodes = [
        Node(
            id="app.main.helper",
            type=NodeType.FUNCTION,
            name="helper",
            file_path="main.py",
            start_line=1,
            end_line=3,
        ),
        Node(
            id="app.utils.helper",
            type=NodeType.FUNCTION,
            name="helper",
            file_path="utils.py",
            start_line=1,
            end_line=3,
        ),
        Node(
            id="app.main.caller",
            type=NodeType.FUNCTION,
            name="caller",
            file_path="main.py",
            start_line=5,
            end_line=8,
        ),
    ]
    edges = [
        Edge(
            id="edge_1",
            source="app.main.caller",
            target="raw_call:helper",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="main.py",
        )
    ]

    resolver = ResolverEngine(nodes, edges)
    resolved, _ = resolver.resolve()

    target_edge = next(e for e in resolved if e.id == "edge_1")
    assert target_edge.target == "app.main.helper"


def test_resolver_leaves_ambiguous_same_file_duplicate_unresolved() -> None:
    """Two symbols with the same name in the same file → leave unresolved (ambiguous)."""
    nodes = [
        Node(
            id="app.mod.execute_v1",
            type=NodeType.FUNCTION,
            name="execute",
            file_path="mod.py",
            start_line=1,
            end_line=3,
        ),
        Node(
            id="app.mod.execute_v2",
            type=NodeType.FUNCTION,
            name="execute",
            file_path="mod.py",
            start_line=5,
            end_line=7,
        ),
        Node(
            id="app.mod.caller",
            type=NodeType.FUNCTION,
            name="caller",
            file_path="mod.py",
            start_line=10,
            end_line=12,
        ),
    ]
    edges = [
        Edge(
            id="edge_1",
            source="app.mod.caller",
            target="raw_call:execute",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        )
    ]

    resolver = ResolverEngine(nodes, edges)
    resolved, _ = resolver.resolve()

    target_edge = next(e for e in resolved if e.id == "edge_1")
    # Ambiguous: resolver must not pick either candidate (creates virtual node instead)
    assert target_edge.target not in ("app.mod.execute_v1", "app.mod.execute_v2")


def test_resolver_resolves_class_instantiation() -> None:
    """Check: If resolver is able to resolve class instantiation calls."""
    nodes = [
        Node(
            id="app.main.func_a",
            type=NodeType.FUNCTION,
            name="func_a",
            file_path="main.py",
            start_line=1,
            end_line=5,
            language="python",
        ),
        Node(
            id="app.models.User",
            type=NodeType.CLASS,
            name="User",
            file_path="models.py",
            start_line=10,
            end_line=20,
            language="python",
        ),
    ]

    edges = [
        Edge(
            id="edge_instantiate",
            source="app.main.func_a",
            target="raw_call:User",
            type=EdgeType.CALLS,
            confidence=0.5,
        )
    ]

    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    target_edge = next(e for e in resolved_edges if e.id == "edge_instantiate")
    assert target_edge.target == "app.models.User"
    assert target_edge.confidence > 0.5


# --- Import Graph Linking (Issue #13) tests ---


def _func_node(fqn: str, file_path: str) -> Node:
    return Node(
        id=fqn,
        type=NodeType.FUNCTION,
        name=fqn.rsplit(".", maxsplit=1)[-1],
        file_path=file_path,
        start_line=1,
        end_line=5,
    )


def test_resolver_direct_import_resolves_call() -> None:
    """from src.utils import helper → helper() resolves to src.utils.helper."""
    nodes = [
        _file_node("main.py", {"helper": "src.utils.helper"}),
        _func_node("src.utils.helper", "src/utils.py"),
        _func_node("main.caller", "main.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="main.caller",
            target="raw_call:helper",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="main.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert next(e for e in result if e.id == "e1").target == "src.utils.helper"


def test_resolver_aliased_import_resolves_call() -> None:
    """from src.utils import helper as h → h() resolves to src.utils.helper."""
    nodes = [
        _file_node("main.py", {"h": "src.utils.helper"}),
        _func_node("src.utils.helper", "src/utils.py"),
        _func_node("main.caller", "main.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="main.caller",
            target="raw_call:h",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="main.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert next(e for e in result if e.id == "e1").target == "src.utils.helper"


def test_resolver_module_prefixed_call_resolves() -> None:
    """import json → json.dumps() resolves to json.dumps (external, kept as-is)."""
    nodes = [
        _file_node("main.py", {"json": "json"}),
        _func_node("main.caller", "main.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="main.caller",
            target="raw_call:json.dumps",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="main.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    edge = next(e for e in result if e.id == "e1")
    assert edge.target == "json.dumps"
    assert not edge.target.startswith("raw_call:")


def test_resolver_imports_edge_emitted() -> None:
    """FILE node with import_map is built during extraction (structural IMPORTS edge)."""
    extractor = PythonExtractor()
    code = "from cgis.pipeline import IngestionPipeline\n"
    _, edges = extractor.parse(code, "service.py")
    imports_edges = [e for e in edges if e.type == EdgeType.IMPORTS]
    assert any(e.target == "cgis.pipeline" for e in imports_edges)


def test_resolver_src_layout_normalization() -> None:
    """from cgis.pipeline import X with node src.cgis.pipeline.X in graph resolves correctly."""
    nodes = [
        _file_node("service.py", {"IngestionPipeline": "cgis.pipeline.IngestionPipeline"}),
        # Node lives under src.cgis prefix
        Node(
            id="src.cgis.pipeline.IngestionPipeline",
            type=NodeType.CLASS,
            name="IngestionPipeline",
            file_path="src/cgis/pipeline.py",
            start_line=1,
            end_line=20,
        ),
        _func_node("service.run", "service.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="service.run",
            target="raw_call:IngestionPipeline",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="service.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert next(e for e in result if e.id == "e1").target == "src.cgis.pipeline.IngestionPipeline"


def test_resolver_suffix_map_takes_priority_over_strip() -> None:
    """suffix_map (layout prefix) is checked before strip leading segments.

    imported_fqn="a.b.c", graph has node "b.c" (ambiguous strip candidate)
    AND "src.a.b.c" (the actual target via suffix_map).
    Without priority swap, strip("a.b.c") → "b.c" (wrong).
    """
    nodes = [
        # import_map: `from a.b import c as Target` → {"Target": "a.b.c"}
        _file_node("service.py", {"Target": "a.b.c"}),
        Node(
            id="b.c",
            type=NodeType.MODULE,
            name="c",
            file_path="b/c.py",
            start_line=1,
            end_line=1,
        ),
        Node(
            id="src.a.b.c",
            type=NodeType.CLASS,
            name="c",
            file_path="src/a/b/c.py",
            start_line=1,
            end_line=10,
        ),
        _func_node("service.use", "service.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="service.use",
            target="raw_call:Target",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="service.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert next(e for e in result if e.id == "e1").target == "src.a.b.c"


def test_resolver_wildcard_import_call_stays_unresolved() -> None:
    """from module import * → calls remain raw_call: (can't statically resolve wildcard)."""
    nodes = [
        _file_node("main.py", {}),  # wildcard leaves import_map empty
        _func_node("main.caller", "main.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="main.caller",
            target="raw_call:mystery_func",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="main.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, virtual_nodes = resolver.resolve()
    # Wildcard import → can't resolve → virtual EXTERNAL node created
    target_edge = next(e for e in result if e.id == "e1")
    assert target_edge.target == "mystery_func"
    assert any(n.id == "mystery_func" for n in virtual_nodes)


# ============================================================================
# Test suite: Local Type Propagation & Instance Method Resolution (Issue #12)
# ============================================================================


def _func_node_with_local_types(
    func_fqn: str, file_path: str, local_types: dict[str, str] | None = None
) -> Node:
    """Helper: build a FUNCTION node with optional local_types metadata."""
    module_path = file_path.replace("/", ".").removesuffix(".py")
    full_fqn = f"{module_path}.{func_fqn}"
    metadata = {}
    if local_types:
        metadata["local_types"] = local_types
    return Node(
        id=full_fqn,
        type=NodeType.FUNCTION,
        name=func_fqn.rsplit(".", maxsplit=1)[-1],
        file_path=file_path,
        start_line=1,
        end_line=10,
        language="python",
        metadata=metadata,
    )


def test_local_type_resolution_assignment() -> None:
    """Assignment: eng = Engine() → eng.execute() resolves to src.mod.Engine.execute."""
    code = """
import src.mod

class Engine:
    def execute(self):
        pass

def main():
    eng = Engine()
    eng.execute()  # Should resolve to src.mod.Engine.execute
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert any(e.source == "src.mod.main" and e.target == "src.mod.Engine.execute" for e in result)


def test_local_type_resolution_param_annotation() -> None:
    """Test 2: Parameter Annotation - def run(store: SQLiteStore) → store.get_nodes() resolves."""
    code = """
class SQLiteStore:
    def get_nodes(self):
        pass

def run(store: SQLiteStore):
    store.get_nodes()  # Should resolve to SQLiteStore.get_nodes
"""
    nodes, edges = PythonExtractor().parse(code, "cgis/storage/sqlite_store.py")
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert any(
        e.source == "cgis.storage.sqlite_store.run"
        and e.target == "cgis.storage.sqlite_store.SQLiteStore.get_nodes"
        for e in result
    )


def test_local_type_resolution_union_type() -> None:
    """Test 3: Union Type Parsing - def f(node: Node | None) → node.method() resolves."""
    code = """
class Node:
    def model_dump(self):
        pass

def process(node: Node | None):
    node.model_dump()  # Should resolve to Node.model_dump
"""
    nodes, edges = PythonExtractor().parse(code, "cgis/core/models.py")
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert any(
        e.source == "cgis.core.models.process" and e.target == "cgis.core.models.Node.model_dump"
        for e in result
    )


def test_local_type_resolution_external_dep() -> None:
    """External dep: console = Console() → console.print() resolves to rich.console.Console.print."""  # noqa: E501
    code = """
from rich.console import Console

def main():
    console = Console()
    console.print()  # Should resolve to rich.console.Console.print
"""
    nodes, edges = PythonExtractor().parse(code, "app/main.py")
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert any(
        e.source == "app.main.main" and e.target == "rich.console.Console.print" for e in result
    )


def test_method_call_result_not_captured_as_local_type() -> None:
    """Method-call results must not be recorded as local types.

    `result = obj.method(...)` cannot have its return type inferred statically.
    Recording `obj.method` as a type leads to spurious targets like
    `module.obj.method.attr` being classified as INTERNAL.
    """
    code = """
class Store:
    def get_item(self):
        pass

def process(store: Store):
    item = store.get_item()   # result of method call — type unknown
    item.render()             # must stay UNKNOWN, not resolve to Store.get_item.render
"""
    nodes, edges = PythonExtractor().parse(code, "app/service.py")
    # item should have no local_type recorded
    func_node = next(n for n in nodes if n.id == "app.service.process")
    local_types = func_node.metadata.get("local_types", {})
    assert "item" not in local_types, (
        f"item should have no type (method-call result), got: {local_types.get('item')}"
    )
    # item.render() must stay unresolved, not spuriously INTERNAL
    resolver = ResolverEngine(nodes, edges)
    result, virtual_nodes = resolver.resolve()
    item_render = next((e for e in result if "item.render" in e.target), None)
    if item_render:
        vnode = next((n for n in virtual_nodes if n.id == item_render.target), None)
        assert vnode is None or vnode.namespace.value != "INTERNAL", (
            f"item.render should not be INTERNAL, got namespace={vnode and vnode.namespace}"
        )


def test_local_type_resolution_typing_optional_annotation() -> None:
    """typing.Optional[X] (module-prefixed wrapper) must extract X, not 'typing.Optional'."""
    code = """
import typing

class SQLiteStore:
    def save(self):
        pass

def run(store: typing.Optional[SQLiteStore]):
    store.save()
"""
    nodes, _edges = PythonExtractor().parse(code, "cgis/storage/sqlite_store.py")
    func_node = next(n for n in nodes if n.id == "cgis.storage.sqlite_store.run")
    local_types = func_node.metadata.get("local_types", {})
    assert local_types.get("store", "").endswith("SQLiteStore"), (
        f"Expected type ending in 'SQLiteStore', got {local_types.get('store')!r}"
    )


def test_local_type_resolution_nested_generic_annotation() -> None:
    """Optional[list[Node]] must not produce a malformed type string."""
    code = """
class Node:
    def dump(self):
        pass

def run(nodes: Optional[list[Node]]):
    pass
"""
    nodes, _edges = PythonExtractor().parse(code, "app/service.py")
    func_node = next(n for n in nodes if n.id == "app.service.run")
    local_types = func_node.metadata.get("local_types", {})
    # Inner type is "list[Node]" — after cleaning should be "list", not "list[Node" (malformed)
    stored = local_types.get("nodes", "")
    assert "[" not in stored, f"Malformed type string in local_types: {stored!r}"


def test_local_type_resolution_optional_annotation() -> None:
    """Optional[X] param annotations must record X as the type, not Optional."""
    code = """
class SQLiteStore:
    def save(self):
        pass

def run(store: Optional[SQLiteStore]):
    store.save()
"""
    nodes, edges = PythonExtractor().parse(code, "cgis/storage/sqlite_store.py")
    func_node = next(n for n in nodes if n.id == "cgis.storage.sqlite_store.run")
    local_types = func_node.metadata.get("local_types", {})
    assert local_types.get("store", "").endswith("SQLiteStore"), (
        f"Expected type ending in 'SQLiteStore', got {local_types.get('store')!r}"
    )

    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    assert any(
        e.source == "cgis.storage.sqlite_store.run"
        and e.target == "cgis.storage.sqlite_store.SQLiteStore.save"
        for e in result
    )


def test_local_type_resolution_module_prefixed_constructor() -> None:
    """module.ClassName() constructors should record the resolved FQN via import_map."""
    code = """
from app import models

def create():
    store = models.Store()
    store.save()
"""
    nodes, _edges = PythonExtractor().parse(code, "app/service.py")
    func_node = next(n for n in nodes if n.id == "app.service.create")
    local_types = func_node.metadata.get("local_types", {})
    assert "store" in local_types, f"Expected 'store' in local_types, got {local_types}"
    assert local_types["store"] == "app.models.Store"


def test_resolver_resolves_dotted_class_ref_via_global_symbols() -> None:
    """class Child(models.Base) resolves Base via global symbols when models not in import map."""
    nodes = [
        Node(
            id="pkg.models.Base",
            type=NodeType.CLASS,
            name="Base",
            file_path="pkg/models.py",
            start_line=1,
            end_line=5,
        ),
        Node(
            id="pkg.child.Child",
            type=NodeType.CLASS,
            name="Child",
            file_path="pkg/child.py",
            start_line=1,
            end_line=5,
        ),
    ]
    edges = [
        Edge(
            id="e_ext",
            source="pkg.child.Child",
            target="raw_class:models.Base",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="pkg/child.py",
        ),
    ]
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    ext_edge = next(e for e in resolved_edges if e.id == "e_ext")
    assert ext_edge.target == "pkg.models.Base"


# --- Inheritance resolution tests ---


def test_resolver_resolves_inherited_method() -> None:
    """Child inherits Parent; self.run() in Child resolves to Parent.run."""
    nodes = [
        Node(
            id="mod.Parent",
            type=NodeType.CLASS,
            name="Parent",
            file_path="mod.py",
            start_line=1,
            end_line=5,
        ),
        Node(
            id="mod.Parent.run",
            type=NodeType.METHOD,
            name="run",
            file_path="mod.py",
            start_line=2,
            end_line=4,
        ),
        Node(
            id="mod.Child",
            type=NodeType.CLASS,
            name="Child",
            file_path="mod.py",
            start_line=7,
            end_line=12,
        ),
        Node(
            id="mod.Child.call_run",
            type=NodeType.METHOD,
            name="call_run",
            file_path="mod.py",
            start_line=8,
            end_line=11,
        ),
    ]
    edges = [
        Edge(
            id="e_extends",
            source="mod.Child",
            target="raw_class:Parent",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="mod.py",
        ),
        Edge(
            id="e_call",
            source="mod.Child.call_run",
            target="raw_call:self.run",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        ),
    ]
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    call_edge = next(e for e in resolved_edges if e.id == "e_call")
    assert call_edge.target == "mod.Parent.run"
    assert call_edge.confidence > 0.5


def test_resolver_resolves_extends_edge_to_fqn() -> None:
    """EXTENDS edge with raw_class: target is resolved to the actual class FQN."""
    nodes = [
        Node(
            id="pkg.base.Base",
            type=NodeType.CLASS,
            name="Base",
            file_path="pkg/base.py",
            start_line=1,
            end_line=5,
        ),
        Node(
            id="pkg.child.Child",
            type=NodeType.CLASS,
            name="Child",
            file_path="pkg/child.py",
            start_line=1,
            end_line=5,
        ),
        _file_node("pkg/child.py", {"Base": "pkg.base.Base"}),
    ]
    edges = [
        Edge(
            id="e_ext",
            source="pkg.child.Child",
            target="raw_class:Base",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="pkg/child.py",
        ),
    ]
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    ext_edge = next(e for e in resolved_edges if e.id == "e_ext")
    assert ext_edge.target == "pkg.base.Base"
    assert ext_edge.confidence == pytest.approx(1.0)


def test_resolver_inherited_method_cycle_safe() -> None:
    """Circular inheritance (A extends B, B extends A) doesn't infinite-loop."""
    nodes = [
        Node(
            id="mod.A", type=NodeType.CLASS, name="A", file_path="mod.py", start_line=1, end_line=3
        ),
        Node(
            id="mod.B", type=NodeType.CLASS, name="B", file_path="mod.py", start_line=5, end_line=7
        ),
        Node(
            id="mod.A.method",
            type=NodeType.METHOD,
            name="method",
            file_path="mod.py",
            start_line=9,
            end_line=11,
        ),
        # B.caller is the method that calls self.method (inherited from A through the cycle)
        Node(
            id="mod.B.caller",
            type=NodeType.METHOD,
            name="caller",
            file_path="mod.py",
            start_line=13,
            end_line=15,
        ),
    ]
    edges = [
        Edge(
            id="e1",
            source="mod.A",
            target="raw_class:B",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="mod.py",
        ),
        Edge(
            id="e2",
            source="mod.B",
            target="raw_class:A",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="mod.py",
        ),
        # self.method called from B.caller — resolved via A through the cycle-safe traversal
        Edge(
            id="e3",
            source="mod.B.caller",
            target="raw_call:self.method",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        ),
    ]
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()
    # must not raise; method should resolve via A
    call_edge = next(e for e in resolved_edges if e.id == "e3")
    assert call_edge.target == "mod.A.method"


# --- Coverage gap tests ---


def test_resolve_self_call_no_class_context() -> None:
    """source FQN with no '.' → _resolve_self_call returns None."""
    nodes = [
        Node(
            id="bare_func",
            type=NodeType.FUNCTION,
            name="bare_func",
            file_path="mod.py",
            start_line=1,
            end_line=2,
        )
    ]
    edges = [
        Edge(
            id="e1",
            source="bare_func",
            target="raw_call:self.run",
            type=EdgeType.CALLS,
            confidence=0.5,
        )
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    edge = next(e for e in resolved if e.id == "e1")
    assert edge.target == "self.run"  # unresolved, prefix stripped by raw_name


def test_resolve_method_hierarchy_cycle_no_method() -> None:
    """Circular inheritance where neither class has the method triggers cycle guard."""
    nodes = [
        Node(
            id="mod.A", type=NodeType.CLASS, name="A", file_path="mod.py", start_line=1, end_line=3
        ),
        Node(
            id="mod.B", type=NodeType.CLASS, name="B", file_path="mod.py", start_line=5, end_line=7
        ),
        Node(
            id="mod.A.go",
            type=NodeType.METHOD,
            name="go",
            file_path="mod.py",
            start_line=2,
            end_line=3,
        ),
    ]
    edges = [
        Edge(
            id="e1",
            source="mod.A",
            target="raw_class:B",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="mod.py",
        ),
        Edge(
            id="e2",
            source="mod.B",
            target="raw_class:A",
            type=EdgeType.EXTENDS,
            confidence=1.0,
            file_path="mod.py",
        ),
        Edge(
            id="e3",
            source="mod.A.go",
            target="raw_call:self.missing",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    edge = next(e for e in resolved if e.id == "e3")
    # neither A nor B defines "missing"; cycle guard fires → stays unresolved
    assert edge.target == "self.missing"


def test_resolve_global_call_uses_edge_file_path_fallback() -> None:
    """_get_normalized_file_path falls back to edge file_path when source_fqn not in nodes."""
    nodes = [
        Node(
            id="mod.target_fn",
            type=NodeType.FUNCTION,
            name="target_fn",
            file_path="mod.py",
            start_line=1,
            end_line=3,
        ),
    ]
    edges = [
        Edge(
            id="e1",
            source="ghost.caller",
            target="raw_call:target_fn",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    edge = next(e for e in resolved if e.id == "e1")
    assert edge.target == "mod.target_fn"


def test_resolve_self_call_nested_function_finds_class() -> None:
    """self.method() inside a nested function resolves via the enclosing class, not the fn."""
    nodes = [
        Node(
            id="mod.MyClass",
            type=NodeType.CLASS,
            name="MyClass",
            file_path="mod.py",
            start_line=1,
            end_line=10,
        ),
        Node(
            id="mod.MyClass.run",
            type=NodeType.METHOD,
            name="run",
            file_path="mod.py",
            start_line=2,
            end_line=5,
        ),
        Node(
            id="mod.MyClass.process",
            type=NodeType.METHOD,
            name="process",
            file_path="mod.py",
            start_line=6,
            end_line=9,
        ),
        Node(
            id="mod.MyClass.process.inner",
            type=NodeType.FUNCTION,
            name="inner",
            file_path="mod.py",
            start_line=7,
            end_line=8,
        ),
    ]
    edges = [
        Edge(
            id="e_nested_call",
            source="mod.MyClass.process.inner",
            target="raw_call:self.run",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="mod.py",
        ),
    ]
    resolver = ResolverEngine(nodes, edges)
    resolved_edges, _ = resolver.resolve()

    call_edge = next(e for e in resolved_edges if e.id == "e_nested_call")
    assert call_edge.target == "mod.MyClass.run"


# ============================================================================
# Test suite: raw_dep: DI alias resolution (Issue #161 slice 1, Task 4)
# ============================================================================


def _alias_node(fqn: str, file_path: str) -> Node:
    """Helper: build a VARIABLE node representing a DI alias."""
    return Node(
        id=fqn,
        type=NodeType.VARIABLE,
        name=fqn.rsplit(".", maxsplit=1)[-1],
        file_path=file_path,
        start_line=5,
        end_line=5,
    )


def _raw_dep_edge(source: str, name: str, file_path: str) -> Edge:
    """Helper: build a speculative raw_dep: candidate edge."""
    return Edge(
        id=f"{file_path}:rawdep_1",
        source=source,
        target=f"raw_dep:{name}",
        type=EdgeType.DEPENDS_ON,
        confidence=0.1,
        file_path=file_path,
    )


def test_raw_dep_resolves_to_same_file_variable() -> None:
    """A raw_dep: candidate matching a VARIABLE node in the graph is kept."""
    nodes = [
        _func_node("deps.resolve_published_owner", "deps.py"),
        _alias_node("deps.ResolvedOwnerDep", "deps.py"),
    ]
    edges = [_raw_dep_edge("deps.resolve_published_owner", "ResolvedOwnerDep", "deps.py")]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert len(resolved) == 1
    assert resolved[0].target == "deps.ResolvedOwnerDep"
    assert resolved[0].confidence == pytest.approx(1.0)


def test_raw_dep_resolves_cross_file_via_import_map() -> None:
    """A raw_dep: candidate resolves through the consuming file's import map."""
    nodes = [
        _file_node("routes.py", {"PublishedOwnerDep": "deps.PublishedOwnerDep"}),
        _func_node("routes.get_vehicle", "routes.py"),
        _alias_node("deps.PublishedOwnerDep", "deps.py"),
    ]
    edges = [_raw_dep_edge("routes.get_vehicle", "PublishedOwnerDep", "routes.py")]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert len(resolved) == 1
    assert resolved[0].target == "deps.PublishedOwnerDep"


def test_raw_dep_to_class_becomes_a_references_edge() -> None:
    """A raw_dep: candidate resolving to an internal CLASS node becomes REFERENCES (D4).

    Was "is dropped" before Task 5: a non-VARIABLE resolution used to be
    discarded outright. It is now the annotation-edge path — an internal
    class candidate survives as a REFERENCES edge instead of a DEPENDS_ON
    wiring edge, so a type that is only ever referenced (never a DI alias
    and never called) still has an incoming edge in the graph.
    """
    nodes = [
        _func_node("routes.get_vehicle", "routes.py"),
        Node(
            id="models.User",
            type=NodeType.CLASS,
            name="User",
            file_path="models.py",
            start_line=1,
            end_line=5,
        ),
    ]
    edges = [_raw_dep_edge("routes.get_vehicle", "User", "routes.py")]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert len(resolved) == 1
    assert resolved[0].type == EdgeType.REFERENCES
    assert resolved[0].source == "routes.get_vehicle"
    assert resolved[0].target == "models.User"
    assert resolved[0].confidence == pytest.approx(1.0)


def test_raw_dep_unresolved_is_dropped_and_never_leaks() -> None:
    """An unresolved raw_dep: target never appears in the resolved edge set."""
    nodes = [_func_node("routes.get_vehicle", "routes.py")]
    edges = [
        _raw_dep_edge("routes.get_vehicle", "TotallyUnknown", "routes.py"),
        Edge(
            id="edge_call",
            source="routes.get_vehicle",
            target="raw_call:unknown_fn",
            type=EdgeType.CALLS,
            confidence=0.5,
        ),
    ]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert not any(e.target.startswith("raw_dep:") for e in resolved)
    # raw_call: keeps unresolved targets (regression guard for the asymmetry)
    assert any(e.target == "unknown_fn" for e in resolved)


def test_raw_dep_ambiguous_across_files_is_dropped() -> None:
    """Two same-named aliases in different files, no import map: candidate is dropped."""
    nodes = [
        _func_node("routes.get_vehicle", "routes.py"),
        _alias_node("deps.OwnerDep", "deps.py"),
        _alias_node("other.OwnerDep", "other.py"),
    ]
    edges = [_raw_dep_edge("routes.get_vehicle", "OwnerDep", "routes.py")]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert resolved == []


def test_raw_dep_explicit_import_shadows_global_alias() -> None:
    """An explicitly imported non-VARIABLE name never falls back to a same-named alias elsewhere.

    Was "is dropped" before Task 5. `resolve_dep_candidate` still refuses to
    fall back to `other.User` (the same-named alias in another file) — that
    shadowing guard is unchanged. What changed is what happens to the
    candidate once dep-resolution gives up: it now resolves as an internal
    class via the same import map and survives as a REFERENCES edge to
    `models.User`, not `other.User` and not a DEPENDS_ON edge.
    """
    nodes = [
        _file_node("routes.py", {"User": "models.User"}),
        _func_node("routes.get_vehicle", "routes.py"),
        Node(
            id="models.User",
            type=NodeType.CLASS,
            name="User",
            file_path="models.py",
            start_line=1,
            end_line=5,
        ),
        _alias_node("other.User", "other.py"),
    ]
    edges = [_raw_dep_edge("routes.get_vehicle", "User", "routes.py")]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    assert len(resolved) == 1
    assert resolved[0].type == EdgeType.REFERENCES
    assert resolved[0].target == "models.User"


def test_variable_nodes_do_not_pollute_call_resolution() -> None:
    """VARIABLE nodes are not in _global_symbols: raw_call: never lands on them."""
    nodes = [
        _func_node("app.caller", "app.py"),
        _alias_node("deps.OwnerDep", "deps.py"),
    ]
    edges = [
        Edge(
            id="edge_call",
            source="app.caller",
            target="raw_call:OwnerDep",
            type=EdgeType.CALLS,
            confidence=0.5,
        )
    ]

    resolved, _ = ResolverEngine(nodes, edges).resolve()

    # Unresolved (kept as bare name), NOT resolved to deps.OwnerDep
    assert resolved[0].target == "OwnerDep"


# ---------------------------------------------------------------------------
# raw_import: resolution (#161 slice 2)
# ---------------------------------------------------------------------------


def _sym_node(fqn: str, file_path: str = "defs.py") -> Node:
    """Minimal FUNCTION node for symbol-import tests."""
    return Node(
        id=fqn,
        type=NodeType.FUNCTION,
        name=fqn.rsplit(".", maxsplit=1)[-1],
        file_path=file_path,
        start_line=1,
        end_line=2,
    )


def _raw_import_edge(source: str, fqn: str) -> Edge:
    """IMPORTS_SYMBOL candidate edge as the extractor emits it."""
    return Edge(
        id=f"{source}:imports_symbol:{fqn}",
        source=source,
        target=f"raw_import:{fqn}",
        type=EdgeType.IMPORTS_SYMBOL,
        confidence=0.1,
        file_path="consumer.py",
    )


def test_raw_import_resolves_exact_node() -> None:
    """A raw_import: target that names an existing node resolves at confidence 1.0."""
    nodes = [_sym_node("defs.Router")]
    edges = [_raw_import_edge("consumer", "defs.Router")]
    resolved, virtual = ResolverEngine(nodes, edges).resolve()
    assert len(resolved) == 1
    assert resolved[0].target == "defs.Router"
    assert resolved[0].type == EdgeType.IMPORTS_SYMBOL
    assert resolved[0].confidence == pytest.approx(1.0)
    assert virtual == []


def test_raw_import_resolves_via_suffix_map() -> None:
    """A src/-layout prefix mismatch resolves through the suffix map."""
    nodes = [_sym_node("src.defs.Router")]
    edges = [_raw_import_edge("consumer", "defs.Router")]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    assert resolved[0].target == "src.defs.Router"


def test_raw_import_unknown_symbol_is_dropped() -> None:
    """External symbols (no node) drop the edge entirely — and mint NO virtual node."""
    edges = [_raw_import_edge("consumer", "fastapi.Depends")]
    resolved, virtual = ResolverEngine([], edges).resolve()
    assert resolved == []
    assert virtual == []


def test_raw_import_never_leaks_into_output() -> None:
    """No-leak negative: no output edge may carry the raw_import: prefix.

    Regression guard for the §2.4 dispatch-placement constraint — if the
    raw_import: branch lands after the passthrough catch-all, this fails.
    """
    nodes = [_sym_node("defs.Router")]
    edges = [
        _raw_import_edge("consumer", "defs.Router"),
        _raw_import_edge("consumer", "totally.unknown.Symbol"),
    ]
    resolved, virtual = ResolverEngine(nodes, edges).resolve()
    assert all(not e.target.startswith("raw_import:") for e in resolved)
    assert all(not v.id.startswith("raw_import:") for v in virtual)


# ---------------------------------------------------------------------------
# Receiver resolution: self.<attr>.<method>() (#414, spec D7/D8)
# ---------------------------------------------------------------------------


def _resolve_two(path_a: str, code_a: str, path_b: str, code_b: str) -> list[Edge]:
    """Parse two modules together and return the resolved edges."""
    extractor = PythonExtractor()
    nodes_a, edges_a = extractor.parse(code_a, path_a)
    nodes_b, edges_b = extractor.parse(code_b, path_b)
    resolved, _ = ResolverEngine(nodes_a + nodes_b, edges_a + edges_b).resolve()
    return resolved


_CLIENT = "class SearchClient:\n    def search(self, index):\n        return {}\n"


def test_self_attribute_call_resolves_through_the_declared_type() -> None:
    """`self.client.search()` resolves to SearchClient.search via self_types."""
    adapter = (
        "from pkg.client import SearchClient\n"
        "class Adapter:\n"
        "    def __init__(self, client: SearchClient) -> None:\n"
        "        self.client = client\n"
        "    def search(self, index):\n"
        "        return self.client.search(index)\n"
    )
    resolved = _resolve_two("pkg/client.py", _CLIENT, "pkg/adapter.py", adapter)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.adapter.Adapter.search", "pkg.client.SearchClient.search") in calls


def test_self_attribute_call_to_a_method_that_does_not_exist_is_not_invented() -> None:
    """A phantom method on an internal receiver must not resolve (spec D7).

    This is the bug class #414 was filed from: a call that mypy silenced with a
    type: ignore and that would have raised AttributeError on first use.
    """
    adapter = (
        "from pkg.client import SearchClient\n"
        "class Adapter:\n"
        "    def __init__(self, client: SearchClient) -> None:\n"
        "        self.client = client\n"
        "    def broken(self):\n"
        "        return self.client.no_such_method()\n"
    )
    resolved = _resolve_two("pkg/client.py", _CLIENT, "pkg/adapter.py", adapter)
    targets = {e.target for e in resolved if e.source == "pkg.adapter.Adapter.broken"}
    assert "pkg.client.SearchClient.no_such_method" not in targets


def test_self_attribute_call_finds_an_inherited_method() -> None:
    """Resolution walks EXTENDS, reusing the existing hierarchy search (spec D7)."""
    base = "class Base:\n    def ping(self):\n        return 1\nclass Child(Base):\n    pass\n"
    user = (
        "from pkg.base import Child\n"
        "class User:\n"
        "    def __init__(self, dep: Child) -> None:\n"
        "        self.dep = dep\n"
        "    def go(self):\n"
        "        return self.dep.ping()\n"
    )
    resolved = _resolve_two("pkg/base.py", base, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.User.go", "pkg.base.Base.ping") in calls


def test_two_classes_with_a_same_named_attribute_do_not_share_a_target() -> None:
    """The placeholder collision: one attribute name, two types, two targets.

    Real instance on this repo: self._parser.parse was one graph vertex for
    PythonExtractor and TypeScriptExtractor, whose parsers are for different
    languages.
    """
    parsers = (
        "class PyParser:\n    def parse(self, s):\n        return s\n"
        "class TsParser:\n    def parse(self, s):\n        return s\n"
    )
    users = (
        "from pkg.parsers import PyParser, TsParser\n"
        "class PyHandler:\n"
        "    def __init__(self, parser: PyParser) -> None:\n"
        "        self.parser = parser\n"
        "    def go(self):\n"
        "        return self.parser.parse('x')\n"
        "class TsHandler:\n"
        "    def __init__(self, parser: TsParser) -> None:\n"
        "        self.parser = parser\n"
        "    def go(self):\n"
        "        return self.parser.parse('x')\n"
    )
    resolved = _resolve_two("pkg/parsers.py", parsers, "pkg/users.py", users)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.users.PyHandler.go", "pkg.parsers.PyParser.parse") in calls
    assert ("pkg.users.TsHandler.go", "pkg.parsers.TsParser.parse") in calls


def test_unannotated_receiver_is_left_alone() -> None:
    """No annotation, no guess — the edge keeps its placeholder (spec D1).

    Guard, not a regression test: this passes before and after the change.
    """
    code = (
        "class Adapter:\n"
        "    def __init__(self, client) -> None:\n"
        "        self.client = client\n"
        "    def go(self):\n"
        "        return self.client.search()\n"
    )
    nodes, edges = PythonExtractor().parse(code, "pkg/adapter.py")
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in resolved if e.source == "pkg.adapter.Adapter.go"}
    assert "self.client.search" in targets


def test_deeper_chain_is_out_of_scope() -> None:
    """`self.a.b.c()` keeps its placeholder — two segments only (spec D8).

    Guard, not a regression test: resolving it would need the return type of
    self.client.search(), which nothing records.
    """
    adapter = (
        "from pkg.client import SearchClient\n"
        "class Adapter:\n"
        "    def __init__(self, client: SearchClient) -> None:\n"
        "        self.client = client\n"
        "    def go(self):\n"
        "        return self.client.search('i').first()\n"
    )
    resolved = _resolve_two("pkg/client.py", _CLIENT, "pkg/adapter.py", adapter)
    targets = {e.target for e in resolved if e.source == "pkg.adapter.Adapter.go"}
    assert any(t.startswith("self.client.search") for t in targets), targets


def test_plain_self_method_call_still_resolves() -> None:
    """The pre-existing `self.helper()` path must not regress.

    Guard: the dotted form is an added branch, not a replacement.
    """
    code = (
        "class Thing:\n"
        "    def helper(self):\n        return 1\n"
        "    def go(self):\n        return self.helper()\n"
    )
    nodes, edges = PythonExtractor().parse(code, "pkg/mod.py")
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.mod.Thing.go", "pkg.mod.Thing.helper") in calls


def test_call_on_a_third_party_receiver_resolves_to_the_library() -> None:
    """`self._parser.parse()` on a tree_sitter.Parser is a real call into a dependency.

    The method has no node in our graph, but the receiver's type is EXTERNAL, so
    the target is kept and the engine mints a boundary node. Dropping it would
    make every library call through an injected collaborator invisible; that is
    the other half of the policy _resolve_local_type_call already applies to
    local variables (spec D7).
    """
    code = (
        "from tree_sitter import Parser\n"
        "class Extractor:\n"
        "    def __init__(self, parser: Parser) -> None:\n"
        "        self._parser = parser\n"
        "    def go(self, code):\n"
        "        return self._parser.parse(code)\n"
    )
    nodes, edges = PythonExtractor().parse(code, "pkg/mod.py")
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in resolved if e.source == "pkg.mod.Extractor.go"}
    assert "tree_sitter.Parser.parse" in targets


def test_phantom_method_on_an_internal_receiver_is_still_dropped() -> None:
    """The external branch must not weaken the internal one.

    A method that does not exist on an internal class stays unresolved — that is
    the AttributeError-shaped bug #414 exists to surface.
    """
    client = "class SearchClient:\n    def search(self, i):\n        return {}\n"
    adapter = (
        "from pkg.client import SearchClient\n"
        "class Adapter:\n"
        "    def __init__(self, client: SearchClient) -> None:\n"
        "        self.client = client\n"
        "    def broken(self):\n"
        "        return self.client.search_available_vehicles()\n"
    )
    resolved = _resolve_two("pkg/client.py", client, "pkg/adapter.py", adapter)
    targets = {e.target for e in resolved if e.source == "pkg.adapter.Adapter.broken"}
    assert "pkg.client.SearchClient.search_available_vehicles" not in targets


def test_builtin_container_receiver_does_not_resolve() -> None:
    """`self._map: dict[str, int]` records the container, which names no class.

    self_types stores `dict` module-qualified (spec D1), so it has no node and
    classifies INTERNAL — correctly leaving `self._map.get()` alone rather than
    inventing a method on a fabricated FQN.
    """
    code = (
        "class Holder:\n"
        "    def __init__(self) -> None:\n"
        "        self._map: dict[str, int] = {}\n"
        "    def go(self):\n"
        "        return self._map.get('k')\n"
    )
    nodes, edges = PythonExtractor().parse(code, "pkg/mod.py")
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in resolved if e.source == "pkg.mod.Holder.go"}
    assert "self._map.get" in targets


def test_inherited_attribute_resolves_from_the_base_class() -> None:
    """The collaborator is injected on a base and used from a subclass (F3).

    ReservationCore.__init__ takes the client; ReservationCreation calls
    self.reservation_client.create(). Looking only at the subclass's own
    self_types missed every such call — five real sites on owner-api.
    """
    client = "class Client:\n    def read(self, i):\n        return i\n"
    svc = (
        "from pkg.client import Client\n"
        "class Core:\n"
        "    def __init__(self, client: Client) -> None:\n"
        "        self.client = client\n"
        "class Creation(Core):\n"
        "    def go(self):\n"
        "        return self.client.read(1)\n"
    )
    resolved = _resolve_two("pkg/client.py", client, "pkg/svc.py", svc)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.svc.Creation.go", "pkg.client.Client.read") in calls


def test_phantom_method_on_a_first_party_receiver_is_not_fabricated() -> None:
    """A project class whose module is in the graph is ours, whatever classify_fqn says.

    classify_fqn judges by root string and external_roots is built from
    import-map values, so a first-party root can classify EXTERNAL — on
    owner-api that minted 131 confident edges onto app.* nodes that do not
    exist. A phantom method on our own class must stay unresolved (D7).
    """
    client = "class Client:\n    def read(self, i):\n        return i\n"
    svc = (
        "from pkg.client import Client\n"
        "class Svc:\n"
        "    def __init__(self, client: Client) -> None:\n"
        "        self.client = client\n"
        "    def go(self):\n"
        "        return self.client.no_such_method()\n"
    )
    resolved = _resolve_two("pkg/client.py", client, "pkg/svc.py", svc)
    targets = {e.target for e in resolved if e.source == "pkg.svc.Svc.go"}
    assert "pkg.client.Client.no_such_method" not in targets
    assert "self.client.no_such_method" in targets


def test_a_genuine_library_receiver_still_resolves() -> None:
    """The first-party guard must not close the external branch it protects.

    tree_sitter is not project code, so a method on it is a real dependency
    call and keeps its target.
    """
    code = (
        "from tree_sitter import Parser\n"
        "class Extractor:\n"
        "    def __init__(self, parser: Parser) -> None:\n"
        "        self._parser = parser\n"
        "    def go(self, code):\n"
        "        return self._parser.parse(code)\n"
    )
    nodes, edges = PythonExtractor().parse(code, "pkg/mod.py")
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in resolved if e.source == "pkg.mod.Extractor.go"}
    assert "tree_sitter.Parser.parse" in targets


def test_multiple_inheritance_takes_the_leftmost_declaration() -> None:
    """`class C(Left, Right)` with the attribute on both resolves to Left's type.

    Python's MRO searches bases left to right. The ancestor walk is iterative
    over a LIFO stack, so extending it in source order pops the rightmost base
    first and silently answers with the wrong class — a wrong type in
    self_types, which is worse than a missing one because the call then resolves
    confidently to the wrong method.
    """
    clients = (
        "class LeftClient:\n    def ping(self):\n        return 'left'\n"
        "class RightClient:\n    def ping(self):\n        return 'right'\n"
    )
    rest = (
        "from pkg.clients import LeftClient, RightClient\n"
        "class LeftBase:\n"
        "    def __init__(self, c: LeftClient) -> None:\n"
        "        self.client = c\n"
        "class RightBase:\n"
        "    def __init__(self, c: RightClient) -> None:\n"
        "        self.client = c\n"
        "class Child(LeftBase, RightBase):\n"
        "    def go(self):\n"
        "        return self.client.ping()\n"
    )
    resolved = _resolve_two("pkg/clients.py", clients, "pkg/rest.py", rest)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.rest.Child.go", "pkg.clients.LeftClient.ping") in calls
    assert ("pkg.rest.Child.go", "pkg.clients.RightClient.ping") not in calls


# ---------------------------------------------------------------------------
# Re-export resolution (#417)
# ---------------------------------------------------------------------------


def _three(defs: tuple[str, str], init: tuple[str, str], use: tuple[str, str]) -> list[Edge]:
    """Parse a definer, an __init__ that re-exports it, and a consumer."""
    extractor = PythonExtractor()
    nodes: list[Node] = []
    edges: list[Edge] = []
    for path, code in (defs, init, use):
        n, e = extractor.parse(code, path)
        nodes += n
        edges += e
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    return resolved


_RATING = ("app/models/rating.py", "class Rating:\n    pass\n")
_CONSUMER = (
    "app/svc.py",
    "from app.models import Rating\n\n\ndef go(x: Rating) -> None:\n    pass\n",
)


def test_explicit_reexport_resolves_to_the_defining_module() -> None:
    """`from .rating import Rating` in __init__ lets a consumer reach the real class.

    The extractor already records this forwarding on the FILE node; the resolver
    never read it, so `from app.models import Rating` mapped to app.models.Rating,
    which has no node, and the edge died (#417 defect 1).
    """
    init = ("app/models/__init__.py", "from .rating import Rating\n")
    resolved = _three(_RATING, init, _CONSUMER)
    refs = {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}
    assert ("app.svc.go", "app.models.rating.Rating") in refs


def test_star_reexport_resolves_to_the_defining_module() -> None:
    """`from .rating import *` — owner-api's actual shape (#417 defect 2).

    A star import contributes no names to the import map, so find_reexports had
    nothing to work from and fixing defect 1 alone would not have helped the one
    file that matters: app/models/__init__.py, with twelve of these.
    """
    init = ("app/models/__init__.py", "from .rating import *\n")
    resolved = _three(_RATING, init, _CONSUMER)
    refs = {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}
    assert ("app.svc.go", "app.models.rating.Rating") in refs


def test_a_reexport_still_needs_someone_to_use_it() -> None:
    """Identity is not usage: forwarding a name is a mention, not a reader.

    An __init__ that imports a name, lists it in __all__ and reads it nowhere has
    used nothing. Counting the re-export as a use resurrects genuinely dead code
    — the owner-api author hit exactly this and it revived two adapters their
    #1343 had deleted.
    """
    init = (
        "app/models/__init__.py",
        'from .rating import Rating\n\n__all__ = ["Rating"]\n',
    )
    unused = ("app/other.py", "def unrelated() -> None:\n    pass\n")
    resolved = _three(_RATING, init, unused)
    users = {
        e.source
        for e in resolved
        if e.target == "app.models.rating.Rating"
        and e.type in (EdgeType.CALLS, EdgeType.REFERENCES)
    }
    assert not users, f"a re-export alone must not count as a use, but: {users}"


def test_multi_hop_reexport_reaches_the_definer() -> None:
    """A -> B -> C forwarding must not stop at B."""
    inner = ("app/models/rating.py", "class Rating:\n    pass\n")
    mid = ("app/models/__init__.py", "from .rating import *\n")
    outer = ("app/__init__.py", "from app.models import *\n")
    consumer = ("app/svc.py", "from app import Rating\n\n\ndef go(x: Rating) -> None:\n    pass\n")
    extractor = PythonExtractor()
    nodes: list[Node] = []
    edges: list[Edge] = []
    for path, code in (inner, mid, outer, consumer):
        n, e = extractor.parse(code, path)
        nodes += n
        edges += e
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    refs = {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}
    assert ("app.svc.go", "app.models.rating.Rating") in refs


def test_a_private_name_is_not_star_reexported() -> None:
    """`import *` does not bring in a leading-underscore name."""
    private = ("app/models/rating.py", "class _Internal:\n    pass\n")
    init = ("app/models/__init__.py", "from .rating import *\n")
    consumer = (
        "app/svc.py",
        "from app.models import _Internal\n\n\ndef go(x: _Internal) -> None:\n    pass\n",
    )
    resolved = _three(private, init, consumer)
    refs = {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}
    assert ("app.svc.go", "app.models.rating._Internal") not in refs


# ---------------------------------------------------------------------------
# Calls outside a function body (#416)
# ---------------------------------------------------------------------------


def test_module_level_construction_is_recorded() -> None:
    """A class built in a module-level registry is used, and must not read as dead.

    `_EXTRACTORS = {".py": PythonExtractor()}` produced no CALLS edge at all,
    because the walker dispatched a call node only when it had an enclosing
    function. Registry dicts, singletons and DI wiring are exactly the shape
    that assembles an application, and all of it was invisible.
    """
    ext = "class Extractor:\n    pass\n"
    reg = "from pkg.ext import Extractor\n\n_REGISTRY = {'py': Extractor()}\n"
    resolved = _resolve_two("pkg/ext.py", ext, "pkg/reg.py", reg)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.reg", "pkg.ext.Extractor") in calls


def test_class_body_call_is_attributed_to_the_class() -> None:
    """`x = Factory()` in a class body belongs to the class, not to the module."""
    fac = "class Factory:\n    pass\n"
    holder = "from pkg.fac import Factory\nclass Holder:\n    made = Factory()\n"
    resolved = _resolve_two("pkg/fac.py", fac, "pkg/holder.py", holder)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.holder.Holder", "pkg.fac.Factory") in calls
    assert ("pkg.holder", "pkg.fac.Factory") not in calls


def test_call_inside_a_module_level_lambda_is_recorded() -> None:
    """A lambda is not a def, so its body was invisible too.

    `build: lambda roots: Extractor(roots)` in a registry tuple is how this
    repository wires its own extractors, and the construction was lost.
    """
    ext = "class Extractor:\n    pass\n"
    reg = "from pkg.ext import Extractor\n\nBUILD = lambda r: Extractor()\n"
    resolved = _resolve_two("pkg/ext.py", ext, "pkg/reg.py", reg)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.reg", "pkg.ext.Extractor") in calls


def test_a_function_body_call_still_belongs_to_the_function() -> None:
    """Guard: the ordinary case must keep its own source, not slide to the module."""
    ext = "class Extractor:\n    pass\n"
    user = "from pkg.ext import Extractor\ndef build():\n    return Extractor()\n"
    resolved = _resolve_two("pkg/ext.py", ext, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.build", "pkg.ext.Extractor") in calls
    assert ("pkg.user", "pkg.ext.Extractor") not in calls


# ---------------------------------------------------------------------------
# A class named in a load position is a reference (D10, #415)
# ---------------------------------------------------------------------------


def _refs(resolved: list[Edge]) -> set[tuple[str, str]]:
    """The (source, target) pairs of every REFERENCES edge."""
    return {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}


_WIDGET = "class Widget:\n    pass\n"


def test_a_class_handed_to_a_call_is_referenced() -> None:
    """`app.add_middleware(Widget)` names Widget and never calls it.

    This is the single largest shape behind the orphan query's false positives
    on application code: a framework is handed the class object and constructs
    it itself, so no CALLS edge exists and the class reads as dead.
    """
    user = "from pkg.w import Widget\n\ndef setup(app):\n    app.add_middleware(Widget)\n"
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    assert ("pkg.user.setup", "pkg.w.Widget") in _refs(resolved)


def test_a_caught_exception_class_is_referenced() -> None:
    """`except Widget:` is a use — the only one an exception type usually gets."""
    user = (
        "from pkg.w import Widget\n\n"
        "def run():\n"
        "    try:\n"
        "        pass\n"
        "    except Widget:\n"
        "        pass\n"
    )
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    assert ("pkg.user.run", "pkg.w.Widget") in _refs(resolved)


def test_an_enum_named_only_as_a_member_access_is_referenced() -> None:
    """`Widget.SIZE` names Widget as the head of the attribute, not as a call."""
    user = "from pkg.w import Widget\n\ndef pick():\n    return Widget.SIZE\n"
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    assert ("pkg.user.pick", "pkg.w.Widget") in _refs(resolved)


def test_a_class_in_a_collection_literal_is_referenced() -> None:
    """A registry tuple names the class; nothing constructs it at that point."""
    user = "from pkg.w import Widget\n\nCHOICES = [('w', Widget)]\n"
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    assert ("pkg.user", "pkg.w.Widget") in _refs(resolved)


def test_a_referenced_function_produces_no_reference_edge() -> None:
    """D3 holds: only an internal CLASS survives, so a function handed to a call is dropped.

    Without this the rule would emit an edge for every callback, decorator
    argument and provider alias in the codebase.
    """
    lib = "def helper():\n    return 1\n"
    user = "from pkg.lib import helper\n\ndef go(app):\n    app.on_event(helper)\n"
    resolved = _resolve_two("pkg/lib.py", lib, "pkg/user.py", user)
    assert not [e for e in resolved if e.type == EdgeType.REFERENCES]
    assert not [e for e in resolved if e.target.startswith("raw_dep:")]


def test_a_constructed_class_still_gets_its_calls_edge_and_no_duplicate_reference() -> None:
    """The call's own function name is excluded — CALLS already says it."""
    user = "from pkg.w import Widget\n\ndef build():\n    return Widget()\n"
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.build", "pkg.w.Widget") in calls
    assert ("pkg.user.build", "pkg.w.Widget") not in _refs(resolved)


def test_an_unimported_local_name_is_not_a_reference() -> None:
    """The import_map gate: a local variable that happens to share a class name.

    Without the gate every `widget = ...` in the codebase would be a candidate,
    and a same-named class elsewhere would collect edges from code that has
    never heard of it.
    """
    other = "class Widget:\n    pass\n"
    user = "def run():\n    Widget = 1\n    return Widget\n"
    resolved = _resolve_two("pkg/w.py", other, "pkg/user.py", user)
    assert ("pkg.user.run", "pkg.w.Widget") not in _refs(resolved)


def test_a_class_defined_in_the_same_file_is_referenced_by_a_sibling() -> None:
    """The second gate: a same-file class needs no import to be named."""
    code = "class Widget:\n    pass\n\ndef register(app):\n    app.add_middleware(Widget)\n"
    resolved = _resolve_two("pkg/w.py", code, "pkg/other.py", "x = 1\n")
    assert ("pkg.w.register", "pkg.w.Widget") in _refs(resolved)


def test_the_member_half_of_an_attribute_is_not_a_candidate() -> None:
    """`thing.Widget` names an attribute, not necessarily the imported class.

    Only the head of an attribute chain is a bare name; the member half is a
    field lookup and emitting for it would attach edges through any object that
    happens to expose a same-named attribute.
    """
    user = "from pkg.w import Widget\n\ndef go(thing):\n    return thing.Widget\n"
    resolved = _resolve_two("pkg/w.py", _WIDGET, "pkg/user.py", user)
    assert ("pkg.user.go", "pkg.w.Widget") not in _refs(resolved)


def test_two_owners_whose_names_run_together_get_distinct_edges() -> None:
    """Edge ids are a PRIMARY KEY, so an ambiguous id silently drops an edge.

    `nameref_{owner}_{name}` made `handle_User` + `Session` and `handle` +
    `User_Session` produce one id, and INSERT OR REPLACE kept whichever came
    last. The separator has to be a character neither an FQN nor a Python name
    can contain.
    """
    lib = "class Session:\n    pass\n\n\nclass User_Session:\n    pass\n"
    user = (
        "from pkg.lib import Session, User_Session\n\n"
        "def handle_User(app):\n"
        "    app.add(Session)\n\n"
        "def handle(app):\n"
        "    app.add(User_Session)\n"
    )
    resolved = _resolve_two("pkg/lib.py", lib, "pkg/user.py", user)
    refs = _refs(resolved)
    assert ("pkg.user.handle_User", "pkg.lib.Session") in refs
    assert ("pkg.user.handle", "pkg.lib.User_Session") in refs
    ids = [e.id for e in resolved if e.type == EdgeType.REFERENCES]
    assert len(ids) == len(set(ids)), "two references collapsed onto one edge id"


def test_a_class_reached_through_its_module_alias_is_referenced() -> None:
    """`from pkg import mod` then `mod.Widget.build()` — the head is a module, not a class.

    Found by review: the candidate for the head alone resolves to a module and
    D3 drops it, so a class only ever reached this way stayed invisible. Two
    production classes in owner-api were reported dead for exactly this reason.
    """
    widget = "class Widget:\n    @classmethod\n    def build(cls):\n        return cls()\n"
    user = "from pkg import w\n\ndef go():\n    return w.Widget.build()\n"
    resolved = _resolve_two("pkg/w.py", widget, "pkg/user.py", user)
    assert ("pkg.user.go", "pkg.w.Widget") in _refs(resolved)


# ---------------------------------------------------------------------------
# Decorator expressions (#429)
# ---------------------------------------------------------------------------


def test_a_class_named_in_a_decorator_argument_is_referenced() -> None:
    """`@router.post(..., response_model=Schema)` names Schema and nothing else does.

    `_walk` hands a decorated definition to `_handle_decorated_definition`, which
    descends into the definition and never into the decorators, so every name in
    a decorator was invisible. The "117 names" this issue cited came from a
    stale checkout; on owner-api at 70c679b6 the change adds 21 distinct
    reference facts, most of them redundant with a return annotation. The
    edge is worth having for the case where it is not redundant — which is
    what this test pins.
    """
    schema = "class Schema:\n    pass\n"
    user = (
        "from pkg.s import Schema\n\n"
        "@router.post('/x', response_model=Schema)\n"
        "def handler():\n"
        "    pass\n"
    )
    resolved = _resolve_two("pkg/s.py", schema, "pkg/user.py", user)
    refs = {(e.source, e.target) for e in resolved if e.type == EdgeType.REFERENCES}
    assert ("pkg.user.handler", "pkg.s.Schema") in refs


def test_a_call_inside_a_decorator_is_attributed_to_the_decorated_function() -> None:
    """A decorator has no owner of its own, so the definition it decorates is it."""
    factory = "def build():\n    return 1\n"
    user = "from pkg.f import build\n\n@app.route(build())\ndef handler():\n    pass\n"
    resolved = _resolve_two("pkg/f.py", factory, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.handler", "pkg.f.build") in calls


def test_a_decorated_class_gets_its_decorator_call_edge() -> None:
    """A decorated function records `raw_call:<decorator>`; a decorated class did not.

    `process_function_node` emits one CALLS edge per decorator name and
    `process_class_node`, given the same list, emitted none — so `@register`
    above a class was a use nothing recorded.
    """
    registry = "def register(cls):\n    return cls\n"
    user = "from pkg.r import register\n\n@register\nclass Held:\n    pass\n"
    resolved = _resolve_two("pkg/r.py", registry, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.Held", "pkg.r.register") in calls


def test_a_decorator_depends_is_a_dependency_of_the_decorated_function() -> None:
    """`dependencies=[Depends(guard)]` guards the function it decorates (#429).

    The decorator sits at module level, but the guard runs before the handler,
    so the DEPENDS_ON edge is sourced at the decorated function — the one place
    an edge's source is not its lexical owner (DI spec §3.2d). Without it
    `cgis audit` read a superuser-only route as unguarded.
    """
    guard = "def guard():\n    return 1\n"
    user = (
        "from pkg.g import guard\n"
        "from fastapi import Depends\n\n"
        "@router.post('/x', dependencies=[Depends(guard)])\n"
        "def handler():\n"
        "    pass\n"
    )
    resolved = _resolve_two("pkg/g.py", guard, "pkg/user.py", user)
    deps = {(e.source, e.target) for e in resolved if e.type == EdgeType.DEPENDS_ON}
    assert deps == {("pkg.user.handler", "pkg.g.guard")}


@pytest.mark.parametrize(
    "dependency",
    ["Depends(guard)", "Security(guard, scopes=['admin'])"],
)
def test_each_decorator_di_spelling_wires_the_guard(dependency: str) -> None:
    """Every spelling the body path accepts is accepted in a decorator too."""
    guard = "def guard():\n    return 1\n"
    user = (
        "from pkg.g import guard\n"
        "from fastapi import Depends, Security\n\n"
        f"@router.get('/x', dependencies=[{dependency}])\n"
        "async def handler():\n"
        "    pass\n"
    )
    resolved = _resolve_two("pkg/g.py", guard, "pkg/user.py", user)
    deps = {(e.source, e.target) for e in resolved if e.type == EdgeType.DEPENDS_ON}
    assert ("pkg.user.handler", "pkg.g.guard") in deps


def test_a_class_decorator_depends_still_emits_no_dependency_edge() -> None:
    """A class is not a FastAPI dependant, so only function decorators wire DI.

    `Depends(x)` above a class is not a guard anything runs; it keeps the
    CALLS-only treatment the decorator walk gives every other call.
    """
    guard = "def guard():\n    return 1\n"
    user = (
        "from pkg.g import guard\n"
        "from fastapi import Depends\n\n"
        "@register(Depends(guard))\n"
        "class Held:\n"
        "    pass\n"
    )
    resolved = _resolve_two("pkg/g.py", guard, "pkg/user.py", user)
    assert not [e for e in resolved if e.type == EdgeType.DEPENDS_ON]


def test_a_function_body_is_still_walked_under_a_decorator() -> None:
    """Guard: adding the decorator pass must not disturb the definition pass."""
    widget = "class Widget:\n    pass\n"
    user = "from pkg.w import Widget\n\n@app.route('/x')\ndef handler():\n    return Widget()\n"
    resolved = _resolve_two("pkg/w.py", widget, "pkg/user.py", user)
    calls = {(e.source, e.target) for e in resolved if e.type == EdgeType.CALLS}
    assert ("pkg.user.handler", "pkg.w.Widget") in calls


def test_a_decorator_call_is_not_recorded_twice() -> None:
    """`process_function_node` already records the decorator's own name.

    Walking the decorator whole emitted `router.post` twice under two edge ids —
    once from the decorator list, once from the call node — and its name a third
    time as a REFERENCES. The walk covers the arguments only.
    """
    code = "@router.post('/x')\ndef handler():\n    pass\n"
    _nodes, edges = PythonExtractor().parse(code, "pkg/user.py")
    to_post = [e for e in edges if e.target == "raw_call:router.post"]
    assert len(to_post) == 1, [e.id for e in to_post]
    assert not [e for e in edges if e.target == "raw_dep:router"]


def test_a_class_reached_through_a_module_alias_in_a_decorator_is_referenced() -> None:
    """`response_model=schemas.Out` — a common FastAPI idiom, and #429's own shape.

    The decorator walk originally reimplemented half of `_record_name_load`: it
    recorded the bare head and not the two-segment path, so a class named through
    its module stayed invisible in exactly the position this feature exists for.
    Both walks share `_append_name_candidates` now.
    """
    schema = "class Schema:\n    pass\n"
    user = "from pkg import s\n\n@router.get('/x', response_model=s.Schema)\ndef f():\n    pass\n"
    resolved = _resolve_two("pkg/s.py", schema, "pkg/user.py", user)
    assert ("pkg.user.f", "pkg.s.Schema") in _refs(resolved)


@pytest.mark.parametrize(
    ("label", "decorator"),
    [
        ("curried", "@a.b(Schema)(Other)"),
        ("subscript", "@registry[Schema]"),
        ("parenthesized", "@(deco(Schema))"),
    ],
)
def test_a_class_named_in_an_unusual_decorator_shape_is_referenced(
    label: str, decorator: str
) -> None:
    """PEP 614 allows an arbitrary expression, so "the outermost call" is not the rule.

    Skipping only the decorator's *head* name — the leftmost primary, which the
    decorator list already recorded — keeps these; the first implementation
    walked only the outermost call's arguments and missed all three.
    """
    schema = "class Schema:\n    pass\n\n\nclass Other:\n    pass\n"
    user = f"from pkg.s import Schema, Other\n\n{decorator}\ndef f():\n    pass\n"
    resolved = _resolve_two("pkg/s.py", schema, "pkg/user.py", user)
    assert ("pkg.user.f", "pkg.s.Schema") in _refs(resolved), label


def test_resolver_external_head_blocks_strip_to_internal_node() -> None:
    """`pytest.mark.api` must not resolve to the repository's own `api` package (#435).

    The import map resolves the head `pytest` to an external root, so the whole
    dotted chain is external. Stripping leading segments off it until something
    matches an internal node contradicts the head that was just resolved — and
    is what turned `@pytest.mark.api` into a CALLS edge on `api/__init__.py`.
    """
    nodes = [
        _file_node("tests/test_thing.py", {"pytest": "pytest"}),
        Node(
            id="api",
            type=NodeType.FILE,
            name="__init__.py",
            file_path="api/__init__.py",
            start_line=1,
            end_line=1,
        ),
        _func_node("tests.test_thing.test_x", "tests/test_thing.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="tests.test_thing.test_x",
            target="raw_call:pytest.mark.api",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="tests/test_thing.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    edge = next(e for e in result if e.id == "e1")
    assert edge.target == "pytest.mark.api"


def test_resolver_external_direct_import_blocks_strip_to_internal_node() -> None:
    """`from pytest import mark` → `mark` must not resolve to a top-level `mark` node (#435).

    Same defect as the dotted chain, reached through the direct-import branch:
    the import map says the name is `pytest.mark`, and stripping that down to a
    node of ours discards the head it just resolved.
    """
    nodes = [
        _file_node("tests/test_thing.py", {"mark": "pytest.mark"}),
        Node(
            id="mark",
            type=NodeType.FILE,
            name="mark.py",
            file_path="mark.py",
            start_line=1,
            end_line=1,
        ),
        _func_node("tests.test_thing.test_x", "tests/test_thing.py"),
    ]
    edges = [
        Edge(
            id="e1",
            source="tests.test_thing.test_x",
            target="raw_call:mark",
            type=EdgeType.CALLS,
            confidence=0.5,
            file_path="tests/test_thing.py",
        )
    ]
    resolver = ResolverEngine(nodes, edges)
    result, _ = resolver.resolve()
    edge = next(e for e in result if e.id == "e1")
    assert edge.target == "pytest.mark"


def _graph_from(files: dict[str, str]) -> tuple[list[Node], list[Edge]]:
    """Parse several sources into one graph, so cross-file resolution is exercised."""
    nodes: list[Node] = []
    edges: list[Edge] = []
    for path, code in files.items():
        file_nodes, file_edges = PythonExtractor().parse(code, path)
        nodes += file_nodes
        edges += file_edges
    return nodes, edges


def test_self_attr_of_foreign_type_does_not_call_an_internal_method() -> None:
    """`self.c: httpx.client.Client` must not make `self.c.get()` call our own `Client.get` (#435).

    Sharper than the decorator case that opened the issue: the target here is a
    METHOD, not a FILE, so the graph gains a confident CALLS edge between two
    pieces of code that have nothing to do with each other — which `impact`,
    `trace_flow` and the orphan query all read as a real relationship.
    """
    nodes, edges = _graph_from(
        {
            "client.py": "class Client:\n    def get(self):\n        pass\n",
            "app/service.py": (
                "import httpx.client\n\n"
                "class Service:\n"
                "    def __init__(self):\n"
                "        self.c: httpx.client.Client = None\n\n"
                "    def fetch(self):\n"
                "        self.c.get()\n"
            ),
        }
    )
    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "app.service.Service.fetch"}
    assert "client.Client.get" not in targets
    assert "httpx.client.Client.get" in targets


def test_from_import_of_foreign_symbol_does_not_link_an_internal_module() -> None:
    """`from pytest import mark` must not emit IMPORTS_SYMBOL into our own `mark` module (#435).

    `_resolved_import_edge` documents that an external symbol drops the edge.
    Suffix stripping made it keep one instead, at confidence 1.0.
    """
    nodes, edges = _graph_from(
        {
            "mark.py": "def helper():\n    pass\n",
            "app/t.py": "from pytest import mark\n\ndef test_x():\n    mark()\n",
        }
    )
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert not [
        e for e in result if e.type == EdgeType.IMPORTS_SYMBOL and e.target.startswith("mark")
    ]


def test_layout_prefix_survives_the_foreign_head_guard() -> None:
    """A node id carrying an extra layout prefix still resolves (#435 guard boundary).

    Nodes are `backend.cgis.*` while the code imports `cgis.pipeline`, so `cgis`
    is absent from `internal_roots` — `_add_node_to_suffix_map` only promotes a
    second segment under `src`/`lib` — and `classify_fqn` calls it EXTERNAL. The
    guard must not fire here: `suffix_map` resolves this by matching a node id
    that *ends* with the FQN, which keeps the head rather than discarding it.
    That is why the guard sits on the strip loop alone.
    """
    nodes, edges = _graph_from(
        {
            "backend/cgis/pipeline.py": "def run():\n    pass\n",
            "backend/cgis/app.py": "from cgis.pipeline import run\n\ndef go():\n    run()\n",
        }
    )
    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "backend.cgis.app.go"}
    assert "backend.cgis.pipeline.run" in targets


@pytest.mark.xfail(
    strict=True,
    reason="`app` misclassifies EXTERNAL when every first-party import under it is "
    "two segments — `_strips_to_a_node` needs two segments to remain. Pre-existing "
    "in classify_fqn; the #435 guard turns it into a failed resolution. Tracked in "
    "#438 — remove this marker when the classifier is fixed.",
)
def test_module_style_first_party_import_at_subdirectory_ingest() -> None:
    """`from app import models` must still reach `models.get_user` (known gap).

    Narrow: one deeper first-party import anywhere in the repository (`from
    app.models import x`) puts `app` in `first_party` and this resolves. It takes
    a codebase whose every import under the root is exactly two segments to hit.
    """
    nodes, edges = _graph_from(
        {
            "models.py": "def get_user():\n    pass\n",
            "svc.py": "from app import models\n\ndef go():\n    models.get_user()\n",
        }
    )
    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "svc.go"}
    assert "models.get_user" in targets


def test_local_type_from_a_with_binding() -> None:
    """`with Engine() as eng` records eng's type, the way an assignment does (#444).

    Found by dogfooding: `SQLiteStore.freshness` reported `in_degree = 0` while
    nine CLI commands called it, because every one of them goes through
    `with SQLiteStore(db) as store`.
    """
    code = """
class Engine:
    def execute(self):
        pass

def main():
    with Engine() as eng:
        eng.execute()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(e.source == "src.mod.main" and e.target == "src.mod.Engine.execute" for e in result)


def test_local_type_from_several_with_items() -> None:
    """`with A() as a, B() as b` binds both — one clause, several items (#444)."""
    code = """
class Reader:
    def read(self):
        pass

class Writer:
    def write(self):
        pass

def main():
    with Reader() as r, Writer() as w:
        r.read()
        w.write()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "src.mod.main"}
    assert "src.mod.Reader.read" in targets
    assert "src.mod.Writer.write" in targets


def test_a_dotted_constructor_in_a_with_is_not_recorded() -> None:
    """`with pkg.C() as v` records nothing, unlike the assignment path (#445 review).

    The two paths differ on purpose. `v = pkg.C()` really does make `v` a `pkg.C`,
    so the assignment path keeps it. A `with` only approximates that — it assumes
    `__enter__` returns `self` — and every dotted constructor in this repository
    is a case where it does not: `mock.patch`, `pytest.raises`, `path.open`. Left
    in, they replaced an honest unresolved edge at confidence 0.8 with a wrong
    target at 1.0.

    A bare name is the case the feature exists for, and the one it keeps.
    """
    code = """
import src.other as other

def main():
    with other.Engine() as eng:
        eng.execute()
    plain = other.Engine()
    plain.execute()
"""
    nodes, _edges = PythonExtractor().parse(code, "src/mod.py")
    main_node = next(n for n in nodes if n.id == "src.mod.main")
    local_types = main_node.metadata.get("local_types", {})

    assert "eng" not in local_types
    assert local_types.get("plain") == "src.other.Engine"


def test_a_with_binding_on_an_unseen_type_stays_unresolved() -> None:
    """`with mock.patch(...) as m` must not fabricate a confident wrong target (#445 review).

    `patch.__enter__` returns a `MagicMock`, not the patcher, so binding `m` to
    `patch` names the wrong type. The assignment path may fall back to an
    EXTERNAL virtual node because `x = C()` really does make `x` a `C`; the
    `with` path is an approximation, so where the type cannot be checked against
    a real node it keeps the honest unresolved form instead.

    Measured: this edge was `mocked.assert_called_once` at confidence 0.8 before
    the feature, and `unittest.mock.patch.assert_called_once` at **1.0** with the
    first version of it — a definitively wrong target, asserted harder.
    """
    code = """
from unittest import mock

def test_it():
    with mock.patch("m.f") as mocked:
        mocked.assert_called_once()
"""
    nodes, edges = PythonExtractor().parse(code, "tests/test_it.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    edge = next(e for e in result if "assert_called_once" in e.target)
    assert edge.target == "mocked.assert_called_once"
    assert edge.confidence < 1.0


def test_a_with_binding_on_a_visible_class_still_resolves() -> None:
    """The internal case — the one the feature is for — is unaffected by that guard."""
    code = """
class Store:
    def query(self):
        pass

def main():
    with Store() as s:
        s.query()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    edge = next(e for e in result if e.target.endswith("Store.query"))
    assert edge.target == "src.mod.Store.query"
    assert edge.confidence == 1.0


def test_a_nested_functions_with_binding_does_not_leak_outward() -> None:
    """An inner `with` must not overwrite the enclosing function's type (#445 review).

    Scanning the whole `with_statement` reached into its body, so a binding
    inside a nested `def` was recorded against the *outer* function — and since
    the walk reaches it after the parameter list, it overwrote a correct type.
    The result was a confidently **wrong** edge, not a missing one.

    cgis's own `src/` has no nested `def` inside a `with`, so the self-parsing
    gate cannot see this; it only appears on target repositories.
    """
    code = """
class A:
    def foo(self):
        pass

class B:
    def go(self):
        pass

class C:
    def foo(self):
        pass

def outer(x: A):
    with B() as helper:
        def inner():
            with C() as x:
                pass
        helper.go()
    x.foo()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    outer = next(n for n in nodes if n.id == "src.mod.outer")
    assert outer.metadata.get("local_types", {}).get("x") == "src.mod.A"

    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "src.mod.outer"}
    assert "src.mod.A.foo" in targets
    assert "src.mod.C.foo" not in targets


def test_an_async_with_binding_is_recorded() -> None:
    """`async with` carries an extra child before the clause; the scan must still find it."""
    code = """
class Session:
    def fetch(self):
        pass

async def main():
    async with Session() as sess:
        sess.fetch()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(e.source == "src.mod.main" and e.target == "src.mod.Session.fetch" for e in result)


def test_the_last_binding_of_a_repeated_name_wins() -> None:
    """`with A() as x, B() as x` binds x to B, as Python does (#445 review).

    The scan used a stack and popped, so it walked the clause right-to-left and
    let the *first* binding overwrite the last — the opposite of the runtime.
    """
    code = """
class A:
    def who(self):
        pass

class B:
    def who(self):
        pass

def main():
    with A() as x, B() as x:
        x.who()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    main_node = next(n for n in nodes if n.id == "src.mod.main")
    assert main_node.metadata.get("local_types", {}).get("x") == "src.mod.B"

    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {e.target for e in result if e.source == "src.mod.main"}
    assert "src.mod.B.who" in targets
    assert "src.mod.A.who" not in targets


def test_local_type_resolution_reaches_an_inherited_method() -> None:
    """`s = Sub(); s.close()` lands on Base.close, as `self.close()` would (#643 A1)."""
    code = """
class Base:
    def close(self):
        pass

class Sub(Base):
    pass

def main():
    s = Sub()
    s.close()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(e.source == "src.mod.main" and e.target == "src.mod.Base.close" for e in result)


def test_local_type_resolution_follows_a_declared_attribute() -> None:
    """`e.store.get()` on `e: Engine` uses Engine's declared `self.store` type (#643 A2)."""
    code = """
class Store:
    def get(self):
        pass

class Engine:
    def __init__(self, store: Store):
        self.store = store

def run(e: Engine):
    e.store.get()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(e.source == "src.mod.run" and e.target == "src.mod.Store.get" for e in result)


def test_local_type_resolution_maps_the_type_through_the_layout() -> None:
    """`Sub` imported as `pkg.base.Sub` is node `src.pkg.base.Sub`: the walk starts there."""
    base = """
class Base:
    def close(self):
        pass

class Sub(Base):
    pass
"""
    use = """
from pkg.base import Sub

def main():
    s = Sub()
    s.close()
"""
    nodes, edges = [], []
    for code, path in ((base, "src/pkg/base.py"), (use, "src/pkg/use.py")):
        n, e = PythonExtractor().parse(code, path)
        nodes += n
        edges += e
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(
        e.source == "src.pkg.use.main" and e.target == "src.pkg.base.Base.close" for e in result
    )


def test_a_same_file_class_method_call_resolves() -> None:
    """`Util.apply(work)` resolves to the same file's class method (#703)."""
    code = """
class Util:
    @staticmethod
    def apply(fn):
        return fn()

def work():
    pass

def go():
    Util.apply(work)
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    calls = {(e.source, e.target) for e in result if e.type is EdgeType.CALLS}
    assert ("src.mod.go", "src.mod.Util.apply") in calls
    assert ("src.mod.go", "src.mod.work") in calls


def test_a_same_file_class_method_call_walks_the_bases() -> None:
    """`Child.ping()` resolves to the method its base defines (#703, #632 gap 2)."""
    code = """
class Base:
    def ping(self):
        pass

class Child(Base):
    def own(self):
        pass

def go():
    Child.ping()
    Child.own()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    calls = {(e.source, e.target) for e in result if e.type is EdgeType.CALLS}
    assert ("src.mod.go", "src.mod.Base.ping") in calls
    assert ("src.mod.go", "src.mod.Child.own") in calls


def test_an_imported_subclass_method_call_walks_the_bases() -> None:
    """`from pkg.base import Child; Child.ping()` lands on Base.ping (#632 gap 2)."""
    base = """
class Base:
    def ping(self):
        pass

class Child(Base):
    pass
"""
    use = """
from pkg.base import Child

def go():
    Child.ping()
"""
    resolved = _resolve_two("pkg/base.py", base, "pkg/use.py", use)
    calls = {(e.source, e.target) for e in resolved if e.type is EdgeType.CALLS}
    assert ("pkg.use.go", "pkg.base.Base.ping") in calls


def test_a_field_chain_on_a_library_type_keeps_its_library_target() -> None:
    """No declared attribute to follow on a library type: the call still names it."""
    code = """
import httpx

def main():
    c = httpx.Client()
    c.a.b.get()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    assert any(e.source == "src.mod.main" and e.target == "httpx.Client.a.b.get" for e in result)


def test_a_diamond_resolves_along_python_s_mro() -> None:
    """`D(B, C)` with B, C on A and `m` on A and C: Python runs C.m, not A.m (#658)."""
    code = """
class A:
    def m(self):
        pass

class B(A):
    pass

class C(A):
    def m(self):
        pass

class D(B, C):
    def own(self):
        self.m()

def main():
    d = D()
    d.m()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    targets = {(e.source, e.target) for e in result if e.type is EdgeType.CALLS}
    assert ("src.mod.main", "src.mod.C.m") in targets
    assert ("src.mod.D.own", "src.mod.C.m") in targets


def test_a_hierarchy_c3_rejects_falls_back_to_depth_first() -> None:
    """`C(A, B)` with `B(A)` has no MRO (Python raises); the depth-first order answers."""
    code = """
class Z:
    def m(self):
        pass

class A(Z):
    pass

class B(A):
    def m(self):
        pass

class C(A, B):
    pass

def main():
    c = C()
    c.m()
"""
    nodes, edges = PythonExtractor().parse(code, "src/mod.py")
    result, _ = ResolverEngine(nodes, edges).resolve()
    # Depth-first: C, A, Z (has m). A forced merge would read C, A, B and pick B.m.
    assert ("src.mod.main", "src.mod.Z.m") in {(e.source, e.target) for e in result}


def test_c3_of_a_cycle_is_none() -> None:
    assert _c3("A", {"A": ["B"], "B": ["A"]}) is None
    assert _c3("A", {"A": ["A"]}) is None
    assert _c3("D", {"D": ["B", "C"], "B": ["A"], "C": ["A"]}) == ["D", "B", "C", "A"]


@pytest.mark.parametrize(("language", "start"), [("python", 0.5), ("typescript", 0.1), ("go", 0.1)])
def test_a_resolved_call_scores_one_in_every_language(language: str, start: float) -> None:
    # #674: confidence is a property of how a call resolved, not of the extractor's
    # starting value; TS and Go resolved calls scored 0.6, below an unresolved 0.8.
    nodes = [
        Node(
            id=f"m.{n}",
            type=NodeType.FUNCTION,
            name=n,
            file_path="m.x",
            start_line=1,
            end_line=2,
            language=language,
        )
        for n in ("caller", "callee")
    ]
    edges = [
        Edge(
            id="m.x:raw_call:callee@1:0",
            source="m.caller",
            target="raw_call:callee",
            type=EdgeType.CALLS,
            confidence=start,
        ),
        Edge(
            id="m.x:raw_call:nowhere@2:0",
            source="m.caller",
            target="raw_call:nowhere",
            type=EdgeType.CALLS,
            confidence=start,
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    by_target = {e.target: e.confidence for e in resolved if e.type == EdgeType.CALLS}
    assert by_target["m.callee"] == pytest.approx(1.0)
    assert by_target["nowhere"] < by_target["m.callee"]


@pytest.mark.parametrize("caller_language", ["typescript", "go"])
def test_a_bare_name_never_resolves_into_another_language(caller_language: str) -> None:
    # #675: the global bare-name fallback crossed languages in a mixed repository.
    nodes = [
        Node(
            id="py.tools.make_widget",
            type=NodeType.FUNCTION,
            name="make_widget",
            file_path="py/tools.py",
            start_line=1,
            end_line=2,
            language="python",
        ),
        Node(
            id="web.main",
            type=NodeType.FUNCTION,
            name="main",
            file_path="web/main.x",
            start_line=1,
            end_line=2,
            language=caller_language,
        ),
    ]
    edges = [
        Edge(
            id="web/main.x:raw_call:make_widget@1:0",
            source="web.main",
            target="raw_call:make_widget",
            type=EdgeType.CALLS,
            confidence=0.1,
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    call = next(e for e in resolved if e.type == EdgeType.CALLS)
    assert call.target != "py.tools.make_widget"


def test_a_bare_name_still_resolves_within_its_language() -> None:
    nodes = [
        Node(
            id="web.tools.makeWidget",
            type=NodeType.FUNCTION,
            name="makeWidget",
            file_path="web/tools.ts",
            start_line=1,
            end_line=2,
            language="typescript",
        ),
        Node(
            id="web.main",
            type=NodeType.FUNCTION,
            name="main",
            file_path="web/main.ts",
            start_line=1,
            end_line=2,
            language="typescript",
        ),
    ]
    edges = [
        Edge(
            id="web/main.ts:raw_call:makeWidget@1:0",
            source="web.main",
            target="raw_call:makeWidget",
            type=EdgeType.CALLS,
            confidence=0.1,
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    assert next(e for e in resolved if e.type == EdgeType.CALLS).target == "web.tools.makeWidget"


def test_a_class_reference_never_resolves_into_another_language() -> None:
    # #675 review: an embedded `Widget` in Go bound to a uniquely named Python class.
    nodes = [
        Node(
            id="py.tools.Widget",
            type=NodeType.CLASS,
            name="Widget",
            file_path="py/tools.py",
            start_line=1,
            end_line=2,
            language="python",
        ),
        Node(
            id="pkg.Frame",
            type=NodeType.CLASS,
            name="Frame",
            file_path="pkg/frame.x",
            start_line=1,
            end_line=2,
            language="go",
        ),
    ]
    edges = [
        Edge(
            id="pkg/frame.x:extends:Widget",
            source="pkg.Frame",
            target="raw_class:Widget",
            type=EdgeType.EXTENDS,
            confidence=1.0,
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    assert all(e.target != "py.tools.Widget" for e in resolved)


@pytest.mark.parametrize("language", ["typescript", "go"])
def test_a_virtual_node_takes_the_language_of_its_caller(language: str) -> None:
    # #672: every virtual boundary node was stored as `python`, the Node default.
    nodes = [
        Node(
            id="m.caller",
            type=NodeType.FUNCTION,
            name="caller",
            file_path="m.x",
            start_line=1,
            end_line=2,
            language=language,
        ),
    ]
    edges = [
        Edge(
            id="m.x:raw_call:nowhere_at_all@1:0",
            source="m.caller",
            target="raw_call:nowhere_at_all",
            type=EdgeType.CALLS,
            confidence=0.1,
        ),
    ]
    _, virtual = ResolverEngine(nodes, edges).resolve()
    assert {v.id: v.language for v in virtual} == {"nowhere_at_all": language}


@pytest.mark.parametrize("order", [("python", "go"), ("go", "python")])
def test_a_virtual_node_shared_by_two_languages_is_named_the_same_way_in_any_order(
    order: tuple[str, str],
) -> None:
    # One id reached from two languages needs one answer, not the first one walked.
    nodes = [
        Node(
            id=f"{lang}.caller",
            type=NodeType.FUNCTION,
            name="caller",
            file_path=f"{lang}.x",
            start_line=1,
            end_line=2,
            language=lang,
        )
        for lang in order
    ]
    edges = [
        Edge(
            id=f"{lang}.x:raw_call:shared_name@1:0",
            source=f"{lang}.caller",
            target="raw_call:shared_name",
            type=EdgeType.CALLS,
            confidence=0.1,
        )
        for lang in order
    ]
    _, virtual = ResolverEngine(nodes, edges).resolve()
    assert {v.id: v.language for v in virtual} == {"shared_name": "go"}


@pytest.mark.parametrize("order", [("python", "typescript"), ("typescript", "python")])
def test_a_known_reading_of_a_shared_virtual_node_beats_an_unknown_one_in_any_order(
    order: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # #678 review: knownness must outrank the language order, even when the only known
    # reading comes from the language that sorts last.
    def classify(_self: object, _fqn: str, source_file: str | None = None) -> NodeNamespace:
        return (
            NodeNamespace.EXTERNAL if (source_file or "").endswith(".ts") else NodeNamespace.UNKNOWN
        )

    monkeypatch.setattr(SymbolIndex, "classify_fqn", classify)
    ext = {"python": "py", "typescript": "ts"}
    nodes = [
        Node(
            id=f"{lang}.caller",
            type=NodeType.FUNCTION,
            name="caller",
            file_path=f"{lang}.{ext[lang]}",
            start_line=1,
            end_line=2,
            language=lang,
        )
        for lang in order
    ]
    edges = [
        Edge(
            id=f"{lang}.{ext[lang]}:raw_call:lib.thing@1:0",
            source=f"{lang}.caller",
            target="raw_call:lib.thing",
            type=EdgeType.CALLS,
            confidence=0.5,
        )
        for lang in order
    ]
    _, virtual = ResolverEngine(nodes, edges).resolve()
    assert {v.id: (v.namespace, v.language) for v in virtual} == {
        "lib.thing": (NodeNamespace.EXTERNAL, "typescript")
    }


def test_a_function_value_that_resolves_to_a_type_is_no_call() -> None:
    # #668: a CV-2 candidate is kept only when it names a function or method.
    nodes = [
        Node(
            id="p.Widget",
            type=NodeType.CLASS,
            name="Widget",
            file_path="p/p.go",
            start_line=1,
            end_line=2,
            language="go",
        ),
        Node(
            id="p.run",
            type=NodeType.FUNCTION,
            name="run",
            file_path="p/p.go",
            start_line=3,
            end_line=4,
            language="go",
        ),
    ]
    edges = [
        Edge(
            id="p.run->value-local:Widget@3:1",
            source="p.run",
            target="raw_call:Widget",
            type=EdgeType.CALLS,
            confidence=0.1,
            context="value-local:",
            file_path="p/p.go",
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    assert [e for e in resolved if e.type is EdgeType.CALLS] == []


@pytest.mark.parametrize("context", ["value-arg:1x:work@1:0", "value-arg:", "value-arg:0"])
def test_a_malformed_value_candidate_is_dropped_not_raised(context: str) -> None:
    # Gemini on #686: a candidate's context is the extractor's; a bad one costs the
    # edge, never the ingest. The first case reaches the position parse; the other two
    # stop earlier (no call site resolves) and only check that nothing raises.
    nodes = [
        Node(
            id="p.run",
            type=NodeType.FUNCTION,
            name="run",
            file_path="p/p.go",
            start_line=1,
            end_line=2,
            language="go",
        ),
        Node(
            id="p.work",
            type=NodeType.FUNCTION,
            name="work",
            file_path="p/p.go",
            start_line=3,
            end_line=4,
            language="go",
        ),
    ]
    edges = [
        # The call at the site resolves (to p.work), so the position is what is parsed.
        Edge(
            id="p.run->raw_call:work@1:5",
            source="p.run",
            target="raw_call:work",
            type=EdgeType.CALLS,
            confidence=0.1,
            context=context,
            file_path="p/p.go",
        ),
    ]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    assert [e for e in resolved if e.type is EdgeType.CALLS] == []


def _py_function(fqn: str, line: int) -> Node:
    return Node(
        id=fqn,
        type=NodeType.FUNCTION,
        name=fqn.rsplit(".", 1)[-1],
        file_path="m.py",
        start_line=line,
        end_line=line,
        language="python",
    )


def _py_value_edge(context: str) -> Edge:
    return Edge(
        id=f"m.py:value_{context}",
        source="m.caller",
        target="raw_call:work",
        type=EdgeType.CALLS,
        confidence=0.1,
        context=context,
        file_path="m.py",
    )


def _value_calls(
    monkeypatch: pytest.MonkeyPatch,
    invokers: dict[str, frozenset[int | str]],
    nodes: list[Node],
    contexts: list[str],
) -> list[Edge]:
    """The CALLS edges value candidates in m.py resolve to under the given invokers."""
    rules = ResolutionRules(invokers=invokers)
    monkeypatch.setattr("cgis.resolver.engine.rules_for", lambda _path: rules)
    edges = [_py_value_edge(c) for c in contexts]
    resolved, _ = ResolverEngine(nodes, edges).resolve()
    return [e for e in resolved if e.type is EdgeType.CALLS]


def test_a_keyword_slot_matches_an_invoker_listed_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #632: Python hands a value over by keyword, `Thread(target=f)`.
    nodes = [_py_function(f, i) for i, f in enumerate(("m.caller", "m.work", "m.run"), 1)]
    calls = _value_calls(
        monkeypatch, {"m.run": frozenset({"target"})}, nodes, ["value-arg:target:run@1:0"]
    )
    assert [(e.source, e.target, e.confidence, e.context) for e in calls] == [
        ("m.caller", "m.work", 1.0, "via m.run")
    ]


def test_an_unresolved_builtin_is_looked_up_by_its_raw_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `map` resolves to no node, so the profile is keyed by the builtin's name.
    nodes = [_py_function(f, i) for i, f in enumerate(("m.caller", "m.work"), 1)]
    calls = _value_calls(monkeypatch, {"map": frozenset({0})}, nodes, ["value-arg:0:map@1:0"])
    assert [(e.source, e.target, e.context) for e in calls] == [("m.caller", "m.work", "via map")]


def test_a_shadowed_builtin_is_not_the_builtin_invoker(monkeypatch: pytest.MonkeyPatch) -> None:
    # A project `map` is the call's target; it is no invoker unless it calls the value.
    nodes = [_py_function(f, i) for i, f in enumerate(("m.caller", "m.work", "m.map"), 1)]
    calls = _value_calls(monkeypatch, {"map": frozenset({0})}, nodes, ["value-arg:0:map@1:0"])
    assert calls == []


def test_a_dotted_unresolved_invoker_is_not_looked_up(monkeypatch: pytest.MonkeyPatch) -> None:
    # `xs.sort` on an untyped receiver names no builtin: no raw-name lookup.
    nodes = [_py_function(f, i) for i, f in enumerate(("m.caller", "m.work"), 1)]
    calls = _value_calls(
        monkeypatch, {"xs.sort": frozenset({"key"})}, nodes, ["value-arg:key:xs.sort@1:0"]
    )
    assert calls == []


def _own_invoker(invokes: list[int | str]) -> Node:
    return _py_function("m.run", 3).model_copy(update={"metadata": {"invokes": invokes}})


def test_an_own_invoker_is_read_from_its_node(monkeypatch: pytest.MonkeyPatch) -> None:
    # CV-4 (#632): `run` calls its parameter `fn`, second by position.
    nodes = [_py_function("m.caller", 1), _py_function("m.work", 2), _own_invoker([1, "fn"])]
    calls = _value_calls(monkeypatch, {}, nodes, ["value-arg:1:run@1:0", "value-arg:fn:run@2:0"])
    assert [(e.source, e.target, e.context) for e in calls] == [
        ("m.caller", "m.work", "via m.run"),
        ("m.caller", "m.work", "via m.run"),
    ]


def test_a_slot_the_own_invoker_does_not_call_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [_py_function("m.caller", 1), _py_function("m.work", 2), _own_invoker([1, "fn"])]
    assert _value_calls(monkeypatch, {}, nodes, ["value-arg:0:run@1:0"]) == []


def test_an_own_invoker_needs_a_callable_node(monkeypatch: pytest.MonkeyPatch) -> None:
    # `invokes` on anything but a function or method is not read.
    variable = _own_invoker([0]).model_copy(update={"type": NodeType.VARIABLE})
    nodes = [_py_function("m.caller", 1), _py_function("m.work", 2), variable]
    assert _value_calls(monkeypatch, {}, nodes, ["value-arg:0:run@1:0"]) == []


def test_an_invoker_read_back_from_the_store_still_invokes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An incremental run reads unchanged files' nodes from the store (JSON metadata).
    with SQLiteStore(str(tmp_path / "g.db")) as store:
        store.upsert_nodes([_own_invoker([1, "fn"])])
        stored = store.get_node("m.run")
    assert stored is not None
    nodes = [_py_function("m.caller", 1), _py_function("m.work", 2), stored]
    calls = _value_calls(monkeypatch, {}, nodes, ["value-arg:fn:run@1:0"])
    assert [(e.source, e.target) for e in calls] == [("m.caller", "m.work")]


def test_an_invokes_of_none_reads_as_no_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gemini on #701: a node whose metadata holds `invokes: None` is no invoker, not a crash.
    nodes = [_py_function("m.caller", 1), _py_function("m.work", 2), _own_invoker([])]
    nodes[2] = nodes[2].model_copy(update={"metadata": {"invokes": None}})
    assert _value_calls(monkeypatch, {}, nodes, ["value-arg:0:run@1:0"]) == []
