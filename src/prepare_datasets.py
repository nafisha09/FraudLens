"""Prepare an augmented PaySim CSV and verify its complete graph ground truth."""

import argparse
import csv
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

if __package__:
    from . import generate_patterns as patterns
    from .sample_dataset import OUTPUT_COLUMNS, publish_outputs, sha256_file
else:
    import generate_patterns as patterns
    from sample_dataset import OUTPUT_COLUMNS, publish_outputs, sha256_file


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SIZE = 10_000
MATCH_FILES = {kind: f"expected_{kind}_matches.csv" for kind in ("chain", "cycle", "fanout")}
PATH_HEADER = ["hops", "condition", "transaction_ids", "account_ids", "transaction_steps"]
FANOUT_HEADER = ["minimum_distinct_recipients", "sender", "recipient_count", "recipient_ids"]


def verify_hash(path, expected, hashes):
    digest = sha256_file(path)
    if digest != expected:
        raise ValueError(f"SHA-256 mismatch for {path.name}.")
    hashes[path.name] = digest


def read_transactions(path, source, writer, seen_ids):
    transactions = []
    accounts = set()
    fraud_labels = Counter()
    empty_attributes = Counter()
    unavailable = set(patterns.UNAVAILABLE) if source == "synthetic" else set()
    with path.open(encoding="utf-8", newline="") as input_file:
        reader = csv.reader(input_file, strict=True)
        if next(reader, None) != OUTPUT_COLUMNS:
            raise ValueError(f"Unexpected column names or order in {path.name}.")
        for number, row in enumerate(reader, start=1):
            location = f"{path.name}, record {number:,}"
            if len(row) != len(OUTPUT_COLUMNS):
                raise ValueError(f"Incorrect field count in {location}.")
            fields = dict(zip(OUTPUT_COLUMNS, row))
            if fields["data_source"] != source:
                raise ValueError(f"Unexpected data_source in {location}.")
            for column, value in fields.items():
                if column in unavailable:
                    if value != "":
                        raise ValueError(f"Expected empty synthetic {column} in {location}.")
                    empty_attributes[column] += 1
                elif not value.strip():
                    raise ValueError(f"Unexpected missing {column} in {location}.")
            identifier = fields["transaction_id"]
            if identifier in seen_ids:
                raise ValueError(f"Duplicate transaction ID {identifier} in {location}.")
            seen_ids.add(identifier)
            label = fields["isFraud"]
            if source == "paysim" and (label not in ("0", "1") or fields["isFlaggedFraud"] not in ("0", "1")):
                raise ValueError(f"Invalid PaySim fraud label in {location}.")
            fraud_labels[label] += 1
            try:
                step = int(fields["step"])
            except ValueError as error:
                raise ValueError(f"Invalid transaction step in {location}.") from error

            sender, receiver = fields["nameOrig"], fields["nameDest"]
            accounts.update((sender, receiver))
            transactions.append(patterns.Transaction(identifier, sender, receiver, step, fields["amount"]))
            # Write the original parsed text fields, including monetary values and blank labels.
            writer.writerow(row)
    return transactions, accounts, fraud_labels, empty_attributes


def match_table(kind, rows):
    if kind == "fanout":
        return FANOUT_HEADER, (
            (threshold, sender, count, json.dumps(recipients))
            for threshold, sender, count, recipients in sorted(rows)
        )
    return PATH_HEADER, (
        (hop, condition, json.dumps(ids), json.dumps(accounts), json.dumps(steps))
        for hop, condition, ids, accounts, steps in sorted(rows)
    )


def verify_synthetic_matches(matches, synthetic_dir):
    for kind, filename in MATCH_FILES.items():
        header, expected_rows = match_table(kind, matches[kind])
        with (synthetic_dir / filename).open(encoding="utf-8", newline="") as source:
            reader = csv.reader(source)
            if next(reader, None) == header:
                expected = Counter(tuple(map(str, row)) for row in expected_rows)
                if Counter(map(tuple, reader)) == expected:
                    continue
        raise ValueError(f"Reference matches differ from {filename}.")


