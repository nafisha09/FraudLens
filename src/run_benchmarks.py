"""Run verified detection queries and preserve formal client-side measurements."""

import argparse
import csv
import hashlib
import json
import os
import platform
import statistics
from contextlib import ExitStack
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from time import perf_counter
from uuid import uuid4

if __package__:
    from .benchmark_connections import neo4j_reader, postgres_reader
    from .detect_chains_neo4j import render_query
    from .detect_chains_postgresql import evaluate_matches, normalize_match, read_expected_matches
    from .detect_fanout import PAYLOAD, normalize_match as normalize_fanout, read_matches
    from .generate_patterns import CONDITIONS, HOPS, THRESHOLDS
    from .validate_dataset import PROJECT_ROOT, resolve_dataset_paths, validate_dataset
    from .verify_database_equivalence import compare_loaded_dataset, verify_import_reports
    from .verify_detection_equivalence import build_detection_report, verify_database_precondition
else:
    from benchmark_connections import neo4j_reader, postgres_reader
    from detect_chains_neo4j import render_query
    from detect_chains_postgresql import evaluate_matches, normalize_match, read_expected_matches
    from detect_fanout import PAYLOAD, normalize_match as normalize_fanout, read_matches
    from generate_patterns import CONDITIONS, HOPS, THRESHOLDS
    from validate_dataset import PROJECT_ROOT, resolve_dataset_paths, validate_dataset
    from verify_database_equivalence import compare_loaded_dataset, verify_import_reports
    from verify_detection_equivalence import build_detection_report, verify_database_precondition


ENGINES = ("postgresql", "neo4j")
SIZES = (10000, 100000, 1000000)
RAW_COLUMNS = (
    "size", "transactions", "accounts", "dataset_sha256", "engine", "database_version",
    "pattern", "hops", "condition", "threshold", "repetition", "warmup",
    "duration_seconds", "result_count", "correctness",
)
GROUP_COLUMNS = ("size", "transactions", "accounts", "dataset_sha256", "pattern", "hops", "condition", "threshold")
SUMMARY_COLUMNS = (*GROUP_COLUMNS, "engine", "database_version", "samples", "mean_seconds", "median_seconds",
                   "min_seconds", "max_seconds", "stdev_seconds", "iqr_seconds")


def load_config(path, warmups=None, repetitions=None):
    config = json.loads(path.read_bytes())
    for key, allowed in (("engines", ENGINES), ("dataset_sizes", SIZES), ("hops", HOPS),
                         ("conditions", CONDITIONS), ("thresholds", THRESHOLDS)):
        values = config.get(key)
        if (not isinstance(values, list) or not values
                or any(type(value) is not type(allowed[0]) or value not in allowed for value in values)
                or len(set(values)) != len(values)
                or (key == "engines" and set(values) != set(ENGINES))):
            raise ValueError(f"Invalid benchmark configuration for {key}.")
    for key, override, minimum in (("warmups", warmups, 0), ("repetitions", repetitions, 1)):
        value = config.get(key) if override is None else override
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} must be an integer of at least {minimum}.")
        config[key] = value
    return config


def query_groups(config, smoke=False):
    if smoke:
        return [("chain", 2, "structural"), ("cycle", 2, "structural"), ("fanout", 3, "")]
    return [*product(("chain", "cycle"), config["hops"], config["conditions"]),
            *(("fanout", threshold, "") for threshold in config["thresholds"])]


def read_query(root, engine, group):
    pattern, size, condition = group
    extension = "sql" if engine == "postgresql" else "cypher"
    name = pattern if pattern == "fanout" else f"{pattern}s"
    query = (root / "database" / engine / "queries" / f"detect_{name}.{extension}").read_text(encoding="utf-8")
    if pattern == "fanout":
        return query, {"threshold": size}
    if engine == "neo4j":
        return render_query(query, size), {"condition": condition}
    return query, {"hops": size, "condition": condition}


