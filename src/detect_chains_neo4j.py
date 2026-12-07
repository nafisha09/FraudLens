"""Detect exact-length transaction chains in Neo4j and check prepared ground truth."""

import csv
from pathlib import Path
from time import perf_counter

from neo4j import READ_ACCESS, GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

if __package__:
    from .detect_chains_postgresql import ChainDetectionError, chain_argument_parser, run_chain_detection
    from .generate_patterns import HOPS
    from .import_neo4j import load_connection_settings
    from .validate_dataset import DEFAULT_SIZE, PROJECT_ROOT
else:
    from detect_chains_postgresql import ChainDetectionError, chain_argument_parser, run_chain_detection
    from generate_patterns import HOPS
    from import_neo4j import load_connection_settings
    from validate_dataset import DEFAULT_SIZE, PROJECT_ROOT


def render_query(template: str, hops: int) -> str:
    """The Cypher quantifier needs a literal. Only insert an allowed integer."""
    if type(hops) is not int or hops not in HOPS:
        raise ValueError("Exact hop length must be 2, 3, 4, or 5.")
    marker = "{{HOPS}}"
    if template.count(marker) != 1:
        raise ValueError("Chain query template must contain exactly one hop marker.")
    return template.replace(marker, f"{{{hops}}}")


def execute_queries(settings, query_template, groups):
    """Fetch every requested result in a Neo4j read-access transaction."""
    queries = {hops: render_query(query_template, hops) for hops in {hops for hops, _ in groups}}
    return execute_read_queries(settings, (
        ((hops, condition), queries[hops], {"condition": condition}, f"{hops} hops and {condition}")
        for hops, condition in groups
    ))


def execute_read_queries(settings, requests):
    results = {}
    phase = "connection or target verification"
    try:
        with GraphDatabase.driver(settings["uri"], auth=(settings["user"], settings["password"])) as driver:
            with driver.session(database=settings["database"], default_access_mode=READ_ACCESS) as session:
                with session.begin_transaction() as transaction:
                    database = transaction.run("CALL db.info() YIELD name RETURN name").single(strict=True)["name"]
                    if database != settings["database"]:
                        raise ChainDetectionError("Connected Neo4j database differs from the configuration.")
                    version = transaction.run("""
                        CALL dbms.components() YIELD name, versions
                        WHERE name <> 'Cypher'
                        RETURN versions[0] AS version
                    """).single(strict=True)["version"]
                    for group, query, parameters, description in requests:
                        phase = f"query for {description}"
                        started = perf_counter()
                        rows = transaction.run(query, **parameters).data()
                        results[group] = (rows, perf_counter() - started)
                    phase = "read transaction completion"
    except (DriverError, Neo4jError):
        raise ChainDetectionError(f"Neo4j failed during {phase}.") from None
    return {"database_name": database, "database_version": version}, results


def _execute_neo4j(project_root, groups):
    query = (project_root / "database/neo4j/queries/detect_chains.cypher").read_text(encoding="utf-8")
    return execute_queries(load_connection_settings(project_root / ".env"), query, groups)


def detect_chains(size=DEFAULT_SIZE, hops=None, condition=None, all_groups=False,
                  project_root=PROJECT_ROOT) -> tuple[Path, bool]:
    return run_chain_detection(size, hops, condition, all_groups, project_root, engine="Neo4j",
                               execute=_execute_neo4j, timed_operations="run and full result materialization")


def main() -> None:
    parser = chain_argument_parser(__doc__)
    args = parser.parse_args()
    try:
        summary, passed = detect_chains(args.size, args.hops, args.condition, args.all_groups, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, csv.Error, ChainDetectionError) as error:
        parser.exit(1, f"Neo4j chain detection failed: {error}\n")
    if not passed:
        parser.exit(1, f"Neo4j chain detection found discrepancies. See {summary}.\n")
    print(f"Neo4j chain detection matched ground truth. Report saved to {summary}.")


if __name__ == "__main__":
    main()
