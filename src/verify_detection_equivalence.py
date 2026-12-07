"""Compare complete all-group detection results from both engines and ground truth."""

import argparse
import csv
import json
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .detect_chains_postgresql import evaluate_matches, read_expected_matches, select_groups
    from .detect_fanout import PAYLOAD, read_matches
    from .generate_patterns import THRESHOLDS
    from .sample_dataset import publish_outputs
    from .validate_dataset import DEFAULT_SIZE, PROJECT_ROOT, resolve_dataset_paths, validate_dataset
else:
    from detect_chains_postgresql import evaluate_matches, read_expected_matches, select_groups
    from detect_fanout import PAYLOAD, read_matches
    from generate_patterns import THRESHOLDS
    from sample_dataset import publish_outputs
    from validate_dataset import DEFAULT_SIZE, PROJECT_ROOT, resolve_dataset_paths, validate_dataset


ENGINES = {"postgresql": "PostgreSQL", "neo4j": "Neo4j"}
PATTERNS = {"chain": "chains", "cycle": "cycles", "fanout": "fanout"}
METRICS = (
    "status", "exact_match_set_equality", "expected_count", "detected_count",
    "true_positives", "false_positives", "false_negatives", "precision", "recall", "f1_score",
    "duplicate_keys", "duplicate_rows", "expected_duplicate_rows",
    "payload_mismatches", "payload_mismatch_counts",
)


def verify_database_precondition(size=DEFAULT_SIZE, project_root=PROJECT_ROOT, *, dataset=None):
    """Verify that the recorded database equivalence covers the current CSV."""
    path, preparation = resolve_dataset_paths(size, project_root)
    if dataset is None:
        dataset = validate_dataset(path, preparation)
    report_path = project_root / "results/verification" / f"{path.stem}_equivalence.json"
    report = json.loads(report_path.read_bytes())
    accounts = dataset.summary["account_counts"]["total"]
    transactions = dataset.summary["transaction_counts"]["total"]
    if (report.get("status") != "passed" or report.get("dataset_filename") != path.name
            or report.get("dataset_sha256") != dataset.sha256
            or report.get("expected_accounts") != accounts or report.get("expected_transactions") != transactions):
        raise ValueError("Database equivalence report does not match the validated dataset.")
    pairs = {"csv_vs_postgresql", "csv_vs_neo4j", "postgresql_vs_neo4j"}
    for key in ("account_comparisons", "transaction_comparisons"):
        comparisons = report[key]
        if comparisons.keys() != pairs or any(
            comparison.get("missing") != 0 or comparison.get("extra") != 0
            or (key == "transaction_comparisons" and comparison.get("mismatched_transactions") != 0)
            for comparison in comparisons.values()
        ):
            raise ValueError("Database equivalence report contains missing comparisons or discrepancies.")
    for source in ("csv", *ENGINES):
        totals = report["sources"][source]
        if (totals.get("unique_accounts") != accounts or totals.get("unique_transactions") != transactions
                or any(totals["issues"].values()) or any(totals["invalid_field_counts"].values())):
            raise ValueError("Database equivalence report contains invalid source counts or fields.")
    return dataset


def group_fields(pattern, group):
    if pattern == "fanout":
        return {"minimum_distinct_recipients": group}
    return {"hops": group[0], "condition": group[1]}


def read_correctness_report(path, dataset, engine, pattern, groups):
    report = json.loads(path.read_bytes())
    if (report.get("dataset_sha256") != dataset.sha256 or report.get("dataset_filename") != dataset.path.name
            or report.get("database", {}).get("engine") != ENGINES[engine] or report.get("mode") != "all"):
        raise ValueError(f"{engine} {pattern} correctness report has invalid dataset SHA-256 or run identity.")
    if report.get("status") not in ("passed", "failed") or not isinstance(report.get("groups"), list):
        raise ValueError(f"{engine} {pattern} correctness report has invalid status or groups.")
    indexed = {}
    for row in report["groups"]:
        group = row["minimum_distinct_recipients"] if pattern == "fanout" else (row["hops"], row["condition"])
        if group not in groups or group in indexed or any(metric not in row for metric in METRICS):
            raise ValueError(f"{engine} {pattern} correctness report has unexpected, duplicate, or incomplete groups.")
        indexed[group] = row
    if indexed.keys() != set(groups):
        raise ValueError(f"{engine} {pattern} correctness report does not contain all required groups.")
    return report["status"], indexed


