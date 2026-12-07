"""Shared fan-out CLI, normalization, and correctness reporting."""

import argparse
import csv
import hashlib
import io
import json
from dataclasses import dataclass

if __package__:
    from .detect_chains_postgresql import ChainDetectionError, evaluate_matches, write_detection_reports
    from .generate_patterns import THRESHOLDS
    from .validate_dataset import DEFAULT_SIZE, resolve_dataset_paths, validate_dataset
else:
    from detect_chains_postgresql import ChainDetectionError, evaluate_matches, write_detection_reports
    from generate_patterns import THRESHOLDS
    from validate_dataset import DEFAULT_SIZE, resolve_dataset_paths, validate_dataset


COLUMNS = ("minimum_distinct_recipients", "sender", "recipient_count", "recipient_ids")
PAYLOAD = ("recipient_count", "recipient_ids")


@dataclass(frozen=True, order=True, slots=True)
class FanoutMatch:
    minimum_distinct_recipients: int
    sender: str
    recipient_count: int
    recipient_ids: tuple[str, ...]

    @property
    def key(self):
        return self.minimum_distinct_recipients, self.sender


def normalize_match(row):
    if row.keys() != set(COLUMNS):
        raise ValueError("Fan-out record has unexpected columns.")
    threshold, sender, count, recipients = (row[column] for column in COLUMNS)
    if isinstance(threshold, str) and threshold.isascii() and threshold.isdecimal():
        threshold = int(threshold)
    if isinstance(count, str) and count.isascii() and count.isdecimal():
        count = int(count)
    if type(threshold) is not int or type(count) is not int or not isinstance(sender, str) or not sender:
        raise ValueError("Invalid threshold, sender, or count in fan-out record.")
    if isinstance(recipients, str):
        recipients = json.loads(recipients)
    if not isinstance(recipients, (list, tuple)) or any(not isinstance(item, str) for item in recipients):
        raise ValueError("Invalid recipient_ids array in fan-out record.")
    # Sorting makes database collations immaterial. Keep repeated values visible.
    return FanoutMatch(threshold, sender, count, tuple(sorted(recipients)))


def read_matches(path, expected_sha256=None):
    raw = path.read_bytes()
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError(f"Ground-truth SHA-256 mismatch for {path.name}.")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames != list(COLUMNS):
        raise ValueError("Unexpected fan-out columns or order.")
    groups = {threshold: [] for threshold in THRESHOLDS}
    for row in reader:
        match = normalize_match(row)
        if match.minimum_distinct_recipients not in groups:
            raise ValueError("Unexpected threshold in fan-out CSV.")
        groups[match.minimum_distinct_recipients].append(match)
    return groups


def run_fanout(size, threshold, all_groups, project_root, *, engine, execute, timed_operations):
    if all_groups and threshold is None:
        thresholds = THRESHOLDS
    elif not all_groups and type(threshold) is int and threshold in THRESHOLDS:
        thresholds = (threshold,)
    else:
        raise ValueError("Provide one supported --threshold or use --all.")

    dataset_path, preparation_path = resolve_dataset_paths(size, project_root)
    dataset = validate_dataset(dataset_path, preparation_path)
    name = dataset_path.stem
    expected_path = project_root / "data/processed/ground_truth" / name / "expected_fanout_matches.csv"
    preparation = json.loads(preparation_path.read_bytes())
    expected = read_matches(expected_path, preparation["output_sha256"][expected_path.name])
    identity, raw_results = execute(project_root, thresholds)
    matches = []
    groups = []
    for minimum in thresholds:
        rows, elapsed = raw_results[minimum]
        actual = [normalize_match(row) for row in rows]
        matches.extend(actual)
        groups.append({"minimum_distinct_recipients": minimum, "preliminary_query_seconds": elapsed,
                       **evaluate_matches(expected[minimum], actual, payload_columns=PAYLOAD)})
    passed = all(group["status"] == "passed" for group in groups)
    summary = {
        "status": "passed" if passed else "failed",
        "mode": "all" if all_groups else "single",
        "dataset_filename": dataset_path.name,
        "dataset_sha256": dataset.sha256,
        "database": {"engine": engine, **identity},
        "thresholds": list(thresholds),
        "groups": groups,
        "preliminary_total_query_seconds": sum(group["preliminary_query_seconds"] for group in groups),
        "timing_boundaries": f"Client-side elapsed time for {timed_operations}, excluding connection setup, "
                             "dataset validation, normalization, correctness evaluation, and file output. "
                             "These measurements are preliminary and do not constitute a benchmark.",
    }
    directory = project_root / "results/detection" / engine.lower() / name / "fanout"
    mode = "all" if all_groups else f"threshold_{threshold}"
    return write_detection_reports(directory, mode, matches, summary, pattern="fanout",
                                   columns=COLUMNS, array_columns=("recipient_ids",)), passed


def fanout_main(description, detect, project_root, engine):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--threshold", type=int, choices=THRESHOLDS)
    mode.add_argument("--all", dest="all_groups", action="store_true")
    args = parser.parse_args()
    try:
        report, passed = detect(args.size, args.threshold, args.all_groups, project_root)
    except (OSError, ValueError, KeyError, csv.Error, ChainDetectionError) as error:
        parser.exit(1, f"{engine} fan-out detection failed: {error}\n")
    if not passed:
        parser.exit(1, f"{engine} fan-out detection found discrepancies. See {report}.\n")
    print(f"{engine} fan-out detection matched ground truth. Report saved to {report}.")
