"""Import a validated CSV into a dedicated, empty Neo4j database.

Run with exclusive write access to the target database. The empty-graph check
and import transaction do not prevent an unrelated writer from adding data.
"""

import argparse
import csv
import json
from collections import Counter
from contextlib import closing
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

from dotenv import dotenv_values
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

if __package__:
    from .sample_dataset import publish_outputs
    from .validate_dataset import (
        DEFAULT_SIZE, NEO4J_SCALE, PROJECT_ROOT, Transaction, disk_backed_accounts, extract_unique_accounts,
        iter_validated_transactions, resolve_dataset_paths, to_neo4j_scaled_integer, validate_dataset,
    )
else:
    from sample_dataset import publish_outputs
    from validate_dataset import (
        DEFAULT_SIZE, NEO4J_SCALE, PROJECT_ROOT, Transaction, disk_backed_accounts, extract_unique_accounts,
        iter_validated_transactions, resolve_dataset_paths, to_neo4j_scaled_integer, validate_dataset,
    )


DEFAULT_BATCH_SIZE = 1_000
PENDING_IMPORT = Path("import/neo4j/bounded_import_pending.json")
BALANCE_FIELDS = {
    "sender_old_balance": "oldbalanceOrg", "sender_new_balance": "newbalanceOrig",
    "receiver_old_balance": "oldbalanceDest", "receiver_new_balance": "newbalanceDest",
}
LABEL_FIELDS = {"is_fraud": "isFraud", "is_flagged_fraud": "isFlaggedFraud"}
OPTIONAL_FIELDS = {**BALANCE_FIELDS, **LABEL_FIELDS}
REQUIRED_PROPERTIES = ("transaction_id", "step", "transaction_type", "amount", "data_source")
CREATE_ACCOUNTS = """
    UNWIND $account_ids AS account_id
    CREATE (:Account {account_id: account_id})
"""
CREATE_RELATIONSHIPS = """
    UNWIND $rows AS row
    MATCH (sender:Account {account_id: row.sender_id})
    MATCH (receiver:Account {account_id: row.receiver_id})
    CREATE (sender)-[transfer:TRANSFERRED_TO]->(receiver)
    SET transfer = row.properties
"""


class Neo4jImportError(RuntimeError):
    """An import error suitable for reporting without raw driver diagnostics."""


def load_connection_settings(env_path: Path) -> dict[str, str]:
    if not env_path.is_file():
        raise ValueError("Neo4j configuration file .env was not found.")
    entries = dotenv_values(env_path, interpolate=False)
    settings = {}
    for key in ("uri", "user", "password", "database"):
        variable = f"NEO4J_{key.upper()}"
        value = entries.get(variable)
        if value is None or not value.strip():
            raise ValueError(f"Missing Neo4j setting {variable}.")
        settings[key] = value if key == "password" else value.strip()

    uri = settings["uri"]
    try:
        address = urlsplit(uri)
        supported = {"bolt", "bolt+s", "bolt+ssc", "neo4j", "neo4j+s", "neo4j+ssc"}
        valid = (address.scheme in supported and address.hostname
                 and address.username is None and address.password is None
                 and not address.fragment and address.path in ("", "/")
                 and not any(character.isspace() for character in uri)
                 and (address.port is None or 1 <= address.port <= 65535))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("NEO4J_URI must be a supported connection URI without embedded credentials.")
    if settings["database"].lower() == "system":
        raise ValueError("NEO4J_DATABASE must identify a user database.")
    return settings


def relationship_row(transaction: Transaction) -> dict:
    properties = {
        "transaction_id": transaction.transaction_id,
        "step": transaction.step,
        "transaction_type": transaction.transaction_type,
        "amount": to_neo4j_scaled_integer(transaction.amount),
        "data_source": transaction.data_source,
    }
    for field in BALANCE_FIELDS:
        value = getattr(transaction, field)
        if value is not None:
            properties[field] = to_neo4j_scaled_integer(value)
    for field in LABEL_FIELDS:
        value = getattr(transaction, field)
        if value is not None:
            properties[field] = value
    return {"sender_id": transaction.sender_id, "receiver_id": transaction.receiver_id,
            "properties": properties}


