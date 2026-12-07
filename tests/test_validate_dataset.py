"""Exercise the shared validator with temporary prepared CSV fixtures."""

import csv
import hashlib
import json
import unittest
from contextlib import redirect_stdout
from decimal import Decimal, Inexact, localcontext
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import (
    extract_unique_accounts,
    iter_validated_transactions,
    main,
    parse_transaction_row,
    resolve_dataset_paths,
    to_neo4j_scaled_integer,
    validate_dataset,
)


ORIGINAL = ["PS_00000001", "007", "TRANSFER", "00123.4500", "C01", "100.00", "-0.01",
            "C02", "0.000", "123.45", "1", "0", "paysim"]
SYNTHETIC = ["SYN_00000001", "8", "TRANSFER", "0.10", "SYN_A", "", "",
             "SYN_B", "", "", "", "", "synthetic"]


class TransactionParsingTest(unittest.TestCase):
    def test_exact_decimal_and_optional_values(self):
        parsed = parse_transaction_row(ORIGINAL)
        self.assertEqual(parsed.transaction_id, "PS_00000001")
        self.assertEqual(parsed.step, 7)
        self.assertEqual(parsed.sender_id, "C01")
        self.assertEqual(parsed.receiver_id, "C02")
        self.assertEqual(parsed.amount.as_tuple(), Decimal("00123.4500").as_tuple())
        self.assertEqual(parsed.sender_new_balance, Decimal("-0.01"))
        self.assertEqual((parsed.is_fraud, parsed.is_flagged_fraud), (1, 0))
        synthetic = parse_transaction_row(SYNTHETIC)
        self.assertEqual(synthetic.amount, Decimal("0.10"))
        self.assertEqual(synthetic.monetary_values[1:], (None,) * 4)
        self.assertIsNone(synthetic.is_fraud)
        self.assertIsNone(synthetic.is_flagged_fraud)
        self.assertIsNone(to_neo4j_scaled_integer(None))

    def test_scaling_is_exact_at_integer_boundaries_even_with_low_decimal_precision(self):
        with localcontext() as context:
            context.prec = 2
            context.traps[Inexact] = True
            for value, scaled in (
                ("123.4500", 12345), ("-0.01", -1), ("1E+2", 10_000), ("0E-1000", 0),
                ("92233720368547758.07", 2 ** 63 - 1),
                ("-92233720368547758.08", -(2 ** 63)),
            ):
                with self.subTest(value=value):
                    self.assertEqual(to_neo4j_scaled_integer(Decimal(value)), scaled)
            for value, message in (
                ("0.001", "represented exactly"), ("1.23001", "represented exactly"),
                ("92233720368547758.071", "represented exactly"),
                ("92233720368547758.08", "64-bit"), ("-92233720368547758.09", "64-bit"),
                ("1E+100000", "64-bit"), ("NaN", "finite"), ("Infinity", "finite"),
            ):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                    to_neo4j_scaled_integer(Decimal(value))

    def test_invalid_row_values(self):
        for column, text, error in (
            ("transaction_id", "", "missing.*transaction_id"),
            ("nameOrig", " ", "missing.*nameOrig"),
            ("nameDest", "", "missing.*nameDest"),
            ("step", "0", "positive"), ("step", "-2", "positive"), ("step", "1.5", "integer"),
            ("step", "2147483648", "PostgreSQL INTEGER"),
            ("type", "UNKNOWN", "transaction category"),
            ("data_source", "test", "data_source"),
            ("amount", "-0.01", "non-negative"), ("amount", "Infinity", "finite"),
            ("amount", "words", "Invalid monetary"),
            ("oldbalanceOrg", "NaN", "finite"), ("newbalanceDest", "-Infinity", "finite"),
            ("isFraud", "2", "binary"), ("isFlaggedFraud", "no", "binary"),
            ("oldbalanceDest", "", "missing.*oldbalanceDest"), ("isFraud", "", "missing.*isFraud"),
            ("nameDest", "SYN_B", "namespace"),
        ):
            with self.subTest(column=column, text=text):
                row = ORIGINAL.copy()
                row[OUTPUT_COLUMNS.index(column)] = text
                with self.assertRaisesRegex(ValueError, error):
                    parse_transaction_row(row)
        for column in ("oldbalanceOrg", "newbalanceOrig", "oldbalanceDest", "newbalanceDest",
                       "isFraud", "isFlaggedFraud"):
            with self.subTest(synthetic_column=column):
                row = SYNTHETIC.copy()
                row[OUTPUT_COLUMNS.index(column)] = "0"
                with self.assertRaisesRegex(ValueError, "Expected empty synthetic"):
                    parse_transaction_row(row)
        row = SYNTHETIC.copy()
        row[7] = "C02"
        with self.assertRaisesRegex(ValueError, "namespace"):
            parse_transaction_row(row)


class ValidateDatasetTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dataset, self.report = resolve_dataset_paths(1, self.root)
        self.destination = self.root / "results/validation/paysim_1_augmented_validation.json"

    def write_fixture(self, rows=(ORIGINAL, SYNTHETIC), *, header=OUTPUT_COLUMNS):
        self.dataset.parent.mkdir(parents=True, exist_ok=True)
        with self.dataset.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(header)
            writer.writerows(rows)
        self.report.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "output_sha256": {self.dataset.name: hashlib.sha256(self.dataset.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 1, "synthetic": 1, "total": 2},
            "account_counts": {"paysim": 2, "synthetic": 2, "total": 4, "overlap": 0},
            "unique_transaction_ids": 2,
        }
        self.report.write_text(json.dumps(payload), encoding="utf-8")

    def test_reusable_interface_and_cli_report(self):
        self.write_fixture()
        result = validate_dataset(self.dataset, self.report)
        self.assertEqual(result.sha256, hashlib.sha256(self.dataset.read_bytes()).hexdigest())
        self.assertEqual(list(iter_validated_transactions(result)),
                         [parse_transaction_row(ORIGINAL), parse_transaction_row(SYNTHETIC)])
        self.assertEqual(extract_unique_accounts(iter_validated_transactions(result)),
                         {"C01", "C02", "SYN_A", "SYN_B"})
        with patch("src.validate_dataset.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["validate_dataset.py", "--size", "1"]
        ), redirect_stdout(StringIO()):
            main()
        summary = json.loads(self.destination.read_bytes())
        self.assertEqual(summary, result.summary)
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(summary["account_counts"]["total"], 4)
        self.assertEqual(summary["fraud_labels"], {"paysim_positive": 1, "paysim_negative": 0, "unavailable": 1})
        self.assertEqual(summary["missing_attributes"]["intentional_total"], 6)
        self.assertEqual(summary["missing_attributes"]["unexpected_total"], 0)
        money = summary["monetary_conversion"]
        self.assertEqual(money["populated_values"], 6)
        self.assertEqual(money["maximum_absolute_scaled_value"], 12345)

    def test_rejects_bad_hash_and_changes_after_validation(self):
        self.write_fixture()
        validated = validate_dataset(self.dataset, self.report)
        with self.dataset.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            validate_dataset(self.dataset, self.report)
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            next(iter_validated_transactions(validated))

    def test_invalid_data_and_preparation_counts(self):
        duplicate = SYNTHETIC.copy()
        duplicate[0] = ORIGINAL[0]
        precision = ORIGINAL.copy()
        precision[3] = "1.001"
        for rows, header, message in (
            ((ORIGINAL, duplicate), OUTPUT_COLUMNS, "duplicate transaction ID"),
            ((precision, SYNTHETIC), OUTPUT_COLUMNS, "amount.*represented exactly"),
            ((ORIGINAL,), OUTPUT_COLUMNS, "count mismatch for transaction_counts"),
            ((ORIGINAL, SYNTHETIC), OUTPUT_COLUMNS[::-1], "exact 13-column header"),
        ):
            with self.subTest(message=message):
                self.write_fixture(rows, header=header)
                with self.assertRaisesRegex(ValueError, message):
                    validate_dataset(self.dataset, self.report)
        self.write_fixture()
        payload = json.loads(self.report.read_bytes())
        payload["account_counts"]["total"] = 5
        self.report.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "count mismatch for account_counts"):
            validate_dataset(self.dataset, self.report)

    def test_cli_does_not_publish_success_on_failure(self):
        self.write_fixture((ORIGINAL,))
        with patch("src.validate_dataset.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["validate_dataset.py", "--size", "1"]
        ), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