def match_counts(matches):
    counts = {}
    for kind in ("chain", "cycle"):
        totals = Counter((hop, condition) for hop, condition, *_ in matches[kind])
        counts[kind] = [
            {"hops": hop, **{condition: totals[hop, condition] for condition in patterns.CONDITIONS}}
            for hop in patterns.HOPS
        ]
    totals = Counter(threshold for threshold, *_ in matches["fanout"])
    counts["fanout"] = [
        {"minimum_distinct_recipients": threshold, "matches": totals[threshold]}
        for threshold in patterns.THRESHOLDS
    ]
    return counts


def validate_development(original, stats, counts):
    recipients = {}
    for edge in original:
        previous = recipients.setdefault(edge.sender, edge.receiver)
        if previous != edge.receiver:
            raise ValueError("The development background contains natural fan-out.")
    if any(patterns.reference_matches(original).values()):
        raise ValueError("The development background contains natural chain or cycle matches.")
    if stats != (660, 19_945, 740, 11, 9_989, 660, 3_960):
        raise ValueError("Development transaction, account, or label totals differ from the verified baseline.")
    expected = (
        [(220, 190, 190), (150, 110, 110), (80, 50, 50), (10, 10, 10)],
        [(10, 10, 10)] * 4,
        [40, 30, 20, 10],
    )
    actual = (
        [(row["structural"], row["non_decreasing"], row["strictly_increasing"]) for row in counts["chain"]],
        [(row["structural"], row["non_decreasing"], row["strictly_increasing"]) for row in counts["cycle"]],
        [row["matches"] for row in counts["fanout"]],
    )
    if actual != expected:
        raise ValueError("Development match counts differ from the verified baseline.")


