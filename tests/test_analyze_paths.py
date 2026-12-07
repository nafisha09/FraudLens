"""Verify reduced-graph path analysis against a small full-graph oracle."""

import csv
import itertools
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.analyze_paths import analyze_paths


# Each row is a separate directed transaction, even if endpoints are repeated.
FIXTURE = [
    ("A", "B", 3), ("B", "C", 3), ("C", "D", 2),
    ("B", "E", 4), ("E", "F", 5), ("F", "G", 6), ("G", "H", 7),
    ("J", "K", 7), ("K", "J", 2), ("K", "L", 1), ("L", "J", 4),
    ("X", "Y", 9),
]


def full_graph_counts(transactions):
    """Try all edge sequences, then deduplicate cycles by rotated edge IDs."""
    results = {"chain": {}, "cycle": {}}
    for hops in range(2, 6):
        chains = [0, 0, 0]
        cycles = [set(), set(), set()]
        for ids in itertools.product(range(len(transactions)), repeat=hops):
            edges = [transactions[index] for index in ids]
            if any(left[1] != right[0] for left, right in zip(edges, edges[1:])):
                continue
            accounts = [edge[0] for edge in edges] + [edges[-1][1]]
            steps = [edge[2] for edge in edges]
            qualifies = (
                True,
                steps == sorted(steps),
                steps == sorted(set(steps)),
            )
            if len(set(accounts)) == hops + 1:
                for index, matched in enumerate(qualifies):
                    chains[index] += matched
            elif accounts[0] == accounts[-1] and len(set(accounts[:-1])) == hops:
                key = min(ids[offset:] + ids[:offset] for offset in range(hops))
                for index, matched in enumerate(qualifies):
                    if matched:
                        cycles[index].add(key)
        results["chain"][hops] = tuple(chains)
        results["cycle"][hops] = tuple(map(len, cycles))
    return results


class AnalyzePathsTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.dataset = self.root / "transactions.csv"
        self.processed = self.root / "processed"
        self.output = self.root / "reports"

    def write_fixture(self, transactions):
        with self.dataset.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["step", "nameOrig", "type", "nameDest", "amount", "isFraud"])
            for row_id, (sender, receiver, step) in enumerate(transactions, start=1):
                writer.writerow([step, sender, "TRANSFER", receiver, row_id + 0.5, row_id % 2])

    def read_report(self, filename):
        with (self.output / filename).open(encoding="utf-8", newline="") as report:
            return list(csv.DictReader(report))

    def report_counts(self):
        return {
            kind: {
                int(row["hops"]): tuple(int(row[column]) for column in (
                    "structural", "non_decreasing", "strictly_increasing"
                ))
                for row in self.read_report(f"{kind}_counts_by_hop.csv")
            }
            for kind in ("chain", "cycle")
        }

    def test_exact_counts_and_cycle_rotation(self):
        self.write_fixture(FIXTURE)
        summary, _ = analyze_paths(self.dataset, self.processed, self.output, 3, 12, 8)
        expected = {
            "chain": {2: (9, 7, 6), 3: (4, 3, 3), 4: (2, 2, 2), 5: (1, 1, 1)},
            "cycle": {2: (1, 1, 1), 3: (1, 1, 1), 4: (0, 0, 0), 5: (0, 0, 0)},
        }
        self.assertEqual(self.report_counts(), expected)
        self.assertEqual(self.report_counts(), full_graph_counts(FIXTURE))
        self.assertEqual(summary["total_original_transactions"], 12)
        self.assertEqual(summary["overlapping_accounts"], 8)
        self.assertEqual(summary["retained_transactions"], 11)
        self.assertEqual(summary["reduced_graph_accounts"], 11)
        self.assertEqual(summary["largest_observed_chain_depth_within_tested_range"], 5)
        self.assertEqual(summary["largest_observed_cycle_depth_within_tested_range"], 3)
        self.assertTrue(summary["chains_found_at_maximum_tested_depth"])
        self.assertFalse(summary["cycles_found_at_maximum_tested_depth"])
        self.assertEqual(list(self.processed.iterdir()), [])

        # The five-hop chain retains sender-only A and receiver-only H.
        chain = next(row for row in self.read_report("example_chains.csv") if row["hops"] == "5")
        self.assertEqual(json.loads(chain["account_ids"]), ["A", "B", "E", "F", "G", "H"])
        self.assertEqual(json.loads(chain["transaction_ids"]), [1, 4, 5, 6, 7])
        cycles = {
            row["condition"]: row for row in self.read_report("example_cycles.csv")
            if row["hops"] == "3"
        }
        self.assertEqual(json.loads(cycles["structural"]["account_ids"]), ["J", "K", "L", "J"])
        temporal = cycles["strictly_increasing"]
        self.assertEqual(json.loads(temporal["account_ids"]), ["K", "L", "J", "K"])
        self.assertEqual(json.loads(temporal["transaction_ids"]), [10, 11, 8])
        self.assertEqual(json.loads(temporal["time_steps"]), [1, 4, 7])
        self.assertEqual(json.loads(temporal["fraud_labels"]), [0, 1, 0])
        self.assertEqual(json.loads(temporal["transaction_types"]), ["TRANSFER"] * 3)
        self.assertEqual(json.loads(temporal["amounts"]), [10.5, 11.5, 8.5])

        first_reports = {path.name: path.read_bytes() for path in self.output.iterdir()}
        analyze_paths(self.dataset, self.processed, self.output, 5, 12, 8)
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.output.iterdir()}, first_reports
        )

    def test_opposite_cycles_and_parallel_transactions(self):
        transactions = [
            ("A", "B", 1), ("B", "C", 2), ("C", "A", 3),
            ("A", "C", 1), ("C", "B", 2), ("B", "A", 3),
            ("A", "B", 1),
        ]
        self.write_fixture(transactions)
        analyze_paths(self.dataset, self.processed, self.output, 2, 7, 3)
        counts = self.report_counts()
        self.assertEqual(counts, full_graph_counts(transactions))
        self.assertEqual(counts["cycle"][3], (3, 3, 3))

    def test_empty_example_reports_and_dataset_checks(self):
        self.write_fixture([("A", "B", 1)])
        with self.assertRaisesRegex(ValueError, "Expected 2 transactions"):
            analyze_paths(self.dataset, self.processed, self.output, 1, 2, 0)
        with self.assertRaisesRegex(ValueError, "Expected 1 overlapping accounts"):
            analyze_paths(self.dataset, self.processed, self.output, 1, 1, 1)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.processed.iterdir()), [])
        analyze_paths(self.dataset, self.processed, self.output, 1, 1, 0,
                      expect_no_two_hop_cycles=True)
        for kind in ("chains", "cycles"):
            with (self.output / f"example_{kind}.csv").open(encoding="utf-8", newline="") as output:
                self.assertEqual(list(csv.reader(output)), [[
                    "hops", "condition", "transaction_ids", "account_ids", "time_steps",
                    "transaction_types", "amounts", "fraud_labels",
                ]])
        self.write_fixture([("A", "B", 1), ("B", "A", 2)])
        with self.assertRaisesRegex(ValueError, "Expected zero two-hop cycles"):
            analyze_paths(self.dataset, self.processed, self.output, 1, 2, 2,
                          expect_no_two_hop_cycles=True)
        self.assertEqual(list(self.processed.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
