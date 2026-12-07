"""Load a validated augmented PaySim dataset into empty PostgreSQL tables."""

import argparse
import csv
import json
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import psycopg
from dotenv import dotenv_values
from psycopg import sql
from psycopg.rows import dict_row

if __package__:
    from .sample_dataset import publish_outputs
    from .validate_dataset import (
        DEFAULT_SIZE, PROJECT_ROOT, Transaction, disk_backed_accounts, extract_unique_accounts,
        iter_validated_transactions, resolve_dataset_paths, validate_dataset,
    )
else:
    from sample_dataset import publish_outputs
    from validate_dataset import (
        DEFAULT_SIZE, PROJECT_ROOT, Transaction, disk_backed_accounts, extract_unique_accounts,
        iter_validated_transactions, resolve_dataset_paths, validate_dataset,
    )


TRANSACTION_COLUMNS = (
    "transaction_id", "step", "transaction_type", "amount", "sender_id", "sender_old_balance",
    "sender_new_balance", "receiver_id", "receiver_old_balance", "receiver_new_balance",
    "is_fraud", "is_flagged_fraud", "data_source",
)
NULL_COLUMNS = {
    "sender_old_balance": "oldbalanceOrg", "sender_new_balance": "newbalanceOrig",
    "receiver_old_balance": "oldbalanceDest", "receiver_new_balance": "newbalanceDest",
    "is_fraud": "isFraud", "is_flagged_fraud": "isFlaggedFraud",
}


class PostgreSQLImportError(RuntimeError):
    """An import failure that can be reported without exposing driver details."""


def load_connection_settings(env_path: Path) -> dict[str, str | int]:
    if not env_path.is_file():
        raise ValueError("PostgreSQL configuration file .env was not found.")
    entries = dotenv_values(env_path, interpolate=False)
    names = {
        "host": "POSTGRES_HOST", "port": "POSTGRES_PORT", "dbname": "POSTGRES_DB",
        "user": "POSTGRES_USER", "password": "POSTGRES_PASSWORD",
    }
    settings = {}
    for key, variable in names.items():
        value = entries.get(variable)
        if value is None or not value.strip():
            raise ValueError(f"Missing PostgreSQL setting {variable}.")
        settings[key] = value if key == "password" else value.strip()

    port = settings["port"]
    if not (port.isascii() and port.isdecimal() and len(port) <= 5 and 1 <= int(port) <= 65535):
        raise ValueError("POSTGRES_PORT must be an integer from 1 to 65535.")
    settings["port"] = int(port)
    return settings


def transaction_row(transaction: Transaction) -> tuple:
    """Map the validated values directly to the COPY columns, including Decimal and None."""
    return tuple(getattr(transaction, column) for column in TRANSACTION_COLUMNS)


def _verify_target(cursor, settings):
    cursor.execute("""
        SELECT current_database() AS database_name, current_user AS role_name,
               current_setting('server_version') AS database_version
    """)
    identity = cursor.fetchone()
    if identity["database_name"] != settings["dbname"] or identity["role_name"] != settings["user"]:
        raise PostgreSQLImportError("Connected database or role does not match the PostgreSQL configuration.")

    cursor.execute("""
        SELECT c.relname, n.nspname
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.oid IN (to_regclass(%s), to_regclass(%s)) AND c.relkind = 'r'
    """, ("accounts", "transactions"))
    tables = {row["relname"]: row["nspname"] for row in cursor.fetchall()}
    if tables.keys() != {"accounts", "transactions"} or tables["accounts"] != tables["transactions"]:
        raise PostgreSQLImportError("Required tables accounts and transactions must exist in the same schema.")
    accounts = sql.Identifier(tables["accounts"], "accounts")
    transactions = sql.Identifier(tables["transactions"], "transactions")
    # Serialize import attempts and block writers until the empty check and load finish.
    cursor.execute(sql.SQL("LOCK TABLE {}, {} IN SHARE ROW EXCLUSIVE MODE").format(accounts, transactions))
    cursor.execute(sql.SQL("""
        SELECT EXISTS (SELECT 1 FROM {}) AS has_accounts,
               EXISTS (SELECT 1 FROM {}) AS has_transactions
    """).format(accounts, transactions))
    existing = cursor.fetchone()
    if existing["has_accounts"] or existing["has_transactions"]:
        raise PostgreSQLImportError("Import requires empty accounts and transactions tables.")
    return identity["database_version"], accounts, transactions


