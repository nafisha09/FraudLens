"""Test deterministic sampling with small, temporary PaySim-shaped CSV files."""

import csv
import hashlib
import json
import random
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.sample_dataset import sample_dataset


COLUMNS = [
    "step", "type", "amount", "nameOrig", "oldbalanceOrg", "newbalanceOrig",
    "nameDest", "oldbalanceDest", "newbalanceDest", "isFraud", "isFlaggedFraud",
]


class SampleDatasetTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.dataset = self.root / "original.csv"
        self.rows = [
            [f"{index:02d}", "PAYMENT" if index % 2 else "TRANSFER",
             f"{index}.000000000000000012300", f"C{index % 4:04d}", "00100.00", "1.0e-7",
             f"C{index % 3 + 2:04d}", "0.000", "-0.00",
             "1" if index % 3 == 0 else "0", "1" if index == 12 else "0"]
            for index in range(1, 13)
        ]
        self.write_fixture()

    def write_fixture(self, columns=COLUMNS):
        offsets = [COLUMNS.index(column) for column in columns]
        with self.dataset.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(columns)
            writer.writerows([row[index] for index in offsets] for row in self.rows)

    def generate(self, sizes, folder="run", **overrides):
        root = self.root / folder
        config = {"expected_rows": 12, "seed": 42, "master_size": 10, "chunk_size": 3}
        config.update(overrides)
        sample_dataset(self.dataset, root / "samples", root / "reports", sizes, **config)
        return root

    def csv_path(self, root, size):
        return root / "samples" / f"paysim_{size}.csv"

    def read_sample(self, root, size):
        with self.csv_path(root, size).open(encoding="utf-8", newline="") as source:
            reader = csv.reader(source)
            self.assertEqual(next(reader), ["transaction_id", *COLUMNS, "data_source"])
            return list(reader)

    def test_prefixes_preserve_source_rows_together_and_across_runs(self):
        # Exercise header reordering and CSV record positions spanning physical lines.
        self.rows[0][1] = "PAYMENT, channel\nbranch"
        self.rows[0][3] = "NA"
        self.write_fixture(list(reversed(COLUMNS)))
        together = self.generate([7, 3, 10])
        master = random.Random(42).sample(range(1, 13), 10)
        previous_ids = set()
        for size in (3, 7, 10):
            with self.subTest(size=size):
                sample = self.read_sample(together, size)
                self.assertEqual(len(sample), size)
                ids = {row[0] for row in sample}
                self.assertEqual(len(ids), size)
                self.assertTrue(previous_ids < ids)
                previous_ids = ids
                expected = [
                    [f"PS_{position:08d}", *self.rows[position - 1], "paysim"]
                    for position in sorted(master[:size])
                ]
                self.assertEqual(sample, expected)
                separate = self.generate([size], folder=f"separate-{size}", chunk_size=5)
                self.assertEqual(
                    self.csv_path(together, size).read_bytes(),
                    self.csv_path(separate, size).read_bytes(),
                )
                self.assertEqual(len(list((separate / "samples").iterdir())), 1)
                self.assertEqual(len(list((separate / "reports").iterdir())), 1)

        repeated = self.generate([3, 7, 10], folder="repeat")
        for size in (3, 7, 10):
            self.assertEqual(
                self.csv_path(together, size).read_bytes(),
                self.csv_path(repeated, size).read_bytes(),
            )

    def test_summary_values_and_hashes(self):
        root = self.generate([12], master_size=12)
        source = self.csv_path(root, 12)
        report = root / "reports" / "paysim_12_summary.json"
        summary = json.loads(report.read_text(encoding="utf-8"))
        expected = {
            "original_dataset_filename": self.dataset.name,
            "original_dataset_sha256": hashlib.sha256(self.dataset.read_bytes()).hexdigest(),
            "expected_original_row_count": 12,
            "actual_original_row_count": 12,
            "random_seed": 42,
            "master_sample_size": 12,
            "requested_sample_size": 12,
            "actual_sample_size": 12,
            "sampling_fraction": 1.0,
            "output_filename": source.name,
            "output_file_size_bytes": source.stat().st_size,
            "output_file_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "unique_transaction_ids": 12,
            "fraudulent_transactions": 4,
            "non_fraudulent_transactions": 8,
            "fraud_percentage": 100 * 4 / 12,
            "flagged_transactions": 1,
            "transaction_type_counts": {"PAYMENT": 6, "TRANSFER": 6},
            "minimum_transaction_step": 1,
            "maximum_transaction_step": 12,
            "missing_or_empty_values": 0,
            "unique_senders": 4,
            "unique_receivers": 3,
            "unique_accounts": 5,
        }
        for field, value in expected.items():
            with self.subTest(field=field):
                self.assertEqual(summary[field], value)

    def test_invalid_configuration_and_input(self):
        for sizes, config in (
            ([], {}), ([0], {}), ([-1], {}), ([2, 2], {}), ([11], {}),
            ([2], {"chunk_size": 0}), ([2], {"master_size": 13}), ([2], {"master_size": 0}),
        ):
            with self.subTest(sizes=sizes, config=config):
                with self.assertRaises(ValueError):
                    self.generate(sizes, **config)
        self.write_fixture(COLUMNS[:-1])
        with self.assertRaisesRegex(ValueError, "Missing columns: isFlaggedFraud"):
            self.generate([2])
        self.dataset.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Dataset not found"):
            self.generate([2])
        self.assertFalse((self.root / "run").exists())

    def test_overwrite_protection_for_each_artifact(self):
        root = self.generate([3])
        sample = self.csv_path(root, 3)
        report = root / "reports" / "paysim_3_summary.json"
        original_sample = sample.read_bytes()
        original_report = report.read_bytes()
        with self.assertRaisesRegex(FileExistsError, "--overwrite"):
            self.generate([3, 7])
        self.assertEqual(sample.read_bytes(), original_sample)
        self.assertEqual(report.read_bytes(), original_report)
        self.assertFalse(self.csv_path(root, 7).exists())
        sample.unlink()
        with self.assertRaisesRegex(FileExistsError, "paysim_3_summary.json"):
            self.generate([3])
        self.assertFalse(sample.exists())
        self.assertEqual(report.read_bytes(), original_report)
        self.generate([3], overwrite=True)
        self.assertEqual(sample.read_bytes(), original_sample)
        self.assertEqual(report.read_bytes(), original_report)

    def test_validation_failure_cleans_temporary_files_and_preserves_existing_outputs(self):
        root = self.generate([3])
        sample = self.csv_path(root, 3)
        original = {path: path.read_bytes() for path in root.glob("*/*")}
        with self.assertRaisesRegex(ValueError, "Expected 13 original rows, found 12"):
            self.generate([3], expected_rows=13, overwrite=True)
        self.assertEqual({path: path.read_bytes() for path in root.glob("*/*")}, original)

        first_sample = random.Random(42).sample(range(1, 13), 12)[:3]
        empty_position = next(position for position in range(1, 13) if position not in first_sample)
        self.rows[empty_position - 1][2] = ""
        self.write_fixture()
        with self.assertRaisesRegex(ValueError, r"missing or empty values in paysim_12\.csv"):
            self.generate([3, 12], master_size=12, overwrite=True)
        self.assertEqual({path: path.read_bytes() for path in root.glob("*/*")}, original)
        self.assertEqual(list((root / "samples").iterdir()), [sample])
        self.assertEqual(len(list((root / "reports").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
