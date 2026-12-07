"""Validate synthetic artifacts using planted-component windows as a test oracle."""

import csv
import hashlib
import json
import unittest
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.generate_patterns import Transaction, generate_patterns, reference_matches


class GeneratePatternsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        self.reports = self.root / "reports"

    def read_csv(self, path):
        with path.open(encoding="utf-8", newline="") as source:
            return list(csv.DictReader(source))

    def read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def test_default_dataset_and_manifest(self):
        generate_patterns(self.data, self.reports)
        rows = self.read_csv(self.data / "synthetic_transactions.csv")
        manifest = self.read_json(self.data / "planted_patterns.json")
        transactions = {row["transaction_id"]: row for row in rows}
        self.assertEqual(len(rows), 660)
        self.assertEqual(len(transactions), 660)
        self.assertEqual(len(manifest), 120)
        self.assertEqual(len({pattern["pattern_id"] for pattern in manifest}), 120)
        self.assertEqual(list(transactions), [f"SYN_{index:08d}" for index in range(1, 661)])
        self.assertEqual(list(rows[0]), [
            "transaction_id", "step", "type", "amount", "nameOrig", "oldbalanceOrg",
            "newbalanceOrig", "nameDest", "oldbalanceDest", "newbalanceDest", "isFraud",
            "isFlaggedFraud", "data_source",
        ])
        for row in rows:
            self.assertTrue(1 <= int(row["step"]) <= 743)
            self.assertGreater(Decimal(row["amount"]), 0)
            self.assertEqual(row["type"], "TRANSFER")
            self.assertEqual(row["data_source"], "synthetic")
            for attribute in ("oldbalanceOrg", "newbalanceOrig", "oldbalanceDest",
                              "newbalanceDest", "isFraud", "isFlaggedFraud"):
                self.assertEqual(row[attribute], "")

        seen_accounts = set()
        seen_transactions = Counter()
        configurations = Counter()
        for pattern in manifest:
            kind, size = pattern["pattern_type"], pattern["configured_size"]
            configurations[kind, size] += 1
            ids, accounts = pattern["transaction_ids"], pattern["account_ids"]
            steps = [int(transactions[identifier]["step"]) for identifier in ids]
            pairs = [(transactions[identifier]["nameOrig"], transactions[identifier]["nameDest"])
                     for identifier in ids]
            self.assertEqual(len(ids), size)
            self.assertEqual(len(accounts), size + 1)
            self.assertEqual(steps, pattern["transaction_steps"])
            self.assertTrue(seen_accounts.isdisjoint(accounts))
            self.assertTrue(all(account.startswith(f"SYN_{pattern['pattern_id']}_")
                                for account in accounts))
            seen_accounts.update(accounts)
            seen_transactions.update(ids)
            if kind == "cycle":
                self.assertEqual(accounts[0], accounts[-1])
                self.assertEqual(len(set(accounts[:-1])), size)
            else:
                self.assertEqual(len(set(accounts)), size + 1)
            if kind == "fanout":
                self.assertEqual(pattern["sender"], accounts[0])
                self.assertEqual(pattern["recipient_ids"], accounts[1:])
                self.assertEqual(pairs, [(accounts[0], account) for account in accounts[1:]])
            else:
                self.assertEqual(pairs, list(zip(accounts, accounts[1:])))
                self.assertEqual(steps, sorted(set(steps)))
        self.assertEqual(configurations, {
            (kind, size): 10 for kind, sizes in (
                ("chain", (2, 3, 4, 5)), ("cycle", (2, 3, 4, 5)), ("fanout", (3, 5, 10, 20)),
            ) for size in sizes
        })
        self.assertEqual(seen_transactions, Counter(transactions.keys()))
        self.assertEqual(len(seen_accounts), 740)

        summary = self.read_json(self.reports / "synthetic_generation_summary.json")
        self.assertEqual(summary["total_unique_accounts"], 740)
        self.assertEqual(summary["total_generated_transactions"], 660)
        self.assertEqual(summary["total_planted_instances"], 120)
        self.assertEqual(summary["unavailable_attribute_values"], 3960)
        self.assertEqual(summary["transactions_by_pattern_type"], {"cycle": 140, "chain": 140, "fanout": 380})
        files = {path.name: path for directory in (self.data, self.reports) for path in directory.iterdir()
                 if path.name != "synthetic_generation_summary.json"}
        self.assertEqual(summary["sha256"], {
            name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()
        })

    def test_complete_expected_match_sets(self):
        generate_patterns(self.data, self.reports)
        manifest = self.read_json(self.data / "planted_patterns.json")
        expected = {"chain": set(), "cycle": set(), "fanout": set()}

        def remember(kind, ids, accounts, steps):
            expected[kind].add((len(ids), "structural", ids, accounts, steps))
            # Whole cycles in this fixture were planted in ascending ID and step
            # order. Chain windows can wrap around and lose temporal validity.
            if steps == tuple(sorted(steps)):
                expected[kind].add((len(ids), "non_decreasing", ids, accounts, steps))
                if len(set(steps)) == len(steps):
                    expected[kind].add((len(ids), "strictly_increasing", ids, accounts, steps))

        for pattern in manifest:
            kind, size = pattern["pattern_type"], pattern["configured_size"]
            ids, accounts, steps = map(tuple, (pattern["transaction_ids"], pattern["account_ids"],
                                               pattern["transaction_steps"]))
            if kind == "fanout":
                recipients = tuple(sorted(pattern["recipient_ids"]))
                for threshold in (3, 5, 10, 20):
                    if size >= threshold:
                        expected[kind].add((threshold, accounts[0], size, recipients))
                continue
            if kind == "cycle":
                remember("cycle", ids, accounts, steps)
            for hop in range(2, 6):
                if kind == "chain":
                    for start in range(size - hop + 1):
                        remember("chain", ids[start:start + hop], accounts[start:start + hop + 1],
                                 steps[start:start + hop])
                elif hop < size:
                    for start in range(size):
                        offsets = [(start + delta) % size for delta in range(hop)]
                        remember("chain", tuple(ids[i] for i in offsets),
                                 tuple(accounts[i] for i in offsets) + (accounts[(start + hop) % size],),
                                 tuple(steps[i] for i in offsets))

        # At two hops, planted chains contribute 10 * (1+2+3+4) and
        # planted cycles contribute 10 * (3+4+5) simple directed paths.
        for kind, structural in (("chain", [220, 150, 80, 10]), ("cycle", [10, 10, 10, 10])):
            rows = self.read_csv(self.data / f"expected_{kind}_matches.csv")
            actual = [
                (int(row["hops"]), row["condition"], *(tuple(json.loads(row[field])) for field in
                     ("transaction_ids", "account_ids", "transaction_steps")))
                for row in rows
            ]
            self.assertEqual(len(actual), len(expected[kind]))
            self.assertEqual(set(actual), expected[kind])
            count_rows = self.read_csv(self.reports / f"expected_{kind}_counts.csv")
            self.assertEqual([int(row["structural"]) for row in count_rows], structural)
            for row in count_rows:
                for condition in ("structural", "non_decreasing", "strictly_increasing"):
                    self.assertEqual(int(row[condition]), sum(
                        hop == int(row["hops"]) and name == condition for hop, name, *_ in actual
                    ))

        rows = self.read_csv(self.data / "expected_fanout_matches.csv")
        actual = [(int(row["minimum_distinct_recipients"]), row["sender"], int(row["recipient_count"]),
                   tuple(json.loads(row["recipient_ids"]))) for row in rows]
        self.assertEqual(len(actual), len(expected["fanout"]))
        self.assertEqual(set(actual), expected["fanout"])
        counts = self.read_csv(self.reports / "expected_fanout_counts.csv")
        self.assertEqual([int(row["matches"]) for row in counts], [40, 30, 20, 10])

    def test_temporal_rotation_and_distinct_recipients(self):
        edges = [
            Transaction("1", "A", "B", 8, "1.00"),
            Transaction("2", "B", "C", 1, "1.00"),
            Transaction("3", "C", "A", 4, "1.00"),
            Transaction("4", "X", "Y", 1, "1.00"),
            Transaction("5", "X", "Y", 1, "1.00"),
            Transaction("6", "X", "Z", 1, "1.00"),
            Transaction("7", "B", "D", 8, "1.00"),
        ]
        matches = reference_matches(edges)
        self.assertEqual(matches["cycle"], [
            (3, condition, ("1", "2", "3"), ("A", "B", "C", "A"), (8, 1, 4))
            for condition in ("structural", "non_decreasing", "strictly_increasing")
        ])
        self.assertEqual(matches["fanout"], [])
        self.assertEqual([row[1] for row in matches["chain"] if row[2] == ("1", "7")],
                         ["structural", "non_decreasing"])

    def test_determinism_overwrite_protection_and_cleanup(self):
        generate_patterns(self.data, self.reports, instances_per_config=1)
        original = {path: path.read_bytes() for directory in (self.data, self.reports)
                    for path in directory.iterdir()}
        self.assertEqual(len(original), 9)
        with self.assertRaisesRegex(FileExistsError, "--overwrite"):
            generate_patterns(self.data, self.reports, seed=11, instances_per_config=1)
        with patch("src.generate_patterns.write_json", side_effect=OSError("test write failure")):
            with self.assertRaisesRegex(OSError, "test write failure"):
                generate_patterns(self.data, self.reports, seed=11, instances_per_config=1, overwrite=True)
        self.assertEqual({path: path.read_bytes() for directory in (self.data, self.reports)
                          for path in directory.iterdir()}, original)
        generate_patterns(self.data, self.reports, instances_per_config=1, overwrite=True)
        self.assertEqual({path: path.read_bytes() for directory in (self.data, self.reports)
                          for path in directory.iterdir()}, original)

    def test_invalid_instance_counts(self):
        for instances in (0, -1, 2_000_000):
            with self.subTest(instances=instances), self.assertRaises(ValueError):
                generate_patterns(self.data, self.reports, instances_per_config=instances)
        self.assertFalse(self.data.exists())
        self.assertFalse(self.reports.exists())


if __name__ == "__main__":
    unittest.main()
