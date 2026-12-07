"""Create deterministic, nested samples of original PaySim transactions."""

import argparse
import csv
import hashlib
import json
import os
import platform
import random
from bisect import bisect_right
from collections import Counter
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = PROJECT_ROOT / "data/raw/PS_20174392719_1491204439457_log.csv"
SAMPLE_DIR = PROJECT_ROOT / "data/processed/samples"
REPORT_DIR = PROJECT_ROOT / "results/sampling"
EXPECTED_ROWS = 6_362_620
DEFAULT_SEED = 42
DEFAULT_CHUNK_SIZE = 100_000
DEFAULT_MASTER_SIZE = 1_000_000
DEFAULT_SAMPLE_SIZE = 10_000
INPUT_COLUMNS = [
    "step", "type", "amount", "nameOrig", "oldbalanceOrg", "newbalanceOrig",
    "nameDest", "oldbalanceDest", "newbalanceDest", "isFraud", "isFlaggedFraud",
]
OUTPUT_COLUMNS = ["transaction_id", *INPUT_COLUMNS, "data_source"]


def validate_configuration(sizes, expected_rows, master_size, chunk_size):
    if not sizes or any(size <= 0 for size in sizes):
        raise ValueError("Request at least one sample size. All sizes must be positive.")
    if len(sizes) != len(set(sizes)):
        raise ValueError("Duplicate sample sizes are not allowed.")
    if chunk_size <= 0:
        raise ValueError("Chunk size must be positive.")
    if not 1 <= master_size <= expected_rows:
        raise ValueError(f"Master sample size must be between 1 and {expected_rows:,}.")
    if max(sizes) > master_size:
        raise ValueError("Requested sample sizes cannot exceed the master sample size.")