def _verify_target(transaction, target_db):
    database = transaction.run("CALL db.info() YIELD name RETURN name").single(strict=True)["name"]
    if database != target_db:
        raise Neo4jImportError("Connected graph database does not match NEO4J_DATABASE.")

    constraints = transaction.run("SHOW CONSTRAINTS YIELD type, entityType, labelsOrTypes, properties")
    uniqueness_types = {
        "UNIQUENESS", "RELATIONSHIP_UNIQUENESS",
        "NODE_PROPERTY_UNIQUENESS", "RELATIONSHIP_PROPERTY_UNIQUENESS",
    }
    existing = {
        (record["entityType"], tuple(record["labelsOrTypes"]), tuple(record["properties"]))
        for record in constraints if record["type"] in uniqueness_types
    }
    requirements = {
        ("NODE", ("Account",), ("account_id",)): "Account.account_id",
        ("RELATIONSHIP", ("TRANSFERRED_TO",), ("transaction_id",)): "TRANSFERRED_TO.transaction_id",
    }
    for descriptor, name in requirements.items():
        if descriptor not in existing:
            raise Neo4jImportError(f"Missing required uniqueness constraint on {name}.")

    node_count = transaction.run("MATCH (node) RETURN count(node) AS total").single(strict=True)["total"]
    relationship_count = transaction.run(
        "MATCH ()-[relationship]->() RETURN count(relationship) AS total"
    ).single(strict=True)["total"]
    if node_count or relationship_count:
        raise Neo4jImportError("Import requires an empty target graph.")
    return transaction.run("""
        CALL dbms.components() YIELD name, versions
        WHERE name <> 'Cypher'
        RETURN versions[0] AS version
    """).single(strict=True)["version"]


def _read_import_statistics(transaction):
    # The verified uniqueness constraints make counts of populated identifiers
    # exact without building a server-side set of all IDs.
    nodes = transaction.run("""
        MATCH (node)
        RETURN count(node) AS total_nodes,
               count(CASE WHEN node:Account THEN 1 END) AS imported_account_count,
               count(CASE WHEN node:Account THEN node.account_id END) AS unique_account_ids,
               count(CASE WHEN node:Account AND node.account_id IS NULL THEN 1 END) AS missing_account_ids
    """).single(strict=True).data()
    relationships = transaction.run("""
        MATCH (sender)-[r]->(receiver)
        RETURN count(r) AS total_relationships,
               count(CASE WHEN type(r) = 'TRANSFERRED_TO' THEN 1 END) AS imported_transaction_count,
               count(CASE WHEN type(r) = 'TRANSFERRED_TO' THEN r.transaction_id END) AS unique_transaction_ids,
               count(CASE WHEN r.data_source = 'paysim' THEN 1 END) AS paysim,
               count(CASE WHEN r.data_source = 'synthetic' THEN 1 END) AS synthetic,
               count(CASE WHEN r.data_source = 'paysim' AND r.is_fraud = 1 THEN 1 END) AS paysim_positive,
               count(CASE WHEN r.data_source = 'paysim' AND r.is_fraud = 0 THEN 1 END) AS paysim_negative,
               count(*) - count(r.is_fraud) AS unavailable,
               count(*) - count(r.sender_old_balance) AS sender_old_balance,
               count(*) - count(r.sender_new_balance) AS sender_new_balance,
               count(*) - count(r.receiver_old_balance) AS receiver_old_balance,
               count(*) - count(r.receiver_new_balance) AS receiver_new_balance,
               count(*) - count(r.is_fraud) AS is_fraud,
               count(*) - count(r.is_flagged_fraud) AS is_flagged_fraud,
               count(CASE WHEN NOT sender:Account OR sender.account_id IS NULL THEN 1 END) AS orphan_senders,
               count(CASE WHEN NOT receiver:Account OR receiver.account_id IS NULL THEN 1 END) AS orphan_receivers,
               count(CASE WHEN any(field IN $required WHERE r[field] IS NULL) THEN 1 END) AS missing_required
    """, required=list(REQUIRED_PROPERTIES)).single(strict=True)
    types = transaction.run("""
        MATCH ()-[r:TRANSFERRED_TO]->()
        RETURN r.transaction_type AS transaction_type, count(*) AS count
    """)
    missing = {field: relationships[field] for field in OPTIONAL_FIELDS}
    return {
        **nodes,
        "total_relationships": relationships["total_relationships"],
        "imported_transaction_count": relationships["imported_transaction_count"],
        "unique_transaction_ids": relationships["unique_transaction_ids"],
        "provenance_counts": {source: relationships[source] for source in ("paysim", "synthetic")},
        "fraud_label_counts": {label: relationships[label] for label in (
            "paysim_positive", "paysim_negative", "unavailable",
        )},
        "missing_property_counts": missing,
        "total_intentionally_absent_properties": sum(missing.values()),
        "relationships_missing_mandatory_properties": relationships["missing_required"],
        "transaction_type_counts": {row["transaction_type"]: row["count"] for row in types},
        "referential_integrity": {key: relationships[key] for key in ("orphan_senders", "orphan_receivers")},
    }


