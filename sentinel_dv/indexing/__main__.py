"""CLI for indexing verification artifacts into the DuckDB store."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sentinel_dv.config import resolve_config, set_config
from sentinel_dv.indexing.indexer import ArtifactIndexer


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Index verification artifacts for Sentinel DV")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    parser.add_argument(
        "--index-all",
        action="store_true",
        help="Scan artifact roots and rebuild the index",
    )
    args = parser.parse_args(argv)

    try:
        config = resolve_config(args.config)
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    set_config(config)
    indexer = ArtifactIndexer(
        config.artifact_roots,
        Path(config.index.path),
        config=config,
    )

    if not args.index_all:
        print(
            "Nothing to do. Pass --index-all to scan and index artifacts. "
            "Example: sentinel-dv-index --config config.yaml --index-all",
            file=sys.stderr,
        )
        sys.exit(2)

    stats = indexer.index_all()
    print(
        f"Indexed runs={stats['runs']} tests={stats['tests']} "
        f"failures={stats['failures']} waveforms={stats.get('waveforms', 0)} "
        f"assertions={stats.get('assertions', 0)} "
        f"assertion_failures={stats.get('assertion_failures', 0)} "
        f"coverage={stats.get('coverage', 0)} "
        f"from {stats['artifacts']} artifacts"
    )
    for warning in stats.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)


if __name__ == "__main__":
    main()
