"""Compare every prepared transaction and account with both imported databases.

Run while neither database has concurrent writers. This verifier holds the
development dataset and database records in memory for exact comparison.
"""

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from itertools import batched
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import psycopg
from neo4j import READ_ACCESS, GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError
from psycopg.rows import dict_row

if __package__:
    from .import_neo4j import PENDING_IMPORT, load_connection_settings as load_neo4j_settings
    from .import_postgresql import TRANSACTION_COLUMNS, load_connection_settings as load_postgresql_settings
    from .benchmark_connections import neo4j_reader, postgres_reader
    from .sample_dataset import publish_outputs
    from .validate_dataset import (
        DEFAULT_SIZE, NEO4J_SCALE, PROJECT_ROOT, extract_unique_accounts, iter_validated_transactions,
        resolve_dataset_paths, to_neo4j_scaled_integer, validate_dataset,
    )
else:
    from import_neo4j import PENDING_IMPORT, load_connection_settings as load_neo4j_settings
    from import_postgresql import TRANSACTION_COLUMNS, load_connection_settings as load_postgresql_settings
    from benchmark_connections import neo4j_reader, postgres_reader
    from sample_dataset import publish_outputs
    from validate_dataset import (
        DEFAULT_SIZE, NEO4J_SCALE, PROJECT_ROOT, extract_unique_accounts, iter_validated_transactions,
        resolve_dataset_paths, to_neo4j_scaled_integer, validate_dataset,
    )


ENDPOINT_FIELDS = {"sender_id", "receiver_id"}
MONEY_FIELDS = {"amount", "sender_old_balance", "sender_new_balance", "receiver_old_balance", "receiver_new_balance"}
LABEL_FIELDS = {"is_fraud", "is_flagged_fraud"}
OPTIONAL_FIELDS = (MONEY_FIELDS - {"amount"}) | LABEL_FIELDS
GRAPH_PROPERTIES = set(TRANSACTION_COLUMNS) - ENDPOINT_FIELDS
MAX_EXAMPLES = 5
INVALID = object()


class EquivalenceError(RuntimeError):
    """Verification could not be completed."""


@dataclass
class SourceRecords:
    accounts: set[str]
    transactions: dict[str, dict]
    issues: dict[str, int]
    invalid_fields: dict[str, int]
    examples: list[dict]


def _example(examples, **details):
    if len(examples) < MAX_EXAMPLES:
        examples.append(details)


def _identifier_is_valid(value):
    return type(value) is str and bool(value.strip())


def _normalize_value(field, value, source):
    if value is None:
        return None
    if field in MONEY_FIELDS:
        if source == "neo4j":
            return value if type(value) is int and -(2 ** 63) <= value < 2 ** 63 else INVALID
        if not isinstance(value, Decimal):
            return INVALID
        try:
            return to_neo4j_scaled_integer(value)
        except ValueError:
            return INVALID
    if field == "step" or field in LABEL_FIELDS:
        return value if type(value) is int else INVALID
    return value if _identifier_is_valid(value) else INVALID


