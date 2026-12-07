"""Partial dataset analysis, warm-up handling, and completed-run validation."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.analyze_benchmarks import analyze_benchmarks, read_completed_run, select_runs
from src.run_benchmarks import RAW_COLUMNS, write_table


class AnalyzeBenchmarksTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = self.root / "results/benchmarks"

    def fixture_run(self, size=10000, *, name="run-a", kind="formal", status="complete"):
        run = self.base / str(size) / name
        run.mkdir(parents=True)
        groups = [["chain", 2, "structural"], ["cycle", 2, "structural"], ["fanout", 3, ""]]
        config = {"engines": ["postgresql", "neo4j"], "warmups": 1, "repetitions": 1}
        metadata = {
            "status": status, "kind": kind, "size": size, "dataset_sha256": str(size),
            "configuration": config, "query_groups": groups, "query_sha256": {"test": "query"},
            "databases": {"postgresql": "17", "neo4j": "2026"}, "system": {"processor": "test"},
        }
        (run / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
        rows = [
            dict(zip(RAW_COLUMNS, (size, size + 660, size * 2, str(size), engine, "test",
                                   pattern, parameter if pattern != "fanout" else "", condition,
                                   parameter if pattern == "fanout" else "", 1, warmup,
                                   1 if warmup else seconds, 2, "passed"), strict=True))
            for engine, seconds in (("postgresql", .006), ("neo4j", .003))
            for pattern, parameter, condition in groups for warmup in (True, False)
        ]
        write_table(run / "raw.csv", RAW_COLUMNS, rows)
        return run, rows

    def test_partial_analysis_generates_figures_without_inventing_sizes(self):
        run, _ = self.fixture_run()
        self.fixture_run(100000, name="run-b", status="failed")
        self.fixture_run(10000, name="run-c", kind="smoke")
        self.assertEqual(select_runs(self.base), [run])
        path = analyze_benchmarks(self.root)
        speedup = (path / "speedup.csv").read_text()
        self.assertIn("0.006,0.003,2.0", speedup)
        self.assertNotIn("100000,", speedup)
        for name in ("chain_runtime.png", "cycle_runtime.png", "fanout_runtime.png",
                     "runtime_by_size.png", "speedup.png"):
            self.assertGreater((path / name).stat().st_size, 1000)

    def test_completed_runs_reject_duplicates_missing_rows_and_invalid_durations(self):
        run, rows = self.fixture_run()
        for bad in ([*rows, rows[0]], rows[:-1], [{**rows[0], "duration_seconds": "nan"}, *rows[1:]]):
            with self.subTest(count=len(bad)):
                write_table(run / "raw.csv", RAW_COLUMNS, bad)
                with self.assertRaises(ValueError):
                    read_completed_run(run)


if __name__ == "__main__":
    unittest.main()
