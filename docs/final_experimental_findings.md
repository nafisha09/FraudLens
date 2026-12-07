# Final experimental findings

The figures in this document come from the three completed formal runs named by the [published manifest](../results/analysis/formal-4558aabe16d9/source_runs.json). Each engine executed 28 groups at three sizes, with five measured repetitions and two warm-ups per group. All 840 measured executions and 336 warm-ups passed their correctness checks. Smoke executions are excluded. [Runtime table](../results/analysis/formal-4558aabe16d9/runtime_summary.csv) · [Speedup table](../results/analysis/formal-4558aabe16d9/speedup.csv)

## Runtime comparison

| Background size | Lower chain median | Lower cycle median | Lower fan-out median |
| ---: | --- | --- | --- |
| 10K | PostgreSQL in 12/12 | PostgreSQL in 12/12 | PostgreSQL in 4/4 |
| 100K | Neo4j in 9/12 | Neo4j in 12/12 | Neo4j in 4/4 |
| 1M | Neo4j in 12/12 | Neo4j in 12/12 | PostgreSQL in 4/4 |

PostgreSQL led every small-dataset group. Its strongest observed advantage was the 10K three-hop nondecreasing chain, with medians of **11.07 ms** for PostgreSQL and **32.20 ms** for Neo4j. Neo4j’s strongest advantage was the 1M five-hop structural cycle, with medians of **10.626 s** for PostgreSQL and **1.733 s** for Neo4j. The PostgreSQL/Neo4j ratio was **6.13×**.

At 1M, the PostgreSQL/Neo4j median ratio ranged from **2.98× to 5.74×** for chain groups and **3.73× to 6.13×** for cycle groups. PostgreSQL’s structural cycle medians rose from **6.85 s** at two hops to **10.63 s** at five hops. Neo4j’s corresponding medians were **1.84 s** and **1.73 s**. Depth did not increase runtime monotonically across configurations. Exact hop lengths change the traversal workload and the number of returned matches.

Fan-out behaved differently from traversal. At 100K the PostgreSQL/Neo4j ratio ranged from **3.48 to 3.84**, while at 1M it ranged from **0.893 to 0.903**. The 1M representative PostgreSQL fan-out plan used `transactions_sender_id_idx`. This is an observed plan choice. The runtime reversal alone does not establish its cause. [1M execution plans](../results/query_plans/paysim_1000000_augmented/20261207T111110Z-9b01c960/plans.json)

## Exact correctness

| Background size | Chains | Cycles | Fan-out | Total per engine |
| ---: | ---: | ---: | ---: | ---: |
| 10K | 1,180 | 120 | 100 | 1,400 |
| 100K | 1,182 | 120 | 100 | 1,402 |
| 1M | 1,773 | 120 | 100 | 1,993 |

For each size, all 28 groups passed ground truth–PostgreSQL, ground truth–Neo4j, and PostgreSQL–Neo4j comparisons. Precision, recall, and F1 were 1.0, with zero missing or extra match keys, duplicate rows, or payload mismatches. The larger backgrounds added natural chain matches. The measurements assess transaction-pattern agreement, and the planted structures supply no real-world fraud labels. [10K verification](../results/reload_archive/20261207T095206Z-cd4588e4/verification/paysim_10000_augmented_detection_equivalence.json) · [100K verification](../results/reload_archive/20261207T101023Z-3e16407e/verification/paysim_100000_augmented_detection_equivalence.json) · [1M verification](../results/verification/paysim_1000000_augmented_detection_equivalence.json)

## Limitations

The study uses one PaySim-derived dataset family, one synthetic pattern generator, one shared laptop, and five measured repetitions per group. Warm caches, fixed engine order, driver decoding, operating system activity, and the DBMS planner can influence client-side measurements. Matching results across engines does not imply identical internal work. The demonstrated advantages apply to these workloads and do not establish how a denser graph, other versions or configurations, or real fraud patterns would perform. [Benchmark methodology](benchmark_methodology.md)