def _copy_statement(table, columns):
    return sql.SQL("COPY {} ({}) FROM STDIN").format(
        table, sql.SQL(", ").join(map(sql.Identifier, columns)),
    )


def _read_import_statistics(cursor, accounts, transactions):
    cursor.execute(sql.SQL("""
        SELECT (SELECT count(*) FROM {accounts}) AS account_count,
               count(*) AS transaction_count,
               count(DISTINCT t.transaction_id) AS unique_transaction_ids,
               count(*) FILTER (WHERE t.data_source = 'paysim') AS paysim,
               count(*) FILTER (WHERE t.data_source = 'synthetic') AS synthetic,
               count(*) FILTER (WHERE t.data_source = 'paysim' AND t.is_fraud = 1) AS paysim_positive,
               count(*) FILTER (WHERE t.data_source = 'paysim' AND t.is_fraud = 0) AS paysim_negative,
               count(*) FILTER (WHERE t.is_fraud IS NULL) AS unavailable,
               count(*) FILTER (WHERE t.sender_old_balance IS NULL) AS sender_old_balance,
               count(*) FILTER (WHERE t.sender_new_balance IS NULL) AS sender_new_balance,
               count(*) FILTER (WHERE t.receiver_old_balance IS NULL) AS receiver_old_balance,
               count(*) FILTER (WHERE t.receiver_new_balance IS NULL) AS receiver_new_balance,
               count(*) FILTER (WHERE t.is_fraud IS NULL) AS is_fraud,
               count(*) FILTER (WHERE t.is_flagged_fraud IS NULL) AS is_flagged_fraud,
               count(*) FILTER (WHERE sender.account_id IS NULL) AS orphan_senders,
               count(*) FILTER (WHERE receiver.account_id IS NULL) AS orphan_receivers
        FROM {transactions} AS t
        LEFT JOIN {accounts} AS sender ON sender.account_id = t.sender_id
        LEFT JOIN {accounts} AS receiver ON receiver.account_id = t.receiver_id
    """).format(accounts=accounts, transactions=transactions))
    counts = cursor.fetchone()
    cursor.execute(sql.SQL("""
        SELECT transaction_type, count(*) AS count FROM {} GROUP BY transaction_type
    """).format(transactions))
    null_counts = {column: counts[column] for column in NULL_COLUMNS}
    return {
        "imported_account_count": counts["account_count"],
        "imported_transaction_count": counts["transaction_count"],
        "unique_transaction_ids": counts["unique_transaction_ids"],
        "provenance_counts": {source: counts[source] for source in ("paysim", "synthetic")},
        "fraud_label_counts": {label: counts[label] for label in ("paysim_positive", "paysim_negative", "unavailable")},
        "null_attribute_counts": null_counts,
        "total_intentional_nulls": sum(null_counts.values()),
        "transaction_type_counts": dict(sorted((row["transaction_type"], row["count"]) for row in cursor.fetchall())),
        "referential_integrity": {"orphan_senders": counts["orphan_senders"],
                                  "orphan_receivers": counts["orphan_receivers"]},
    }


def _verify_statistics(actual, validated, transaction_types):
    expected = {
        "imported_account_count": validated["account_counts"]["total"],
        "imported_transaction_count": validated["transaction_counts"]["total"],
        "unique_transaction_ids": validated["unique_transaction_ids"],
        "provenance_counts": {source: validated["transaction_counts"][source] for source in ("paysim", "synthetic")},
        "fraud_label_counts": validated["fraud_labels"],
        "null_attribute_counts": {
            db_column: validated["missing_attributes"]["intentional_by_column"][csv_column]
            for db_column, csv_column in NULL_COLUMNS.items()
        },
        "total_intentional_nulls": validated["missing_attributes"]["intentional_total"],
        "transaction_type_counts": dict(transaction_types),
        "referential_integrity": {"orphan_senders": 0, "orphan_receivers": 0},
    }
    for name, value in expected.items():
        if actual[name] != value:
            raise PostgreSQLImportError(f"Import verification failed for {name}. Expected {value}, found {actual[name]}.")


