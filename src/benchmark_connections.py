"""Read-only benchmark sessions with verified target identities."""

from contextlib import contextmanager

import psycopg
from neo4j import GraphDatabase, READ_ACCESS
from neo4j.exceptions import DriverError, Neo4jError
from psycopg.rows import dict_row

if __package__:
    from .import_postgresql import load_connection_settings as load_postgresql
    from .import_neo4j import load_connection_settings as load_neo4j
else:
    from import_postgresql import load_connection_settings as load_postgresql
    from import_neo4j import load_connection_settings as load_neo4j


@contextmanager
def postgres_reader(root):
    settings = load_postgresql(root / ".env")
    try:
        with psycopg.connect(**settings, autocommit=True, row_factory=dict_row) as connection:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("""SELECT current_database() AS database_name, current_user AS role_name,
                                         current_setting('server_version') AS database_version""")
                record = cursor.fetchone()
                if record["database_name"] != settings["dbname"] or record["role_name"] != settings["user"]:
                    raise ValueError("PostgreSQL database or role differs from the configuration.")
                yield record["database_name"], record["database_version"], connection, cursor
    except psycopg.Error:
        raise RuntimeError("PostgreSQL read-only operation failed.") from None


@contextmanager
def neo4j_reader(root):
    settings = load_neo4j(root / ".env")
    try:
        with GraphDatabase.driver(settings["uri"], auth=(settings["user"], settings["password"])) as driver:
            with driver.session(database=settings["database"], default_access_mode=READ_ACCESS) as session:
                with session.begin_transaction() as transaction:
                    name = transaction.run("CALL db.info() YIELD name RETURN name").single(strict=True)["name"]
                    if name != settings["database"]:
                        raise ValueError("Neo4j database differs from the configuration.")
                    version = transaction.run("""
                        CALL dbms.components() YIELD name, versions
                        WHERE name <> 'Cypher' RETURN versions[0] AS version
                    """).single(strict=True)["version"]
                    yield name, version, transaction
    except (DriverError, Neo4jError):
        raise RuntimeError("Neo4j read-only operation failed.") from None
