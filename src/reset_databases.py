"""Empty the dedicated project databases only with explicit deletion authorization."""

import argparse
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

if __package__:
    from .benchmark_connections import neo4j_reader, postgres_reader
    from .import_neo4j import PENDING_IMPORT, load_connection_settings as load_graph
    from .import_postgresql import load_connection_settings as load_pg
    from .prepare_benchmark_dataset import SIZES, ensure_dataset
    from .validate_dataset import PROJECT_ROOT
else:
    from benchmark_connections import neo4j_reader, postgres_reader
    from import_neo4j import PENDING_IMPORT, load_connection_settings as load_graph
    from import_postgresql import load_connection_settings as load_pg
    from prepare_benchmark_dataset import SIZES, ensure_dataset
    from validate_dataset import PROJECT_ROOT


def verify_targets(root, pg, graph):
    if pg["dbname"] != "fraud_detection" or graph["database"] != "neo4j":
        raise ValueError("Reset is limited to the dedicated fraud_detection and neo4j databases.")
    with postgres_reader(root) as (name, _, _, cursor):
        cursor.execute("""SELECT to_regclass('public.accounts') IS NOT NULL
                                 AND to_regclass('public.transactions') IS NOT NULL
                                 AND to_regclass('accounts') = to_regclass('public.accounts')
                                 AND to_regclass('transactions') = to_regclass('public.transactions') AS valid""")
        if name != pg["dbname"] or cursor.fetchone()["valid"] is not True:
            raise ValueError("PostgreSQL reset target or project tables are invalid.")
    with neo4j_reader(root) as (name, _, transaction):
        if name != graph["database"]:
            raise ValueError("Neo4j reset target differs from the configuration.")
        if transaction.run("""
            MATCH (n) WHERE size(labels(n)) <> 1 OR NOT n:Account OR n.account_id IS NULL
            RETURN count(n) AS unexpected
        """).single(strict=True)["unexpected"]:
            raise ValueError("Neo4j contains nodes outside the project account model.")
        if transaction.run("""
            MATCH (a)-[r]->(b)
            WHERE type(r) <> 'TRANSFERRED_TO' OR NOT a:Account OR NOT b:Account OR r.transaction_id IS NULL
            RETURN count(r) AS unexpected
        """).single(strict=True)["unexpected"]:
            raise ValueError("Neo4j contains relationships outside the project transaction model.")


def archive_receipts(root):
    results = root / "results"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = results / "reload_archive" / f"{stamp}-{uuid4().hex[:8]}"
    patterns = ("import/postgresql/paysim_*_augmented_import.json", "import/neo4j/paysim_*_augmented_import.json",
                "verification/paysim_*_augmented_equivalence.json",
                "verification/paysim_*_augmented_detection_equivalence.json")
    for pattern in patterns:
        for source in sorted(results.glob(pattern)):
            target = destination / source.relative_to(results)
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
    return destination


def _delete_postgres(pg):
    try:
        with psycopg.connect(**pg, autocommit=True) as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            if cursor.fetchone() != (pg["dbname"], pg["user"]):
                raise ValueError("PostgreSQL identity changed before reset.")
            cursor.execute("LOCK TABLE public.transactions, public.accounts IN SHARE ROW EXCLUSIVE MODE")
            cursor.execute("DELETE FROM public.transactions")
            cursor.execute("DELETE FROM public.accounts")
    except psycopg.Error:
        raise RuntimeError("PostgreSQL reset failed. Check database state before retrying.") from None


def _delete_graph(settings, batch_size):
    try:
        with GraphDatabase.driver(settings["uri"], auth=(settings["user"], settings["password"])) as driver:
            with driver.session(database=settings["database"]) as session:
                name = session.run("CALL db.info() YIELD name RETURN name").single(strict=True)["name"]
                if name != settings["database"]:
                    raise ValueError("Neo4j identity changed before reset.")
                for pattern, variable in (("()-[r:TRANSFERRED_TO]->()", "r"), ("(n:Account)", "n")):
                    query = f"MATCH {pattern} WITH {variable} LIMIT $batch DELETE {variable} RETURN count(*) AS removed"
                    while True:
                        result = session.run(query, batch=batch_size)
                        count = result.single(strict=True)["removed"]
                        result.consume()
                        if count == 0:
                            break
                if session.run("MATCH (n) RETURN count(n) AS total").single(strict=True)["total"]:
                    raise RuntimeError("Neo4j reset left unexpected nodes.")
    except (Neo4jError, DriverError):
        raise RuntimeError("Neo4j reset failed. Some batches may have committed. Check both databases.") from None


def reset_databases(size, *, confirm_delete=False, batch_size=10000, root=PROJECT_ROOT):
    if confirm_delete is not True:
        raise ValueError("Reset requires explicit --confirm-delete authorization.")
    if type(batch_size) is not int or batch_size <= 0 or size not in SIZES:
        raise ValueError("Invalid dataset size or reset batch size.")
    ensure_dataset(size, root)
    pg = load_pg(root / ".env")
    graph = load_graph(root / ".env")
    verify_targets(root, pg, graph)
    archive = archive_receipts(root)
    print(f"Previous import and equivalence receipts archived under {archive}.", flush=True)
    _delete_postgres(pg)
    _delete_graph(graph, batch_size)
    pending = root / "results" / PENDING_IMPORT
    if pending.exists() or pending.is_symlink():
        archived_pending = archive / PENDING_IMPORT
        archived_pending.parent.mkdir(parents=True, exist_ok=True)
        pending.replace(archived_pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=SIZES, default=10000)
    parser.add_argument("--confirm-delete", action="store_true")
    parser.add_argument("--batch-size", type=int, default=10000)
    args = parser.parse_args()
    try:
        reset_databases(args.size, confirm_delete=args.confirm_delete, batch_size=args.batch_size)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"Database reset failed: {error}\n")
    print("Both project databases are empty. Schemas and indexes are retained.")


if __name__ == "__main__":
    main()
