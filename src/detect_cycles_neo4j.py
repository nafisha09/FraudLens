"""Detect exact-length directed cycles in Neo4j and check prepared ground truth."""

import csv
from pathlib import Path

if __package__:
    from .detect_chains_neo4j import execute_queries
    from .detect_chains_postgresql import ChainDetectionError, chain_argument_parser, run_path_detection
    from .import_neo4j import load_connection_settings
    from .validate_dataset import DEFAULT_SIZE, PROJECT_ROOT
else:
    from detect_chains_neo4j import execute_queries
    from detect_chains_postgresql import ChainDetectionError, chain_argument_parser, run_path_detection
    from import_neo4j import load_connection_settings
    from validate_dataset import DEFAULT_SIZE, PROJECT_ROOT


def _execute_cycles(project_root, groups):
    query = (project_root / "database/neo4j/queries/detect_cycles.cypher").read_text(encoding="utf-8")
    return execute_queries(load_connection_settings(project_root / ".env"), query, groups)


def detect_cycles(size=DEFAULT_SIZE, hops=None, condition=None, all_groups=False,
                  project_root=PROJECT_ROOT) -> tuple[Path, bool]:
    return run_path_detection(size, hops, condition, all_groups, project_root, pattern="cycle", engine="Neo4j",
                              execute=_execute_cycles, timed_operations="run and full result materialization")


def main():
    parser = chain_argument_parser(__doc__)
    args = parser.parse_args()
    try:
        report, passed = detect_cycles(args.size, args.hops, args.condition, args.all_groups, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, csv.Error, ChainDetectionError) as error:
        parser.exit(1, f"Neo4j cycle detection failed: {error}\n")
    if not passed:
        parser.exit(1, f"Neo4j cycle detection found discrepancies. See {report}.\n")
    print(f"Neo4j cycle detection matched ground truth. Report saved to {report}.")


if __name__ == "__main__":
    main()