def prepare_datasets(project_root=PROJECT_ROOT, *, size=DEFAULT_SIZE, overwrite=False):
    if size <= 0:
        raise ValueError("Background sample size must be positive.")
    processed = project_root / "data/processed"
    results = project_root / "results"
    base = f"paysim_{size}"
    name = f"{base}_augmented"
    sample_path = processed / "samples" / f"{base}.csv"
    sample_report = results / "sampling" / f"{base}_summary.json"
    synthetic_dir = processed / "synthetic"
    synthetic_path = synthetic_dir / "synthetic_transactions.csv"
    synthetic_report = results / "synthetic/synthetic_generation_summary.json"
    manifest_name = "planted_patterns.json"
    truth_names = (manifest_name, *MATCH_FILES.values())

    dataset_path = processed / "augmented" / f"{name}.csv"
    truth_dir = processed / "ground_truth" / name
    summary_path = results / "preparation" / f"{name}_summary.json"
    output_paths = [dataset_path, *(truth_dir / filename for filename in truth_names), summary_path]
    for path in output_paths:
        if not overwrite and (path.exists() or path.is_symlink()):
            raise FileExistsError(f"Output already exists: {path}. Use --overwrite to replace it.")

    sampling = json.loads(sample_report.read_bytes())
    generation = json.loads(synthetic_report.read_bytes())
    input_hashes = {path.name: sha256_file(path) for path in (sample_report, synthetic_report)}
    verify_hash(sample_path, sampling["output_file_sha256"], input_hashes)
    for path in (synthetic_path, *(synthetic_dir / filename for filename in truth_names)):
        verify_hash(path, generation["sha256"].get(path.name), input_hashes)
    print("Verified input SHA-256 hashes. Combining transactions.", flush=True)

    with ExitStack() as stack:
        staged = {}
        stages = {}
        for path in output_paths:
            if path.parent not in stages:
                path.parent.mkdir(parents=True, exist_ok=True)
                stages[path.parent] = Path(stack.enter_context(
                    TemporaryDirectory(prefix="preparation-", dir=path.parent)
                ))
            staged[path] = stages[path.parent] / path.name

        seen_ids = set()
        with staged[dataset_path].open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(OUTPUT_COLUMNS)
            original, original_accounts, original_labels, _ = read_transactions(
                sample_path, "paysim", writer, seen_ids,
            )
            synthetic, synthetic_accounts, synthetic_labels, blanks = read_transactions(
                synthetic_path, "synthetic", writer, seen_ids,
            )
        if len(original) != size or size != sampling["actual_sample_size"]:
            raise ValueError(f"Expected {size:,} original transactions, found {len(original):,}, "
                             f"with {sampling['actual_sample_size']:,} reported.")
        if len(synthetic) != generation["total_generated_transactions"]:
            raise ValueError("Synthetic transaction count differs from the generation report.")
        if original_accounts & synthetic_accounts:
            raise ValueError("Account namespace collision between PaySim and synthetic transactions.")
        if (any(account.startswith("SYN_") for account in original_accounts)
                or any(not account.startswith("SYN_") for account in synthetic_accounts)):
            raise ValueError("Account identifiers violate the isolated SYN_ namespace.")
        if (len(original_accounts) != sampling["unique_accounts"]
                or len(synthetic_accounts) != generation["total_unique_accounts"]):
            raise ValueError("Input account counts differ from the existing reports.")

        total = len(original) + len(synthetic)
        with staged[dataset_path].open(encoding="utf-8", newline="") as combined:
            reader = csv.reader(combined)
            if next(reader) != OUTPUT_COLUMNS or sum(1 for _ in reader) != total or len(seen_ids) != total:
                raise ValueError("Augmented CSV failed the header, row count, or unique ID check.")

        print("Enumerating and validating expected graph matches.", flush=True)
        synthetic_matches = patterns.reference_matches(synthetic)
        verify_synthetic_matches(synthetic_matches, synthetic_dir)
        if size == DEFAULT_SIZE:
            expected = match_counts(synthetic_matches)
            validate_development(original, (
                len(synthetic), len(original_accounts), len(synthetic_accounts),
                original_labels["1"], original_labels["0"], synthetic_labels[""], sum(blanks.values()),
            ), expected)
            # Without cross-namespace edges or background matches, these complete
            # synthetic matches are also the complete augmented matches.
            for filename in MATCH_FILES.values():
                copyfile(synthetic_dir / filename, staged[truth_dir / filename])
        else:
            combined_matches = patterns.reference_matches(original + synthetic)
            expected = match_counts(combined_matches)
            for kind, filename in MATCH_FILES.items():
                header, rows = match_table(kind, combined_matches[kind])
                patterns.write_csv(staged[truth_dir / filename], header, rows)
        copyfile(synthetic_dir / manifest_name, staged[truth_dir / manifest_name])

        summary = {
            "dataset": dataset_path.name,
            "background_sample_size": size,
            "input_sha256": input_hashes,
            "output_sha256": {path.name: sha256_file(staged[path]) for path in output_paths[:-1]},
            "transaction_counts": {"paysim": len(original), "synthetic": len(synthetic), "total": total},
            "account_counts": {"paysim": len(original_accounts), "synthetic": len(synthetic_accounts),
                               "total": len(original_accounts) + len(synthetic_accounts), "overlap": 0},
            "unique_transaction_ids": len(seen_ids),
            "provenance_distribution": {"paysim": len(original), "synthetic": len(synthetic)},
            "fraud_labels": {"paysim_positive": original_labels["1"], "paysim_negative": original_labels["0"],
                             "unavailable": synthetic_labels[""]},
            "missing_attributes": {"intentional_total": sum(blanks.values()),
                                   "intentional_by_column": dict(blanks), "unexpected_total": 0},
            "expected_match_counts": expected,
            "cross_namespace_connections": 0,
            "ground_truth_note": "Planted structures are controlled test patterns. Synthetic fraud labels "
                                 "are unavailable. Cycle IDs use the smallest transaction-ID rotation.",
        }
        patterns.write_json(staged[summary_path], summary)
        publish_outputs([(staged[path], path) for path in output_paths], overwrite)

    print(f"Prepared {total:,} transactions in {dataset_path}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="background sample size (default: %(default)s)")
    parser.add_argument("--overwrite", action="store_true", help="replace existing preparation outputs")
    args = parser.parse_args()
    try:
        prepare_datasets(size=args.size, overwrite=args.overwrite)
    except (OSError, ValueError, KeyError, csv.Error) as error:
        parser.exit(1, f"Dataset preparation failed: {error}\n")


if __name__ == "__main__":
    main()
