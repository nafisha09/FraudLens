"""Dashboard evidence selection, read-only safeguards, and visualization tests."""

import csv
import io
import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.dashboard_data import (
    DashboardError, DatasetInfo, current_dataset, filter_performance, live_detection, load_correctness,
    load_formal_results, matches_csv,
)
from src.dashboard_plots import ENGINE_COLORS, draw_match, interactive_match, match_geometry, runtime_chart, speedup_chart
from src.detect_chains_postgresql import ChainMatch, read_expected_matches
from src.detect_fanout import FanoutMatch
from src.run_benchmarks import RAW_COLUMNS, write_table


class DashboardTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.results = self.root / "results"
        self.analysis = self.results / "analysis/final"
        self.info = self.dataset(10000)

    @staticmethod
    def write(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def dataset(self, size):
        path = self.root / "data/processed/augmented" / f"paysim_{size}_augmented.csv"
        sha = str(size)
        transactions = {"paysim": size, "synthetic": 660, "total": size + 660}
        accounts = {"total": size * 2}
        metadata = {"transaction_counts": transactions, "account_counts": accounts}
        self.write(self.results / "validation" / f"{path.stem}_validation.json",
                   {"dataset": path.name, "dataset_sha256": sha, "status": "passed", **metadata})
        self.write(self.results / "preparation" / f"{path.stem}_summary.json", {
            "output_sha256": {path.name: sha, "expected_chain_matches.csv": "fixture"}, **metadata,
        })
        return DatasetInfo(size, path, sha, size + 660, size * 2)

    def benchmark_run(self, info, run_id, kind="formal"):
        path = self.results / "benchmarks" / info.path.stem / run_id
        engines = {"postgresql": {"database_version": "17.12"}, "neo4j": {"database_version": "2026.10.2"}}
        self.write(path / "metadata.json", {
            "kind": kind, "status": "complete", "size": info.size, "dataset_sha256": info.sha256,
            "configuration": {"engines": list(engines), "warmups": 1, "repetitions": 1},
            "query_groups": [["chain", 2, "structural"]], "query_sha256": {"query": "digest"},
            "databases": engines, "system": {"processor": "fixture"},
        })
        write_table(path / "raw.csv", RAW_COLUMNS, [
            dict(zip(RAW_COLUMNS, (info.size, info.transactions, info.accounts, info.sha256,
                                   engine, versions["database_version"], "chain", 2, "structural", "", 1,
                                   warmup, 10.0 if warmup else (0.004 if engine == "postgresql" else 0.002),
                                   2, "passed"), strict=True))
            for engine, versions in engines.items() for warmup in (True, False)
        ])

    def test_formal_manifest_filters_warmups_smoke_and_dataset(self):
        self.benchmark_run(self.info, "named")
        self.benchmark_run(self.info, "newer-smoke", "smoke")
        self.benchmark_run(self.dataset(100000), "second")
        self.write(self.analysis / "source_runs.json", ["named", "second"])
        report = load_formal_results(self.root, "final")
        self.assertEqual((report["measured"], report["warmups"]), (4, 4))
        runtime = filter_performance(report["runtime"], sizes=[100000], pattern="chain", parameters=[2],
                                     conditions=["structural"], engines=["postgresql"])
        self.assertEqual(list(runtime["median_seconds"]), [0.004])
        self.assertEqual(list(report["speedup"]["postgresql_over_neo4j"]), [2.0, 2.0])
        self.write(self.analysis / "source_runs.json", ["newer-smoke"])
        with self.assertRaisesRegex(DashboardError, "not a completed formal run"):
            load_formal_results(self.root, "final")

    def active_receipts(self, info):
        identities = {}
        for engine, label, name, version in (
            ("postgresql", "PostgreSQL", "local_pg", "17.12"), ("neo4j", "Neo4j", "local_graph", "2026.10.2"),
        ):
            identity = {"database_name": name, "database_version": version}
            identities[engine] = identity
            self.write(self.results / "import" / engine / f"{info.path.stem}_import.json", {
                "dataset_filename": info.path.name, "dataset_sha256": info.sha256, "status": "committed",
                "database_engine": label, "imported_account_count": info.accounts,
                "imported_transaction_count": info.transactions, **identity,
            })
        self.write(self.results / "verification" / f"{info.path.stem}_equivalence.json", {
            "dataset_filename": info.path.name, "dataset_sha256": info.sha256, "status": "passed",
            "expected_accounts": info.accounts, "expected_transactions": info.transactions,
            "databases": identities,
        })

    def test_current_scope_excludes_archived_receipts_and_rejects_missing_reports(self):
        current = self.dataset(1000000)
        self.active_receipts(current)
        old = self.results / "reload_archive/archived/verification" / f"{self.info.path.stem}_detection_equivalence.json"
        self.write(old, {"dataset_sha256": self.info.sha256, "dataset_filename": self.info.path.name, "status": "passed"})
        self.assertEqual(current_dataset(self.root)[0], current)
        self.assertTrue(load_correctness(self.root, self.info.size)[1])
        with self.assertRaisesRegex(DashboardError, "No current or archived"):
            load_correctness(self.root, current.size)

    def test_live_validation_and_connection_failure_are_safe(self):
        self.active_receipts(self.info)
        with patch("src.dashboard_data.postgres_reader") as reader:
            with self.assertRaises(DashboardError):
                live_detection(self.root, "postgresql", "chain", 6, "structural")
            reader.assert_not_called()
        with self.assertRaisesRegex(DashboardError, "without a temporal"):
            live_detection(self.root, "neo4j", "fanout", 3, "structural")

        @contextmanager
        def offline(root):
            raise RuntimeError("fixture-secret")
            yield

        with patch("src.dashboard_data.postgres_reader", offline), patch(
            "src.dashboard_data.read_query", return_value=("fixture", {}),
        ), patch("src.dashboard_data.read_expected_matches", return_value={(2, "structural"): []}):
            with self.assertRaisesRegex(DashboardError, "Check that") as error:
                live_detection(self.root, "postgresql", "chain", 2, "structural")
        self.assertNotIn("fixture-secret", str(error.exception))

    def test_csv_round_trip_and_graph_layout(self):
        cycle = ChainMatch(2, "structural", ("T1", "T2"), ("A", "B", "A"), (8, 1))
        path = self.root / "matches.csv"
        path.write_text(matches_csv("cycle", [cycle]), encoding="utf-8")
        self.assertEqual(read_expected_matches(path)[2, "structural"], [cycle])
        points, edges, omitted = match_geometry("cycle", cycle)
        self.assertEqual(len(points), 2)
        self.assertEqual([edge[:2] for edge in edges], [("A", "B"), ("B", "A")])
        self.assertEqual(omitted, 0)
        fanout = FanoutMatch(20, "A", 20, ("A", *[f"R{i}" for i in range(19)]))
        _, edges, omitted = match_geometry("fanout", fanout)
        self.assertEqual(edges[0][:2], ("A", "A"))
        self.assertEqual(omitted, 8)
        self.assertEqual(draw_match("fanout", fanout)[1], 8)
        exported = next(csv.DictReader(io.StringIO(matches_csv("fanout", [fanout]))))
        self.assertEqual(len(json.loads(exported["recipient_ids"])), 20)

    def test_interactive_cycle_shows_both_directions_and_transfer_details(self):
        cycle = ChainMatch(2, "structural", ("T1", "T2"), ("A", "B", "A"), (8, 1))
        figure, omitted = interactive_match("cycle", cycle)
        self.assertEqual(omitted, 0)
        self.assertEqual(figure.layout.dragmode, "pan")
        first, second = figure.layout.annotations
        self.assertLess(first.x, first.ax)
        self.assertGreater(second.x, second.ax)
        self.assertNotEqual(first.y, second.y)
        self.assertEqual(list(figure.data[1].customdata), [
            "A → B<br>Transaction T1<br>Step 8",
            "B → A<br>Transaction T2<br>Step 1",
        ])

    def test_interactive_fanout_preserves_self_transfer_and_caps_recipients(self):
        fanout = FanoutMatch(20, "A", 20, ("A", *[f"R{i}" for i in range(19)]))
        figure, omitted = interactive_match("fanout", fanout)
        self.assertEqual(omitted, 8)
        self.assertEqual(len(figure.layout.annotations), 12)
        self.assertEqual(len(figure.data[-1].text), 12)
        self.assertEqual(figure.data[-1].customdata[0], "Sender and recipient")
        self.assertGreater(max(figure.data[0].y[:25]), 0)

    def test_interactive_benchmark_units_colors_and_speedup(self):
        self.benchmark_run(self.info, "named")
        self.write(self.analysis / "source_runs.json", ["named"])
        report = load_formal_results(self.root, "final")
        runtime = runtime_chart(report["runtime"], "size", "Background size")
        self.assertEqual(runtime.layout.xaxis.categoryarray, ("10K",))
        self.assertEqual({trace.name: list(trace.y) for trace in runtime.data}, {"PostgreSQL": [4], "Neo4j": [2]})
        self.assertEqual({trace.line.color for trace in runtime.data}, set(ENGINE_COLORS.values()))
        variability = runtime_chart(report["runtime"], "hops", "Exact hops", variability=True)
        self.assertTrue(all(list(trace.y) == [0] for trace in variability.data))
        ratio = speedup_chart(report["speedup"], "hops", "Exact hops")
        self.assertEqual(list(ratio.data[0].y), [2])
        self.assertEqual(ratio.layout.yaxis.type, "log")
        self.assertEqual(ratio.layout.shapes[0].y0, 1)


if __name__ == "__main__":
    unittest.main()
