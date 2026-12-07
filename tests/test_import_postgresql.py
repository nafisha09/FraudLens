"""Test the importer using temporary CSVs and mocked Psycopg connections."""

import csv
import hashlib
import json
import unittest
from contextlib import contextmanager
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import psycopg

from src.import_postgresql import (
    PostgreSQLImportError, import_postgresql, load_connection_settings, main, transaction_row,
)
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import parse_transaction_row, resolve_dataset_paths


ORIGINAL = ["PS_00000001", "007", "PAYMENT", "0123.4500", "C01", "100.00", "-0.01",
            "C02", "0.000", "123.45", "1", "0", "paysim"]
SYNTHETIC = ["SYN_00000001", "8", "TRANSFER", "0.10", "SYN_A", "", "",
             "SYN_B", "", "", "", "", "synthetic"]
SETTINGS = """POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=test_database
POSTGRES_USER=test_role
POSTGRES_PASSWORD='fixture password'
"""


class ImportPostgreSQLTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env_path = self.root / ".env"
        self.env_path.write_text(SETTINGS, encoding="utf-8")
        self.dataset, preparation = resolve_dataset_paths(1, self.root)
        self.dataset.parent.mkdir(parents=True)
        with self.dataset.open("w", newline="", encoding="utf-8") as output:
            csv.writer(output).writerows([OUTPUT_COLUMNS, ORIGINAL, SYNTHETIC])
        preparation.parent.mkdir(parents=True)
        preparation.write_text(json.dumps({
            "output_sha256": {self.dataset.name: hashlib.sha256(self.dataset.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 1, "synthetic": 1, "total": 2},
            "account_counts": {"paysim": 2, "synthetic": 2, "total": 4, "overlap": 0},
            "unique_transaction_ids": 2,
        }), encoding="utf-8")
        self.destination = self.root / "results/import/postgresql/paysim_1_augmented_import.json"
        self.identity = {"database_name": "test_database", "role_name": "test_role", "database_version": "17.12"}
        self.tables = [{"relname": name, "nspname": "public"} for name in ("accounts", "transactions")]
        self.counts = {
            "account_count": 4, "transaction_count": 2, "unique_transaction_ids": 2,
            "paysim": 1, "synthetic": 1, "paysim_positive": 1, "paysim_negative": 0, "unavailable": 1,
            "sender_old_balance": 1, "sender_new_balance": 1, "receiver_old_balance": 1,
            "receiver_new_balance": 1, "is_fraud": 1, "is_flagged_fraud": 1,
            "orphan_senders": 0, "orphan_receivers": 0,
        }
        self.events = []
        self.connect = self.enterContext(patch("src.import_postgresql.psycopg.connect"))

    def mock_database(self, *, nonempty=None, commit_error=None, types=None):
        connection = self.connect.return_value.__enter__.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [
            self.identity,
            {"has_accounts": nonempty == "accounts", "has_transactions": nonempty == "transactions"},
            self.counts,
        ]
        cursor.fetchall.side_effect = [self.tables, types if types is not None else [
            {"transaction_type": "TRANSFER", "count": 1}, {"transaction_type": "PAYMENT", "count": 1},
        ]]
        self.account_copy = MagicMock()
        self.transaction_copy = MagicMock()
        cursor.copy.side_effect = [self.account_copy, self.transaction_copy]

        @contextmanager
        def transaction():
            self.events.append("begin")
            try:
                yield
            except BaseException:
                self.events.append("rollback")
                raise
            self.assertFalse(self.destination.exists())
            if commit_error is not None:
                self.events.append("commit failed")
                raise commit_error
            self.events.append("commit")

        connection.transaction.side_effect = transaction
        return cursor

    def test_mapping_preserves_decimals_and_none(self):
        row = transaction_row(parse_transaction_row(ORIGINAL))
        self.assertEqual(row, ("PS_00000001", 7, "PAYMENT", Decimal("123.4500"), "C01",
                               Decimal("100.00"), Decimal("-0.01"), "C02", Decimal("0.000"),
                               Decimal("123.45"), 1, 0, "paysim"))
        self.assertEqual(row[3].as_tuple(), Decimal("123.4500").as_tuple())
        self.assertEqual(transaction_row(parse_transaction_row(SYNTHETIC)), (
            "SYN_00000001", 8, "TRANSFER", Decimal("0.10"), "SYN_A", None, None,
            "SYN_B", None, None, None, None, "synthetic",
        ))

    def test_connection_configuration(self):
        settings = load_connection_settings(self.env_path)
        self.assertEqual(settings["port"], 5432)
        self.assertEqual(settings["password"], "fixture password")
        for contents, message in (
            (SETTINGS.replace("5432", "65536"), "POSTGRES_PORT"),
            (SETTINGS.replace("5432", "invalid"), "POSTGRES_PORT"),
            (SETTINGS.replace("'fixture password'", ""), "POSTGRES_PASSWORD"),
        ):
            with self.subTest(message=message):
                self.env_path.write_text(contents, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    load_connection_settings(self.env_path)
        self.env_path.unlink()
        with self.assertRaisesRegex(ValueError, "was not found"):
            load_connection_settings(self.env_path)
        self.connect.assert_not_called()

    def test_success_verifies_stats_and_publishes_after_commit(self):
        cursor = self.mock_database()
        self.assertEqual(import_postgresql(1, self.root), self.destination)
        self.assertEqual(self.events, ["begin", "commit"])
        report_text = self.destination.read_text(encoding="utf-8")
        self.assertNotIn("fixture password", report_text)
        self.assertNotIn("test_role", report_text)
        report = json.loads(report_text)
        self.assertEqual(report["status"], "committed")
        self.assertEqual(report["dataset_sha256"], hashlib.sha256(self.dataset.read_bytes()).hexdigest())
        self.assertEqual(report["database_version"], "17.12")
        self.assertEqual(report["imported_account_count"], 4)
        self.assertEqual(report["imported_transaction_count"], 2)
        self.assertEqual(report["unique_transaction_ids"], 2)
        self.assertEqual(report["provenance_counts"], {"paysim": 1, "synthetic": 1})
        self.assertEqual(report["fraud_label_counts"], {"paysim_positive": 1, "paysim_negative": 0, "unavailable": 1})
        self.assertEqual(report["total_intentional_nulls"], 6)
        self.assertEqual(report["transaction_type_counts"], {"PAYMENT": 1, "TRANSFER": 1})
        self.assertEqual(report["referential_integrity"], {"orphan_senders": 0, "orphan_receivers": 0})
        account_sql, transaction_sql = [call.args[0].as_string() for call in cursor.copy.call_args_list]
        self.assertEqual(account_sql, 'COPY "public"."accounts" ("account_id") FROM STDIN')
        self.assertIn('("transaction_id", "step", "transaction_type", "amount", "sender_id"', transaction_sql)
        self.assertIn('"is_fraud", "is_flagged_fraud", "data_source") FROM STDIN', transaction_sql)
        account_rows = self.account_copy.__enter__.return_value.write_row.call_args_list
        transaction_rows = self.transaction_copy.__enter__.return_value.write_row.call_args_list
        self.assertEqual([call.args[0] for call in account_rows], [("C01",), ("C02",), ("SYN_A",), ("SYN_B",)])
        self.assertEqual([call.args[0] for call in transaction_rows],
                         [transaction_row(parse_transaction_row(row)) for row in (ORIGINAL, SYNTHETIC)])
        with self.assertRaisesRegex(PostgreSQLImportError, "report already exists"):
            import_postgresql(1, self.root)
        self.connect.assert_called_once()

    def test_rejects_nonempty_tables_before_copy(self):
        for table in ("accounts", "transactions"):
            with self.subTest(table=table):
                self.events.clear()
                cursor = self.mock_database(nonempty=table)
                with self.assertRaisesRegex(PostgreSQLImportError, "requires empty"):
                    import_postgresql(1, self.root)
                self.assertEqual(self.events, ["begin", "rollback"])
                cursor.copy.assert_not_called()
                self.assertFalse(self.destination.exists())

    def test_large_import_streams_disk_staged_accounts_into_one_mocked_copy_transaction(self):
        self.mock_database()
        with patch("src.import_postgresql.resolve_dataset_paths", return_value=resolve_dataset_paths(1, self.root)), patch(
            "src.import_postgresql.extract_unique_accounts", side_effect=AssertionError("in-memory account set"),
        ):
            path = import_postgresql(1_000_000, self.root)
        self.assertEqual(self.events, ["begin", "commit"])
        self.assertEqual([call.args[0] for call in self.account_copy.__enter__.return_value.write_row.call_args_list],
                         [("C01",), ("C02",), ("SYN_A",), ("SYN_B",)])
        self.assertIn("Disk account staging", json.loads(path.read_bytes())["timing_boundaries"]["account_load"])

    def test_wrong_target_and_missing_tables(self):
        self.identity["role_name"] = "other"
        cursor = self.mock_database()
        with self.assertRaisesRegex(PostgreSQLImportError, "database or role"):
            import_postgresql(1, self.root)
        cursor.copy.assert_not_called()
        self.identity["role_name"] = "test_role"
        self.tables.pop()
        cursor = self.mock_database()
        with self.assertRaisesRegex(PostgreSQLImportError, "Required tables"):
            import_postgresql(1, self.root)
        cursor.copy.assert_not_called()
        self.assertEqual(self.events, ["begin", "rollback", "begin", "rollback"])

    def test_count_or_attribute_mismatch_rolls_back(self):
        for column, value, message in (
            ("account_count", 3, "imported_account_count"),
            ("transaction_count", 1, "imported_transaction_count"),
            ("is_flagged_fraud", 0, "null_attribute_counts"),
            ("orphan_receivers", 1, "referential_integrity"),
        ):
            with self.subTest(column=column):
                self.events.clear()
                original_value = self.counts[column]
                self.counts[column] = value
                self.mock_database()
                with self.assertRaisesRegex(PostgreSQLImportError, message):
                    import_postgresql(1, self.root)
                self.assertEqual(self.events, ["begin", "rollback"])
                self.assertFalse(self.destination.exists())
                self.counts[column] = original_value
        self.mock_database(types=[{"transaction_type": "TRANSFER", "count": 2}])
        with self.assertRaisesRegex(PostgreSQLImportError, "transaction_type_counts"):
            import_postgresql(1, self.root)

    def test_copy_failure_rolls_back_and_redacts_driver_details(self):
        self.mock_database()
        writer = self.transaction_copy.__enter__.return_value
        writer.write_row.side_effect = psycopg.errors.UniqueViolation("fixture password")
        with self.assertRaisesRegex(PostgreSQLImportError, "transaction COPY") as failure:
            import_postgresql(1, self.root)
        self.assertNotIn("fixture password", str(failure.exception))
        self.assertEqual(self.events, ["begin", "rollback"])
        self.assertFalse(self.destination.exists())

    def test_commit_failure_has_no_report(self):
        self.mock_database(commit_error=psycopg.OperationalError("connection lost"))
        with self.assertRaisesRegex(PostgreSQLImportError, "during commit"):
            import_postgresql(1, self.root)
        self.assertEqual(self.events, ["begin", "commit failed"])
        self.assertFalse(self.destination.exists())

    def test_report_failure_distinguishes_successful_commit(self):
        self.mock_database()
        with patch("src.import_postgresql.publish_outputs", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(PostgreSQLImportError, "committed, but"):
                import_postgresql(1, self.root)
        self.assertEqual(self.events, ["begin", "commit"])
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_invalid_arguments_and_hash_never_connect(self):
        with self.dataset.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            import_postgresql(1, self.root)
        for value in ("0", "-1", "invalid"):
            with self.subTest(value=value), patch("sys.argv", ["import_postgresql.py", "--size", value]), patch(
                "sys.stderr", StringIO()
            ):
                with self.assertRaises(SystemExit):
                    main()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
