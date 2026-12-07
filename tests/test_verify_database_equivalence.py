"""Test record-level comparison and report generation with mocked database reads."""

import csv
import hashlib
import json
import unittest
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from neo4j import READ_ACCESS

from src.import_neo4j import relationship_row
from src.import_postgresql import TRANSACTION_COLUMNS
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import parse_transaction_row, resolve_dataset_paths
from src.verify_database_equivalence import (
    EquivalenceError, compare_sources, main, verify_database_equivalence,
)


ORIGINAL = ["PS_00000001", "7", "PAYMENT", "123.45", "C01", "100.00", "-0.01",
            "C02", "0.00", "123.45", "0", "1", "paysim"]
SYNTHETIC = ["SYN_00000001", "8", "TRANSFER", "0.10", "SYN_A", "", "",
             "SYN_B", "", "", "", "", "synthetic"]


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.expected = [parse_transaction_row(row) for row in (ORIGINAL, SYNTHETIC)]
        self.pg_accounts = ["C01", "C02", "SYN_A", "SYN_B"]
        self.pg_transactions = [
            {column: getattr(row, column) for column in TRANSACTION_COLUMNS} for row in self.expected
        ]
        self.neo_nodes = [
            {"labels": ["Account"], "properties": {"account_id": account}} for account in self.pg_accounts
        ]
        self.neo_edges = [
            {"relationship_type": "TRANSFERRED_TO", **relationship_row(row)} for row in self.expected
        ]

    def compare(self):
        return compare_sources(self.expected, self.pg_accounts, self.pg_transactions, self.neo_nodes, self.neo_edges)

    def test_identical_records_with_exact_money_and_nulls(self):
        self.pg_transactions[0]["amount"] = Decimal("123.450000")
        self.pg_transactions[1]["amount"] = Decimal("0.10000")
        self.assertIsNone(self.pg_transactions[1]["is_fraud"])
        self.assertNotIn("is_fraud", self.neo_edges[1]["properties"])
        report = self.compare()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(len(report["transaction_comparisons"]), 3)
        self.assertTrue(all(not any(pair["per_field_mismatches"].values())
                            for pair in report["transaction_comparisons"].values()))

    def test_missing_extra_and_duplicate_identifiers(self):
        self.pg_accounts[:] = ["C01", "SYN_A", "SYN_B", "C03", "C03", " "]
        self.pg_transactions.pop()
        extra = {**self.pg_transactions[0], "transaction_id": "PS_EXTRA"}
        self.pg_transactions.extend([extra, extra])
        report = self.compare()
        accounts = report["account_comparisons"]["csv_vs_postgresql"]
        transactions = report["transaction_comparisons"]["csv_vs_postgresql"]
        self.assertEqual(report["status"], "failed")
        self.assertEqual((accounts["missing"], accounts["extra"]), (1, 1))
        self.assertEqual(accounts["missing_examples"], ["C02"])
        self.assertEqual((transactions["missing"], transactions["extra"]), (1, 1))
        self.assertEqual(transactions["missing_examples"], ["SYN_00000001"])
        issues = report["sources"]["postgresql"]["issues"]
        self.assertEqual(issues["duplicate_account_identifiers"], 1)
        self.assertEqual(issues["invalid_account_identifiers"], 1)
        self.assertEqual(issues["duplicate_transaction_identifiers"], 1)

    def test_direction_and_graph_structure(self):
        self.neo_edges[0]["sender_id"], self.neo_edges[0]["receiver_id"] = "C02", "C01"
        self.neo_edges[0]["relationship_type"] = "OTHER"
        self.neo_edges[0]["properties"]["unexpected"] = "value"
        self.neo_nodes[0]["labels"].append("Other")
        self.neo_nodes.append({"labels": [], "properties": {"account_id": "C07"}})
        report = self.compare()
        pair = report["transaction_comparisons"]["csv_vs_neo4j"]
        self.assertEqual(pair["reversed_endpoints"], 1)
        self.assertEqual(pair["endpoint_mismatches"], 1)
        self.assertEqual(pair["per_field_mismatches"]["sender_id"], 1)
        self.assertEqual(pair["per_field_mismatches"]["receiver_id"], 1)
        issues = report["sources"]["neo4j"]["issues"]
        self.assertEqual(issues["unexpected_nodes"], 1)
        self.assertEqual(issues["nodes_with_unexpected_labels"], 1)
        self.assertEqual(issues["unexpected_relationship_types"], 1)
        self.assertEqual(issues["relationships_with_unexpected_properties"], 1)

    def test_wrong_scaling_and_type_are_different_failures(self):
        for money, invalid_count in ((123, 0), (12345.0, 1), (True, 1)):
            with self.subTest(money=money):
                self.neo_edges[0]["properties"]["amount"] = money
                report = self.compare()
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["transaction_comparisons"]["csv_vs_neo4j"]["monetary_mismatches"], 1)
                self.assertEqual(report["sources"]["neo4j"]["invalid_field_counts"]["amount"], invalid_count)

    def test_missing_fraud_vs_zero(self):
        del self.neo_edges[0]["properties"]["is_fraud"]
        self.neo_edges[1]["properties"]["is_fraud"] = 0
        report = self.compare()
        pair = report["transaction_comparisons"]["csv_vs_neo4j"]
        self.assertEqual(pair["missing_attribute_mismatches"], 2)
        self.assertEqual(pair["per_field_mismatches"]["is_fraud"], 2)

    def test_identical_database_errors_still_disagree_with_csv(self):
        self.pg_transactions[0]["step"] = 100
        self.neo_edges[0]["properties"]["step"] = 100
        report = self.compare()
        pairs = report["transaction_comparisons"]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(pairs["postgresql_vs_neo4j"]["mismatched_transactions"], 0)
        self.assertEqual(pairs["csv_vs_postgresql"]["per_field_mismatches"]["step"], 1)
        self.assertEqual(pairs["csv_vs_neo4j"]["per_field_mismatches"]["step"], 1)


class VerificationCommandTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.dataset, preparation = resolve_dataset_paths(1, self.root)
        self.dataset.parent.mkdir(parents=True)
        with self.dataset.open("w", encoding="utf-8", newline="") as output:
            csv.writer(output).writerows([OUTPUT_COLUMNS, ORIGINAL, SYNTHETIC])
        self.digest = hashlib.sha256(self.dataset.read_bytes()).hexdigest()
        self.write_json(preparation, {
            "output_sha256": {self.dataset.name: self.digest},
            "transaction_counts": {"paysim": 1, "synthetic": 1, "total": 2},
            "account_counts": {"paysim": 2, "synthetic": 2, "total": 4, "overlap": 0},
            "unique_transaction_ids": 2,
        })
        for engine, label, database in (("postgresql", "PostgreSQL", "testdb"), ("neo4j", "Neo4j", "testgraph")):
            self.write_json(self.import_report(engine), {
                "status": "committed", "database_engine": label, "database_name": database,
                "dataset_filename": self.dataset.name, "dataset_sha256": self.digest,
            })
        (self.root / ".env").write_text(
            "POSTGRES_HOST=localhost\nPOSTGRES_PORT=5432\nPOSTGRES_DB=testdb\nPOSTGRES_USER=testuser\n"
            "POSTGRES_PASSWORD=test-secret\nNEO4J_URI=neo4j://localhost:7687\n"
            "NEO4J_USER=graphuser\nNEO4J_PASSWORD=graph-secret\nNEO4J_DATABASE=testgraph\n",
            encoding="utf-8",
        )
        self.destination = self.root / "results/verification/paysim_1_augmented_equivalence.json"
        self.pg_driver = self.enterContext(patch("src.verify_database_equivalence.psycopg.connect"))
        self.graph_driver = self.enterContext(patch("src.verify_database_equivalence.GraphDatabase.driver"))

    def write_json(self, path, report):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report), encoding="utf-8")

    def import_report(self, engine):
        return self.root / "results/import" / engine / "paysim_1_augmented_import.json"

    def mock_database_reads(self, wrong_endpoint=False):
        accounts = ["C01", "C02", "SYN_A", "SYN_B"]
        transactions = [parse_transaction_row(row) for row in (ORIGINAL, SYNTHETIC)]
        connection = self.pg_driver.return_value.__enter__.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {
            "database_name": "testdb", "role_name": "testuser", "database_version": "17.12",
        }
        cursor.fetchall.side_effect = [
            [{"account_id": identifier} for identifier in accounts],
            [{column: getattr(tx, column) for column in TRANSACTION_COLUMNS} for tx in transactions],
        ]
        driver = self.graph_driver.return_value.__enter__.return_value
        session = driver.session.return_value.__enter__.return_value
        graph = session.begin_transaction.return_value.__enter__.return_value
        db_info, components, nodes, edges = (MagicMock() for _ in range(4))
        db_info.single.return_value = {"name": "testgraph"}
        components.single.return_value = {"version": "2026.10.2"}
        nodes.data.return_value = [{"labels": ["Account"], "properties": {"account_id": identifier}}
                                   for identifier in accounts]
        edges.data.return_value = [{"relationship_type": "TRANSFERRED_TO", **relationship_row(tx)}
                                   for tx in transactions]
        if wrong_endpoint:
            edges.data.return_value[0]["receiver_id"] = "C01"
        graph.run.side_effect = [db_info, components, nodes, edges]
        return cursor, driver, graph

    def test_success_report_and_read_only_database_operations(self):
        cursor, driver, graph = self.mock_database_reads()
        destination, passed = verify_database_equivalence(1, self.root)
        self.assertEqual(destination, self.destination)
        self.assertTrue(passed)
        report_text = destination.read_text(encoding="utf-8")
        self.assertNotIn("test-secret", report_text)
        self.assertNotIn("graph-secret", report_text)
        report = json.loads(report_text)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["dataset_sha256"], self.digest)
        self.assertEqual(report["databases"]["neo4j"]["database_version"], "2026.10.2")
        self.assertEqual(report["expected_accounts"], 4)
        self.assertEqual(report["expected_transactions"], 2)
        self.assertIn("REPEATABLE READ, READ ONLY", cursor.execute.call_args_list[0].args[0])
        driver.session.assert_called_once_with(database="testgraph", default_access_mode=READ_ACCESS)
        graph.commit.assert_not_called()

    def test_failed_report_and_nonzero_cli_exit(self):
        self.mock_database_reads(wrong_endpoint=True)
        with patch("src.verify_database_equivalence.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["verify_database_equivalence.py", "--size", "1"]
        ), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as failure:
                main()
        self.assertEqual(failure.exception.code, 1)
        report = json.loads(self.destination.read_bytes())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["transaction_comparisons"]["csv_vs_neo4j"]["mismatch_examples"], [
            {"transaction_id": "PS_00000001", "fields": ["receiver_id"]},
        ])

    def test_bad_report_hash_and_invalid_sizes_never_connect(self):
        path = self.import_report("neo4j")
        report = json.loads(path.read_bytes())
        report["dataset_sha256"] = "wrong"
        self.write_json(path, report)
        with self.assertRaisesRegex(EquivalenceError, "Neo4j import report.*SHA-256"):
            verify_database_equivalence(1, self.root)
        for value in ("0", "-1", "bad"):
            with self.subTest(value=value), patch(
                "sys.argv", ["verify_database_equivalence.py", "--size", value]
            ), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit):
                    main()
        self.pg_driver.assert_not_called()
        self.graph_driver.assert_not_called()
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