def sha256_file(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def transaction_id(position):
    return f"PS_{position:08d}"


def extract_samples(dataset_path, staged_samples, selected, chunk_size):
    total = cursor = 0
    with ExitStack() as stack:
        writers = {
            size: csv.writer(stack.enter_context(path.open("w", encoding="utf-8", newline="")))
            for size, path in staged_samples.items()
        }
        for writer in writers.values():
            writer.writerow(OUTPUT_COLUMNS)
        chunks = stack.enter_context(pd.read_csv(
            dataset_path, dtype=str, na_filter=False, chunksize=chunk_size,
        ))
        for chunk in chunks:
            end = total + len(chunk)
            if not chunk.index.equals(pd.RangeIndex(total, end)):
                raise ValueError(f"Unexpected CSV record layout after source row {total:,}.")
            stop = bisect_right(selected, (end, len(selected)), lo=cursor)
            if stop > cursor:
                positions = selected[cursor:stop]
                offsets = [position - total - 1 for position, _ in positions]
                rows = chunk.iloc[offsets][INPUT_COLUMNS].itertuples(index=False, name=None)
                for (position, rank), fields in zip(positions, rows, strict=True):
                    record = (transaction_id(position), *fields, "paysim")
                    for size, writer in writers.items():
                        if rank < size:
                            writer.writerow(record)
            cursor = stop
            total = end
            print(f"CSV scan | {total:,} rows read | {cursor:,} selected rows written", flush=True)
    return total


def summarize_sample(path, size, selected):
    """Validate the staged output and calculate globally exact sample statistics."""
    senders, receivers = set(), set()
    types = Counter()
    count = fraud = flagged = missing = 0
    min_step = max_step = None
    positions = (position for position, rank in selected if rank < size)
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.reader(source)
        if next(reader, None) != OUTPUT_COLUMNS:
            raise ValueError(f"Unexpected output header in {path.name}.")
        for row in reader:
            count += 1
            position = next(positions, None)
            if position is None or len(row) != len(OUTPUT_COLUMNS):
                raise ValueError(f"Unexpected sample record {count:,} in {path.name}.")
            if row[0] != transaction_id(position) or row[-1] != "paysim":
                raise ValueError(f"Invalid transaction ID or provenance at source row {position:,}.")
            missing += sum(not field.strip() for field in row)
            step, kind, _, sender, _, _, receiver, _, _, label, flag = row[1:-1]
            try:
                step = int(step)
                label = int(label)
                flag = int(flag)
                if label not in (0, 1) or flag not in (0, 1):
                    raise ValueError("Fraud labels must be binary.")
            except ValueError as error:
                raise ValueError(f"Invalid step or fraud label at source row {position:,}: {error}") from error
            min_step = step if min_step is None else min(min_step, step)
            max_step = step if max_step is None else max(max_step, step)
            fraud += label
            flagged += flag
            types[kind] += 1
            senders.add(sender)
            receivers.add(receiver)

    if count != size:
        raise ValueError(f"Expected {size:,} sample rows in {path.name}, found {count:,}.")
    if missing:
        raise ValueError(f"Found {missing:,} missing or empty values in {path.name}.")

    return {
        "actual_sample_size": count,
        # IDs were checked against the sorted, unique source positions above.
        "unique_transaction_ids": count,
        "fraudulent_transactions": fraud,
        "non_fraudulent_transactions": count - fraud,
        "fraud_percentage": 100 * fraud / count,
        "flagged_transactions": flagged,
        "transaction_type_counts": dict(sorted(types.items())),
        "minimum_transaction_step": min_step,
        "maximum_transaction_step": max_step,
        "missing_or_empty_values": missing,
        "unique_senders": len(senders),
        "unique_receivers": len(receivers),
        "unique_accounts": len(senders) + sum(account not in senders for account in receivers),
    }


def publish_outputs(staged_files, overwrite):
    if overwrite:
        for staged, destination in staged_files:
            staged.replace(destination)
        return

    # Link completed files without replacing concurrent or pre-existing outputs.
    # Staging in the destination directory keeps each link on the same filesystem.
    with ExitStack() as rollback:
        for staged, destination in staged_files:
            os.link(staged, destination)
            rollback.callback(destination.unlink, missing_ok=True)
        rollback.pop_all()


def sample_dataset(dataset_path, sample_dir, report_dir, sizes, *, expected_rows=EXPECTED_ROWS,
                   seed=DEFAULT_SEED, master_size=DEFAULT_MASTER_SIZE,
                   chunk_size=DEFAULT_CHUNK_SIZE, overwrite=False):
    sizes = tuple(sizes)
    validate_configuration(sizes, expected_rows, master_size, chunk_size)
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")

    sample_paths = {size: sample_dir / f"paysim_{size}.csv" for size in sizes}
    report_paths = {size: report_dir / f"paysim_{size}_summary.json" for size in sizes}
    for path in (*sample_paths.values(), *report_paths.values()):
        if not overwrite and (path.exists() or path.is_symlink()):
            raise FileExistsError(f"Output already exists: {path}. Use --overwrite to replace it.")

    header = pd.read_csv(dataset_path, nrows=0).columns
    if len(header) != len(INPUT_COLUMNS) or set(header) != set(INPUT_COLUMNS):
        missing = sorted(set(INPUT_COLUMNS).difference(header))
        detail = f" Missing columns: {', '.join(missing)}." if missing else ""
        raise ValueError(f"Input must contain exactly the 11 PaySim columns.{detail}")

    # Membership is assigned by the unsorted master sequence. Sorting only the
    # largest requested prefix by source position makes CSV output predictable.
    master = random.Random(seed).sample(range(1, expected_rows + 1), master_size)
    selected = sorted((position, rank) for rank, position in enumerate(islice(master, max(sizes))))
    del master

    print("Calculating the original CSV SHA-256.", flush=True)
    before = dataset_path.stat()
    source_hash = sha256_file(dataset_path)
    sample_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="sampling-", dir=sample_dir) as sample_stage, \
            TemporaryDirectory(prefix="sampling-", dir=report_dir) as report_stage:
        staged_samples = {size: Path(sample_stage) / path.name for size, path in sample_paths.items()}
        total = extract_samples(dataset_path, staged_samples, selected, chunk_size)
        if total != expected_rows:
            raise ValueError(f"Expected {expected_rows:,} original rows, found {total:,}.")
        after = dataset_path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("The original CSV changed during sampling.")

        staged_files = []
        for size, staged_csv in staged_samples.items():
            print(f"Validating {staged_csv.name} and computing its summary.", flush=True)
            stats = summarize_sample(staged_csv, size, selected)
            summary = {
                "original_dataset_filename": dataset_path.name,
                "original_dataset_sha256": source_hash,
                "expected_original_row_count": expected_rows,
                "actual_original_row_count": total,
                "sampling_algorithm": "random.Random(seed).sample(range(1, row_count + 1), master_size)",
                "random_seed": seed,
                "python_version": platform.python_version(),
                "master_sample_size": master_size,
                "requested_sample_size": size,
                "sampling_fraction": stats["actual_sample_size"] / total,
                "output_filename": staged_csv.name,
                "output_file_size_bytes": staged_csv.stat().st_size,
                "output_file_sha256": sha256_file(staged_csv),
                **stats,
                "membership_order": "Prefix of the unsorted master sample.",
                "output_order": "Ascending one-based original CSV data-record position.",
                "sampling_limitation": "Random sampling does not guarantee preservation of natural "
                                       "chains, cycles, fan-out structures, or the original fraud distribution.",
            }
            staged_report = Path(report_stage) / report_paths[size].name
            with staged_report.open("w", encoding="utf-8") as output:
                json.dump(summary, output, indent=2)
                output.write("\n")
            staged_files.extend(((staged_csv, sample_paths[size]), (staged_report, report_paths[size])))

        publish_outputs(staged_files, overwrite)

    for size in sizes:
        print(f"Saved {size:,} transactions to {sample_paths[size]} and summary to {report_paths[size]}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[DEFAULT_SAMPLE_SIZE],
                        help="requested sample sizes (default: %(default)s)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help="random seed (default: %(default)s)")
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        help="rows per CSV chunk (default: %(default)s)")
    parser.add_argument("--master-size", type=int, default=DEFAULT_MASTER_SIZE,
                        help="master sequence size (default: %(default)s)")
    parser.add_argument("--overwrite", action="store_true", help="replace existing requested outputs")
    args = parser.parse_args()
    try:
        sample_dataset(DATASET_PATH, SAMPLE_DIR, REPORT_DIR, args.sizes,
                       seed=args.seed, master_size=args.master_size,
                       chunk_size=args.chunk_size, overwrite=args.overwrite)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"Sampling failed: {error}\n")


if __name__ == "__main__":
    main()
