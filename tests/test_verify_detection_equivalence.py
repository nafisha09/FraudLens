"""Exercise complete CSV and report comparisons without database connections."""

import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.detect_chains_postgresql import COLUMNS as PATH_COLUMNS
from src.detect_chains_postgresql import evaluate_matches, normalize_match, select_groups
from src.detect_fanout import COLUMNS as FANOUT_COLUMNS
from src.detect_fanout import PAYLOAD, normalize_match as normalize_fanout
from src.generate_patterns import THRESHOLDS, Transaction, reference_matches
from src.sample_dataset import OUTPUT_COLUMNS
from src.validate_dataset import PROJECT_ROOT, resolve_dataset_paths
from src.verify_detection_equivalence import (
    ENGINES, PATTERNS, group_fields, verify_database_precondition, verify_detection_equivalence,
)


class DetectionEquivalenceTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        dataset, preparation = resolve_dataset_paths(5, self.root)
        self.name = dataset.stem
        self.results = self.root / "results"
        edges = [Transaction(f"T{i}", start, end, i + 1, "1")
                 for i, (start, end) in enumerate((("A", "B"), ("B", "C"), ("C", "A"), ("A", "A"), ("A", "C")))]
        self.write_csv(dataset, OUTPUT_COLUMNS, (
            (edge.transaction_id, edge.step, "TRANSFER", edge.amount, edge.sender, "0", "0", edge.receiver,
             "0", "0", "0", "0", "paysim") for edge in edges
        ))
        reference = reference_matches(edges)
        hashes = {dataset.name: hashlib.sha256(dataset.read_bytes()).hexdigest()}
        for pattern, folder in PATTERNS.items():
            fanout = pattern == "fanout"
            columns = FANOUT_COLUMNS if fanout else PATH_COLUMNS
            options = {"payload_columns": PAYLOAD} if fanout else {}
            parser = normalize_fanout if fanout else normalize_match
            groups = THRESHOLDS if fanout else select_groups(None, None, True)
            arrays = {"recipient_ids"} if fanout else set(PATH_COLUMNS[2:])
            rows = [tuple(json.dumps(value) if column in arrays else value
                          for column, value in zip(columns, row, strict=True)) for row in reference[pattern]]
            truth = self.root / "data/processed/ground_truth" / self.name / f"expected_{pattern}_matches.csv"
            self.write_csv(truth, columns, rows)
            hashes[truth.name] = hashlib.sha256(truth.read_bytes()).hexdigest()
            expected = [parser(dict(zip(columns, row, strict=True))) for row in rows]
            for engine, label in ENGINES.items():
                csv_path, report_path = self.paths(engine, folder)
                self.write_csv(csv_path, columns, rows)
                summaries = []
                for group in groups:
                    selected = [row for row in expected if (row.key[0] if fanout else row.key[:2]) == group]
                    summaries.append({**group_fields(pattern, group), **evaluate_matches(selected, selected, **options)})
                self.write_json(report_path, {
                    "dataset_sha256": hashes[dataset.name], "dataset_filename": dataset.name,
                    "mode": "all", "status": "passed", "database": {"engine": label}, "groups": summaries,
                })
        self.write_json(preparation, {
            "output_sha256": hashes, "transaction_counts": {"paysim": 5, "synthetic": 0, "total": 5},
            "account_counts": {"paysim": 3, "synthetic": 0, "total": 3, "overlap": 0},
            "unique_transaction_ids": 5,
        })
        self.database_report = self.results / "verification" / f"{self.name}_equivalence.json"
        pairs = ("csv_vs_postgresql", "csv_vs_neo4j", "postgresql_vs_neo4j")
        self.write_json(self.database_report, {
            "status": "passed", "dataset_sha256": hashes[dataset.name], "dataset_filename": dataset.name,
            "expected_accounts": 3, "expected_transactions": 5,
            "account_comparisons": {pair: {"missing": 0, "extra": 0} for pair in pairs},
            "transaction_comparisons": {
                pair: {"missing": 0, "extra": 0, "mismatched_transactions": 0} for pair in pairs
            },
            "sources": {source: {"unique_accounts": 3, "unique_transactions": 5,
                                 "issues": {}, "invalid_field_counts": {}} for source in ("csv", *ENGINES)},
        })

    def paths(self, engine, folder):
        base = self.results / "detection" / engine / self.name / folder
        return base / f"{folder}_all.csv", base / f"{folder}_all_correctness.json"

    def write_csv(self, path, columns, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(columns)
            writer.writerows(rows)

    def write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_complete_results_are_compared_in_28_groups(self):
        verify_database_precondition(5, self.root)
        report, passed = verify_detection_equivalence(5, self.root)
        self.assertTrue(passed)
        summary = json.loads(report.read_bytes())
        self.assertEqual(summary["combined_group_count"], 28)
        self.assertEqual(len(set(summary["combined_record_counts"].values())), 1)
        for pattern in summary["patterns"].values():
            self.assertTrue(all(group["f1_score"] == 1.0
                                for pair in pattern["comparisons"].values() for group in pair))

    def test_identical_wrong_payload_in_both_engines_fails(self):
        for engine in ENGINES:
            path, _ = self.paths(engine, "fanout")
            self.write_csv(path, FANOUT_COLUMNS, [(3, "A", 3, '["A", "B", "X"]')])
        report, passed = verify_detection_equivalence(5, self.root)
        comparison = json.loads(report.read_bytes())["patterns"]["fanout"]["comparisons"]
        self.assertFalse(passed)
        self.assertEqual(comparison["postgresql_vs_neo4j"][0]["payload_mismatches"], 0)
        self.assertEqual(comparison["ground_truth_vs_postgresql"][0]["payload_mismatches"], 1)
        self.assertEqual(comparison["ground_truth_vs_neo4j"][0]["payload_mismatches"], 1)

    def test_missing_extra_and_duplicate_results_fail(self):
        path, _ = self.paths("neo4j", "fanout")
        extra = (3, "X", 3, '["A", "B", "C"]')
        self.write_csv(path, FANOUT_COLUMNS, [extra, extra])
        report, passed = verify_detection_equivalence(5, self.root)
        self.assertFalse(passed)
        result = json.loads(report.read_bytes())["patterns"]["fanout"]["comparisons"]["ground_truth_vs_neo4j"][0]
        self.assertEqual((result["false_negatives"], result["false_positives"], result["duplicate_rows"]), (1, 1, 1))

    def test_missing_reports_and_invalid_hashes_or_groups(self):
        _, path = self.paths("neo4j", "cycles")
        report = json.loads(path.read_bytes())
        self.write_json(path, {**report, "dataset_sha256": "wrong"})
        with self.assertRaisesRegex(ValueError, "invalid dataset SHA-256"):
            verify_detection_equivalence(5, self.root)
        self.write_json(path, {**report, "groups": report["groups"][:-1]})
        with self.assertRaisesRegex(ValueError, "all required groups"):
            verify_detection_equivalence(5, self.root)
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            verify_detection_equivalence(5, self.root)

    def test_failed_recorded_status_and_invalid_live_preflight(self):
        _, path = self.paths("neo4j", "cycles")
        report = json.loads(path.read_bytes())
        self.write_json(path, {**report, "status": "failed"})
        _, passed = verify_detection_equivalence(5, self.root)
        self.assertFalse(passed)
        preflight = json.loads(self.database_report.read_bytes())
        self.write_json(self.database_report, {**preflight, "dataset_sha256": "wrong"})
        with self.assertRaisesRegex(ValueError, "does not match"):
            verify_database_precondition(5, self.root)


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell is required")
class DetectionWorkflowTest(unittest.TestCase):
    def test_command_order_and_immediate_stop_on_error(self):
        source = Path(sys.executable)
        config = source.parent.parent / "pyvenv.cfg"
        if not config.is_file():
            self.skipTest("Run from the project virtual environment to copy its launcher.")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "scripts/run_all_detection.ps1"
            workflow.parent.mkdir()
            shutil.copyfile(PROJECT_ROOT / "scripts/run_all_detection.ps1", workflow)
            launcher = root / ".venv/Scripts/python.exe"
            launcher.parent.mkdir(parents=True)
            shutil.copyfile(source, launcher)
            shutil.copyfile(config, launcher.parent.parent / config.name)
            scripts = root / "src"
            scripts.mkdir()
            detectors = ["detect_chains_postgresql.py", "detect_chains_neo4j.py",
                         "detect_cycles_postgresql.py", "detect_cycles_neo4j.py",
                         "detect_fanout_postgresql.py", "detect_fanout_neo4j.py"]
            verifier = "verify_detection_equivalence.py"
            stub = (
                "from pathlib import Path\n"
                "import sys\n"
                "name = Path(sys.argv[0]).name\n"
                "with Path('calls.txt').open('a', encoding='utf-8') as log:\n"
                "    log.write(' '.join([name, *sys.argv[1:]]) + '\\n')\n"
                "if Path('fail.txt').is_file() and name == 'detect_cycles_postgresql.py':\n"
                "    raise SystemExit(7)\n"
            )
            for name in (*detectors, verifier):
                (scripts / name).write_text(stub, encoding="utf-8")
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned",
                       "-File", str(workflow), "-Size", "5"]
            expected = [f"{verifier} --size 5 --preflight",
                        *(f"{name} --size 5 --all" for name in detectors), f"{verifier} --size 5"]
            log = root / "calls.txt"
            for fail, returncode, calls in ((False, 0, expected), (True, 7, expected[:4])):
                with self.subTest(fail=fail):
                    if fail:
                        (root / "fail.txt").touch()
                    log.write_text("", encoding="utf-8")
                    run = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=30)
                    self.assertEqual(run.returncode, returncode, run.stderr)
                    self.assertEqual(log.read_text(encoding="utf-8").splitlines(), calls)


if __name__ == "__main__":
    unittest.main()