def benchmark_preflight(root, size):
    path, preparation = resolve_dataset_paths(size, root)
    dataset = validate_dataset(path, preparation)
    results = root / "results"
    validation = results / "validation" / f"{path.stem}_validation.json"
    if json.loads(validation.read_bytes()) != dataset.summary:
        raise ValueError("Validation report differs from the current validated CSV.")
    verify_database_precondition(size, root, dataset=dataset)
    imports = verify_import_reports(results, dataset)
    latest_import = max((results / "import" / engine / f"{path.stem}_import.json").stat().st_mtime_ns
                        for engine in ENGINES)
    verification_dir = results / "verification"
    equivalence = verification_dir / f"{path.stem}_equivalence.json"
    detection = verification_dir / f"{path.stem}_detection_equivalence.json"
    inputs = [equivalence, detection]
    for engine in ENGINES:
        for folder in ("chains", "cycles", "fanout"):
            directory = results / "detection" / engine / path.stem / folder
            inputs.extend(directory / f"{folder}_all{suffix}" for suffix in (".csv", "_correctness.json"))
    if any(file.stat().st_mtime_ns < latest_import for file in inputs):
        raise ValueError("Equivalence or detection reports predate the latest database import.")
    if detection.stat().st_mtime_ns < max(file.stat().st_mtime_ns for file in inputs[2:]):
        raise ValueError("Detection equivalence report predates the all-group detection outputs.")
    verified_detection = json.loads(detection.read_bytes())
    if (verified_detection.get("status") != "passed"
            or verified_detection != build_detection_report(dataset, preparation, root)):
        raise ValueError("Detection report does not match the current all-group results.")
    identities, comparison = compare_loaded_dataset(dataset, imports, root)
    if comparison["status"] != "passed":
        raise ValueError("Fresh record-level verification found database discrepancies.")

    expected = {}
    hashes = json.loads(preparation.read_bytes())["output_sha256"]
    for pattern in ("chain", "cycle", "fanout"):
        truth = root / "data/processed/ground_truth" / path.stem / f"expected_{pattern}_matches.csv"
        expected[pattern] = (read_matches if pattern == "fanout" else read_expected_matches)(truth, hashes[truth.name])
    return dataset, identities, expected


def verify_rows(rows, group, expected):
    pattern, parameter, condition = group
    if pattern == "fanout":
        result = evaluate_matches(expected[pattern][parameter], [normalize_fanout(row) for row in rows],
                                  payload_columns=PAYLOAD)
    else:
        result = evaluate_matches(expected[pattern][parameter, condition], [normalize_match(row) for row in rows])
    return result["status"] == "passed"


def aggregate(rows):
    groups = {}
    for row in rows:
        if row["warmup"] or row["correctness"] != "passed":
            continue
        key = tuple(row[column] for column in (*GROUP_COLUMNS, "engine", "database_version"))
        groups.setdefault(key, []).append(row["duration_seconds"])
    output = []
    for key, durations in groups.items():
        quartiles = statistics.quantiles(durations, n=4, method="inclusive") if len(durations) > 1 else None
        output.append({
            **dict(zip((*GROUP_COLUMNS, "engine", "database_version"), key, strict=True)),
            "samples": len(durations), "mean_seconds": statistics.mean(durations),
            "median_seconds": statistics.median(durations), "min_seconds": min(durations), "max_seconds": max(durations),
            "stdev_seconds": statistics.stdev(durations) if len(durations) > 1 else 0.0,
            "iqr_seconds": quartiles[2] - quartiles[0] if quartiles else 0.0,
        })
    return output


def speedup_rows(summaries):
    groups = {}
    for row in summaries:
        key = tuple(row[column] for column in GROUP_COLUMNS)
        groups.setdefault(key, {})[row["engine"]] = row["median_seconds"]
    return [
        {**dict(zip(GROUP_COLUMNS, key, strict=True)), "postgresql_median_seconds": pair["postgresql"],
         "neo4j_median_seconds": pair["neo4j"],
         "postgresql_over_neo4j": pair["postgresql"] / pair["neo4j"] if pair["postgresql"] > 0 and pair["neo4j"] > 0 else None}
        for key, pair in groups.items() if pair.keys() == set(ENGINES)
    ]


