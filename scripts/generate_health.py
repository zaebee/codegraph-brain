"""Generate docs/architecture/health_badge.json for the Shields.io endpoint badge.

Reads an existing graph DB (--db) or ingests src/cgis/ into a fresh temporary DB,
then computes health metrics and writes a Shields.io-compatible JSON badge file.

Health scoring:
  - resolved_ratio >= 0.85 and node_count > 0  → healthy  (green)
  - resolved_ratio >= 0.70                      → degraded (yellow)
  - otherwise                                   → unhealthy (red)
"""

import argparse
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

import cgis
from cgis.languages import extractors
from cgis.pipeline import IngestionPipeline
from cgis.storage.sqlite_store import SQLiteStore

_SRC = Path("src/cgis")
_OUTPUT = Path("docs/architecture/health_badge.json")


@dataclass
class _HealthResult:
    message: str
    color: str
    node_count: int
    edge_count: int
    resolved: int
    unresolved: int


def _compute_health(db_path: str) -> _HealthResult:
    """Read an existing DB and return health metrics."""
    with SQLiteStore(db_path) as store:
        node_count = store.get_node_count()
        stats = store.get_edge_stats()

    # Resolved means the edge reached an INTERNAL node. Targets at a virtual
    # boundary node (STDLIB, EXTERNAL, UNKNOWN) or a dangling/raw_call target
    # stay unresolved here; `get_edge_stats` splits those buckets and excludes
    # derived/key edges, so its total is the denominator (#681).
    edge_count = stats.total
    resolved = stats.resolved
    unresolved = edge_count - resolved
    resolved_ratio = resolved / edge_count if edge_count else 1.0

    if node_count > 0 and resolved_ratio >= 0.85:
        message, color = "healthy", "brightgreen"
    elif node_count > 0 and resolved_ratio >= 0.70:
        message, color = "degraded", "yellow"
    else:
        message, color = "unhealthy", "red"

    return _HealthResult(
        message=message,
        color=color,
        node_count=node_count,
        edge_count=edge_count,
        resolved=resolved,
        unresolved=unresolved,
    )


def generate_health(db: str | None = None) -> None:
    """Compute health badge from an existing DB or by ingesting src/cgis/ on the fly."""
    if not _SRC.exists():
        msg = f"Source directory not found: {_SRC}"
        raise FileNotFoundError(msg)

    _OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    if db:
        result = _compute_health(db)
    else:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            db_path = tmp.name
        try:
            pipeline = IngestionPipeline(extractors([]))
            with SQLiteStore(db_path) as store:
                pipeline.run(str(_SRC), store=store)
            result = _compute_health(db_path)
        finally:
            Path(db_path).unlink(missing_ok=True)

    badge: dict[str, str | int] = {
        "schemaVersion": 1,
        "label": "graph status",
        "message": result.message,
        "color": result.color,
        "namedLogo": "graphql",
        "cacheSeconds": 3600,
    }
    _OUTPUT.write_text(json.dumps(badge, indent=2), encoding="utf-8")

    print(
        f"✅ Health: {result.message} | "
        f"nodes={result.node_count} "
        f"edges={result.edge_count} "
        f"unresolved={result.unresolved}"
    )
    print(f"   Written to {_OUTPUT}")


if __name__ == "__main__":
    cgis.log_to_stderr()  # stdout carries the report (#619)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=None,
        help="Path to an existing graph DB. If omitted, src/cgis/ is ingested fresh.",
    )
    args = parser.parse_args()
    generate_health(db=args.db)
