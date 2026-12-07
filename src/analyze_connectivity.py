"""Measure directed connectivity in the PaySim dataset using disk-backed SQLite."""

import argparse
import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = PROJECT_ROOT / "data/raw/PS_20174392719_1491204439457_log.csv"
OUTPUT_DIR = PROJECT_ROOT / "results/connectivity"
PROCESSED_DIR = PROJECT_ROOT / "data/processed"
EXPECTED_TRANSACTIONS = 6_362_620
DEFAULT_CHUNK_SIZE = 100_000
REQUIRED_COLUMNS = ["type", "nameOrig", "nameDest"]
FANOUT_THRESHOLDS = (2, 3, 5, 10)
SCOPE_COLUMNS = [
    "transaction_count", "unique_senders", "unique_receivers",
    "sender_receiver_overlap", "unique_directed_pairs", "self_transfer_transactions",
]


def ingest_transactions(database, dataset_path, chunk_size, expected_transactions):
    columns = pd.read_csv(dataset_path, nrows=0).columns
    missing = sorted(set(REQUIRED_COLUMNS).difference(columns))
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    # One row per transaction type and directed pair. The primary key merges
    # occurrences even when they appear in different CSV chunks.
    database.execute("""
        CREATE TABLE typed_pairs (
            transaction_type TEXT NOT NULL,
            sender TEXT NOT NULL,
            receiver TEXT NOT NULL,
            transactions INTEGER NOT NULL,
            PRIMARY KEY (transaction_type, sender, receiver)
        ) WITHOUT ROWID
    """)
    total = 0
    with pd.read_csv(
        dataset_path, usecols=REQUIRED_COLUMNS, dtype="string",
        keep_default_na=False, chunksize=chunk_size,
    ) as chunks:
        for number, chunk in enumerate(chunks, start=1):
            for column in REQUIRED_COLUMNS:
                values = chunk[column]
                if (values.isna() | values.str.strip().eq("")).any():
                    raise ValueError(f"Missing or empty {column} in CSV chunk {number:,}.")
            pair_counts = chunk.groupby(REQUIRED_COLUMNS, sort=False).size()
            # The transaction context commits one batch at a time.
            with database:
                database.executemany("""
                    INSERT INTO typed_pairs VALUES (?, ?, ?, ?)
                    ON CONFLICT (transaction_type, sender, receiver) DO UPDATE
                    SET transactions = typed_pairs.transactions + excluded.transactions
                """, ((*pair, int(count)) for pair, count in pair_counts.items()))
            total += len(chunk)
            print(f"CSV chunk {number:,} | {total:,} transactions ingested", flush=True)

    if total != expected_transactions:
        raise ValueError(
            f"Expected {expected_transactions:,} transactions but processed {total:,}."
        )
    return total


def build_graph_tables(database):
    print("Combining directed pairs across transaction types and creating indexes.", flush=True)
    database.executescript("""
        CREATE INDEX typed_pairs_by_pair ON typed_pairs (sender, receiver, transactions);
        CREATE TABLE pairs (
            sender TEXT NOT NULL,
            receiver TEXT NOT NULL,
            transactions INTEGER NOT NULL,
            PRIMARY KEY (sender, receiver)
        ) WITHOUT ROWID;
        INSERT INTO pairs
        SELECT sender, receiver, SUM(transactions)
        FROM typed_pairs GROUP BY sender, receiver;
        CREATE INDEX pairs_by_receiver ON pairs (receiver, transactions);

        CREATE TABLE accounts (
            account TEXT PRIMARY KEY,
            out_degree INTEGER NOT NULL DEFAULT 0,
            in_degree INTEGER NOT NULL DEFAULT 0,
            distinct_recipients INTEGER NOT NULL DEFAULT 0,
            distinct_senders INTEGER NOT NULL DEFAULT 0
        ) WITHOUT ROWID;
        INSERT INTO accounts (account, out_degree, distinct_recipients)
        SELECT sender, SUM(transactions), COUNT(*) FROM pairs GROUP BY sender;
        INSERT INTO accounts (account, in_degree, distinct_senders)
        SELECT receiver, SUM(transactions), COUNT(*) FROM pairs GROUP BY receiver
        ON CONFLICT (account) DO UPDATE SET
            in_degree = excluded.in_degree,
            distinct_senders = excluded.distinct_senders;
    """)


def account_totals(database, total):
    row = database.execute("""
        SELECT COUNT(*) AS unique_accounts,
               COUNT(CASE WHEN out_degree > 0 THEN 1 END) AS unique_senders,
               COUNT(CASE WHEN in_degree > 0 THEN 1 END) AS unique_receivers,
               COUNT(CASE WHEN out_degree > 0 AND in_degree > 0 THEN 1 END) AS both,
               COUNT(CASE WHEN in_degree = 0 THEN 1 END) AS sender_only,
               COUNT(CASE WHEN out_degree = 0 THEN 1 END) AS receiver_only
        FROM accounts
    """).fetchone()
    counts = {"total_transactions": total, **dict(row)}
    both = counts["both"]
    sender_only = counts["sender_only"]
    receiver_only = counts["receiver_only"]
    if (counts["unique_accounts"] != sender_only + receiver_only + both
            or counts["unique_senders"] != sender_only + both
            or counts["unique_receivers"] != receiver_only + both):
        raise ValueError("Account connectivity totals failed the consistency checks.")
    unique_accounts = counts["unique_accounts"]
    counts["both_percentage"] = 100 * both / unique_accounts if unique_accounts else 0.0
    return counts


