"""Check cycle semantics with the reference and runner behavior with mocked PostgreSQL."""

import csv
import hashlib
import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

from src.detect_chains_postgresql import COLUMNS, select_groups
from src.detect_cycles_postgresql import ChainDetectionError, detect_cycles, main
from src.generate_patterns import Transaction, reference_matches
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import PROJECT_ROOT, resolve_dataset_paths


def edge(identifier, sender, receiver, step):
    return Transaction(identifier, sender, receiver, step, "1.00")


def cycle_rows(edges):
    rows = reference_matches(edges)["cycle"]
    return [dict(zip(COLUMNS, (hops, condition, list(ids), list(accounts), list(steps)), strict=True))
            for hops, condition, ids, accounts, steps in rows]


class CycleReferenceTest(unittest.TestCase):
    def test_reciprocal_cycle_keeps_parallel_edges_and_uses_smallest_transaction_id(self):
        rows = cycle_rows([
            edge("PS_2", "A", "B", 1), edge("PS_3", "A", "B", 2),
            edge("PS_10", "B", "A", 9), edge("PS_0", "B", "B", 10),
        ])
        self.assertEqual(len(rows), 6)
        structural = [row for row in rows if row["condition"] == "structural"]
        self.assertEqual([row["transaction_ids"] for row in structural], [["PS_10", "PS_2"], ["PS_10", "PS_3"]])
        self.assertTrue(all(row["account_ids"] == ["B", "A", "B"] for row in rows))
        self.assertTrue(all(row["hops"] == 2 for row in rows))
        self.assertEqual([row["transaction_steps"] for row in structural], [[9, 1], [9, 2]])

    def test_temporal_qualification_can_require_noncanonical_rotation(self):
        rows = cycle_rows([
            edge("PS_1", "B", "A", 8), edge("PS_2", "A", "C", 1), edge("PS_3", "C", "B", 4),
        ])
        self.assertEqual({row["condition"] for row in rows}, {"structural", "non_decreasing", "strictly_increasing"})
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["transaction_ids"], ["PS_1", "PS_2", "PS_3"])
            self.assertEqual(row["account_ids"], ["B", "A", "C", "B"])
            self.assertEqual(row["transaction_steps"], [8, 1, 4])

    def test_equal_steps_are_nondecreasing_and_multiple_descents_fail_every_rotation(self):
        for steps, conditions in (
            ((7, 7, 7), {"structural", "non_decreasing"}),
            ((1, 3, 2, 4), {"structural"}),
        ):
            with self.subTest(steps=steps):
                accounts = "ABCD"[:len(steps)]
                edges = [
                    edge(f"PS_{i}", accounts[i], accounts[(i + 1) % len(accounts)], step)
                    for i, step in enumerate(steps)
                ]
                rows = cycle_rows(edges)
                self.assertEqual(len(rows), len(conditions))
                self.assertEqual({row["condition"] for row in rows}, conditions)


class CycleRunnerTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        dataset, preparation = resolve_dataset_paths(5, self.root)
        edges = [
            edge("PS_1", "B", "A", 8), edge("PS_2", "A", "C", 1),
            edge("PS_3", "C", "B", 4), edge("PS_4", "D", "E", 7), edge("PS_5", "E", "D", 7),
        ]
        dataset.parent.mkdir(parents=True)
        with dataset.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(OUTPUT_COLUMNS)
            for transaction in edges:
                writer.writerow([transaction.transaction_id, transaction.step, "TRANSFER", transaction.amount,
                                 transaction.sender, "10", "9", transaction.receiver, "0", "1", "0", "0", "paysim"])
        self.truth = self.root / "data/processed/ground_truth/paysim_5_augmented/expected_cycle_matches.csv"
        self.truth.parent.mkdir(parents=True)
        self.reference_rows = cycle_rows(edges)
        with self.truth.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(COLUMNS)
            for row in self.reference_rows:
                writer.writerow([row["hops"], row["condition"], *(json.dumps(row[field]) for field in COLUMNS[2:])])
        preparation.parent.mkdir(parents=True)
        self.digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
        preparation.write_text(json.dumps({
            "output_sha256": {dataset.name: self.digest, self.truth.name: hashlib.sha256(self.truth.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 5, "synthetic": 0, "total": 5},
            "account_counts": {"paysim": 5, "synthetic": 0, "total": 5, "overlap": 0},
            "unique_transaction_ids": 5,
        }), encoding="utf-8")
        query = Path("database/postgresql/queries/detect_cycles.sql")
        stored = self.root / query
        stored.parent.mkdir(parents=True)
        self.query = (PROJECT_ROOT / query).read_text(encoding="utf-8")
        stored.write_text(self.query, encoding="utf-8")
        (self.root / ".env").write_text(
            "POSTGRES_HOST=localhost\nPOSTGRES_PORT=5432\nPOSTGRES_DB=testdb\n"
            "POSTGRES_USER=testuser\nPOSTGRES_PASSWORD=test-secret\n", encoding="utf-8",
        )
        self.output = self.root / "results/detection/postgresql/paysim_5_augmented/cycles"
        self.connect = self.enterContext(patch("src.detect_chains_postgresql.psycopg.connect"))
        self.connection = self.connect.return_value.__enter__.return_value
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = {
            "database_name": "testdb", "role_name": "testuser", "database_version": "17.12",
        }

    def test_single_group_binds_parameters_and_preserves_canonical_payload(self):
        self.cursor.fetchall.return_value = [
            row for row in self.reference_rows if (row["hops"], row["condition"]) == (3, "strictly_increasing")
        ]
        with patch("src.detect_cycles_postgresql.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["detect_cycles_postgresql.py", "--size", "5", "--hops", "3", "--condition", "strictly_increasing"],
        ), redirect_stdout(StringIO()):
            main()
        self.cursor.execute.assert_any_call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        self.cursor.execute.assert_called_with(self.query, {"hops": 3, "condition": "strictly_increasing"})
        self.assertIn("WITH RECURSIVE", self.query)
        self.assertIn('t.transaction_id COLLATE "C" > c.transaction_ids[1] COLLATE "C"', self.query)
        self.assertIn("c.hops + 1 = p.target_hops AND t.receiver_id = c.account_ids[1]", self.query)
        self.assertIn("generate_series(0, c.hops - 2)", self.query)
        with (self.output / "cycles_hops_3_strictly_increasing.csv").open(encoding="utf-8", newline="") as source:
            row = next(csv.DictReader(source))
        self.assertEqual(json.loads(row["account_ids"]), ["B", "A", "C", "B"])
        self.assertEqual(json.loads(row["transaction_steps"]), [8, 1, 4])
        report = json.loads((self.output / "cycles_hops_3_strictly_increasing_correctness.json").read_bytes())
        self.assertEqual(report["dataset_sha256"], self.digest)
        self.assertEqual(report["groups"][0]["f1_score"], 1.0)

    def test_all_groups_write_separate_cycle_outputs(self):
        groups = select_groups(None, None, True)
        self.cursor.fetchall.side_effect = [
            [row for row in self.reference_rows if (row["hops"], row["condition"]) == group] for group in groups
        ]
        chain_file = self.output.parent / "chains/chains_all.csv"
        chain_file.parent.mkdir(parents=True)
        chain_file.write_text("existing chain output", encoding="utf-8")
        path, passed = detect_cycles(5, all_groups=True, project_root=self.root)
        self.assertTrue(passed)
        self.assertEqual(path.name, "cycles_all_correctness.json")
        self.assertEqual(self.cursor.fetchall.call_count, 12)
        report = json.loads(path.read_bytes())
        self.assertEqual([(row["hops"], row["condition"]) for row in report["groups"]], list(groups))
        self.assertTrue((self.output / "cycles_all.csv").is_file())
        self.assertEqual(chain_file.read_text(encoding="utf-8"), "existing chain output")

    def test_duplicates_and_incorrect_cycle_payload_fail(self):
        actual = next(row for row in self.reference_rows if (row["hops"], row["condition"]) == (2, "structural"))
        self.cursor.fetchall.return_value = [
            actual, {**actual, "account_ids": ["E", "D", "E"], "transaction_steps": [7, 9]},
        ]
        path, passed = detect_cycles(5, 2, "structural", project_root=self.root)
        self.assertFalse(passed)
        group = json.loads(path.read_bytes())["groups"][0]
        self.assertEqual(group["status"], "failed")
        self.assertTrue(group["exact_match_set_equality"])
        self.assertEqual(group["duplicate_keys"], 1)
        self.assertEqual(group["duplicate_rows"], 1)
        self.assertEqual(group["payload_mismatch_counts"], {"account_ids": 1, "transaction_steps": 1})
        with (self.output / "cycles_hops_2_structural.csv").open(encoding="utf-8", newline="") as source:
            self.assertEqual(len(list(csv.DictReader(source))), 2)

    def test_database_failure_and_invalid_ground_truth(self):
        self.cursor.execute.side_effect = [None, None, psycopg.OperationalError("test-secret")]
        with self.assertRaisesRegex(ChainDetectionError, "query for 2 hops") as failure:
            detect_cycles(5, 2, "structural", project_root=self.root)
        self.assertNotIn("test-secret", str(failure.exception))
        self.assertFalse(self.output.exists())
        self.connect.reset_mock()
        with self.truth.open("ab") as output:
            output.write(b"\n")
        with self.assertRaisesRegex(ValueError, "Ground-truth SHA-256 mismatch"):
            detect_cycles(5, 2, "structural", project_root=self.root)
        self.connect.assert_not_called()

    def test_invalid_cli_arguments_never_connect(self):
        for arguments in (
            [], ["--all", "--hops", "2"], ["--hops", "3"],
            ["--hops", "1", "--condition", "structural"],
            ["--hops", "2", "--condition", "invalid"], ["--all", "--size", "-1"],
        ):
            with self.subTest(arguments=arguments), patch(
                "sys.argv", ["detect_cycles_postgresql.py", *arguments],
            ), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit):
                    main()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
