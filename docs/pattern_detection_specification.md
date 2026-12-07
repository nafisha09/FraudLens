# Transaction pattern detection specification

PostgreSQL and Neo4j must detect the same directed transaction patterns on the complete imported dataset. Each PostgreSQL transaction row and each Neo4j `TRANSFERRED_TO` relationship represent one directed edge from sender to receiver. The stable `transaction_id` identifies the edge, and `step` is its discrete time value. Multiple edges can connect the same ordered pair of accounts.

This specification follows [the ground-truth enumerator](../src/generate_patterns.py) and [dataset preparation](../src/prepare_datasets.py). It uses the account and transaction mappings in the [PostgreSQL schema](postgresql_schema.md) and the [Neo4j schema](neo4j_schema.md).

## Multi-hop chains

A chain of exactly `h` hops takes `h` directed transactions through `h + 1` distinct accounts. Each transaction's receiver is the next transaction's sender. The tested lengths are 2, 3, 4, and 5. A five-hop chain belongs to the five-hop group. Its shorter contiguous subpaths qualify independently at their own lengths. A search bounded by five hops still has to report each exact length separately.

The ordered transaction ID sequence identifies the chain. Parallel transactions produce separate matches if they create different transaction ID sequences. The output includes each ordered sequence once per qualifying condition. A self-transfer repeats the current account and cannot be part of a chain. A chain may come from a segment of a cycle if the segment visits distinct accounts.

| Condition name | Chain qualification |
| --- | --- |
| `structural` | Every consecutive pair of transactions connects in the required direction, with no step comparison. |
| `non_decreasing` | Every successive transaction has `next_step >= previous_step`. |
| `strictly_increasing` | Every successive transaction has `next_step > previous_step`. |

The temporal groups overlap. A strictly increasing chain also belongs to the nondecreasing and structural groups. Equal step values can qualify as nondecreasing and leave the exact chronology within that step unknown.

## Cycles

A cycle of exactly `h` hops takes `h` directed transactions through `h` distinct accounts before returning to its starting account. The account sequence therefore contains `h + 1` entries. The final entry repeats the first, and the first `h` entries are pairwise distinct. The tested lengths are 2, 3, 4, and 5. A self-transfer closes in one hop and cannot appear in a tested simple cycle.

The canonical cycle identity is the lexicographically smallest rotation of its ordered transaction IDs. Rotate the account sequence and step sequence to the same starting edge, then repeat the rotated starting account at the end. Emit one row for each canonical sequence and qualifying condition. Parallel transactions can produce distinct cycles. A reverse traversal qualifies only if the necessary directed transactions exist. It is a separate cycle if its transaction sequence is outside the original rotation class. For a reciprocal two-edge cycle, traversing the same cycle from the other endpoint is a rotation.

| Condition name | Cycle qualification |
| --- | --- |
| `structural` | The directed simple cycle exists, with no step comparison. |
| `non_decreasing` | At least one rotation satisfies `next_step >= previous_step` for every consecutive pair in that rotation. |
| `strictly_increasing` | At least one rotation satisfies `next_step > previous_step` for every consecutive pair in that rotation. |

Check the `h - 1` successive step pairs in each candidate rotation. The last-to-first step comparison is excluded. A condition is recorded once even when several rotations qualify. All rows display the canonical rotation. Consequently, a temporal result can display a canonical step sequence that fails its condition while another rotation satisfies it.

## Fan-out

For each sender, collect the set of receivers reached by its outgoing transactions. A sender qualifies at each minimum threshold in 3, 5, 10, and 20 that its distinct recipient count meets or exceeds. A sender with 20 recipients produces one row for each of the four thresholds. Each row includes the complete recipient set, even when it is larger than the threshold.

Repeated transactions to the same receiver count once toward the distinct recipient total. The reference includes the sender itself once in its recipient set if it has a self-transfer. Sort recipient IDs lexicographically. Fan-out imposes no temporal or monetary conditions.

## Query scope

Evaluate all eligible transactions in the complete imported dataset, across all transaction categories and both provenance values. Keep synthetic identifier prefixes, `data_source`, `is_fraud`, and `is_flagged_fraud` out of detection filters. Account IDs and transaction IDs identify and order matches. Query inputs must be independent of specific identifiers in the development data, expected match counts, and the planted-pattern manifest. Use the ground truth only to evaluate correctness.

## Common result format

Use the following column names and order, matching the existing development files. Parse the array-valued CSV cells as JSON arrays. Account and transaction identifiers are strings, and hop counts, steps, thresholds, and recipient counts are integers.