def _index_source(source, account_rows, transaction_rows):
    accounts = set()
    transactions = {}
    issues = dict.fromkeys((
        "invalid_account_identifiers", "duplicate_account_identifiers",
        "invalid_transaction_identifiers", "duplicate_transaction_identifiers",
        "unexpected_nodes", "nodes_with_unexpected_labels", "nodes_with_unexpected_properties",
        "unexpected_relationship_types", "relationships_with_unexpected_properties",
    ), 0)
    invalid = dict.fromkeys(TRANSACTION_COLUMNS, 0)
    examples = []

    def flag(kind, **details):
        issues[kind] += 1
        _example(examples, kind=kind, **details)

    for number, row in enumerate(account_rows, start=1):
        if source == "neo4j":
            labels, properties = set(row["labels"]), row["properties"]
            if "Account" not in labels:
                flag("unexpected_nodes", record=number)
            if labels - {"Account"}:
                flag("nodes_with_unexpected_labels", record=number, labels=sorted(labels - {"Account"}))
            if properties.keys() - {"account_id"}:
                flag("nodes_with_unexpected_properties", record=number)
            identifier = properties.get("account_id")
        else:
            identifier = row
        if not _identifier_is_valid(identifier):
            flag("invalid_account_identifiers", record=number)
        elif identifier in accounts:
            flag("duplicate_account_identifiers", account_id=identifier)
        else:
            accounts.add(identifier)

    for number, row in enumerate(transaction_rows, start=1):
        if source == "neo4j":
            if row["relationship_type"] != "TRANSFERRED_TO":
                flag("unexpected_relationship_types", record=number)
            properties = row["properties"]
            if properties.keys() - GRAPH_PROPERTIES:
                flag("relationships_with_unexpected_properties", record=number)
            fields = {**properties, "sender_id": row["sender_id"], "receiver_id": row["receiver_id"]}
        else:
            fields = row
        identifier = fields.get("transaction_id")
        if not _identifier_is_valid(identifier):
            flag("invalid_transaction_identifiers", record=number)
        elif identifier in transactions:
            flag("duplicate_transaction_identifiers", transaction_id=identifier)
        normalized = {}
        for field in TRANSACTION_COLUMNS:
            value = _normalize_value(field, fields.get(field), source)
            explicit_graph_null = source == "neo4j" and field in GRAPH_PROPERTIES and field in fields
            if value is INVALID or (value is None and (field not in OPTIONAL_FIELDS or explicit_graph_null)):
                invalid[field] += 1
                _example(examples, kind="invalid_or_missing_field", field=field, record=number)
            normalized[field] = value
        if _identifier_is_valid(identifier):
            transactions.setdefault(identifier, normalized)

    return SourceRecords(accounts, transactions, issues, invalid, examples)


def _membership(left, right):
    missing = left - right
    extra = right - left
    return {"missing": len(missing), "extra": len(extra),
            "missing_examples": sorted(missing)[:MAX_EXAMPLES], "extra_examples": sorted(extra)[:MAX_EXAMPLES]}


def compare_sources(csv_transactions, postgres_accounts, postgres_transactions, neo4j_nodes, neo4j_relationships):
    """Compare records independently of database connections or result types."""
    expected = list(csv_transactions)
    sources = {
        "csv": _index_source("csv", extract_unique_accounts(expected),
                             ({column: getattr(tx, column) for column in TRANSACTION_COLUMNS} for tx in expected)),
        "postgresql": _index_source("postgresql", postgres_accounts, postgres_transactions),
        "neo4j": _index_source("neo4j", neo4j_nodes, neo4j_relationships),
    }
    diagnostics = {
        name: {"unique_accounts": len(source.accounts), "unique_transactions": len(source.transactions),
               "issues": source.issues, "invalid_field_counts": source.invalid_fields, "examples": source.examples}
        for name, source in sources.items()
    }
    passed = not any(any(source.issues.values()) or any(source.invalid_fields.values()) for source in sources.values())
    account_comparisons = {}
    transaction_comparisons = {}
    for (left_name, left), (right_name, right) in combinations(sources.items(), 2):
        pair = f"{left_name}_vs_{right_name}"
        account = _membership(left.accounts, right.accounts)
        account_comparisons[pair] = account
        transaction = _membership(left.transactions.keys(), right.transactions.keys())
        mismatches = dict.fromkeys(TRANSACTION_COLUMNS, 0)
        counts = dict.fromkeys(("mismatched_transactions", "endpoint_mismatches", "reversed_endpoints",
                                "attribute_mismatches", "monetary_mismatches", "missing_attribute_mismatches"), 0)
        examples = []
        for identifier in sorted(left.transactions.keys() & right.transactions.keys()):
            lrow, rrow = left.transactions[identifier], right.transactions[identifier]
            differing = [field for field in TRANSACTION_COLUMNS if lrow[field] != rrow[field]]
            if not differing:
                continue
            _example(examples, transaction_id=identifier, fields=differing)
            for field in differing:
                mismatches[field] += 1
            changed = set(differing)
            counts["mismatched_transactions"] += 1
            counts["endpoint_mismatches"] += bool(changed & ENDPOINT_FIELDS)
            counts["reversed_endpoints"] += (
                ENDPOINT_FIELDS <= changed
                and lrow["sender_id"] == rrow["receiver_id"] and lrow["receiver_id"] == rrow["sender_id"]
            )
            counts["attribute_mismatches"] += bool(changed - ENDPOINT_FIELDS)
            counts["monetary_mismatches"] += bool(changed & MONEY_FIELDS)
            counts["missing_attribute_mismatches"] += any(
                (lrow[field] is None) != (rrow[field] is None) for field in changed - ENDPOINT_FIELDS
            )
        transaction_comparisons[pair] = {
            **transaction, **counts, "per_field_mismatches": mismatches, "mismatch_examples": examples,
        }
        if account["missing"] or account["extra"] or transaction["missing"] or transaction["extra"] or examples:
            passed = False
    return {"status": "passed" if passed else "failed", "sources": diagnostics,
            "account_comparisons": account_comparisons, "transaction_comparisons": transaction_comparisons}


