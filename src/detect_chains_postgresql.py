"""Detect exact-length transaction chains and compare them with prepared ground truth."""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import psycopg
from psycopg.rows import dict_row

if __package__:
    from .generate_patterns import CONDITIONS, HOPS
    from .import_postgresql import load_connection_settings
    from .sample_dataset import publish_outputs
    from .validate_dataset import DEFAULT_SIZE, PROJECT_ROOT, resolve_dataset_paths, validate_dataset
else:
    from generate_patterns import CONDITIONS, HOPS
    from import_postgresql import load_connection_settings
    from sample_dataset import publish_outputs
    from validate_dataset import DEFAULT_SIZE, PROJECT_ROOT, resolve_dataset_paths, validate_dataset


COLUMNS = ("hops", "condition", "transaction_ids", "account_ids", "transaction_steps")
ARRAY_COLUMNS = COLUMNS[2:]
MAX_EXAMPLES = 5


class ChainDetectionError(RuntimeError):
    """A database operation failed or reached an unexpected target."""


@dataclass(frozen=True, order=True, slots=True)
class ChainMatch:
    hops: int
    condition: str
    transaction_ids: tuple[str, ...]
    account_ids: tuple[str, ...]
    transaction_steps: tuple[int, ...]

    @property
    def key(self) -> tuple[int, str, tuple[str, ...]]:
        return self.hops, self.condition, self.transaction_ids


def select_groups(hops, condition, all_groups):
    if all_groups:
        if hops is not None or condition is not None:
            raise ValueError("--all cannot be combined with --hops or --condition.")
        return tuple(product(HOPS, sorted(CONDITIONS)))
    if hops not in HOPS or condition not in CONDITIONS:
        raise ValueError("Provide both --hops and --condition, or use --all.")
    return ((hops, condition),)


def normalize_match(row: dict) -> ChainMatch:
    """Decode CSV arrays or convert Psycopg arrays into a comparable result."""
    if row.keys() != set(COLUMNS):
        raise ValueError("Chain record has unexpected columns.")
    hops = row["hops"]
    if isinstance(hops, str) and hops.isascii() and hops.isdecimal():
        hops = int(hops)
    if type(hops) is not int or hops <= 0 or not isinstance(row["condition"], str) or not row["condition"]:
        raise ValueError("Invalid hops or condition in chain record.")

    arrays = []
    for field, item_type in zip(ARRAY_COLUMNS, (str, str, int), strict=True):
        values = row[field]
        if isinstance(values, str):
            values = json.loads(values)
        if not isinstance(values, (list, tuple)) or any(type(item) is not item_type for item in values):
            raise ValueError(f"Invalid array for {field} in chain record.")
        arrays.append(tuple(values))
    return ChainMatch(hops, row["condition"], *arrays)


def read_expected_matches(path: Path, expected_sha256: str | None = None) -> dict:
    raw = path.read_bytes()
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError(f"Ground-truth SHA-256 mismatch for {path.name}.")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames != list(COLUMNS):
        raise ValueError("Unexpected chain ground-truth columns or order.")
    groups = {group: [] for group in product(HOPS, CONDITIONS)}
    for row in reader:
        match = normalize_match(row)
        group = (match.hops, match.condition)
        if group not in groups:
            raise ValueError("Unexpected hop length or condition in chain ground truth.")
        groups[group].append(match)
    return groups


def execute_queries(settings, query, groups):
    """Read and fully fetch each group in one read-only snapshot."""
    return execute_read_queries(settings, (
        ((hops, condition), query, {"hops": hops, "condition": condition}, f"{hops} hops and {condition}")
        for hops, condition in groups
    ))


