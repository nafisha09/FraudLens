"""Verify augmented dataset preparation with temporary inputs and reports."""

import csv
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.generate_patterns import generate_patterns
from src.prepare_datasets import prepare_datasets
from src.sample_dataset import OUTPUT_COLUMNS


class PrepareDatasetsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.processed = self.root / "data/processed"
        self.results = self.root / "results"
        self.synthetic = self.processed / "synthetic"
        self.synthetic_reports = self.results / "synthetic"
        generate_patterns(self.synthetic, self.synthetic_reports)

    def sample_row(self, index, sender, receiver, *, step="007", fraud="0"):
        return [f"PS_{index:08d}", step, "TRANSFER", "00001.234567890123450",
                sender, "00100.00", "1.0e-7", receiver, "0.000", "-0.00", fraud, "0", "paysim"]

    def write_sample(self, rows, columns=OUTPUT_COLUMNS):
        size = len(rows)
        path = self.processed / "samples" / f"paysim_{size}.csv"
        path.parent.mkdir(exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(columns)
            writer.writerows(rows)
        report = self.results / "sampling" / f"paysim_{size}_summary.json"
        report.parent.mkdir(exist_ok=True)
        report.write_text(json.dumps({
            "actual_sample_size": size,
            "unique_accounts": len({row[index] for row in rows for index in (4, 7)}),
            "output_file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        return path

    def read_csv(self, path):
        with path.open(encoding="utf-8", newline="") as source:
            return list(csv.reader(source))

    def outputs(self, size):
        name = f"paysim_{size}_augmented"
        return (self.processed / "augmented" / f"{name}.csv",
                self.processed / "ground_truth" / name,
                self.results / "preparation" / f"{name}_summary.json")

    def assert_unpublished(self, size):
        dataset, truth, report = self.outputs(size)
        for directory in (dataset.parent, truth, report.parent):
            self.assertEqual(list(directory.iterdir()) if directory.exists() else [], [])

    def test_development_combination_and_exact_ground_truth(self):
        rows = [self.sample_row(index + 1, f"C{index}", f"M{index % 9945}",
                                fraud="1" if index < 11 else "0")
                for index in range(10_000)]
        sample = self.write_sample(rows)
        prepare_datasets(self.root)
        dataset, truth, report = self.outputs(10_000)
        combined = self.read_csv(dataset)
        expected = self.read_csv(sample) + self.read_csv(self.synthetic / "synthetic_transactions.csv")[1:]
        self.assertEqual(combined, expected)
        self.assertEqual(len(combined) - 1, 10_660)
        self.assertEqual(len(list(truth.iterdir())), 4)
        for path in truth.iterdir():
            self.assertEqual(path.read_bytes(), (self.synthetic / path.name).read_bytes())

        summary = json.loads(report.read_bytes())
        self.assertEqual(summary["transaction_counts"], {"paysim": 10_000, "synthetic": 660, "total": 10_660})
        self.assertEqual(summary["account_counts"],
                         {"paysim": 19_945, "synthetic": 740, "total": 20_685, "overlap": 0})
        self.assertEqual(summary["unique_transaction_ids"], 10_660)
        self.assertEqual(summary["cross_namespace_connections"], 0)
        self.assertEqual(summary["provenance_distribution"], {"paysim": 10_000, "synthetic": 660})
        self.assertEqual(summary["fraud_labels"],
                         {"paysim_positive": 11, "paysim_negative": 9_989, "unavailable": 660})
        self.assertEqual(summary["missing_attributes"]["intentional_total"], 3960)
        self.assertEqual(summary["missing_attributes"]["unexpected_total"], 0)
        self.assertEqual(summary["expected_match_counts"], json.loads(
            (self.synthetic_reports / "synthetic_generation_summary.json").read_bytes()
        )["expected_match_counts"])
        for path in (dataset, *truth.iterdir()):
            self.assertEqual(summary["output_sha256"][path.name], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(summary["input_sha256"][sample.name], hashlib.sha256(sample.read_bytes()).hexdigest())

    def test_other_size_includes_natural_matches(self):
        rows = [
            self.sample_row(1, "A", "B", step="001"),
            self.sample_row(2, "B", "C", step="002"),
            self.sample_row(3, "B", "D", step="003"),
            self.sample_row(4, "B", "E", step="004"),
            self.sample_row(5, "C", "B", step="005"),
        ]
        self.write_sample(rows)
        prepare_datasets(self.root, size=5)
        _, truth, report = self.outputs(5)
        chains = self.read_csv(truth / "expected_chain_matches.csv")
        self.assertIn(["2", "strictly_increasing", '["PS_00000001", "PS_00000002"]',
                       '["A", "B", "C"]', "[1, 2]"], chains)
        cycles = self.read_csv(truth / "expected_cycle_matches.csv")
        self.assertIn(["2", "strictly_increasing", '["PS_00000002", "PS_00000005"]',
                       '["B", "C", "B"]', "[2, 5]"], cycles)
        self.assertIn(["3", "B", "3", '["C", "D", "E"]'],
                      self.read_csv(truth / "expected_fanout_matches.csv"))
        counts = json.loads(report.read_bytes())["expected_match_counts"]
        self.assertEqual(counts["cycle"][0]["structural"], 11)
        self.assertEqual(counts["fanout"][0]["matches"], 41)

    def test_default_rejects_natural_background_matches(self):
        for sender, message in (("M0", "natural chain or cycle"), ("C0", "natural fan-out")):
            with self.subTest(message=message):
                rows = [self.sample_row(index + 1, f"C{index}", f"M{index}") for index in range(10_000)]
                # C0 -> M0 -> M1 forms a chain. Alternatively add C0 -> M1
                # alongside C0 -> M0 to form a distinct-recipient fan-out.
                rows[1][4] = sender
                self.write_sample(rows)
                with self.assertRaisesRegex(ValueError, message):
                    prepare_datasets(self.root)
                self.assert_unpublished(10_000)

    def test_rejects_duplicate_id_namespace_collision_and_missing_value(self):
        first_synthetic = self.read_csv(self.synthetic / "synthetic_transactions.csv")[1]
        for field, value, message in (
            (0, first_synthetic[0], "Duplicate transaction ID"),
            (4, first_synthetic[4], "Account namespace collision"),
            (3, " ", "Unexpected missing amount"),
        ):
            with self.subTest(message=message):
                row = self.sample_row(1, "A", "B")
                row[field] = value
                self.write_sample([row])
                with self.assertRaisesRegex(ValueError, message):
                    prepare_datasets(self.root, size=1)
                self.assert_unpublished(1)

    def test_hash_and_reference_mismatches(self):
        sample = self.write_sample([self.sample_row(1, "A", "B")])
        with sample.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for paysim_1.csv"):
            prepare_datasets(self.root, size=1)
        self.write_sample([self.sample_row(1, "A", "B")])
        match_file = self.synthetic / "expected_chain_matches.csv"
        lines = match_file.read_bytes().splitlines(keepends=True)
        match_file.write_bytes(b"".join(lines[:-1]))
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for expected_chain_matches.csv"):
            prepare_datasets(self.root, size=1)
        report = self.synthetic_reports / "synthetic_generation_summary.json"
        payload = json.loads(report.read_bytes())
        payload["sha256"][match_file.name] = hashlib.sha256(match_file.read_bytes()).hexdigest()
        report.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Reference matches differ"):
            prepare_datasets(self.root, size=1)
        self.assert_unpublished(1)

    def test_rejects_schema_and_count_mismatches(self):
        row = self.sample_row(1, "A", "B")
        self.write_sample([row], columns=list(reversed(OUTPUT_COLUMNS)))
        with self.assertRaisesRegex(ValueError, "column names or order"):
            prepare_datasets(self.root, size=1)
        self.write_sample([row])
        report = self.results / "sampling/paysim_1_summary.json"
        payload = json.loads(report.read_bytes())
        payload["actual_sample_size"] = 2
        report.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Expected 1 original transactions"):
            prepare_datasets(self.root, size=1)
        self.assert_unpublished(1)

    def test_determinism_overwrite_protection_and_cleanup(self):
        self.write_sample([self.sample_row(1, "A", "B")])
        prepare_datasets(self.root, size=1)
        dataset, truth, report = self.outputs(1)
        paths = (dataset, *truth.iterdir(), report)
        initial = {path: path.read_bytes() for path in paths}
        with self.assertRaisesRegex(FileExistsError, "--overwrite"):
            prepare_datasets(self.root, size=1)
        prepare_datasets(self.root, size=1, overwrite=True)
        self.assertEqual({path: path.read_bytes() for path in paths}, initial)

        invalid = self.sample_row(1, "A", "B")
        invalid[10] = ""
        self.write_sample([invalid])
        with self.assertRaisesRegex(ValueError, "Unexpected missing isFraud"):
            prepare_datasets(self.root, size=1, overwrite=True)
        self.assertEqual({path: path.read_bytes() for path in paths}, initial)
        for directory in (dataset.parent, truth, report.parent):
            self.assertFalse(any(path.is_dir() for path in directory.iterdir()))


if __name__ == "__main__":
    unittest.main()