def read_postgresql(settings):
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
                    raise EquivalenceError("Connected PostgreSQL database or role differs from the configuration.")
                cursor.execute("SELECT account_id FROM accounts ORDER BY account_id")
                accounts = [row["account_id"] for row in cursor.fetchall()]
                # The column list is a constant shared with the PostgreSQL importer.
                cursor.execute(f"SELECT {', '.join(TRANSACTION_COLUMNS)} FROM transactions ORDER BY transaction_id")
                transactions = cursor.fetchall()
    except psycopg.Error:
        raise EquivalenceError("PostgreSQL read-only retrieval failed.") from None
    return ({key: identity[key] for key in ("database_name", "database_version")}, accounts, transactions)


def read_neo4j(settings):
    try:
        with GraphDatabase.driver(settings["uri"], auth=(settings["user"], settings["password"])) as driver:
            with driver.session(database=settings["database"], default_access_mode=READ_ACCESS) as session:
                with session.begin_transaction() as transaction:
                    name = transaction.run("CALL db.info() YIELD name RETURN name").single(strict=True)["name"]
                    if name != settings["database"]:
                        raise EquivalenceError("Connected Neo4j database differs from the configuration.")
                    version = transaction.run("""
                        CALL dbms.components() YIELD name, versions
                        WHERE name <> 'Cypher'
                        RETURN versions[0] AS version
                    """).single(strict=True)["version"]
                    nodes = transaction.run("""
                        MATCH (node)
                        RETURN labels(node) AS labels, properties(node) AS properties
                        ORDER BY elementId(node)
                    """).data()
                    relationships = transaction.run("""
                        MATCH (sender)-[r]->(receiver)
                        RETURN type(r) AS relationship_type, properties(r) AS properties,
                               sender.account_id AS sender_id, receiver.account_id AS receiver_id
                        ORDER BY elementId(r)
                    """).data()
    except (Neo4jError, DriverError):
        raise EquivalenceError("Neo4j read-only retrieval failed.") from None
    return ({"database_name": name, "database_version": version}, nodes, relationships)


def verify_import_reports(results: Path, dataset) -> dict[str, dict]:
    pending = results / PENDING_IMPORT
    if pending.exists() or pending.is_symlink():
        raise EquivalenceError("An unfinished Neo4j import blocks verification and benchmarking until authorized reset.")
    reports = {}
    for engine, display_name in (("postgresql", "PostgreSQL"), ("neo4j", "Neo4j")):
        path = results / "import" / engine / f"{dataset.path.stem}_import.json"
        report = json.loads(path.read_bytes())
        if (report.get("status") != "committed" or report.get("database_engine") != display_name
                or report.get("dataset_filename") != dataset.path.name
                or report.get("dataset_sha256") != dataset.sha256):
            raise EquivalenceError(f"{display_name} import report does not match the validated dataset and SHA-256.")
        reports[engine] = report
    return reports


def _ledger_record(fields, source):
    values = []
    for name in TRANSACTION_COLUMNS:
        value = _normalize_value(name, fields.get(name), source)
        if value is INVALID or (value is None and name not in OPTIONAL_FIELDS):
            raise EquivalenceError(f"Invalid {source} field {name}.")
        values.append(value)
    return values[0], json.dumps(values[1:], separators=(",", ":"), ensure_ascii=False)