| Pattern | CSV columns in order | Canonical comparison key |
| --- | --- | --- |
| Chain | `hops`, `condition`, `transaction_ids`, `account_ids`, `transaction_steps` | `(hops, condition, ordered transaction_ids)` |
| Cycle | `hops`, `condition`, `transaction_ids`, `account_ids`, `transaction_steps` | `(hops, condition, canonical transaction_ids)` |
| Fan-out | `minimum_distinct_recipients`, `sender`, `recipient_count`, `recipient_ids` | `(minimum_distinct_recipients, sender)` |

For paths and cycles, transaction and step arrays contain `hops` entries, and the account array contains `hops + 1` entries. The temporal condition strings are exactly the names in the tables above. Fan-out recipient IDs are unique, and `recipient_count` equals the array length.

Sort chain and cycle rows by numeric hop length, then condition text, then transaction ID sequence. Sort fan-out rows by numeric threshold, then sender ID. Use case-sensitive, lexicographic character order, consistent with Python string ordering in the reference. Compare sequences element by element and use the same ordering for cycle rotations and recipient lists. Where database collation differs, select equivalent ordering or normalize in shared result handling before comparison. Compare decoded field values to avoid treating CSV or JSON formatting differences as result differences.

## Verified development expectations

These counts describe `paysim_10000_augmented.csv`, with 10,660 transactions and 20,685 accounts as recorded in the [database equivalence report](../results/verification/paysim_10000_augmented_equivalence.json). The [preparation report](../results/preparation/paysim_10000_augmented_summary.json) and [synthetic summary](../results/synthetic/synthetic_generation_summary.json) agree with the counts derived from the match CSVs. A local read-only run of the reference enumerator over the complete augmented CSV reproduced every ground-truth match record.

| Exact hops | Chain structural | Chain nondecreasing | Chain strict | Cycle structural | Cycle nondecreasing | Cycle strict |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 220 | 190 | 190 | 10 | 10 | 10 |
| 3 | 150 | 110 | 110 | 10 | 10 | 10 |
| 4 | 80 | 50 | 50 | 10 | 10 | 10 |
| 5 | 10 | 10 | 10 | 10 | 10 | 10 |

| Minimum distinct recipients | Qualifying senders |
| ---: | ---: |
| 3 | 40 |
| 5 | 30 |
| 10 | 20 |
| 20 | 10 |

The match files live in [the augmented ground-truth directory](../data/processed/ground_truth/paysim_10000_augmented/). For this dataset, preparation verified that the original background contributes no matches and that the original and synthetic account sets are disjoint. The augmented match files are byte-for-byte identical to the synthetic match files. This equivalence applies to the verified development sample. Other background sizes may contribute natural matches and need their own complete ground truth.

The 220 structural two-hop chains include 100 segments from planted chains and 120 segments from planted cycles of lengths 3, 4, and 5. The exploratory [path script](../src/analyze_paths.py) uses the smallest starting account to count cycles once and can rotate a temporal example to show the qualifying order. Ground-truth exports use the smallest transaction-ID rotation for every condition. These conventions can display the same cycle differently while preserving the count. The [connectivity analysis](../src/analyze_connectivity.py) reports exploratory fan-out thresholds of 2, 3, 5, and 10. Detection uses the ground-truth thresholds of 3, 5, 10, and 20.

## Correctness evaluation

For each pattern, evaluate each hop-and-condition group or fan-out threshold separately. Let `E` be the set of expected canonical keys and `D` the set of detected canonical keys. Classify each key once.

| Measure | Definition |
| --- | --- |
| True positives (TP) | Keys in both `D` and `E`. |
| False positives (FP) | Keys in `D` that are absent from `E`. |
| False negatives (FN) | Keys in `E` that are absent from `D`. |
| Precision | `TP / (TP + FP)`. |
| Recall | `TP / (TP + FN)`. |
| F1-score | `2 × precision × recall / (precision + recall)`. |
| Exact match-set equality | `D = E`, so both FP and FN are zero. |

When both sets are empty, exact equality holds and precision, recall, and F1 are reported as 1 by convention. When exactly one set is empty, exact equality fails and all three scores are reported as 0. For nonempty sets with no shared key, report F1 as 0.

A complete correctness pass also requires exactly one row per key and matching payload fields for each shared key. Compare path account sequences and steps against ground truth. Compare every fan-out recipient and the recipient count. Report duplicate keys and payload mismatches separately from key-level metrics so set conversion cannot hide duplicate rows or incorrect payloads. Report representative missing or extra keys when equality fails.

These metrics measure detection of defined transaction patterns against reference matches. They do not measure real-world fraud classification accuracy or establish the movement of the same funds.

## Benchmarking considerations

- Use identical pattern semantics, condition groups, and thresholds in both engines on record-equivalent datasets.
- Materialize comparable results, including the same complete match identities and payload fields.
- Define equivalent execution timing boundaries, with correctness evaluation against ground truth measured separately.
- Document database-specific optimizations and their effect on the work measured.