def write_table(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def write_metadata(directory, metadata):
    staged = directory / "metadata.tmp"
    staged.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    staged.replace(directory / "metadata.json")


def run_benchmarks(size, config, root=PROJECT_ROOT, *, smoke=False):
    if size not in config["dataset_sizes"]:
        raise ValueError("Requested size is not enabled in the benchmark configuration.")
    if smoke and size != 10000:
        raise ValueError("Smoke mode is limited to the development dataset.")
    dataset, identities, expected = benchmark_preflight(root, size)
    groups = query_groups(config, smoke)
    jobs = {(engine, group): read_query(root, engine, group) for engine in config["engines"] for group in groups}
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = root / "results/benchmarks" / dataset.path.stem / f"{now}-{uuid4().hex[:8]}"
    directory.mkdir(parents=True)
    metadata = {
        "status": "running", "kind": "smoke" if smoke else "formal", "size": size,
        "dataset_sha256": dataset.sha256, "configuration": config, "query_groups": groups,
        "databases": identities, "system": {"platform": platform.platform(), "python": platform.python_version(),
                                          "processor": platform.processor(), "logical_cpus": os.cpu_count()},
        "query_sha256": {f"{engine}/{group}": hashlib.sha256(query.encode()).hexdigest()
                         for (engine, group), (query, _) in jobs.items()},
    }
    write_metadata(directory, metadata)
    measurements = []
    try:
        with ExitStack() as connections, (directory / "raw.csv").open("w", encoding="utf-8", newline="") as raw:
            pg_name, pg_version, _, cursor = connections.enter_context(postgres_reader(root))
            graph_name, graph_version, graph = connections.enter_context(neo4j_reader(root))
            actual = {"postgresql": (pg_name, pg_version), "neo4j": (graph_name, graph_version)}
            for engine, (name, version) in actual.items():
                if (name, version) != (identities[engine]["database_name"], identities[engine]["database_version"]):
                    raise ValueError(f"{engine} identity changed after verification.")
            writer = csv.DictWriter(raw, fieldnames=RAW_COLUMNS)
            writer.writeheader()
            for engine in config["engines"]:
                for group in groups:
                    query, params = jobs[engine, group]
                    pattern, parameter, condition = group
                    for warmup, count in ((True, config["warmups"]), (False, config["repetitions"])):
                        for repetition in range(1, count + 1):
                            started = perf_counter()
                            if engine == "postgresql":
                                cursor.execute(query, params, prepare=False)
                                rows = cursor.fetchall()
                            else:
                                rows = graph.run(query, **params).data()
                            elapsed = perf_counter() - started
                            record = {
                                "size": size, "transactions": dataset.summary["transaction_counts"]["total"],
                                "accounts": dataset.summary["account_counts"]["total"], "dataset_sha256": dataset.sha256,
                                "engine": engine, "database_version": actual[engine][1], "pattern": pattern,
                                "hops": "" if pattern == "fanout" else parameter, "condition": condition,
                                "threshold": parameter if pattern == "fanout" else "",
                                "repetition": repetition, "warmup": warmup, "duration_seconds": elapsed,
                                "result_count": len(rows), "correctness": "failed",
                            }
                            try:
                                if verify_rows(rows, group, expected):
                                    record["correctness"] = "passed"
                            finally:
                                writer.writerow(record)
                                raw.flush()
                                os.fsync(raw.fileno())
                            if record["correctness"] != "passed":
                                raise ValueError(f"{engine} {group} returned incorrect results.")
                            measurements.append(record)
        summaries = aggregate(measurements)
        write_table(directory / "summary.csv", SUMMARY_COLUMNS, summaries)
        write_table(directory / "speedup.csv", (*GROUP_COLUMNS, "postgresql_median_seconds",
                    "neo4j_median_seconds", "postgresql_over_neo4j"), speedup_rows(summaries))
        metadata["status"] = "complete"
    except (Exception, KeyboardInterrupt):
        metadata["status"] = "failed"
        raise
    finally:
        write_metadata(directory, metadata)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=SIZES, default=10000)
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "experiments/benchmark_config.json")
    parser.add_argument("--warmups", type=int)
    parser.add_argument("--repetitions", type=int)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    warmups = 0 if args.smoke and args.warmups is None else args.warmups
    repetitions = 1 if args.smoke and args.repetitions is None else args.repetitions
    try:
        output = run_benchmarks(args.size, load_config(args.config, warmups, repetitions), smoke=args.smoke)
    except (OSError, ValueError, RuntimeError, KeyError, csv.Error) as error:
        parser.exit(1, f"Benchmark failed: {error}\n")
    print(f"Benchmark measurements saved to {output}.")


if __name__ == "__main__":
    main()
