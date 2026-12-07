"""Count simple directed PaySim chains and cycles of two to five transactions."""

import argparse
import csv
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = PROJECT_ROOT / "data/raw/PS_20174392719_1491204439457_log.csv"
PROCESSED_DIR = PROJECT_ROOT / "data/processed"
OUTPUT_DIR = PROJECT_ROOT / "results/paths"
DEFAULT_CHUNK_SIZE = 100_000
HOPS = range(2, 6)
CONDITIONS = ("structural", "non_decreasing", "strictly_increasing")
EXAMPLES_PER_GROUP = 5
ACCOUNT_COLUMNS = ["nameOrig", "nameDest"]
TRANSACTION_COLUMNS = [*ACCOUNT_COLUMNS, "type", "step", "amount", "isFraud"]


@dataclass(frozen=True, slots=True)
class Transaction:
    source_row_id: int
    receiver: str
    transaction_type: str
    step: int
    amount: float
    fraud_label: int


def find_overlap(dataset_path, processed_dir, chunk_size, expected_transactions, expected_overlap):
    processed_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    with TemporaryDirectory(prefix="paths-", dir=processed_dir) as directory:
        with closing(sqlite3.connect(Path(directory) / "accounts.sqlite3")) as database:
            database.execute("PRAGMA cache_size = -65536")
            for table in ("senders", "receivers"):
                database.execute(f"CREATE TABLE {table} (account TEXT PRIMARY KEY) WITHOUT ROWID")
            with pd.read_csv(
                dataset_path, usecols=ACCOUNT_COLUMNS, dtype="string",
                keep_default_na=False, chunksize=chunk_size,
            ) as chunks:
                for chunk in chunks:
                    with database:
                        for table, column in zip(("senders", "receivers"), ACCOUNT_COLUMNS):
                            accounts = chunk[column].unique()
                            if any(pd.isna(account) or not account.strip() for account in accounts):
                                raise ValueError(f"Missing or empty account identifier in {column}.")
                            database.executemany(
                                f"INSERT OR IGNORE INTO {table} VALUES (?)",
                                ((account,) for account in accounts),
                            )
                    total += len(chunk)
                    print(f"Account scan | {total:,} transactions processed", flush=True)

            if total != expected_transactions:
                raise ValueError(f"Expected {expected_transactions:,} transactions, found {total:,}.")
            print("Finding accounts that appear as both sender and receiver.", flush=True)
            overlap = {
                row[0] for row in database.execute(
                    "SELECT account FROM senders INNER JOIN receivers USING (account)"
                )
            }
            if len(overlap) != expected_overlap:
                raise ValueError(f"Expected {expected_overlap:,} overlapping accounts, found {len(overlap):,}.")
    return total, overlap


def build_reduced_graph(dataset_path, overlap, chunk_size):
    adjacency = defaultdict(list)
    retained = total = 0
    accounts = set()
    with pd.read_csv(
        dataset_path, usecols=TRANSACTION_COLUMNS, keep_default_na=False,
        dtype={"nameOrig": "string", "nameDest": "string", "type": "string",
               "step": "int64", "amount": "float64", "isFraud": "int64"},
        chunksize=chunk_size,
    ) as chunks:
        for chunk in chunks:
            # Source IDs are one-based CSV data-record positions, independent of chunk size.
            chunk.index = range(total + 1, total + len(chunk) + 1)
            total += len(chunk)
            # Every edge of a chain with at least two hops touches an intermediate
            # account. Every cycle edge touches two accounts with both roles.
            selected = chunk["nameOrig"].isin(overlap) | chunk["nameDest"].isin(overlap)
            for row_id, sender, receiver, kind, step, amount, fraud in (
                chunk.loc[selected, TRANSACTION_COLUMNS].itertuples(name=None)
            ):
                adjacency[sender].append(Transaction(row_id, receiver, kind, step, amount, fraud))
                accounts.update((sender, receiver))
                retained += 1
            print(f"Graph scan | {total:,} transactions processed | {retained:,} retained", flush=True)
    return adjacency, retained, len(accounts), total


def temporal_conditions(edges):
    """Return the temporal conditions satisfied by the given transaction order."""
    steps = [edge.step for edge in edges]
    successive = list(zip(steps, steps[1:]))
    if all(left < right for left, right in successive):
        return CONDITIONS[1:]
    if all(left <= right for left, right in successive):
        return CONDITIONS[1:2]
    return ()


def enumerate_patterns(adjacency):
    counts = {
        kind: {hop: dict.fromkeys(CONDITIONS, 0) for hop in HOPS}
        for kind in ("chain", "cycle")
    }
    examples = defaultdict(list)

    def record(kind, accounts, edges):
        hop = len(edges)

        def record_condition(condition, ordered_accounts, ordered_edges):
            counts[kind][hop][condition] += 1
            group = examples[kind, hop, condition]
            if len(group) < EXAMPLES_PER_GROUP:
                group.append((tuple(ordered_accounts), tuple(ordered_edges)))

        record_condition("structural", accounts, edges)
        if kind == "chain":
            for condition in temporal_conditions(edges):
                record_condition(condition, accounts, edges)
            return

        # A condition counts once if any rotation qualifies. Keep the first
        # qualifying rotation for that condition's example.
        found = set()
        for offset in range(hop):
            rotated_edges = edges[offset:] + edges[:offset]
            for condition in temporal_conditions(rotated_edges):
                if condition not in found:
                    rotated_accounts = accounts[offset:-1] + accounts[:offset + 1]
                    record_condition(condition, rotated_accounts, rotated_edges)
                    found.add(condition)

    def visit(accounts, edges):
        start, current = accounts[0], accounts[-1]
        hop = len(edges) + 1
        for edge in adjacency.get(current, ()):
            receiver = edge.receiver
            if receiver == start:
                # Distinct cycle vertices give each directed cycle exactly one
                # smallest starting account. Parallel transactions stay distinct.
                if hop in HOPS and start == min(accounts):
                    record("cycle", accounts + [receiver], edges + [edge])
            elif receiver not in accounts:
                next_accounts = accounts + [receiver]
                next_edges = edges + [edge]
                if hop in HOPS:
                    record("chain", next_accounts, next_edges)
                if hop < max(HOPS):
                    visit(next_accounts, next_edges)

    # Graph insertion order and outgoing edge order follow CSV record order.
    for sender in adjacency:
        visit([sender], [])
    return counts, examples


