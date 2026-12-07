"""Collect representative read-only PostgreSQL and Neo4j execution plans."""

import argparse
import json
from datetime import datetime, timezone
from uuid import uuid4

if __package__:
    from .benchmark_connections import neo4j_reader, postgres_reader
    from .run_benchmarks import SIZES, benchmark_preflight, read_query, verify_rows
    from .validate_dataset import PROJECT_ROOT
else:
    from benchmark_connections import neo4j_reader, postgres_reader
    from run_benchmarks import SIZES, benchmark_preflight, read_query, verify_rows
    from validate_dataset import PROJECT_ROOT


REPRESENTATIVE = (("chain", 3, "structural"), ("cycle", 3, "non_decreasing"), ("fanout", 5, ""))


def profile_query(query):
    # Cypher language selection precedes PROFILE in the statement preamble.
    if query.startswith("CYPHER 25\n"):
        return "CYPHER 25\nPROFILE\n" + query.removeprefix("CYPHER 25\n")
    return "PROFILE\n" + query


def walk_operators(plan, children):
    yield plan
    for child in plan.get(children, []):
        yield from walk_operators(child, children)


def collect_plans(size, root=PROJECT_ROOT):
    dataset, identities, expected = benchmark_preflight(root, size)
    plans = {"postgresql": {}, "neo4j": {}}
    with postgres_reader(root) as (db, version, _, cursor):
        if (db, version) != (identities["postgresql"]["database_name"], identities["postgresql"]["database_version"]):
            raise ValueError("PostgreSQL identity changed after verification.")
        for group in REPRESENTATIVE:
            query, params = read_query(root, "postgresql", group)
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params, prepare=False)
            record = cursor.fetchone()["QUERY PLAN"]
            tree = record[0]["Plan"]
            operators = list(walk_operators(tree, "Plans"))
            plans["postgresql"][group[0]] = {
                "group": group, "plan": record,
                "operators": sorted({node["Node Type"] for node in operators}),
                "indexes": sorted({node["Index Name"] for node in operators if "Index Name" in node}),
            }
    with neo4j_reader(root) as (db, version, transaction):
        if (db, version) != (identities["neo4j"]["database_name"], identities["neo4j"]["database_version"]):
            raise ValueError("Neo4j identity changed after verification.")
        for group in REPRESENTATIVE:
            query, params = read_query(root, "neo4j", group)
            result = transaction.run(profile_query(query), **params)
            rows = result.data()
            profile = result.consume().profile
            if profile is None or not verify_rows(rows, group, expected):
                raise ValueError(f"Neo4j profile missing or results incorrect for {group}.")
            operators = list(walk_operators(profile, "children"))
            plans["neo4j"][group[0]] = {
                "group": group, "profile": profile,
                "operators": sorted({node["operatorType"] for node in operators}),
                "index_operators": sorted({node["operatorType"] for node in operators if "Index" in node["operatorType"]}),
            }
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = root / "results/query_plans" / dataset.path.stem / f"{now}-{uuid4().hex[:8]}"
    destination.mkdir(parents=True)
    report = {"dataset": dataset.path.name, "dataset_sha256": dataset.sha256, "databases": identities, "plans": plans,
              "note": "Instrumented execution plans. PostgreSQL buffers and Neo4j database hits are not equivalent."}
    output = destination / "plans.json"
    output.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=SIZES, default=10000)
    args = parser.parse_args()
    try:
        output = collect_plans(args.size)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"Query plan collection failed: {error}\n")
    print(f"Execution plans saved to {output}.")


if __name__ == "__main__":
    main()
