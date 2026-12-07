"""Test Neo4j import control flow with temporary CSVs and a mocked driver."""

import csv
import hashlib
import json
import unittest
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from neo4j import Record
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from src.import_neo4j import (
    CREATE_ACCOUNTS, CREATE_RELATIONSHIPS, PENDING_IMPORT, Neo4jImportError, import_neo4j,
    load_connection_settings, main, relationship_row,
)
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import parse_transaction_row, resolve_dataset_paths, validate_dataset
from src.verify_database_equivalence import EquivalenceError, verify_import_reports


ORIGINAL = ["PS_00000001", "007", "PAYMENT", "0123.4500", "C01", "100.00", "-0.01",
            "C02", "0.000", "123.45", "1", "0", "paysim"]
PARALLEL = ["PS_00000002", "008", "PAYMENT", "0.10", *ORIGINAL[4:]]
SYNTHETIC = ["SYN_00000001", "8", "TRANSFER", "0.10", "SYN_A", "", "",
             "SYN_B", "", "", "", "", "synthetic"]
SETTINGS = """NEO4J_URI=neo4j://localhost:7687
NEO4J_DATABASE=test_graph
NEO4J_USER=test_role
NEO4J_PASSWORD='fixture password'
"""


class ImportNeo4jTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = self.root / ".env"
        self.env.write_text(SETTINGS, encoding="utf-8")
        self.dataset, preparation = resolve_dataset_paths(2, self.root)
        self.dataset.parent.mkdir(parents=True)
        with self.dataset.open("w", newline="", encoding="utf-8") as output:
            csv.writer(output).writerows([OUTPUT_COLUMNS, ORIGINAL, PARALLEL, SYNTHETIC])
        preparation.parent.mkdir(parents=True)
        preparation.write_text(json.dumps({
            "output_sha256": {self.dataset.name: hashlib.sha256(self.dataset.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 2, "synthetic": 1, "total": 3},
            "account_counts": {"paysim": 2, "synthetic": 2, "total": 4, "overlap": 0},
            "unique_transaction_ids": 3,
        }), encoding="utf-8")
        self.validation = self.root / "results/validation/paysim_2_augmented_validation.json"
        self.validation.parent.mkdir()
        self.validation.write_text(json.dumps(validate_dataset(self.dataset, preparation).summary), encoding="utf-8")
        self.destination = self.root / "results/import/neo4j/paysim_2_augmented_import.json"
        self.driver = self.enterContext(patch("src.import_neo4j.GraphDatabase.driver"))
        self.connection = self.driver.return_value.__enter__.return_value
        self.session = self.connection.session.return_value.__enter__.return_value
        self.events = []
        self.account_batches = []
        self.relationship_batches = []
        self.node_stats = {
            "total_nodes": 4, "imported_account_count": 4, "unique_account_ids": 4, "missing_account_ids": 0,
        }
        self.relationship_stats = {
            "total_relationships": 3, "imported_transaction_count": 3, "unique_transaction_ids": 3,
            "paysim": 2, "synthetic": 1, "paysim_positive": 2, "paysim_negative": 0, "unavailable": 1,
            "sender_old_balance": 1, "sender_new_balance": 1, "receiver_old_balance": 1,
            "receiver_new_balance": 1, "is_fraud": 1, "is_flagged_fraud": 1,
            "orphan_senders": 0, "orphan_receivers": 0, "missing_required": 0,
        }
        # Exercise the type names returned by both Cypher 5 and Cypher 25.
        self.constraints = [
            {"type": "UNIQUENESS", "entityType": "NODE",
             "labelsOrTypes": ["Account"], "properties": ["account_id"]},
            {"type": "RELATIONSHIP_PROPERTY_UNIQUENESS", "entityType": "RELATIONSHIP",
             "labelsOrTypes": ["TRANSFERRED_TO"], "properties": ["transaction_id"]},
        ]

    def mock_database(self, *, nodes=0, relationships=0, name="test_graph", short_batch=False,
                      write_error=None, commit_error=None):
        transaction = MagicMock()
        committed = False

        @contextmanager
        def begin():
            nonlocal committed
            committed = False
            self.events.append("begin")
            try:
                yield transaction
            finally:
                if not committed:
                    self.events.append("close uncommitted")

        def commit():
            nonlocal committed
            self.assertFalse(self.destination.exists())
            if commit_error:
                self.events.append("commit failed")
                raise commit_error
            self.events.append("commit")
            committed = True

        def run(query, **params):
            normalized = " ".join(query.split())
            result = MagicMock()
            if query == CREATE_ACCOUNTS:
                batch = params["account_ids"]
                self.account_batches.append(batch)
                result.consume.return_value.counters.nodes_created = len(batch)
            elif query == CREATE_RELATIONSHIPS:
                if write_error:
                    raise write_error
                batch = params["rows"]
                self.relationship_batches.append(batch)
                result.consume.return_value.counters.relationships_created = len(batch) - int(short_batch)
            elif normalized.startswith("CALL db.info"):
                result.single.return_value = Record({"name": name})
            elif normalized.startswith("SHOW CONSTRAINTS"):
                result.__iter__.return_value = iter(self.constraints)
            elif normalized == "MATCH (node) RETURN count(node) AS total":
                result.single.return_value = Record({"total": nodes})
            elif normalized.startswith("MATCH ()-[relationship]->()"):
                result.single.return_value = Record({"total": relationships})
            elif normalized.startswith("CALL dbms.components"):
                result.single.return_value = Record({"version": "2026.10.2"})
            elif normalized.startswith("MATCH (node) RETURN count(node) AS total_nodes"):
                result.single.return_value = Record(self.node_stats)
            elif normalized.startswith("MATCH (sender)-[r]->(receiver)"):
                result.single.return_value = Record(self.relationship_stats)
            elif normalized.startswith("MATCH ()-[r:TRANSFERRED_TO]->()"):
                result.__iter__.return_value = iter([
                    {"transaction_type": "PAYMENT", "count": 2}, {"transaction_type": "TRANSFER", "count": 1},
                ])
            else:
                self.fail(f"Unexpected test query {normalized}")
            return result

        transaction.run.side_effect = run
        transaction.commit.side_effect = commit
        self.session.begin_transaction.side_effect = begin
        return transaction

    def test_settings(self):
        self.assertEqual(load_connection_settings(self.env)["password"], "fixture password")
        for text, message in (
            (SETTINGS.replace("7687", "99999"), "NEO4J_URI"),
            (SETTINGS.replace("localhost", "user:embedded@localhost"), "NEO4J_URI"),
            (SETTINGS.replace("neo4j://", "https://"), "NEO4J_URI"),
            (SETTINGS.replace("test_graph", "system"), "NEO4J_DATABASE"),
            (SETTINGS.replace("'fixture password'", ""), "NEO4J_PASSWORD"),
        ):
            with self.subTest(message=message):
                self.env.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    load_connection_settings(self.env)
        self.env.unlink()
        with self.assertRaisesRegex(ValueError, "was not found"):
            load_connection_settings(self.env)
        self.driver.assert_not_called()

    def test_relationship_mapping_and_exact_money(self):
        row = relationship_row(parse_transaction_row(ORIGINAL))
        self.assertEqual(row, {"sender_id": "C01", "receiver_id": "C02", "properties": {
            "transaction_id": "PS_00000001", "step": 7, "transaction_type": "PAYMENT", "amount": 12345,
            "sender_old_balance": 10000, "sender_new_balance": -1, "receiver_old_balance": 0,
            "receiver_new_balance": 12345, "is_fraud": 1, "is_flagged_fraud": 0, "data_source": "paysim",
        }})
        synthetic = relationship_row(parse_transaction_row(SYNTHETIC))
        self.assertEqual(synthetic["properties"], {
            "transaction_id": "SYN_00000001", "step": 8, "transaction_type": "TRANSFER",
            "amount": 10, "data_source": "synthetic",
        })
        self.assertIs(type(synthetic["properties"]["amount"]), int)

    def test_batches_verify_and_publish_after_one_commit(self):
        transaction = self.mock_database()
        result = import_neo4j(2, 2, self.root)
        self.assertEqual(result, self.destination)
        self.assertEqual(self.events, ["begin", "commit"])
        self.session.begin_transaction.assert_called_once()
        transaction.commit.assert_called_once()
        self.connection.verify_connectivity.assert_called_once()
        self.connection.session.assert_called_once_with(database="test_graph")
        self.assertEqual(self.account_batches, [["C01", "C02"], ["SYN_A", "SYN_B"]])
        self.assertEqual([len(batch) for batch in self.relationship_batches], [2, 1])
        first_batch = self.relationship_batches[0]
        self.assertEqual([(row["sender_id"], row["receiver_id"]) for row in first_batch], [("C01", "C02")] * 2)
        self.assertEqual([row["properties"]["transaction_id"] for row in first_batch],
                         ["PS_00000001", "PS_00000002"])
        raw_report = result.read_text(encoding="utf-8")
        self.assertNotIn("fixture password", raw_report)
        self.assertNotIn("test_role", raw_report)
        report = json.loads(raw_report)
        self.assertEqual(report["status"], "committed")
        self.assertEqual(report["database_version"], "2026.10.2")
        self.assertEqual(report["dataset_sha256"], hashlib.sha256(self.dataset.read_bytes()).hexdigest())
        self.assertEqual(report["imported_account_count"], 4)
        self.assertEqual(report["imported_transaction_count"], 3)
        self.assertEqual(report["unique_account_ids"], 4)
        self.assertEqual(report["unique_transaction_ids"], 3)
        self.assertEqual(report["total_intentionally_absent_properties"], 6)
        self.assertEqual(report["transaction_type_counts"], {"PAYMENT": 2, "TRANSFER": 1})
        self.assertEqual(report["monetary_scale_factor"], 100)
        self.assertEqual(report["referential_integrity"], {"orphan_senders": 0, "orphan_receivers": 0})
        with self.assertRaisesRegex(Neo4jImportError, "report already exists"):
            import_neo4j(2, 2, self.root)
        self.driver.assert_called_once()

    def test_nonempty_or_wrong_graph_rejected_before_writes(self):
        for arguments, message in (({"nodes": 1}, "empty target graph"),
                                   ({"relationships": 1}, "empty target graph"),
                                   ({"name": "other"}, "does not match")):
            with self.subTest(arguments=arguments):
                self.events.clear()
                self.mock_database(**arguments)
                with self.assertRaisesRegex(Neo4jImportError, message):
                    import_neo4j(2, 2, self.root)
                self.assertEqual(self.events, ["begin", "close uncommitted"])
                self.assertEqual(self.account_batches, [])
                self.assertFalse(self.destination.exists())

    def test_constraint_verification_rejects_wrong_property(self):
        self.constraints[-1]["properties"] = ["another_id"]
        self.mock_database()
        with self.assertRaisesRegex(Neo4jImportError, "constraint on TRANSFERRED_TO.transaction_id"):
            import_neo4j(2, 2, self.root)
        self.assertEqual(self.account_batches, [])

    def test_count_and_integrity_mismatches_do_not_commit(self):
        for statistics, key, value, message in (
            (self.node_stats, "unique_account_ids", 3, "unique_account_ids"),
            (self.relationship_stats, "unique_transaction_ids", 2, "unique_transaction_ids"),
            (self.relationship_stats, "is_flagged_fraud", 0, "missing_property_counts"),
            (self.relationship_stats, "missing_required", 1, "mandatory_properties"),
            (self.relationship_stats, "orphan_receivers", 1, "referential_integrity"),
        ):
            with self.subTest(key=key), patch.dict(statistics, {key: value}):
                self.events.clear()
                transaction = self.mock_database()
                with self.assertRaisesRegex(Neo4jImportError, message):
                    import_neo4j(2, 2, self.root)
                transaction.commit.assert_not_called()
                self.assertEqual(self.events, ["begin", "close uncommitted"])
                self.assertFalse(self.destination.exists())

    def test_short_batch_and_driver_failure_roll_back(self):
        for arguments, message in (
            ({"short_batch": True}, "did not create every edge"),
            ({"write_error": Neo4jError("fixture password")}, "relationship loading"),
        ):
            with self.subTest(message=message):
                self.events.clear()
                self.mock_database(**arguments)
                with self.assertRaisesRegex(Neo4jImportError, message) as raised:
                    import_neo4j(2, 2, self.root)
                self.assertNotIn("fixture password", str(raised.exception))
                self.assertEqual(self.events, ["begin", "close uncommitted"])
                self.assertFalse(self.destination.exists())

    def test_bounded_load_commits_accounts_before_relationships_and_verifies_before_receipt(self):
        transaction = self.mock_database()
        committed = []
        commit = transaction.commit.side_effect
        pending = self.root / "results" / PENDING_IMPORT

        def record_commit():
            self.assertTrue(pending.exists())
            committed.append((len(self.account_batches), len(self.relationship_batches)))
            commit()

        transaction.commit.side_effect = record_commit
        with patch("src.import_neo4j.extract_unique_accounts", side_effect=AssertionError("in-memory account set")):
            result = import_neo4j(2, 1, self.root, transaction_size=2)
        self.assertEqual(committed, [(2, 0), (4, 0), (4, 2), (4, 3)])
        self.assertEqual(self.account_batches, [["C01"], ["C02"], ["SYN_A"], ["SYN_B"]])
        self.assertFalse(pending.exists())
        report = json.loads(result.read_bytes())
        self.assertEqual(report["status"], "committed")
        self.assertEqual(report["transaction_size"], 2)
        self.assertEqual(report["imported_transaction_count"], 3)

    def test_bounded_failure_blocks_retry_and_benchmark_receipt_lookup(self):
        transaction = self.mock_database()
        commit = transaction.commit.side_effect
        acknowledgements = 0

        def fail_after_first_commit():
            nonlocal acknowledgements
            if acknowledgements:
                raise ServiceUnavailable("test-secret")
            commit()
            acknowledgements += 1

        transaction.commit.side_effect = fail_after_first_commit
        with self.assertRaisesRegex(Neo4jImportError, "2 accounts and 0 relationships.*authorized reset") as error:
            import_neo4j(2, 1, self.root, transaction_size=2)
        self.assertNotIn("test-secret", str(error.exception))
        self.assertFalse(self.destination.exists())
        self.assertTrue((self.root / "results" / PENDING_IMPORT).is_file())
        self.assertEqual(self.relationship_batches, [])
        with self.assertRaisesRegex(Neo4jImportError, "authorized reset"):
            import_neo4j(2, 1, self.root)
        with self.assertRaisesRegex(EquivalenceError, "blocks verification and benchmarking"):
            verify_import_reports(self.root / "results", None)
        self.driver.assert_called_once()

    def test_bounded_verification_failure_preserves_marker_without_receipt(self):
        self.node_stats["total_nodes"] = 3
        self.mock_database()
        with self.assertRaisesRegex(Neo4jImportError, "post-import verification.*4 accounts and 3 relationships"):
            import_neo4j(2, 1, self.root, transaction_size=2)
        self.assertFalse(self.destination.exists())
        self.assertTrue((self.root / "results" / PENDING_IMPORT).is_file())

    def test_commit_failure_and_report_failure_are_distinct(self):
        self.mock_database(commit_error=ServiceUnavailable("connection lost"))
        with self.assertRaisesRegex(Neo4jImportError, "failed during commit"):
            import_neo4j(2, 2, self.root)
        self.assertEqual(self.events, ["begin", "commit failed", "close uncommitted"])
        self.assertFalse(self.destination.exists())
        self.events.clear()
        self.mock_database()
        with patch("src.import_neo4j.publish_outputs", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(Neo4jImportError, "committed, but"):
                import_neo4j(2, 2, self.root)
        self.assertEqual(self.events, ["begin", "commit"])
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_invalid_arguments_or_reports_never_connect(self):
        report = json.loads(self.validation.read_bytes())
        report["dataset_sha256"] = "bad hash"
        self.validation.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(Neo4jImportError, "validation report differs"):
            import_neo4j(2, 2, self.root)
        with self.dataset.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            import_neo4j(2, 2, self.root)
        for flag, value in (("--size", "0"), ("--size", "bad"), ("--batch-size", "0"), ("--batch-size", "-1"),
                            ("--transaction-size", "0"), ("--transaction-size", "-1")):
            with self.subTest(flag=flag, value=value), patch("sys.argv", ["import_neo4j.py", flag, value]), patch(
                "sys.stderr", StringIO()
            ):
                with self.assertRaises(SystemExit):
                    main()
        self.driver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