def import_postgresql(size: int = DEFAULT_SIZE, project_root: Path = PROJECT_ROOT) -> Path:
    dataset_path, preparation_report = resolve_dataset_paths(size, project_root)
    destination = project_root / "results/import/postgresql" / f"{dataset_path.stem}_import.json"
    if destination.exists() or destination.is_symlink():
        raise PostgreSQLImportError("The PostgreSQL import report already exists.")

    dataset = validate_dataset(dataset_path, preparation_report)
    disk_staging = size >= 1_000_000
    account_ids = None if disk_staging else extract_unique_accounts(iter_validated_transactions(dataset))
    settings = load_connection_settings(project_root / ".env")
    transaction_types: Counter[str] = Counter()
    started = perf_counter()
    phase = "connection"
    try:
        with psycopg.connect(**settings, autocommit=True, row_factory=dict_row) as connection:
            with connection.transaction(), connection.cursor() as cursor:
                phase = "target verification"
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                version, accounts, transactions = _verify_target(cursor, settings)

                phase = "account COPY"
                account_started = perf_counter()
                ordered_accounts = disk_backed_accounts(dataset) if disk_staging else nullcontext(sorted(account_ids))
                del account_ids
                with ordered_accounts as ids:
                    with cursor.copy(_copy_statement(accounts, ("account_id",))) as copy:
                        for account in ids:
                            copy.write_row((account,))
                account_elapsed = perf_counter() - account_started

                phase = "transaction COPY"
                transaction_started = perf_counter()
                with cursor.copy(_copy_statement(transactions, TRANSACTION_COLUMNS)) as copy:
                    for transaction in iter_validated_transactions(dataset):
                        copy.write_row(transaction_row(transaction))
                        transaction_types[transaction.transaction_type] += 1
                transaction_elapsed = perf_counter() - transaction_started

                phase = "post-import verification"
                verification_started = perf_counter()
                statistics = _read_import_statistics(cursor, accounts, transactions)
                _verify_statistics(statistics, dataset.summary, transaction_types)
                verification_elapsed = perf_counter() - verification_started
                phase = "commit"
            total_elapsed = perf_counter() - started
            phase = "connection close after successful commit"
    except psycopg.Error as error:
        # Driver diagnostics can contain connection settings or input values.
        state = f" (SQLSTATE {error.sqlstate})" if error.sqlstate else ""
        detail = " Verify the database state before retrying." if phase.startswith(("commit", "connection close")) else ""
        raise PostgreSQLImportError(f"PostgreSQL failed during {phase}{state}.{detail}") from None

    report = {
        "status": "committed",
        "database_engine": "PostgreSQL",
        "database_version": version,
        "database_name": settings["dbname"],
        "dataset_filename": dataset.path.name,
        "dataset_sha256": dataset.sha256,
        "import_method": "Psycopg 3 COPY FROM STDIN with write_row in a single transaction",
        **statistics,
        "timing_seconds": {"account_load": account_elapsed, "transaction_load": transaction_elapsed,
                           "verification": verification_elapsed, "total_import": total_elapsed},
        "timing_boundaries": {
            "account_load": ("Disk account staging, COPY setup, row writes, and COPY completion." if disk_staging
                             else "Account COPY setup, sorting, row writes, and COPY completion."),
            "transaction_load": "Transaction COPY setup, CSV digest recheck, parsing, row writes, and COPY completion.",
            "verification": "Post-load database statistics and comparison against validated input.",
            "total_import": ("Connection opening through commit, including disk account staging. "
                             "Excludes dataset preflight, configuration loading, and report publication."
                             if disk_staging else "From connection opening through commit. Excludes dataset preflight, "
                             "account extraction, configuration loading, and report publication."),
        },
    }
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="postgresql-import-", dir=destination.parent) as directory:
            staged = Path(directory) / destination.name
            staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            publish_outputs([(staged, destination)], overwrite=False)
    except OSError as error:
        raise PostgreSQLImportError("Database import committed, but the import report could not be published.") from error
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="prepared background sample size (default: %(default)s)")
    args = parser.parse_args()
    try:
        destination = import_postgresql(args.size, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, csv.Error, PostgreSQLImportError) as error:
        parser.exit(1, f"PostgreSQL import failed: {error}\n")
    print(f"PostgreSQL import committed. Report saved to {destination}.")


if __name__ == "__main__":
    main()