def pair_totals(database):
    return dict(database.execute("""
        SELECT COUNT(*) AS unique_directed_pairs,
               COUNT(CASE WHEN transactions > 1 THEN 1 END) AS repeated_directed_pairs,
               COALESCE(SUM(transactions - 1), 0) AS transactions_beyond_first,
               COALESCE(MAX(transactions), 0) AS max_transactions_per_directed_pair,
               COALESCE(SUM(CASE WHEN sender = receiver THEN transactions END), 0)
                   AS self_transfer_transactions,
               (
                   SELECT COUNT(*) FROM pairs AS forward
                   WHERE forward.sender < forward.receiver
                     AND EXISTS (
                         SELECT 1 FROM pairs AS reverse
                         WHERE reverse.sender = forward.receiver
                           AND reverse.receiver = forward.sender
                     )
               ) AS reciprocal_unordered_pairs
        FROM pairs
    """).fetchone())


def scoped_connectivity(database, transaction_types):
    placeholders = ", ".join("?" for _ in transaction_types)
    # Group across the selected types before counting distinct directed pairs.
    # Group role markers by account to measure overlap within this scope.
    return tuple(database.execute(f"""
        WITH selected_pairs AS MATERIALIZED (
            SELECT sender, receiver, SUM(transactions) AS transactions
            FROM typed_pairs WHERE transaction_type IN ({placeholders})
            GROUP BY sender, receiver
        ),
        roles AS (
            SELECT sender AS account, 1 AS sends, 0 AS receives
            FROM selected_pairs GROUP BY sender
            UNION ALL
            SELECT receiver, 0, 1 FROM selected_pairs GROUP BY receiver
        ),
        accounts_in_scope AS (
            SELECT MAX(sends) AS sends, MAX(receives) AS receives FROM roles GROUP BY account
        )
        SELECT COALESCE((SELECT SUM(transactions) FROM selected_pairs), 0),
               COALESCE(SUM(sends), 0), COALESCE(SUM(receives), 0),
               COUNT(CASE WHEN sends = 1 AND receives = 1 THEN 1 END),
               (SELECT COUNT(*) FROM selected_pairs),
               COALESCE((
                   SELECT SUM(transactions) FROM selected_pairs WHERE sender = receiver
               ), 0)
        FROM accounts_in_scope
    """, transaction_types).fetchone())


