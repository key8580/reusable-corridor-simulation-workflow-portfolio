"""Index local run manifests and query the SQLite run registry."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from run_registry import (
    index_run_folder,
    list_runs,
    list_scenarios,
    open_registry,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("runs/runs.db"))
    parser.add_argument("--runs", type=Path, default=Path("runs"))
    parser.add_argument("--index", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--scenarios", action="store_true")
    args = parser.parse_args()

    if args.index:
        indexed = index_run_folder(args.database, args.runs)
        print(
            json.dumps(
                {
                    "indexed": len(indexed),
                    "runs": list_runs(args.database),
                },
                indent=2,
            )
        )
        return

    if args.summary:
        connection = open_registry(args.database)
        rows = connection.execute(
            "SELECT * FROM run_summary ORDER BY started_at DESC"
        ).fetchall()
        connection.close()
        print(json.dumps([dict(row) for row in rows], indent=2))
        return

    if args.scenarios:
        print(json.dumps(list_scenarios(args.database), indent=2))
        return

    print(json.dumps(list_runs(args.database), indent=2))


if __name__ == "__main__":
    main()
