"""Benchmark preparation, measurement, reset guards, and failure handling tests."""

import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.collect_query_plans import profile_query
from src.detect_chains_postgresql import normalize_match
from src.detect_fanout import normalize_match as normalize_fanout
from src.reset_databases import PENDING_IMPORT, reset_databases, verify_targets
from src.run_benchmarks import (
    GROUP_COLUMNS, PROJECT_ROOT, aggregate, benchmark_preflight, load_config, run_benchmarks, speedup_rows,
)
from src.verify_database_equivalence import EquivalenceError, _mark_verified


class BenchmarkTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = load_config(PROJECT_ROOT / "experiments/benchmark_config.json", 1, 2)

    def test_config_validation_and_overrides(self):
        self.assertEqual((self.config["warmups"], self.config["repetitions"]), (1, 2))
        path = self.root / "config.json"
        for changes in ({"hops": [2, 2]}, {"thresholds": [1]}, {"warmups": -1}, {"repetitions": 0},
                        {"engines": ["postgresql"]}, {"dataset_sizes": [True]}):
            path.write_text(json.dumps({**self.config, **changes}), encoding="utf-8")
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                load_config(path)

    def test_aggregation_excludes_warmups_and_speedup_handles_zero(self):
        group = dict(zip(GROUP_COLUMNS, (10000, 10660, 20685, "digest", "chain", 2, "structural", "")))
        rows = [
            {**group, "engine": engine, "database_version": "test", "duration_seconds": duration,
             "warmup": warmup, "correctness": "passed"}
            for engine, duration, warmup in (
                ("postgresql", 100, True), ("postgresql", 2, False), ("postgresql", 4, False),
                ("neo4j", 1, False), ("neo4j", 2, False),
            )
        ]
        result = aggregate(rows)
        self.assertEqual(result[0]["samples"], 2)
        self.assertEqual(result[0]["median_seconds"], 3)
        self.assertEqual(result[0]["iqr_seconds"], 1)
        self.assertAlmostEqual(result[0]["stdev_seconds"], 2 ** .5)
        self.assertEqual(speedup_rows(result)[0]["postgresql_over_neo4j"], 2)
        result[1]["median_seconds"] = 0
        self.assertIsNone(speedup_rows(result)[0]["postgresql_over_neo4j"])

    def test_repeated_smoke_measurements_and_failure_preserve_separate_raw_runs(self):
        dataset = SimpleNamespace(path=Path("paysim_10000_augmented.csv"), sha256="digest", summary={
            "transaction_counts": {"total": 4}, "account_counts": {"total": 3},
        })
        identity = {engine: {"database_name": engine, "database_version": "test"}
                    for engine in ("postgresql", "neo4j")}
        path_values = {"hops": 2, "condition": "structural", "transaction_ids": ["T1", "T2"],
                       "account_ids": ["A", "B", "C"], "transaction_steps": [1, 2]}
        fanout = {"minimum_distinct_recipients": 3, "sender": "A", "recipient_count": 3,
                  "recipient_ids": ["A", "B", "C"]}
        expected = {"chain": {(2, "structural"): [normalize_match(path_values)]},
                    "cycle": {(2, "structural"): []}, "fanout": {3: [normalize_fanout(fanout)]}}
        pg = MagicMock()
        graph = MagicMock()
        group_rows = {"chain": [path_values], "cycle": [], "fanout": [fanout]}
        pg.fetchall.side_effect = [rows for rows in group_rows.values() for _ in range(3)]
        graph.run.side_effect = [SimpleNamespace(data=lambda rows=rows: rows)
                                 for rows in group_rows.values() for _ in range(3)]

        @contextmanager
        def pg_reader(root):
            yield "postgresql", "test", None, pg

        @contextmanager
        def graph_reader(root):
            yield "neo4j", "test", graph

        with patch("src.run_benchmarks.benchmark_preflight", return_value=(dataset, identity, expected)), patch(
            "src.run_benchmarks.read_query", return_value=("query", {}),
        ), patch("src.run_benchmarks.postgres_reader", pg_reader), patch("src.run_benchmarks.neo4j_reader", graph_reader):
            completed = run_benchmarks(10000, self.config, self.root, smoke=True)
            with (completed / "raw.csv").open(newline="", encoding="utf-8") as raw:
                rows = list(csv.DictReader(raw))
            self.assertEqual((len(rows), sum(row["warmup"] == "True" for row in rows)), (18, 6))
            pg.fetchall.side_effect = [[]]
            with self.assertRaisesRegex(ValueError, "incorrect results"):
                run_benchmarks(10000, self.config, self.root, smoke=True)
            failed = next(path for path in completed.parent.iterdir() if path != completed)
            self.assertEqual(json.loads((failed / "metadata.json").read_bytes())["status"], "failed")
            self.assertIn("failed", (failed / "raw.csv").read_text())
            self.assertTrue((completed / "summary.csv").is_file())

    def test_stale_validation_stops_before_database_access(self):
        dataset = SimpleNamespace(summary={"status": "passed"}, path=Path("paysim_10000_augmented.csv"))
        directory = self.root / "results/validation"
        directory.mkdir(parents=True)
        (directory / "paysim_10000_augmented_validation.json").write_text('{"status":"stale"}')
        with patch("src.run_benchmarks.validate_dataset", return_value=dataset), patch(
            "src.run_benchmarks.compare_loaded_dataset",
        ) as reader:
            with self.assertRaisesRegex(ValueError, "Validation report differs"):
                benchmark_preflight(self.root, 10000)
            reader.assert_not_called()

    def test_reset_requires_confirmation_and_rejects_wrong_identity(self):
        with patch("src.reset_databases.ensure_dataset") as prepare, patch("src.reset_databases._delete_postgres") as delete:
            with self.assertRaisesRegex(ValueError, "confirm-delete"):
                reset_databases(10000, root=self.root)
            prepare.assert_not_called()
            delete.assert_not_called()
        with patch("src.reset_databases.postgres_reader") as reader:
            with self.assertRaisesRegex(ValueError, "dedicated"):
                verify_targets(self.root, {"dbname": "other"}, {"database": "neo4j"})
            reader.assert_not_called()

    def test_pending_import_marker_is_archived_only_after_both_mocked_resets_succeed(self):
        marker = self.root / "results" / PENDING_IMPORT
        marker.parent.mkdir(parents=True)
        marker.write_text('{"status":"unverified"}')
        archive = self.root / "results/reload_archive/check"
        with patch("src.reset_databases.ensure_dataset"), patch("src.reset_databases.load_pg"), patch(
            "src.reset_databases.load_graph",
        ), patch("src.reset_databases.verify_targets"), patch(
            "src.reset_databases.archive_receipts", return_value=archive,
        ), patch("src.reset_databases._delete_postgres"), patch(
            "src.reset_databases._delete_graph", side_effect=RuntimeError("fixture failure"),
        ) as graph:
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                reset_databases(1_000_000, confirm_delete=True, root=self.root)
            self.assertTrue(marker.exists())
            graph.side_effect = None
            reset_databases(1_000_000, confirm_delete=True, root=self.root)
        self.assertFalse(marker.exists())
        self.assertTrue((archive / PENDING_IMPORT).is_file())

    def test_ledger_requires_exact_unique_records_and_all_rows(self):
        for payloads, expected in (
            ([("A", "1"), ("B", "2")], None),
            ([("A", "1"), ("A", "1")], "duplicate"),
            ([("A", "1")], "missing"),
            ([("A", "wrong"), ("B", "2")], "mismatching"),
        ):
            with self.subTest(payloads=payloads), closing(sqlite3.connect(":memory:")) as ledger:
                ledger.executescript("CREATE TABLE transactions(id TEXT PRIMARY KEY,payload TEXT,neo4j INT DEFAULT 0);"
                                     "INSERT INTO transactions(id,payload) VALUES('A','1'),('B','2');")
                if expected:
                    with self.assertRaisesRegex(EquivalenceError, expected):
                        _mark_verified(ledger, "transactions", "neo4j", payloads)
                else:
                    _mark_verified(ledger, "transactions", "neo4j", payloads)

    def test_profile_preserves_language_preamble(self):
        self.assertEqual(profile_query("CYPHER 25\nMATCH (n) RETURN n"), "CYPHER 25\nPROFILE\nMATCH (n) RETURN n")


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell required")
class BenchmarkWorkflowTest(unittest.TestCase):
    def test_default_workflow_stops_before_reload_or_detection_on_failed_verification(self):
        source = Path(sys.executable)
        config = source.parent.parent / "pyvenv.cfg"
        if not config.is_file():
            self.skipTest("Project virtual environment launcher required")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / ".venv/Scripts/python.exe"
            launcher.parent.mkdir(parents=True)
            shutil.copyfile(source, launcher)
            shutil.copyfile(config, launcher.parent.parent / config.name)
            for folder in ("src", "scripts"):
                (root / folder).mkdir()
            script = root / "scripts/run_benchmark.ps1"
            shutil.copyfile(PROJECT_ROOT / "scripts/run_benchmark.ps1", script)
            for name, code in (("prepare_benchmark_dataset.py", 0), ("verify_database_equivalence.py", 9)):
                (root / "src" / name).write_text(f"raise SystemExit({code})\n", encoding="utf-8")
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-File", str(script)]
            result = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 9, result.stderr)
            refused = subprocess.run([*command, "-Reload"], cwd=root, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("ConfirmDelete", refused.stderr)

            # Use stub commands to test the authorized reload path without accessing a database.
            loader = root / "scripts/load_dataset.ps1"
            shutil.copyfile(PROJECT_ROOT / "scripts/load_dataset.ps1", loader)
            for name in ("reset_databases.py", "import_postgresql.py", "verify_database_equivalence.py"):
                (root / "src" / name).write_text("raise SystemExit(0)\n", encoding="utf-8")
            (root / "src/import_neo4j.py").write_text(
                "import sys\nprint(' '.join(sys.argv[1:]))\nraise SystemExit(0)\n", encoding="utf-8",
            )
            for size, expected in (
                ("100000", "--size 100000"),
                ("1000000", "--size 1000000 --batch-size 1000 --transaction-size 2000"),
            ):
                with self.subTest(size=size):
                    result = subprocess.run(
                        [*command[:-1], str(loader), "-Size", size, "-ConfirmDelete"], cwd=root,
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), expected)


if __name__ == "__main__":
    unittest.main()
