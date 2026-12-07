"""Reference semantics and mocked Neo4j cycle query tests."""

import unittest
from unittest.mock import MagicMock, patch

from neo4j import READ_ACCESS
from neo4j.exceptions import Neo4jError

from src.detect_chains_neo4j import execute_queries, render_query
from src.detect_chains_postgresql import ChainDetectionError, evaluate_matches, normalize_match
from src.generate_patterns import Transaction, reference_matches
from src.validate_dataset import PROJECT_ROOT


def cycles(edges):
    return reference_matches([Transaction(identifier, sender, receiver, step, "1.00")
                              for identifier, sender, receiver, step in edges])["cycle"]


class Neo4jCycleTest(unittest.TestCase):
    def setUp(self):
        self.query = (PROJECT_ROOT / "database/neo4j/queries/detect_cycles.cypher").read_text()
        self.settings = {"uri": "neo4j://localhost:7687", "database": "test", "user": "user", "password": "fixture"}
        self.driver = self.enterContext(patch("src.detect_chains_neo4j.GraphDatabase.driver"))
        self.session = self.driver.return_value.__enter__.return_value.session
        self.tx = self.session.return_value.__enter__.return_value.begin_transaction.return_value.__enter__.return_value
        self.info, self.version, self.result = (MagicMock() for _ in range(3))
        self.info.single.return_value = {"name": "test"}
        self.version.single.return_value = {"version": "2026.10.2"}
        self.tx.run.side_effect = [self.info, self.version, self.result]

    def test_reference_temporal_rotation_and_unqualifying_cycles(self):
        for steps, expected in (
            ((8, 1, 4), {"structural", "non_decreasing", "strictly_increasing"}),
            ((7, 7, 7), {"structural", "non_decreasing"}),
            ((1, 3, 2, 4), {"structural"}),
        ):
            with self.subTest(steps=steps):
                accounts = "ABCD"[:len(steps)]
                matches = cycles([(f"T{i}", account, accounts[(i + 1) % len(steps)], steps[i])
                                  for i, account in enumerate(accounts)])
                self.assertEqual({row[1] for row in matches}, expected)
                self.assertEqual(len(matches), len(expected))
                self.assertTrue(all(row[-1] == steps for row in matches))

    def test_reference_keeps_parallel_edges_and_rejects_repeated_vertices(self):
        matches = cycles([("T1", "A", "B", 4), ("T2", "A", "B", 4),
                          ("T3", "B", "A", 2), ("T4", "B", "B", 3),
                          ("T5", "A", "C", 1), ("T6", "C", "A", 2)])
        structural = {(hops, ids) for hops, mode, ids, *_ in matches if mode == "structural"}
        self.assertEqual(structural, {(2, ("T1", "T3")), (2, ("T2", "T3")), (2, ("T5", "T6"))})

    def test_binding_materialization_and_canonical_payload(self):
        expected = {"hops": 3, "condition": "strictly_increasing", "transaction_ids": ["T0", "T1", "T2"],
                    "account_ids": ["A", "B", "C", "A"], "transaction_steps": [8, 1, 4]}
        group = (3, "strictly_increasing")
        self.result.data.return_value = [expected]
        _, results = execute_queries(self.settings, self.query, (group,))
        rendered = render_query(self.query, 3)
        self.assertIn("->{3}(finish:Account)", rendered)
        self.assertIn("WHERE finish = start", rendered)
        self.assertIn("single(j IN range(0, hops - 1)", rendered)
        self.assertNotIn("MATCH cycle = ACYCLIC", rendered)
        self.tx.run.assert_called_with(rendered, condition=group[1])
        self.session.assert_called_once_with(database="test", default_access_mode=READ_ACCESS)
        self.result.data.assert_called_once_with()
        actual = list(map(normalize_match, results[group][0]))
        self.assertEqual(evaluate_matches([normalize_match(expected)], actual)["status"], "passed")

    def test_bad_quantifier_and_database_failure(self):
        with self.assertRaises(ValueError):
            execute_queries(self.settings, self.query, ((True, "structural"),))
        self.driver.assert_not_called()
        self.result.data.side_effect = Neo4jError("fixture")
        with self.assertRaisesRegex(ChainDetectionError, "query for 2 hops"):
            execute_queries(self.settings, self.query, ((2, "structural"),))


if __name__ == "__main__":
    unittest.main()