def execute_read_queries(settings, requests):
    results = {}
    phase = "connection or target verification"
    try:
        with psycopg.connect(**settings, autocommit=True, row_factory=dict_row) as connection:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("""
                    SELECT current_database() AS database_name, current_user AS role_name,
                           current_setting('server_version') AS database_version
                """)
                identity = cursor.fetchone()
                if identity["database_name"] != settings["dbname"] or identity["role_name"] != settings["user"]:
                    raise ChainDetectionError("Connected PostgreSQL database or role differs from the configuration.")
                for group, query, parameters, description in requests:
                    phase = f"query for {description}"
                    started = perf_counter()
                    cursor.execute(query, parameters)
                    rows = cursor.fetchall()
                    results[group] = (rows, perf_counter() - started)
                phase = "read transaction completion"
    except psycopg.Error:
        raise ChainDetectionError(f"PostgreSQL failed during {phase}.") from None
    return {key: identity[key] for key in ("database_name", "database_version")}, results


def evaluate_matches(expected, detected, *, payload_columns=("account_ids", "transaction_steps")) -> dict:
    expected_by_key = {match.key: match for match in expected}
    seen = Counter(match.key for match in detected)
    expected_keys = expected_by_key.keys()
    detected_keys = seen.keys()
    missing = expected_keys - detected_keys
    extra = detected_keys - expected_keys
    shared = expected_keys & detected_keys
    duplicates = {key: count for key, count in seen.items() if count > 1}
    payload_fields = {}
    for match in detected:
        reference = expected_by_key.get(match.key)
        if reference is not None:
            differences = {field for field in payload_columns
                           if getattr(match, field) != getattr(reference, field)}
            if differences:
                payload_fields.setdefault(match.key, set()).update(differences)

    tp, fp, fn = len(shared), len(extra), len(missing)
    if not expected_keys and not detected_keys:
        precision = recall = f1 = 1.0
    elif not expected_keys or not detected_keys:
        precision = recall = f1 = 0.0
    else:
        precision, recall = tp / len(detected_keys), tp / len(expected_keys)
        f1 = 2 * precision * recall / (precision + recall) if tp else 0.0

    exact_keys = not missing and not extra
    expected_duplicate_rows = len(expected) - len(expected_keys)
    return {
        "status": "passed" if exact_keys and not duplicates and not expected_duplicate_rows
                              and not payload_fields else "failed",
        "exact_match_set_equality": exact_keys,
        "expected_count": len(expected),
        "detected_count": len(detected),
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "precision": precision,
        "recall": recall,
        "f1_score": f1,
        "duplicate_keys": len(duplicates),
        "duplicate_rows": len(detected) - len(detected_keys),
        "expected_duplicate_rows": expected_duplicate_rows,
        "payload_mismatches": len(payload_fields),
        "payload_mismatch_counts": {
            field: sum(field in fields for fields in payload_fields.values())
            for field in payload_columns
        },
        "discrepancy_examples": {
            "missing": sorted(missing)[:MAX_EXAMPLES],
            "extra": sorted(extra)[:MAX_EXAMPLES],
            "duplicates": [{"key": key, "count": duplicates[key]} for key in sorted(duplicates)[:MAX_EXAMPLES]],
            "payload_mismatches": [{"key": key, "fields": sorted(payload_fields[key])}
                                   for key in sorted(payload_fields)[:MAX_EXAMPLES]],
        },
    }


def write_detection_reports(directory: Path, mode: str, matches, summary: dict, *, pattern="chain",
                            columns=COLUMNS, array_columns=ARRAY_COLUMNS) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    prefix = "fanout" if pattern == "fanout" else f"{pattern}s"
    stem = f"{prefix}_{mode}"
    csv_name = f"{stem}.csv"
    json_name = f"{stem}_correctness.json"
    with TemporaryDirectory(prefix=f"{pattern}-detection-", dir=directory) as stage:
        staged_csv, staged_json = Path(stage) / csv_name, Path(stage) / json_name
        with staged_csv.open("w", newline="", encoding="utf-8") as output:
            writer = csv.writer(output)
            writer.writerow(columns)
            for match in sorted(matches):
                writer.writerow(json.dumps(getattr(match, field)) if field in array_columns else getattr(match, field)
                                for field in columns)
        staged_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        publish_outputs([(staged_csv, directory / csv_name), (staged_json, directory / json_name)], overwrite=True)
    return directory / json_name


