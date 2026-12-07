"""Test the PostgreSQL chain runner with temporary files and mocked cursors."""

import csv
import hashlib
import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

from src.detect_chains_postgresql import (
    COLUMNS, PROJECT_ROOT, ChainDetectionError, detect_chains, evaluate_matches,
    main, normalize_match, select_groups,
)
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import resolve_dataset_paths


TWO_HOPS = {
    "hops": 2, "condition": "structural", "transaction_ids": ["PS_1", "PS_2"],
    "account_ids": ["A", "B", "C"], "transaction_steps": [1, 2],
}
THREE_HOPS = {
    "hops": 3, "condition": "structural", "transaction_ids": ["PS_1", "PS_2", "PS_3"],
    "account_ids": ["A", "B", "C", "D"], "transaction_steps": [1, 2, 3],
}


def csv_row(match):
    return [match["hops"], match["condition"], *(json.dumps(match[field]) for field in COLUMNS[2:])]


class MatchEvaluationTest(unittest.TestCase):
    def test_normalization_decodes_csv_arrays_and_preserves_sql_order(self):
        csv_values = dict(zip(COLUMNS, map(str, csv_row(TWO_HOPS))))
        expected = normalize_match(csv_values)
        self.assertEqual(expected, normalize_match(TWO_HOPS))
        self.assertEqual(expected.key, (2, "structural", ("PS_1", "PS_2")))
        with self.assertRaisesRegex(ValueError, "transaction_steps"):
            normalize_match({**TWO_HOPS, "transaction_steps": [1, True]})

    def test_duplicate_and_incorrect_payload_fail_even_when_keys_match(self):
        expected = normalize_match(TWO_HOPS)
        changed = normalize_match({**TWO_HOPS, "account_ids": ["A", "Z", "C"], "transaction_steps": [1, 8]})
        report = evaluate_matches([expected], [expected, changed])
        self.assertEqual(report["status"], "failed")
        self.assertTrue(report["exact_match_set_equality"])
        self.assertEqual(report["duplicate_keys"], 1)
        self.assertEqual(report["duplicate_rows"], 1)
        self.assertEqual(report["payload_mismatches"], 1)
        self.assertEqual(report["payload_mismatch_counts"], {"account_ids": 1, "transaction_steps": 1})

    def test_missing_and_extra_sequences_and_shorter_hops(self):
        expected = normalize_match(THREE_HOPS)
        shorter = normalize_match(TWO_HOPS)
        other_edges = normalize_match({**THREE_HOPS, "transaction_ids": ["PS_1", "PS_9", "PS_3"]})
        report = evaluate_matches([expected], [shorter, other_edges])
        self.assertEqual((report["true_positives"], report["false_positives"], report["false_negatives"]), (0, 2, 1))
        self.assertIn(shorter.key, report["discrepancy_examples"]["extra"])
        self.assertEqual(report["discrepancy_examples"]["missing"], [expected.key])

    def test_empty_set_conventions_and_partial_scores(self):
        row = normalize_match(TWO_HOPS)
        other = normalize_match(THREE_HOPS)
        for expected, actual, scores in (
            ([], [], (1.0, 1.0, 1.0)),
            ([row], [], (0.0, 0.0, 0.0)),
            ([], [row], (0.0, 0.0, 0.0)),
            ([row, other], [row], (1.0, 0.5, 2 / 3)),
        ):
            with self.subTest(expected=expected, actual=actual):
                report = evaluate_matches(expected, actual)
                self.assertEqual(tuple(report[key] for key in ("precision", "recall", "f1_score")), scores)


class DetectionRunnerTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        dataset, preparation = resolve_dataset_paths(3, self.root)
        dataset.parent.mkdir(parents=True)
        rows = [OUTPUT_COLUMNS]
        for index, (sender, receiver) in enumerate(zip("ABC", "BCD"), start=1):
            rows.append([f"PS_{index}", index, "PAYMENT", "1.00", sender, "10", "9",
                         receiver, "0", "1", "0", "0", "paysim"])
        with dataset.open("w", encoding="utf-8", newline="") as output:
            csv.writer(output).writerows(rows)
        self.truth = self.root / "data/processed/ground_truth/paysim_3_augmented/expected_chain_matches.csv"
        self.truth.parent.mkdir(parents=True)
        with self.truth.open("w", encoding="utf-8", newline="") as output:
            csv.writer(output).writerows([COLUMNS, csv_row(TWO_HOPS), csv_row(THREE_HOPS)])
        preparation.parent.mkdir(parents=True)
        self.digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
        preparation.write_text(json.dumps({
            "output_sha256": {dataset.name: self.digest,
                              self.truth.name: hashlib.sha256(self.truth.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 3, "synthetic": 0, "total": 3},
            "account_counts": {"paysim": 4, "synthetic": 0, "total": 4, "overlap": 0},
            "unique_transaction_ids": 3,
        }), encoding="utf-8")
        query_path = self.root / "database/postgresql/queries/detect_chains.sql"
        query_path.parent.mkdir(parents=True)
        self.query = (PROJECT_ROOT / "database/postgresql/queries/detect_chains.sql").read_text()
        query_path.write_text(self.query, encoding="utf-8")
        (self.root / ".env").write_text(
            "POSTGRES_HOST=localhost\nPOSTGRES_PORT=5432\nPOSTGRES_DB=testdb\n"
            "POSTGRES_USER=testuser\nPOSTGRES_PASSWORD=test-secret\n", encoding="utf-8",
        )
        self.output = self.root / "results/detection/postgresql/paysim_3_augmented/chains"
        self.connect = self.enterContext(patch("src.detect_chains_postgresql.psycopg.connect"))
        self.connection = self.connect.return_value.__enter__.return_value
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = {
            "database_name": "testdb", "role_name": "testuser", "database_version": "17.12",
        }

    def test_parameter_binding_and_single_group_report(self):
        self.cursor.fetchall.return_value = [TWO_HOPS]
        path, passed = detect_chains(3, 2, "structural", project_root=self.root)
        self.assertTrue(passed)
        self.assertEqual(path, self.output / "chains_hops_2_structural_correctness.json")
        self.cursor.execute.assert_any_call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        self.cursor.execute.assert_called_with(self.query, {"hops": 2, "condition": "structural"})
        self.assertIn("WITH RECURSIVE", self.query)
        self.assertIn("c.hops = p.target_hops", self.query)
        self.assertIn("c.hops < p.target_hops", self.query)
        self.assertIn("NOT (t.receiver_id = ANY(c.account_ids))", self.query)
        with (self.output / "chains_hops_2_structural.csv").open(encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            self.assertEqual(reader.fieldnames, list(COLUMNS))
            self.assertEqual(json.loads(next(reader)["transaction_ids"]), ["PS_1", "PS_2"])
        report = json.loads(path.read_bytes())
        self.assertEqual(report["dataset_sha256"], self.digest)
        self.assertEqual(report["groups"][0]["detected_count"], 1)
        self.assertGreaterEqual(report["preliminary_total_query_seconds"], 0.0)

    def test_all_mode_runs_each_group_and_materializes_results(self):
        groups = select_groups(None, None, True)
        fixture_rows = {(2, "structural"): [TWO_HOPS], (3, "structural"): [THREE_HOPS]}
        self.cursor.fetchall.side_effect = [fixture_rows.get(group, []) for group in groups]
        path, passed = detect_chains(3, all_groups=True, project_root=self.root)
        self.assertTrue(passed)
        self.assertEqual(path.name, "chains_all_correctness.json")
        self.assertEqual(self.cursor.fetchall.call_count, 12)
        self.connection.transaction.assert_called_once()
        bindings = [call.args[1] for call in self.cursor.execute.call_args_list if len(call.args) == 2]
        self.assertEqual(bindings, [{"hops": hop, "condition": condition} for hop, condition in groups])
        self.assertEqual(len(json.loads(path.read_bytes())["groups"]), 12)

    def test_correctness_failure_writes_failed_summary_and_keeps_duplicate_rows(self):
        self.cursor.fetchall.return_value = [TWO_HOPS, TWO_HOPS]
        with patch("src.detect_chains_postgresql.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["detect_chains_postgresql.py", "--size", "3", "--hops", "3", "--condition", "structural"],
        ), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        report = json.loads((self.output / "chains_hops_3_structural_correctness.json").read_bytes())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["groups"][0]["false_positives"], 1)
        self.assertEqual(report["groups"][0]["false_negatives"], 1)
        self.assertEqual(report["groups"][0]["duplicate_rows"], 1)
        with (self.output / "chains_hops_3_structural.csv").open(newline="", encoding="utf-8") as source:
            rows = list(csv.DictReader(source))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], rows[1])

    def test_database_failure_is_redacted_and_writes_no_report(self):
        self.cursor.execute.side_effect = [None, None, psycopg.OperationalError("test-secret")]
        with self.assertRaisesRegex(ChainDetectionError, "query for 2 hops") as error:
            detect_chains(3, 2, "structural", project_root=self.root)
        self.assertNotIn("test-secret", str(error.exception))
        self.assertFalse(self.output.exists())

    def test_wrong_database_and_ground_truth_hash(self):
        self.cursor.fetchone.return_value["database_name"] = "other"
        with self.assertRaisesRegex(ChainDetectionError, "database or role"):
            detect_chains(3, 2, "structural", project_root=self.root)
        self.cursor.fetchall.assert_not_called()
        self.connect.reset_mock()
        with self.truth.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "Ground-truth SHA-256 mismatch"):
            detect_chains(3, 2, "structural", project_root=self.root)
        self.connect.assert_not_called()

    def test_invalid_cli_arguments_never_connect(self):
        for arguments in (
            [], ["--hops", "2"], ["--condition", "structural"],
            ["--hops", "6", "--condition", "structural"],
            ["--hops", "2", "--condition", "invalid"],
            ["--all", "--hops", "2"], ["--all", "--condition", "structural"],
            ["--all", "--size", "0"],
        ):
            with self.subTest(arguments=arguments), patch(
                "sys.argv", ["detect_chains_postgresql.py", *arguments]
            ), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit):
                    main()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