def write_reports(database, total, output_dir):
    print("Aggregating account connectivity, degrees, and directed pairs.", flush=True)
    accounts = account_totals(database, total)
    pairs = pair_totals(database)

    degree_reports = [
        ("in_degree_distribution", "in_degree", ""),
        ("out_degree_distribution", "out_degree", ""),
        ("distinct_recipient_distribution", "distinct_recipients",
         "WHERE out_degree > 0"),
        ("distinct_sender_distribution", "distinct_senders",
         "WHERE in_degree > 0"),
    ]
    tables = {
        "account_connectivity": (list(accounts), [tuple(accounts.values())]),
        "transaction_pair_summary": (list(pairs), [tuple(pairs.values())]),
    }
    maxima = {}
    for report, column, condition in degree_reports:
        rows = database.execute(f"""
            SELECT {column}, COUNT(*) FROM accounts {condition}
            GROUP BY {column} ORDER BY {column}
        """).fetchall()
        tables[report] = ([column, "account_count"], rows)
        maxima[f"maximum_{column}"] = rows[-1][0] if rows else 0

    fanout_counts = database.execute("""
        SELECT COUNT(CASE WHEN distinct_recipients >= 2 THEN 1 END),
               COUNT(CASE WHEN distinct_recipients >= 3 THEN 1 END),
               COUNT(CASE WHEN distinct_recipients >= 5 THEN 1 END),
               COUNT(CASE WHEN distinct_recipients >= 10 THEN 1 END)
        FROM accounts
    """).fetchone()
    fanout = list(zip(FANOUT_THRESHOLDS, fanout_counts))
    tables["fanout_thresholds"] = (["minimum_distinct_recipients", "account_count"], fanout)

    prefix_counts = {
        row[0]: tuple(row[1:]) for row in database.execute("""
            SELECT CASE SUBSTR(account, 1, 1)
                       WHEN 'C' THEN 'C' WHEN 'M' THEN 'M' ELSE 'Other'
                   END AS prefix,
                   COUNT(*),
                   COUNT(CASE WHEN out_degree > 0 THEN 1 END),
                   COUNT(CASE WHEN in_degree > 0 THEN 1 END)
            FROM accounts GROUP BY prefix
        """)
    }
    prefix_rows = [(prefix, *prefix_counts.get(prefix, (0, 0, 0))) for prefix in ("C", "M", "Other")]
    prefix_columns = ["prefix", "unique_accounts", "unique_senders", "unique_receivers"]
    tables["account_prefix_distribution"] = (prefix_columns, prefix_rows)

    transaction_types = [
        row[0] for row in database.execute(
            "SELECT DISTINCT transaction_type FROM typed_pairs ORDER BY transaction_type"
        )
    ]
    type_results = {}
    for transaction_type in transaction_types:
        print(f"Aggregating transaction type {transaction_type}.", flush=True)
        type_results[transaction_type] = scoped_connectivity(database, (transaction_type,))

    print("Aggregating the combined TRANSFER and CASH_OUT scope.", flush=True)
    scope_rows = [
        ("All transaction types", total, accounts["unique_senders"], accounts["unique_receivers"],
         accounts["both"], pairs["unique_directed_pairs"], pairs["self_transfer_transactions"]),
        ("TRANSFER only", *type_results.get("TRANSFER", (0,) * len(SCOPE_COLUMNS))),
        ("TRANSFER and CASH_OUT", *scoped_connectivity(database, ("TRANSFER", "CASH_OUT"))),
    ]
    tables["connectivity_by_transaction_type"] = (
        ["transaction_type", *SCOPE_COLUMNS],
        [(transaction_type, *stats) for transaction_type, stats in type_results.items()],
    )
    tables["connectivity_by_scope"] = (["scope", *SCOPE_COLUMNS], scope_rows)

    summary = {
        "account_connectivity": accounts,
        "degree_maxima": maxima,
        "fanout_thresholds": dict(fanout),
        "transaction_pairs": pairs,
        "account_prefixes": [dict(zip(prefix_columns, row)) for row in prefix_rows],
        "connectivity_by_scope": [dict(zip(["scope", *SCOPE_COLUMNS], row)) for row in scope_rows],
        "definitions": {
            "both_percentage": "Percentage of all unique accounts that both send and receive.",
            "transaction_degree": "In-degree counts received transactions and out-degree counts "
                                  "sent transactions. Both distributions include zero-degree accounts.",
            "distinct_neighbor_degree": "Counts unique recipients per sender or unique senders "
                                        "per receiver. Each distribution includes only its stated role.",
            "self_transfers": "Contribute once to each degree and once to each distinct neighbor count.",
            "repeated_directed_pairs": "Ordered account pairs with more than one transaction.",
            "transactions_beyond_first": "Sum of pair transaction counts minus one per directed pair.",
            "reciprocal_unordered_pairs": "Pairs of different accounts with transactions in both directions.",
            "account_prefix": "Case-sensitive first character, grouped as C, M, or Other. Sender "
                              "and receiver columns count unique accounts in each respective role.",
            "sender_receiver_overlap": "Unique accounts appearing in both roles within the stated scope.",
        },
    }

    print(f"Writing connectivity reports to {output_dir}.", flush=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "connectivity_summary.json").open("w", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")
    for name, (columns, rows) in tables.items():
        with (output_dir / f"{name}.csv").open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(columns)
            writer.writerows(rows)
    return accounts, pairs


def analyze_connectivity(dataset_path, output_dir, processed_dir, chunk_size, expected_transactions):
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")
    processed_dir.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with TemporaryDirectory(prefix="connectivity-", dir=processed_dir) as directory:
            temporary_path = Path(directory)
            with closing(sqlite3.connect(temporary_path / "connectivity.sqlite3")) as database:
                database.row_factory = sqlite3.Row
                # Keep large intermediate sorts on disk and cap the main page cache at 64 MiB.
                database.execute("PRAGMA temp_store = FILE")
                database.execute("PRAGMA cache_size = -65536")
                total = ingest_transactions(database, dataset_path, chunk_size, expected_transactions)
                build_graph_tables(database)
                accounts, pairs = write_reports(database, total, output_dir)
    except (Exception, KeyboardInterrupt):
        if temporary_path is not None:
            if temporary_path.exists():
                print(f"Temporary SQLite files may remain in {temporary_path}.", flush=True)
            else:
                print("Temporary SQLite files were removed.", flush=True)
        raise

    print(f"Processed {total:,} transactions across {accounts['unique_accounts']:,} accounts.")
    print(f"Directed pairs {pairs['unique_directed_pairs']:,} | "
          f"Repeated pairs {pairs['repeated_directed_pairs']:,} | "
          f"Self-transfers {pairs['self_transfer_transactions']:,}")
    print(f"Reports saved to {output_dir}. Temporary SQLite files removed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        help="CSV rows per chunk (default: %(default)s)")
    args = parser.parse_args()
    if args.chunk_size <= 0:
        parser.error("--chunk-size must be a positive integer")
    try:
        analyze_connectivity(DATASET_PATH, OUTPUT_DIR, PROCESSED_DIR,
                             args.chunk_size, EXPECTED_TRANSACTIONS)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Connectivity analysis failed: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Connectivity analysis interrupted.\n")


if __name__ == "__main__":
    main()