def _mark_verified(ledger, table, source, rows):
    # Each exact match can change its source flag only once. A duplicate, extra,
    # or mismatching payload therefore reduces the number of updated rows.
    predicate = "id = ?" if table == "accounts" else "id = ? AND payload = ?"
    for batch in batched(rows, 5000):
        changed = ledger.executemany(
            f"UPDATE {table} SET {source} = 1 WHERE {predicate} AND {source} = 0", batch,
        ).rowcount
        if changed != len(batch):
            raise EquivalenceError(f"{source} {table} contains an extra, duplicate, or mismatching record.")
    if ledger.execute(f"SELECT 1 FROM {table} WHERE {source} = 0 LIMIT 1").fetchone():
        raise EquivalenceError(f"{source} {table} is missing validated records.")


def _graph_accounts(records):
    for node in records:
        props = node["properties"]
        if node["labels"] != ["Account"] or set(props) != {"account_id"} or not _identifier_is_valid(props["account_id"]):
            raise EquivalenceError("Neo4j contains an unexpected node or account identifier.")
        yield (props["account_id"],)


def _graph_records(records):
    for row in records:
        props = row["properties"]
        if (row["relationship_type"] != "TRANSFERRED_TO" or props.keys() - GRAPH_PROPERTIES
                or any(value is None for value in props.values())):
            raise EquivalenceError("Neo4j contains an unexpected relationship type or property.")
        yield _ledger_record({**props, "sender_id": row["sender_id"], "receiver_id": row["receiver_id"]}, "neo4j")


def _compare_on_disk(dataset, project_root, imports):
    """Stream both databases through an exact temporary SQLite ledger."""
    with TemporaryDirectory(prefix="database-equivalence-") as folder, closing(
        sqlite3.connect(Path(folder) / "records.sqlite3")
    ) as ledger:
        ledger.execute("PRAGMA cache_size = -32768")
        ledger.executescript("""
            CREATE TABLE accounts (id TEXT PRIMARY KEY, postgresql INTEGER DEFAULT 0,
                                   neo4j INTEGER DEFAULT 0) WITHOUT ROWID;
            CREATE TABLE transactions (id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                                       postgresql INTEGER DEFAULT 0, neo4j INTEGER DEFAULT 0) WITHOUT ROWID;
        """)
        with ledger:
            for batch in batched(iter_validated_transactions(dataset), 5000):
                ledger.executemany("INSERT OR IGNORE INTO accounts (id) VALUES (?)",
                                   ((account,) for tx in batch for account in (tx.sender_id, tx.receiver_id)))
                ledger.executemany("INSERT INTO transactions (id,payload) VALUES (?,?)", (
                    _ledger_record({column: getattr(tx, column) for column in TRANSACTION_COLUMNS}, "csv")
                    for tx in batch
                ))
        identities = {}
        with postgres_reader(project_root) as (name, version, connection, _), ledger:
            if name != imports["postgresql"]["database_name"]:
                raise EquivalenceError("PostgreSQL database differs from the import report.")
            identities["postgresql"] = {"engine": "PostgreSQL", "database_name": name, "database_version": version}
            with connection.cursor(name="verify_accounts") as cursor:
                cursor.execute("SELECT account_id FROM accounts")
                _mark_verified(ledger, "accounts", "postgresql", ((row["account_id"],) for row in cursor))
            with connection.cursor(name="verify_transactions") as cursor:
                cursor.execute(f"SELECT {', '.join(TRANSACTION_COLUMNS)} FROM transactions")
                _mark_verified(ledger, "transactions", "postgresql", (_ledger_record(row, "postgresql") for row in cursor))
        with neo4j_reader(project_root) as (name, version, transaction), ledger:
            if name != imports["neo4j"]["database_name"]:
                raise EquivalenceError("Neo4j database differs from the import report.")
            identities["neo4j"] = {"engine": "Neo4j", "database_name": name, "database_version": version}
            _mark_verified(ledger, "accounts", "neo4j", _graph_accounts(transaction.run("""
                MATCH (node) RETURN labels(node) AS labels, properties(node) AS properties
            """)))
            _mark_verified(ledger, "transactions", "neo4j", _graph_records(transaction.run("""
                MATCH (sender)-[r]->(receiver)
                RETURN type(r) AS relationship_type, properties(r) AS properties,
                       sender.account_id AS sender_id, receiver.account_id AS receiver_id
            """)))
        accounts = ledger.execute("SELECT count(*) FROM accounts").fetchone()[0]
        transactions = ledger.execute("SELECT count(*) FROM transactions").fetchone()[0]
        if (accounts, transactions) != (dataset.summary["account_counts"]["total"],
                                        dataset.summary["transaction_counts"]["total"]):
            raise EquivalenceError("SQLite verification ledger counts differ from the validated dataset.")
    comparison = compare_sources([], [], [], [], [])
    for source in comparison["sources"].values():
        source.update(unique_accounts=accounts, unique_transactions=transactions)
    return identities, comparison