def compare_pattern(results, truth, dataset, pattern, expected_sha256):
    groups = THRESHOLDS if pattern == "fanout" else select_groups(None, None, True)
    read_rows = read_matches if pattern == "fanout" else read_expected_matches
    options = {"payload_columns": PAYLOAD} if pattern == "fanout" else {}
    filename = f"{PATTERNS[pattern]}_all"
    rows = {"ground_truth": read_rows(truth, expected_sha256)}
    reported = {}
    statuses = {}
    for engine in ENGINES:
        directory = results / "detection" / engine / dataset.path.stem / PATTERNS[pattern]
        statuses[engine], reported[engine] = read_correctness_report(
            directory / f"{filename}_correctness.json", dataset, engine, pattern, groups,
        )
        rows[engine] = read_rows(directory / f"{filename}.csv")

    pairs = {}
    report_discrepancies = []
    for left, right in combinations(rows, 2):
        comparisons = []
        for group in groups:
            compared = evaluate_matches(rows[left][group], rows[right][group], **options)
            comparisons.append({**group_fields(pattern, group), **compared})
            if left == "ground_truth":
                differences = [key for key in METRICS if reported[right][group][key] != compared[key]]
                if differences:
                    report_discrepancies.append({"engine": right, **group_fields(pattern, group), "fields": differences})
        pairs[f"{left}_vs_{right}"] = comparisons

    passed = (not report_discrepancies and all(value == "passed" for value in statuses.values())
              and all(row["status"] == "passed" for comparisons in pairs.values() for row in comparisons))
    return {
        "status": "passed" if passed else "failed",
        "group_count": len(groups),
        "record_counts": {source: sum(map(len, matches.values())) for source, matches in rows.items()},
        "correctness_report_statuses": statuses,
        "correctness_report_discrepancies": report_discrepancies,
        "comparisons": pairs,
    }


def build_detection_report(dataset, preparation_path, project_root):
    path = dataset.path
    preparation = json.loads(preparation_path.read_bytes())
    results = project_root / "results"
    truth = project_root / "data/processed/ground_truth" / path.stem
    patterns = {}
    for pattern in PATTERNS:
        expected = truth / f"expected_{pattern}_matches.csv"
        patterns[pattern] = compare_pattern(
            results, expected, dataset, pattern, preparation["output_sha256"][expected.name],
        )
    passed = all(report["status"] == "passed" for report in patterns.values())
    return {
        "status": "passed" if passed else "failed",
        "dataset_filename": path.name,
        "dataset_sha256": dataset.sha256,
        "combined_group_count": sum(pattern["group_count"] for pattern in patterns.values()),
        "combined_record_counts": {
            source: sum(pattern["record_counts"][source] for pattern in patterns.values())
            for source in ("ground_truth", *ENGINES)
        },
        "patterns": patterns,
    }


def verify_detection_equivalence(size=DEFAULT_SIZE, project_root=PROJECT_ROOT):
    path, preparation_path = resolve_dataset_paths(size, project_root)
    dataset = validate_dataset(path, preparation_path)
    report = build_detection_report(dataset, preparation_path, project_root)
    results = project_root / "results"
    destination = results / "verification" / f"{path.stem}_detection_equivalence.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="detection-equivalence-", dir=destination.parent) as stage:
        staged = Path(stage) / destination.name
        staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        publish_outputs([(staged, destination)], overwrite=True)
    return destination, report["status"] == "passed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--preflight", action="store_true", help="check the recorded database equivalence only")
    args = parser.parse_args()
    try:
        if args.preflight:
            verify_database_precondition(args.size, PROJECT_ROOT)
            print("Verified the database equivalence report and dataset hash.")
            return
        report, passed = verify_detection_equivalence(args.size, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        parser.exit(1, f"Detection equivalence verification failed: {error}\n")
    if not passed:
        parser.exit(1, f"Detection equivalence verification found discrepancies. See {report}.\n")
    print(f"Detection results match across both databases and ground truth. Report saved to {report}.")


if __name__ == "__main__":
    main()