def _verify_statistics(actual, validated, transaction_types):
    account_count = validated["account_counts"]["total"]
    transaction_count = validated["transaction_counts"]["total"]
    expected = {
        "total_nodes": account_count,
        "imported_account_count": account_count,
        "unique_account_ids": account_count,
        "missing_account_ids": 0,
        "total_relationships": transaction_count,
        "imported_transaction_count": transaction_count,
        "unique_transaction_ids": validated["unique_transaction_ids"],
        "provenance_counts": {source: validated["transaction_counts"][source] for source in ("paysim", "synthetic")},
        "fraud_label_counts": validated["fraud_labels"],
        "missing_property_counts": {
            prop: validated["missing_attributes"]["intentional_by_column"][column]
            for prop, column in OPTIONAL_FIELDS.items()
        },
        "total_intentionally_absent_properties": validated["missing_attributes"]["intentional_total"],
        "relationships_missing_mandatory_properties": 0,
        "transaction_type_counts": dict(transaction_types),
        "referential_integrity": {"orphan_senders": 0, "orphan_receivers": 0},
    }
    for key, value in expected.items():
        if actual[key] != value:
            raise Neo4jImportError(f"Import verification failed for {key}. Expected {value}, found {actual[key]}.")


def _write_accounts(transaction, accounts):
    counters = transaction.run(CREATE_ACCOUNTS, account_ids=list(accounts)).consume().counters
    if counters.nodes_created != len(accounts):
        raise Neo4jImportError("Account batch did not create every requested node.")


def _write_relationships(transaction, transactions):
    rows = [relationship_row(item) for item in transactions]
    counters = transaction.run(CREATE_RELATIONSHIPS, rows=rows).consume().counters
    if counters.relationships_created != len(rows):
        raise Neo4jImportError("Relationship batch did not create every edge. Check account endpoints.")


def _commit_batches(session, rows, write_batch, batch_size, transaction_size, progress, kind):
    for group in batched(rows, transaction_size):
        with session.begin_transaction() as transaction:
            for batch in batched(group, batch_size):
                write_batch(transaction, batch)
            transaction.commit()
            progress[kind] += len(group)