def compare_loaded_dataset(dataset, imports, project_root):
    if dataset.summary["transaction_counts"]["total"] >= 1_000_000:
        try:
            return _compare_on_disk(dataset, project_root, imports)
        except (RuntimeError, sqlite3.Error) as error:
            raise EquivalenceError(str(error)) from None
    env_path = project_root / ".env"
    pg_settings = load_postgresql_settings(env_path)
    graph_settings = load_neo4j_settings(env_path)
    if (pg_settings["dbname"] != imports["postgresql"].get("database_name")
            or graph_settings["database"] != imports["neo4j"].get("database_name")):
        raise EquivalenceError("Configured database names differ from the import reports.")
    pg_identity, accounts, transactions = read_postgresql(pg_settings)
    graph_identity, nodes, edges = read_neo4j(graph_settings)
    comparison = compare_sources(iter_validated_transactions(dataset), accounts, transactions, nodes, edges)
    return ({"postgresql": {"engine": "PostgreSQL", **pg_identity},
             "neo4j": {"engine": "Neo4j", **graph_identity}}, comparison)


def verify_database_equivalence(size: int = DEFAULT_SIZE, project_root: Path = PROJECT_ROOT) -> tuple[Path, bool]:
    started = perf_counter()
    path, preparation = resolve_dataset_paths(size, project_root)
    results = project_root / "results"
    destination = results / "verification" / f"{path.stem}_equivalence.json"
    if destination.exists() or destination.is_symlink():
        raise EquivalenceError("The equivalence report already exists.")

    dataset = validate_dataset(path, preparation)
    imports = verify_import_reports(results, dataset)
    identities, comparison = compare_loaded_dataset(dataset, imports, project_root)
    report = {
        "dataset_filename": dataset.path.name,
        "dataset_sha256": dataset.sha256,
        "databases": identities,
        "expected_accounts": dataset.summary["account_counts"]["total"],
        "expected_transactions": dataset.summary["transaction_counts"]["total"],
        **comparison,
        "monetary_representation": {"postgresql": "Exact Decimal", "neo4j": "Signed 64-bit integer",
                                    "comparison": "Exact scaled integer", "scale_factor": NEO4J_SCALE},
        "verification_duration_seconds": perf_counter() - started,
        "assumptions_and_limitations": [
            "No concurrent writers during verification. The two databases are read independently.",
            "The 1M path streams database records through a temporary exact SQLite ledger and fails on the first "
            "discrepant batch. Smaller runs retain records in memory for detailed diagnostics.",
            "Missing and extra mean absent from or present only in the right-hand source.",
            "Mismatch categories count affected transactions and can overlap. Duplicate counts exclude the first occurrence.",
            "Elapsed time includes validation, retrieval and comparison and excludes report publication.",
        ],
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="equivalence-", dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        publish_outputs([(staged, destination)], overwrite=False)
    return destination, report["status"] == "passed"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="prepared background sample size (default: %(default)s)")
    parser.add_argument("--check-only", action="store_true", help="verify live records without writing a report")
    args = parser.parse_args()
    try:
        if args.check_only:
            dataset = validate_dataset(*resolve_dataset_paths(args.size, PROJECT_ROOT))
            _, comparison = compare_loaded_dataset(dataset, verify_import_reports(PROJECT_ROOT / "results", dataset),
                                                   PROJECT_ROOT)
            if comparison["status"] != "passed":
                raise EquivalenceError("Fresh database comparison found discrepancies.")
            print("Fresh record-level database equivalence passed.")
            return
        report, passed = verify_database_equivalence(args.size, PROJECT_ROOT)
    except (OSError, ValueError, KeyError, csv.Error, EquivalenceError) as error:
        parser.exit(1, f"Database equivalence verification failed: {error}\n")
    if not passed:
        parser.exit(1, f"Database equivalence verification found discrepancies. See {report}.\n")
    print(f"Database equivalence verified. Report saved to {report}.")


if __name__ == "__main__":
    main()
