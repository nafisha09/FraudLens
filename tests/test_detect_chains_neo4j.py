"""Test Neo4j chain queries and shared correctness reporting with a mocked driver."""

import csv
import hashlib
import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from neo4j import READ_ACCESS
from neo4j.exceptions import Neo4jError

from src.detect_chains_neo4j import detect_chains, main, render_query
from src.detect_chains_postgresql import COLUMNS, ChainDetectionError, select_groups
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import PROJECT_ROOT, resolve_dataset_paths


FIRST = {"hops": 2, "condition": "structural", "transaction_ids": ["PS_1", "PS_2"],
         "account_ids": ["A", "B", "C"], "transaction_steps": [1, 2]}
SECOND = {"hops": 2, "condition": "structural", "transaction_ids": ["PS_1", "PS_3"],
          "account_ids": ["A", "B", "C"], "transaction_steps": [1, 1]}


class Neo4jChainDetectionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        dataset, preparation = resolve_dataset_paths(3, self.root)
        dataset.parent.mkdir(parents=True)
        with dataset.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(OUTPUT_COLUMNS)
            for index, (sender, receiver, step) in enumerate((("A", "B", 1), ("B", "C", 2), ("B", "C", 1)), start=1):
                writer.writerow([f"PS_{index}", step, "PAYMENT", "1.00", sender, "10", "9", receiver,
                                 "0", "1", "0", "0", "paysim"])
        self.truth = self.root / "data/processed/ground_truth/paysim_3_augmented/expected_chain_matches.csv"
        self.truth.parent.mkdir(parents=True)
        with self.truth.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(COLUMNS)
            for row in (FIRST, SECOND, {**FIRST, "condition": "non_decreasing"},
                        {**SECOND, "condition": "non_decreasing"}, {**FIRST, "condition": "strictly_increasing"}):
                writer.writerow([row["hops"], row["condition"], *(json.dumps(row[key]) for key in COLUMNS[2:])])
        preparation.parent.mkdir(parents=True)
        self.digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
        preparation.write_text(json.dumps({
            "output_sha256": {dataset.name: self.digest,
                              self.truth.name: hashlib.sha256(self.truth.read_bytes()).hexdigest()},
            "transaction_counts": {"paysim": 3, "synthetic": 0, "total": 3},
            "account_counts": {"paysim": 3, "synthetic": 0, "total": 3, "overlap": 0},
            "unique_transaction_ids": 3,
        }), encoding="utf-8")
        relative_query = Path("database/neo4j/queries/detect_chains.cypher")
        query = self.root / relative_query
        query.parent.mkdir(parents=True)
        self.template = (PROJECT_ROOT / relative_query).read_text(encoding="utf-8")
        query.write_text(self.template, encoding="utf-8")
        (self.root / ".env").write_text(
            "NEO4J_URI=neo4j://localhost:7687\nNEO4J_USER=test_user\n"
            "NEO4J_PASSWORD=test-secret\nNEO4J_DATABASE=testgraph\n", encoding="utf-8",
        )
        self.output = self.root / "results/detection/neo4j/paysim_3_augmented/chains"
        self.driver = self.enterContext(patch("src.detect_chains_neo4j.GraphDatabase.driver"))
        self.connection = self.driver.return_value.__enter__.return_value
        self.session = self.connection.session.return_value.__enter__.return_value
        self.transaction = self.session.begin_transaction.return_value.__enter__.return_value

    def mock_results(self, *groups, database="testgraph"):
        info, version = MagicMock(), MagicMock()
        info.single.return_value = {"name": database}
        version.single.return_value = {"version": "2026.10.2"}
        self.query_results = []
        for rows in groups:
            result = MagicMock()
            result.data.return_value = rows
            self.query_results.append(result)
        self.transaction.run.side_effect = [info, version, *self.query_results]

    def test_safe_fixed_quantifier(self):
        for hops in (2, 3, 4, 5):
            with self.subTest(hops=hops):
                query = render_query(self.template, hops)
                self.assertIn(f"[:TRANSFERRED_TO]->{{{hops}}}(:Account)", query)
                self.assertIn("CYPHER 25", query)
                self.assertIn("ACYCLIC", query)
                self.assertIn("CASE $condition", query)
                self.assertNotIn("{{HOPS}}", query)
        for invalid in (1, 6, 2.0, True, "2", "2} RETURN 1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                render_query(self.template, invalid)
        with self.assertRaisesRegex(ValueError, "one hop marker"):
            render_query(self.template * 2, 2)

    def test_single_group_parameter_binding_and_report(self):
        self.mock_results([SECOND, FIRST])
        report_path, passed = detect_chains(3, 2, "structural", project_root=self.root)
        self.assertTrue(passed)
        self.assertEqual(report_path.name, "chains_hops_2_structural_correctness.json")
        self.connection.session.assert_called_once_with(database="testgraph", default_access_mode=READ_ACCESS)
        self.transaction.run.assert_called_with(render_query(self.template, 2), condition="structural")
        self.transaction.commit.assert_not_called()
        self.query_results[0].data.assert_called_once_with()
        report = json.loads(report_path.read_bytes())
        self.assertEqual(report["dataset_sha256"], self.digest)
        self.assertEqual(report["database"], {"engine": "Neo4j", "database_name": "testgraph",
                                             "database_version": "2026.10.2"})
        self.assertEqual(report["groups"][0]["detected_count"], 2)
        self.assertEqual(report["groups"][0]["precision"], 1.0)
        with (self.output / "chains_hops_2_structural.csv").open(encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            self.assertEqual(reader.fieldnames, list(COLUMNS))
            self.assertEqual([json.loads(row["transaction_ids"]) for row in reader],
                             [["PS_1", "PS_2"], ["PS_1", "PS_3"]])

    def test_all_groups_match_postgresql_order_and_fully_materialize(self):
        groups = select_groups(None, None, True)
        fixture = {
            (2, "structural"): [FIRST, SECOND],
            (2, "non_decreasing"): [{**row, "condition": "non_decreasing"} for row in (FIRST, SECOND)],
            (2, "strictly_increasing"): [{**FIRST, "condition": "strictly_increasing"}],
        }
        self.mock_results(*(fixture.get(group, []) for group in groups))
        report_path, passed = detect_chains(3, all_groups=True, project_root=self.root)
        self.assertTrue(passed)
        self.assertEqual(report_path.name, "chains_all_correctness.json")
        calls = self.transaction.run.call_args_list[2:]
        self.assertEqual(len(calls), 12)
        for call, (hops, condition), result in zip(calls, groups, self.query_results, strict=True):
            self.assertEqual(call.args, (render_query(self.template, hops),))
            self.assertEqual(call.kwargs, {"condition": condition})
            result.data.assert_called_once_with()
        reports = json.loads(report_path.read_bytes())["groups"]
        self.assertEqual([(row["hops"], row["condition"]) for row in reports], list(groups))
        self.assertTrue(all(row["f1_score"] == 1 for row in reports))

    def test_discrepancies_write_failed_report_and_preserve_duplicates(self):
        wrong_payload = {**FIRST, "account_ids": ["A", "D", "C"], "transaction_steps": [1, 9]}
        extra = {**FIRST, "transaction_ids": ["PS_1", "PS_other"]}
        self.mock_results([FIRST, wrong_payload, extra])
        with patch("src.detect_chains_neo4j.PROJECT_ROOT", self.root), patch(
            "sys.argv", ["detect_chains_neo4j.py", "--size", "3", "--hops", "2", "--condition", "structural"],
        ), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 1)
        report = json.loads((self.output / "chains_hops_2_structural_correctness.json").read_bytes())
        self.assertEqual(report["status"], "failed")
        group = report["groups"][0]
        self.assertEqual(group["duplicate_keys"], 1)
        self.assertEqual(group["duplicate_rows"], 1)
        self.assertEqual((group["true_positives"], group["false_positives"], group["false_negatives"]), (1, 1, 1))
        self.assertEqual(group["payload_mismatch_counts"], {"account_ids": 1, "transaction_steps": 1})
        with (self.output / "chains_hops_2_structural.csv").open(encoding="utf-8", newline="") as source:
            self.assertEqual(len(list(csv.DictReader(source))), 3)

    def test_database_failure_is_redacted_and_writes_no_report(self):
        self.mock_results([])
        self.query_results[0].data.side_effect = Neo4jError("test-secret")
        with self.assertRaisesRegex(ChainDetectionError, "query for 2 hops") as error:
            detect_chains(3, 2, "structural", project_root=self.root)
        self.assertNotIn("test-secret", str(error.exception))
        self.assertFalse(self.output.exists())

    def test_wrong_database_rejected_before_detection(self):
        self.mock_results(database="other")
        with self.assertRaisesRegex(ChainDetectionError, "database differs"):
            detect_chains(3, 2, "structural", project_root=self.root)
        self.transaction.run.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_invalid_cli_parameters_never_connect(self):
        for args in ([], ["--hops", "2"], ["--hops", "6", "--condition", "structural"],
                     ["--hops", "2", "--condition", "bad"], ["--all", "--hops", "2"],
                     ["--all", "--condition", "structural"], ["--all", "--size", "0"]):
            with self.subTest(args=args), patch("sys.argv", ["detect_chains_neo4j.py", *args]), patch(
                "sys.stderr", StringIO()
            ):
                with self.assertRaises(SystemExit):
                    main()
        self.driver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
