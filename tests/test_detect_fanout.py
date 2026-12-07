"""Reference and mocked database tests for shared fan-out detection."""

import csv
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import psycopg

from src.detect_chains_postgresql import ChainDetectionError, evaluate_matches
from src.detect_fanout import COLUMNS, PAYLOAD, normalize_match
from src.detect_fanout_neo4j import detect_fanout as neo4j_fanout
from src.detect_fanout_postgresql import detect_fanout as postgres_fanout
from src.generate_patterns import Transaction, reference_matches
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import PROJECT_ROOT, resolve_dataset_paths


class FanoutTest(unittest.TestCase):
    def test_reference_includes_self_and_counts_each_recipient_once(self):
        recipients = ["A", *[f"R{i}" for i in range(19)], "R0"]
        edges = [Transaction(f"T{i}", "A", receiver, 1, "1.00") for i, receiver in enumerate(recipients)]
        matches = reference_matches(edges)["fanout"]
        self.assertEqual([row[0] for row in matches], [3, 5, 10, 20])
        self.assertTrue(all(row[2] == 20 and row[3] == sorted(set(recipients)) for row in matches))
        self.assertEqual([row[0] for row in reference_matches(edges[:3])["fanout"]], [3])
        self.assertEqual(reference_matches(edges[:2])["fanout"], [])

    def test_payload_sorting_and_duplicate_detection(self):
        row = dict(zip(COLUMNS, (3, "A", 3, ["C", "A", "B"])))
        ordered = normalize_match(row)
        self.assertEqual(ordered.recipient_ids, ("A", "B", "C"))
        wrong = normalize_match({**row, "recipient_ids": ["A", "B", "B"], "recipient_count": 2})
        extra = normalize_match({**row, "sender": "B"})
        result = evaluate_matches([ordered], [ordered, wrong, extra], payload_columns=PAYLOAD)
        self.assertEqual(result["duplicate_rows"], 1)
        self.assertEqual(result["payload_mismatch_counts"], {"recipient_count": 1, "recipient_ids": 1})
        self.assertEqual(result["false_positives"], 1)
        self.assertEqual(evaluate_matches([ordered], [], payload_columns=PAYLOAD)["false_negatives"], 1)

    def test_both_runners_bind_thresholds_and_publish_same_rows(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            dataset, preparation = resolve_dataset_paths(3, root)
            dataset.parent.mkdir(parents=True)
            with dataset.open("w", encoding="utf-8", newline="") as output:
                writer = csv.writer(output)
                writer.writerow(OUTPUT_COLUMNS)
                for i, receiver in enumerate(("A", "B", "C"), start=1):
                    writer.writerow([f"T{i}", 1, "TRANSFER", "1", "A", "0", "0", receiver, "0", "0", "0", "0", "paysim"])
            truth = root / "data/processed/ground_truth/paysim_3_augmented/expected_fanout_matches.csv"
            truth.parent.mkdir(parents=True)
            with truth.open("w", encoding="utf-8", newline="") as output:
                csv.writer(output).writerows([COLUMNS, (3, "A", 3, '["A", "B", "C"]')])
            preparation.parent.mkdir(parents=True)
            preparation.write_text(json.dumps({
                "output_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (dataset, truth)},
                "transaction_counts": {"paysim": 3, "synthetic": 0, "total": 3},
                "account_counts": {"paysim": 3, "synthetic": 0, "total": 3, "overlap": 0},
                "unique_transaction_ids": 3,
            }), encoding="utf-8")
            for engine, suffix in (("postgresql", "sql"), ("neo4j", "cypher")):
                relative = Path(f"database/{engine}/queries/detect_fanout.{suffix}")
                (root / relative).parent.mkdir(parents=True)
                (root / relative).write_text((PROJECT_ROOT / relative).read_text(), encoding="utf-8")
            (root / ".env").write_text(
                "POSTGRES_HOST=localhost\nPOSTGRES_PORT=5432\nPOSTGRES_DB=test\nPOSTGRES_USER=user\n"
                "POSTGRES_PASSWORD=fixture\nNEO4J_URI=neo4j://localhost:7687\nNEO4J_DATABASE=test\n"
                "NEO4J_USER=user\nNEO4J_PASSWORD=fixture\n", encoding="utf-8",
            )
            row = dict(zip(COLUMNS, (3, "A", 3, ["C", "B", "A"])))
            with patch("src.detect_chains_postgresql.psycopg.connect") as pg, patch(
                "src.detect_chains_neo4j.GraphDatabase.driver",
            ) as graph:
                connection = pg.return_value.__enter__.return_value
                cursor = connection.cursor.return_value.__enter__.return_value
                cursor.fetchone.return_value = {"database_name": "test", "role_name": "user", "database_version": "17"}
                cursor.fetchall.side_effect = [[row], [], [], []]
                driver = graph.return_value.__enter__.return_value
                session = driver.session.return_value.__enter__.return_value
                tx = session.begin_transaction.return_value.__enter__.return_value
                info, version, *outputs = (MagicMock() for _ in range(6))
                info.single.return_value = {"name": "test"}
                version.single.return_value = {"version": "2026.10.2"}
                for result, rows in zip(outputs, [[row], [], [], []], strict=True):
                    result.data.return_value = rows
                tx.run.side_effect = [info, version, *outputs]
                sql_report, sql_ok = postgres_fanout(3, all_groups=True, project_root=root)
                graph_report, graph_ok = neo4j_fanout(3, all_groups=True, project_root=root)
                self.assertTrue(sql_ok and graph_ok)
                self.assertEqual([call.args[1]["threshold"] for call in cursor.execute.call_args_list[2:]], [3, 5, 10, 20])
                self.assertEqual([call.kwargs["threshold"] for call in tx.run.call_args_list[2:]], [3, 5, 10, 20])
                self.assertEqual((sql_report.parent / "fanout_all.csv").read_bytes(),
                                 (graph_report.parent / "fanout_all.csv").read_bytes())
                cursor.execute.side_effect = psycopg.OperationalError("fixture")
                with self.assertRaises(ChainDetectionError):
                    postgres_fanout(3, threshold=3, project_root=root)
                with self.assertRaises(ValueError):
                    postgres_fanout(3, threshold=2, project_root=root)


if __name__ == "__main__":
    unittest.main()
