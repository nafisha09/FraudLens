# Short project demonstration

Allow about five minutes. Start with the [dashboard](user_guide.md) and keep saved results available as a fallback if a database is offline.

1. **Overview, 30 seconds.** Introduce Team 6, the same-data comparison, and the three dataset sizes. Explain that the structures are indicators for review.
2. **Explorer, one minute.** Show a three-hop saved cycle and its directed edges. Switch to fan-out and show the complete recipient table and CSV download. If the active databases are available, run one two-hop structural chain explicitly and point out the interactive timing label.
3. **Correctness, 45 seconds.** Compare all three sources through the pair selector. Show a historical 10K or 100K report and the verification associated with the active dataset. Point out exact match-set equality and zero duplicate or payload discrepancies.
4. **Performance, 90 seconds.** Select structural chains and compare 10K with 1M. Then show 1M structural five-hop cycles and fan-out to illustrate the measured change in the leading engine. Use the ratio definition and avoid generalizing across workloads.
5. **SQL vs Cypher, 45 seconds.** Show a recursive SQL path and the matching Cypher traversal. Display the 1M fan-out plan and mention the PostgreSQL sender index only for that observed plan.

Finish with the [formal findings](final_experimental_findings.md) and explain the limits of one dataset family and one machine.
