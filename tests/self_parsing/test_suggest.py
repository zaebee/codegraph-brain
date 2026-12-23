"""Self-parsing validation for suggest-packages: the tool must catch the smell
it was built for (cgis.query) and read an already-nested package as non-split (#242)."""

from cgis.core.models import Edge, Node
from cgis.query.analysis.suggest_service import suggest_packages
from cgis.storage.sqlite_store import SQLiteStore


def test_cgis_query_divergence_dropped_after_restructure(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """Slice 2 split query/ into subpackages — cgis.query is no longer flat, so its
    divergence falls from the flat 1.0 toward alignment (measured ~0.31). Residual
    remains because the chosen by-responsibility layout (drift/analysis/context/
    render) is deliberately COARSER than the tool's by-connectivity communities
    (RFC §4: the algorithm suggests, the human groups). The tool therefore still
    nominally reports 'split'/'under_split' — it always pursues maximal community
    granularity — but the divergence drop is the measurable win the restructure
    bought."""
    store, _, _ = root_graph_data
    report = suggest_packages(
        store.db_path, prefix="cgis.query", with_calls=False, all_descendants=True
    )
    assert report.divergence < 0.5  # was 1.0 when flat; the restructure aligned the layout
    assert report.direction == "under_split"


def test_cgis_query_drift_subpkg_is_cohesive(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """The new query/drift/ subpackage is internally cohesive (low intra-package Q)
    → verdict 'leave': a sound boundary, not an arbitrary cut (#242 slice 2)."""
    store, _, _ = root_graph_data
    report = suggest_packages(store.db_path, prefix="cgis.query.drift", with_calls=False)
    assert report.verdict == "leave"
    assert report.modularity_q < 0.25


def test_cgis_guardian_nested_reads_below_flat(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """cgis.guardian has a real providers/ subpackage, so its divergence is
    BELOW the flat 1.0 — the nested layout carries some signal.

    HONESTY NOTE: guardian reads 'split' because its Q (~0.35) is at/above the
    split threshold — driven by modularity, NOT by low divergence (its D ~ 0.72
    is still high). So this case does NOT exercise the D=0.2 aligned boundary —
    that boundary is covered end-to-end by test_suggest_aligned_nested_is_aligned
    (a synthetic nested-and-aligned package), since cgis has no genuinely
    well-aligned nested package in-repo. We pin the real numbers.

    (Re-pinned in #255: adding a 4th provider, providers/ollama.py, tightened the
    providers/ cluster and pushed Q from ~0.33 over the 0.35 threshold —
    borderline → split. The nested-reads-below-flat claim, D < 1.0, is unchanged.)

    (Re-pinned again in #246: split_diff_by_file moved from chunker.py to the
    pure diff leaf diff_index.py, which the skeptic pass needs too. A shared leaf
    is imported from more clusters — chunker, github_poster, skeptic — so it adds
    cross-community edges and Q fell 0.3516 → 0.3320, back under the threshold:
    split → borderline. That is the honest cost of correct layering, and the
    metric that actually tracks the layout got BETTER: divergence 0.7224 → 0.6705.
    The load-bearing claim, D < 1.0, holds and strengthened.)

    (Re-pinned in feat/786-zai-provider: adding two more providers,
    providers/zai.py and providers/openai.py, tightened the providers/ cluster
    and raised Q from 0.3375 to 0.3539, over the 0.35 split threshold —
    borderline → split. Divergence moved 0.5629 → 0.5345, so the nested layout
    stayed at least as aligned; the load-bearing claim D < 1.0 is unchanged.)"""
    store, _, _ = root_graph_data
    report = suggest_packages(
        store.db_path, prefix="cgis.guardian", with_calls=False, all_descendants=True
    )
    assert report.verdict == "split"
    assert report.modularity_q >= 0.35  # at/over the split threshold → why it's 'split'
    assert report.divergence < 1.0  # nested → below the flat-package degenerate 1.0


def test_cgis_query_children_need_no_regrouping(
    root_graph_data: tuple[SQLiteStore, list[Node], list[Edge]],
) -> None:
    """At the level of its own children, cgis.query reads 'leave' (#446).

    Clustering every file, the tool says 'split' — but it says it about a package
    that is already five sub-packages and two modules, with each sub-package's
    `__init__` sitting beside its own files. Asked the question the verdict is
    about, whether those eight children should be regrouped, the answer is no:
    measured Q ~0.20, under the 0.25 'leave' threshold.
    """
    store, _, _ = root_graph_data
    report = suggest_packages(store.db_path, prefix="cgis.query", with_calls=False)
    assert report.level == "children"
    members = sorted(f for c in report.communities for f in c.files)
    # `targeted_tests` is the #786 guardian test-selection helper, added under
    # cgis.query so Guardian does not take a forbidden edge to storage.
    assert members == [
        "analysis",
        "context",
        "diffcheck",
        "drift",
        "engine",
        "fqn",
        "render",
        "targeted_tests",
    ]
    assert report.verdict == "leave"
