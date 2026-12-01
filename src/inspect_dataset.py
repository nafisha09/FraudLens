"""Inspect the PaySim CSV in chunks and write report-ready summaries."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = PROJECT_ROOT / "data/raw/PS_20174392719_1491204439457_log.csv"
OUTPUT_DIR = PROJECT_ROOT / "results/eda"
REQUIRED_COLUMNS = {"type", "isFraud", "isFlaggedFraud", "amount", "step"}
DEFAULT_CHUNK_SIZE = 100_000


def distribution(counts, column, total):
    """Build a distribution whose percentages use the full dataset as denominator."""
    rows = [
        (value, count, 100 * count / total if total else 0.0)
        for value, count in counts.items()
    ]
    return pd.DataFrame(rows, columns=[column, "count", "percentage"])


def inspect_dataset(chunk_size):
    columns = pd.read_csv(DATASET_PATH, nrows=0).columns.tolist()
    missing_columns = REQUIRED_COLUMNS.difference(columns)
    if missing_columns:
        raise ValueError(f"Missing required columns: {', '.join(sorted(missing_columns))}")

    total = 0
    missing_values = Counter()
    inferred_types = {column: set() for column in columns}
    types = Counter()
    fraud = Counter({0: 0, 1: 0})
    flagged_fraud = Counter({0: 0, 1: 0})
    fraud_by_type = Counter()
    timesteps = Counter()
    amount_count = 0
    amount_chunk_sums = []
    minimum_amount = maximum_amount = None

    with pd.read_csv(DATASET_PATH, chunksize=chunk_size) as chunks:
        for number, chunk in enumerate(chunks, start=1):
            if chunk.empty:
                continue
            total += len(chunk)
            missing_values.update(chunk.isna().sum().to_dict())
            for column, dtype in chunk.dtypes.items():
                inferred_types[column].add(str(dtype))

            # Keep missing labels visible so distribution counts still add up.
            transaction_type = chunk["type"].fillna("<missing>")
            fraud_label = chunk["isFraud"].astype("object").fillna("<missing>")
            flagged_label = chunk["isFlaggedFraud"].astype("object").fillna("<missing>")
            types.update(transaction_type.value_counts().to_dict())
            fraud.update(fraud_label.value_counts().to_dict())
            flagged_fraud.update(flagged_label.value_counts().to_dict())
            fraud_by_type.update(
                chunk.groupby([transaction_type, fraud_label], sort=False).size().to_dict()
            )

            # Missing time steps are counted in missing_values.csv.
            steps = pd.to_numeric(chunk["step"], errors="raise").dropna()
            if not steps.map(math.isfinite).all():
                raise ValueError("The step column contains an infinite value.")
            timesteps.update(steps.value_counts().to_dict())
            amounts = pd.to_numeric(chunk["amount"], errors="raise").dropna()
            if not amounts.empty:
                chunk_min = float(amounts.min())
                chunk_max = float(amounts.max())
                if not (math.isfinite(chunk_min) and math.isfinite(chunk_max)):
                    raise ValueError("The amount column contains an infinite value.")
                minimum_amount = chunk_min if minimum_amount is None else min(minimum_amount, chunk_min)
                maximum_amount = chunk_max if maximum_amount is None else max(maximum_amount, chunk_max)
                amount_count += len(amounts)
                amount_chunk_sums.append(math.fsum(amounts))

            print(f"Chunk {number:,}: {total:,} transactions processed", flush=True)

    # Sum the chunk totals and divide by the number of non-missing amounts.
    mean_amount = math.fsum(amount_chunk_sums) / amount_count if amount_count else None
    summary = {
        "dataset": DATASET_PATH.name,
        "total_transactions": total,
        "column_count": len(columns),
        "column_names": columns,
        "minimum_amount": minimum_amount,
        "maximum_amount": maximum_amount,
        "mean_amount": mean_amount,
        "non_missing_amount_count": amount_count,
        "minimum_timestep": min(timesteps, default=None),
        "maximum_timestep": max(timesteps, default=None),
        "fraudulent_transactions": int(fraud[1]),
        "non_fraudulent_transactions": int(fraud[0]),
    }

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with (OUTPUT_DIR / "dataset_summary.json").open("w", encoding="utf-8") as output:
        json.dump(summary, output, indent=2, allow_nan=False)
        output.write("\n")

    # Record every dtype observed, since Pandas can infer different types per chunk.
    column_information = pd.DataFrame({
        "column": columns,
        "inferred_dtypes": [", ".join(sorted(inferred_types[column])) for column in columns],
    })
    missing = pd.DataFrame({
        "column": columns,
        "missing_count": [missing_values[column] for column in columns],
    })
    fraud_breakdown = pd.DataFrame(
        [(kind, label, count, 100 * count / types[kind])
         for (kind, label), count in fraud_by_type.items()],
        columns=["type", "isFraud", "count", "percentage_within_type"],
    )
    timestep_distribution = pd.DataFrame(
        sorted(timesteps.items()), columns=["step", "count"]
    )
    tables = {
        "column_information.csv": column_information,
        "transaction_type_distribution.csv": distribution(types, "type", total),
        "fraud_distribution.csv": distribution(fraud, "isFraud", total),
        "flagged_fraud_distribution.csv": distribution(flagged_fraud, "isFlaggedFraud", total),
        "fraud_by_transaction_type.csv": fraud_breakdown,
        "missing_values.csv": missing,
        "timestep_distribution.csv": timestep_distribution,
    }
    for filename, table in tables.items():
        table.to_csv(OUTPUT_DIR / filename, index=False, float_format="%.6f")

    print(f"\nInspected {total:,} transactions across {len(columns)} columns.")
    print(f"Fraud labels: {fraud[1]:,} fraudulent, {fraud[0]:,} non-fraudulent.")
    if mean_amount is not None:
        print(f"Amount: min {minimum_amount:,.2f}, max {maximum_amount:,.2f}, mean {mean_amount:,.2f}.")
    if timesteps:
        print(f"Time steps: {summary['minimum_timestep']} to {summary['maximum_timestep']}.")
    print(f"Reports saved to {OUTPUT_DIR}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        help="rows per chunk (default: %(default)s)")
    args = parser.parse_args()
    if args.chunk_size <= 0:
        parser.error("--chunk-size must be a positive integer")

    if not DATASET_PATH.is_file():
        parser.exit(1, f"Dataset not found: {DATASET_PATH}\n")
    try:
        inspect_dataset(args.chunk_size)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Dataset inspection failed: {error}\n")


if __name__ == "__main__":
    main()