def run_path_detection(size, hops, condition, all_groups, project_root, *, pattern, engine,
                       execute, timed_operations) -> tuple[Path, bool]:
    """Validate shared inputs and evaluate and publish results from either engine."""
    groups = select_groups(hops, condition, all_groups)
    dataset_path, preparation_path = resolve_dataset_paths(size, project_root)
    dataset = validate_dataset(dataset_path, preparation_path)
    name = dataset_path.stem
    expected_path = project_root / "data/processed/ground_truth" / name / f"expected_{pattern}_matches.csv"
    preparation = json.loads(preparation_path.read_bytes())
    expected = read_expected_matches(expected_path, preparation["output_sha256"][expected_path.name])
    identity, raw_results = execute(project_root, groups)

    matches = []
    group_reports = []
    for group in groups:
        rows, elapsed = raw_results[group]
        actual = [normalize_match(row) for row in rows]
        matches.extend(actual)
        group_reports.append({"hops": group[0], "condition": group[1], "preliminary_query_seconds": elapsed,
                              **evaluate_matches(expected[group], actual)})
    passed = all(report["status"] == "passed" for report in group_reports)
    mode = "all" if all_groups else f"hops_{hops}_{condition}"
    summary = {
        "status": "passed" if passed else "failed",
        "mode": "all" if all_groups else "single",
        "dataset_filename": dataset_path.name,
        "dataset_sha256": dataset.sha256,
        "database": {"engine": engine, **identity},
        "hop_lengths": sorted({hops for hops, _ in groups}),
        "conditions": sorted({condition for _, condition in groups}),
        "groups": group_reports,
        "preliminary_total_query_seconds": sum(report["preliminary_query_seconds"] for report in group_reports),
        "timing_boundaries": f"Client-side elapsed time for {timed_operations}, excluding connection setup, "
                             "dataset validation, normalization, correctness evaluation, and file output. "
                             "These measurements are preliminary and do not constitute a benchmark.",
    }
    output = project_root / "results/detection" / engine.lower() / name / f"{pattern}s"
    return write_detection_reports(output, mode, matches, summary, pattern=pattern), passed


def run_chain_detection(size, hops, condition, all_groups, project_root, *, engine,
                        execute, timed_operations) -> tuple[Path, bool]:
    return run_path_detection(size, hops, condition, all_groups, project_root, pattern="chain", engine=engine,
                              execute=execute, timed_operations=timed_operations)


def _execute_postgresql(project_root, groups):
    query = (project_root / "database/postgresql/queries/detect_chains.sql").read_text(encoding="utf-8")
    return execute_queries(load_connection_settings(project_root / ".env"), query, groups)


def detect_chains(size=DEFAULT_SIZE, hops=None, condition=None, all_groups=False,
                  project_root=PROJECT_ROOT) -> tuple[Path, bool]:
    return run_chain_detection(size, hops, condition, all_groups, project_root, engine="PostgreSQL",
                               execute=_execute_postgresql, timed_operations="execute and fetchall")


def chain_argument_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="prepared background sample size (default: %(default)s)")
    parser.add_argument("--hops", type=int, choices=HOPS, help="exact chain hop length")
    parser.add_argument("--condition", choices=CONDITIONS, help="temporal condition")
    parser.add_argument("--all", dest="all_groups", action="store_true", help="evaluate all 12 groups")
    return parser


def main() -> None:
    parser = chain_argument_parser(__doc__)
    args = parser.parse_args()
    try:
        summary, passed = detect_chains(args.size, args.hops, args.condition, args.all_groups, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, csv.Error, ChainDetectionError) as error:
        parser.exit(1, f"PostgreSQL chain detection failed: {error}\n")
    if not passed:
        parser.exit(1, f"PostgreSQL chain detection found discrepancies. See {summary}.\n")
    print(f"PostgreSQL chain detection matched ground truth. Report saved to {summary}.")


if __name__ == "__main__":
    main()