def import_neo4j(size: int = DEFAULT_SIZE, batch_size: int = DEFAULT_BATCH_SIZE,
                 project_root: Path = PROJECT_ROOT, *, transaction_size: int | None = None) -> Path:
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("Batch size must be positive.")
    bounded = transaction_size is not None
    if bounded and (type(transaction_size) is not int or transaction_size <= 0):
        raise ValueError("Transaction size must be positive.")
    dataset_path, preparation = resolve_dataset_paths(size, project_root)
    validation_path = project_root / "results/validation" / f"{dataset_path.stem}_validation.json"
    destination = project_root / "results/import/neo4j" / f"{dataset_path.stem}_import.json"
    pending = project_root / "results" / PENDING_IMPORT
    if pending.exists() or pending.is_symlink():
        raise Neo4jImportError("An unfinished bounded import requires the authorized reset workflow before retrying.")
    if destination.exists() or destination.is_symlink():
        raise Neo4jImportError("The Neo4j import report already exists.")
    dataset = validate_dataset(dataset_path, preparation)
    prior_validation = json.loads(validation_path.read_bytes())
    for key, value in dataset.summary.items():
        if prior_validation.get(key) != value:
            raise Neo4jImportError(f"Existing validation report differs from fresh validation for {key}.")
    account_ids = None if bounded else extract_unique_accounts(iter_validated_transactions(dataset))
    settings = load_connection_settings(project_root / ".env")
    transaction_types: Counter[str] = Counter()

    def write_relationships(transaction, batch):
        _write_relationships(transaction, batch)
        transaction_types.update(item.transaction_type for item in batch)

    started = perf_counter()
    phase = "connection"
    marked = False
    progress = {"accounts": 0, "relationships": 0}
    try:
        with GraphDatabase.driver(settings["uri"], auth=(settings["user"], settings["password"])) as driver:
            driver.verify_connectivity()
            with driver.session(database=settings["database"]) as session:
                phase = "target verification"
                if bounded:
                    with session.begin_transaction() as transaction:
                        version = _verify_target(transaction, settings["database"])
                    with disk_backed_accounts(dataset) as accounts:
                        pending.parent.mkdir(parents=True, exist_ok=True)
                        with pending.open("x", encoding="utf-8") as marker:
                            marked = True
                            json.dump({"status": "unverified", "dataset_sha256": dataset.sha256}, marker)
                        phase = "account loading"
                        account_started = perf_counter()
                        _commit_batches(session, accounts, _write_accounts, batch_size, transaction_size,
                                        progress, "accounts")
                        account_elapsed = perf_counter() - account_started

                    phase = "relationship loading"
                    relationship_started = perf_counter()
                    with closing(iter_validated_transactions(dataset)) as relationships:
                        _commit_batches(session, relationships, write_relationships, batch_size, transaction_size,
                                        progress, "relationships")
                    relationship_elapsed = perf_counter() - relationship_started

                    phase = "post-import verification"
                    verification_started = perf_counter()
                    with session.begin_transaction() as transaction:
                        statistics = _read_import_statistics(transaction)
                        _verify_statistics(statistics, dataset.summary, transaction_types)
                    verification_elapsed = perf_counter() - verification_started
                else:
                    with session.begin_transaction() as transaction:
                        version = _verify_target(transaction, settings["database"])
                        phase = "account loading"
                        account_started = perf_counter()
                        for batch in batched(sorted(account_ids), batch_size):
                            _write_accounts(transaction, batch)
                        account_elapsed = perf_counter() - account_started
                        del account_ids

                        phase = "relationship loading"
                        relationship_started = perf_counter()
                        with closing(iter_validated_transactions(dataset)) as relationships:
                            for batch in batched(relationships, batch_size):
                                write_relationships(transaction, batch)
                        relationship_elapsed = perf_counter() - relationship_started

                        phase = "post-import verification"
                        verification_started = perf_counter()
                        statistics = _read_import_statistics(transaction)
                        _verify_statistics(statistics, dataset.summary, transaction_types)
                        verification_elapsed = perf_counter() - verification_started
                        phase = "commit"
                        transaction.commit()
                total_elapsed = perf_counter() - started
                phase = "connection close after successful commit"
    except (Exception, KeyboardInterrupt) as error:
        driver_failure = isinstance(error, (Neo4jError, DriverError))
        if marked:
            detail = f" {error}" if isinstance(error, Neo4jImportError) else ""
            raise Neo4jImportError(
                f"Bounded import failed during {phase}.{detail} Acknowledged commits: "
                f"{progress['accounts']:,} accounts and {progress['relationships']:,} relationships. "
                "The target may contain partial data. Run the authorized reset workflow before retrying."
            ) from None
        if driver_failure:
            detail = " Verify the database state before retrying." if phase == "commit" else ""
            raise Neo4jImportError(f"Neo4j operation failed during {phase}.{detail}") from None
        raise

    report = {
        "status": "committed",
        "database_engine": "Neo4j",
        "database_version": version,
        "database_name": settings["database"],
        "dataset_filename": dataset.path.name,
        "dataset_sha256": dataset.sha256,
        "import_method": ("Neo4j driver UNWIND batches with CREATE in bounded transactions" if bounded
                          else "Neo4j driver UNWIND batches with CREATE in a single explicit transaction"),
        "transaction_size": transaction_size,
        "batch_size": batch_size,
        "monetary_scale_factor": NEO4J_SCALE,
        **statistics,
        "timing_seconds": {"account_load": account_elapsed, "relationship_load": relationship_elapsed,
                           "verification": verification_elapsed, "total_import": total_elapsed},
        "timing_boundaries": {
            "account_load": ("Account writes, result consumption, and batch commits after disk staging." if bounded
                             else "Account sorting, batch writes, and result consumption."),
            "relationship_load": "CSV digest recheck, parsing, exact scaling, batch writes, and result consumption.",
            "verification": "Post-load graph statistics and comparison against validated input.",
            "total_import": ("Driver startup through final verification, including disk account staging and "
                             "batch commits. Excludes dataset preflight, configuration loading, and report publication."
                             if bounded else "From driver startup and connectivity verification through commit. Excludes "
                             "dataset preflight, account extraction, configuration loading, and report publication."),
        },
    }
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="neo4j-import-", dir=destination.parent) as directory:
            staged = Path(directory) / destination.name
            staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            publish_outputs([(staged, destination)], overwrite=False)
    except OSError as error:
        detail = " Run the authorized reset workflow before retrying." if marked else ""
        raise Neo4jImportError(f"Database import committed, but the import report could not be published.{detail}") from error
    if marked:
        try:
            pending.unlink()
        except OSError:
            raise Neo4jImportError("Import verified and receipt published, but the unfinished-import marker "
                                   "could not be cleared. The benchmark gate remains closed.") from None
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="prepared background sample size (default: %(default)s)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help="rows per UNWIND batch (default: %(default)s)")
    parser.add_argument("--transaction-size", type=int,
                        help="maximum writes per commit; omit for one transaction covering the entire import")
    args = parser.parse_args()
    try:
        destination = import_neo4j(args.size, args.batch_size, PROJECT_ROOT, transaction_size=args.transaction_size)
    except (OSError, ValueError, KeyError, csv.Error, Neo4jImportError) as error:
        parser.exit(1, f"Neo4j import failed: {error}\n")
    print(f"Neo4j import committed. Report saved to {destination}.")


if __name__ == "__main__":
    main()