def write_reports(output_dir, summary, counts, examples):
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "path_analysis_summary.json").open("w", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")

    for kind in ("chain", "cycle"):
        with (output_dir / f"{kind}_counts_by_hop.csv").open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["hops", *CONDITIONS])
            for hop in HOPS:
                writer.writerow([hop, *(counts[kind][hop][condition] for condition in CONDITIONS)])

        with (output_dir / f"example_{kind}s.csv").open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["hops", "condition", "transaction_ids", "account_ids", "time_steps",
                             "transaction_types", "amounts", "fraud_labels"])
            for hop in HOPS:
                for condition in CONDITIONS:
                    for accounts, edges in examples.get((kind, hop, condition), ()):
                        writer.writerow([
                            hop, condition, json.dumps([edge.source_row_id for edge in edges]),
                            json.dumps(accounts), json.dumps([edge.step for edge in edges]),
                            json.dumps([edge.transaction_type for edge in edges]),
                            json.dumps([edge.amount for edge in edges]),
                            json.dumps([edge.fraud_label for edge in edges]),
                        ])


def analyze_paths(dataset_path, processed_dir, output_dir, chunk_size, expected_transactions,
                  expected_overlap, *, expect_no_two_hop_cycles=False):
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")
    missing = set(TRANSACTION_COLUMNS).difference(pd.read_csv(dataset_path, nrows=0).columns)
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(sorted(missing))}.")

    total, overlap = find_overlap(dataset_path, processed_dir, chunk_size,
                                  expected_transactions, expected_overlap)
    print(f"Found {len(overlap):,} overlapping accounts. Building the reduced graph.", flush=True)
    adjacency, retained, reduced_accounts, graph_scan_total = build_reduced_graph(
        dataset_path, overlap, chunk_size
    )
    if graph_scan_total != total:
        raise ValueError(f"Account scan processed {total:,} rows but graph scan processed {graph_scan_total:,}.")

    print("Enumerating simple chains and cycles of two to five hops.", flush=True)
    counts, examples = enumerate_patterns(adjacency)
    for kind, hop_counts in counts.items():
        for hop, conditions in hop_counts.items():
            structural, non_decreasing, strict = (conditions[name] for name in CONDITIONS)
            if not 0 <= strict <= non_decreasing <= structural:
                raise ValueError(f"Invalid temporal counts for {hop}-hop {kind}s.")
    if expect_no_two_hop_cycles and counts["cycle"][2]["structural"]:
        raise ValueError("Expected zero two-hop cycles in the original PaySim dataset.")

    summary = {
        "total_original_transactions": total,
        "overlapping_accounts": len(overlap),
        "retained_transactions": retained,
        "reduced_graph_accounts": reduced_accounts,
        "tested_hops": list(HOPS),
        "example_limit_per_hop_and_condition": EXAMPLES_PER_GROUP,
        "definitions": {
            "transaction_id": "One-based CSV data-record position, excluding the header.",
            "example_sequence_fields": "Ordered JSON arrays within CSV cells.",
            "cycle_temporality": "A cycle qualifies if any rotation satisfies the condition "
                                 "between successive steps, excluding the last-to-first comparison.",
            "temporal_interpretation": "Identical steps leave exact chronological order unknown. "
                                       "Step consistency alone does not establish fund movement.",
        },
    }
    for kind in ("chain", "cycle"):
        summary[f"largest_observed_{kind}_depth_within_tested_range"] = max(
            (hop for hop in HOPS if counts[kind][hop]["structural"]), default=None
        )
        summary[f"{kind}s_found_at_maximum_tested_depth"] = bool(counts[kind][max(HOPS)]["structural"])
    print(f"Writing path reports to {output_dir}.", flush=True)
    write_reports(output_dir, summary, counts, examples)
    print(f"Retained {retained:,} of {total:,} transactions across {reduced_accounts:,} accounts.")
    for hop in HOPS:
        print(f"{hop} hops | {counts['chain'][hop]['structural']:,} chains | "
              f"{counts['cycle'][hop]['structural']:,} cycles")
    return summary, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        help="CSV rows per chunk (default: %(default)s)")
    args = parser.parse_args()
    if args.chunk_size <= 0:
        parser.error("--chunk-size must be a positive integer")
    try:
        analyze_paths(DATASET_PATH, PROCESSED_DIR, OUTPUT_DIR, args.chunk_size, 6_362_620, 1_769,
                      expect_no_two_hop_cycles=True)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Path analysis failed: {error}\n")


if __name__ == "__main__":
    main()
