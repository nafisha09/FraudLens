# Benchmark methodology

## Scope and environment

This phase compares PostgreSQL 17.12 with Neo4j 2026.10.2 on the project’s Windows 11 machine, with a 13th Gen Intel Core i5-1335U, 10 cores, 12 logical processors and about 16 GB RAM. The project virtual environment uses Python 3.12.10. Benchmark metadata records the observed DBMS versions, Python and operating system information, logical CPU count, query hashes, dataset hash and effective configuration.

The local `assignment/` directory contained no assignment document when inspected. The repetition policy below is a project configuration. Check it against any course handout that is distributed separately.

| PaySim background | Augmented transactions | Accounts | Chain match records | Cycle match records | Fan-out match records |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 10,000 | 10,660 | 20,685 | 1,180 | 120 | 100 |
| 100,000 | 100,660 | 193,642 | 1,182 | 120 | 100 |
| 1,000,000 | 1,000,660 | 1,648,762 | 1,773 | 120 | 100 |

These counts come from the preparation and validation reports. Both larger samples use the seed-42 master sequence. An offline check confirmed that the smaller sample’s rows, including their original field values, occur in the larger sample at each nesting boundary. Each size uses the same 660 synthetic transactions. The reference enumerator computes complete ground truth from the augmented graph, including natural background matches. Exact monetary conversion is checked by the shared validator.

## Procedure

1. Verify the selected prepared dataset and its recorded SHA-256. The loader can prepare a missing 100K or 1M sample using the existing pipeline.
2. Verify both loaded databases at record level against the CSV. Use the explicit reload mode only when deletion has been authorized. Reload archives import and equivalence receipts before deleting records, then uses the existing importers and produces a fresh equivalence report.
3. Run all detection groups and compare ground truth, PostgreSQL and Neo4j at record level. Benchmark preflight rejects stale import-relative reports, recalculates detection correctness from the saved CSVs, and checks the current live database contents again.
4. Run the formal benchmarks. Use two warm-ups and five measured repetitions per group by default. Keep all query results materialized and check keys, payloads and duplicates after each execution, including warm-ups.
5. Analyze completed formal runs. Collect representative query execution plans in a separate step.

The groups are the 2-, 3-, 4- and 5-hop chain and cycle queries, each under structural, nondecreasing and strictly increasing conditions, plus fan-out thresholds of 3, 5, 10 and 20 distinct recipients. [Detection definitions](pattern_detection_specification.md)

## Timing and repetitions

The client uses `time.perf_counter` from immediately before query execution until the driver has fetched and materialized the full result. This includes server work, transfer and driver decoding. It excludes connection and transaction setup, dataset validation, normalization, result comparison and file output. The runner reuses one read connection per engine and executes queries sequentially in configuration order. Each engine runs the exact same query file used by its detection runner.

Warm-ups and measured repetitions are marked in `raw.csv`. Only measured, correct rows enter the aggregate calculations. Aggregates include mean, median, minimum, maximum, sample standard deviation and inclusive interquartile range. A group with one measured run reports zero for the two variability statistics.

The speedup ratio is PostgreSQL median duration divided by Neo4j median duration for the same dataset and group. Above 1 favors Neo4j for that group, below 1 favors PostgreSQL, and zero-duration cases leave the ratio blank.

The protocol uses ordinary warm caches. It leaves caches in place, imposes no artificial delays, and does not adjust indexes. Psycopg auto-preparation is disabled for the timed statements to avoid a preparation threshold changing behavior between repetitions. Neo4j may cache its compiled plans naturally. Planning and cache behavior remain engine-specific. Fixed engine order, filesystem caching, background workload, and the shared machine can affect results.

## Outputs and interruption recovery

- `results/benchmarks/<dataset>/<run>/` contains an atomic status file, durable raw attempts, per-engine aggregates and speedups. An interrupted attempt retains its own run directory. Start a new run to recover and keep its samples separate.
- `results/analysis/` contains CSV comparison and variability tables and 300 dpi PNGs. The default analysis selects completed formal runs with matching query hashes, groups, engine versions, machine metadata, warm-ups and repetition settings. It can show a single dataset size. The size plot shows the median of group medians. Smoke runs require an explicit `--run` and get their own analysis folder.
- `results/query_plans/` stores representative instrumented plans for a three-hop structural chain, a three-hop nondecreasing cycle and fan-out at five recipients. Plan statistics and preliminary detection timings are separate from formal benchmark measurements.

## Execution plans and scalability

The 10K plan collection showed recursive unions, work-table scans and hash joins for PostgreSQL paths. The cycle plan also used function scans for step rotations. PostgreSQL fan-out used a sequential scan, sort and aggregate. Neo4j used `VarLengthExpand(All)` for paths and a directed relationship-type scan with eager aggregation for fan-out. No index access operator was observed in these six development profiles.

Recursive SQL explicitly carries arrays of visited accounts, edge IDs and steps. Cypher expresses direction and hop bounds through path patterns. In both cases, path enumeration can grow rapidly with branching and hop count. Returning every matching record also imposes a materialization cost in both engines. Fan-out must scan relevant edges and retain distinct recipients before applying the threshold. PostgreSQL buffer counts and Neo4j database hits measure different operations, and plan instrumentation adds overhead. Use the plans to explain observed work within each engine. [PostgreSQL EXPLAIN](https://www.postgresql.org/docs/17/sql-explain.html) · [Neo4j result summaries](https://neo4j.com/docs/python-manual/current/result-summary/)

## Import modes and memory

The 10K and 100K reloads use a single Neo4j write transaction. UNWIND batches limit the rows sent per request. The writes become durable together after verification. A failed write rolls back the entire transaction, while a failed commit acknowledgement can leave the outcome uncertain. [Neo4j Python driver transactions](https://neo4j.com/docs/python-manual/current/transactions/)

The 1M reload uses 1,000 rows per UNWIND request and a cap of 2,000 writes per transaction. All account transactions commit before relationship loading starts. The cap is a conservative starting point, with no claim about peak memory or throughput until a full 1M run. A bounded transaction limits the outstanding writes within one commit. The complete import spans many commits, so earlier batches can remain after a failure. [Neo4j memory configuration](https://neo4j.com/docs/operations-manual/current/performance/memory-configuration/)

Bounded Neo4j imports and the 1M PostgreSQL COPY stage stream sorted, exact account IDs from a temporary SQLite table with a 16 MiB page-cache target. This avoids keeping an account set and a sorted copy during writes. PostgreSQL still uses one transaction for accounts and relationships. Neo4j verifies populated identifier counts under the existing uniqueness constraints. The full record-level comparison remains an independent check after import.

Validation streams transaction records while retaining exact identifier sets, so it still has a working set proportional to the number of accounts and transactions. The 1M record-level comparison streams through a separate SQLite ledger with a 32 MiB cache target, avoiding three in-memory copies. Query execution, plan collection and benchmarking still fully fetch each result. Ground truth for 1M has 1,993 final records in total, but intermediate traversal states, server sorts, page cache and write-ahead logs may be much larger.

At the latest check the machine had 15.64 GB RAM, 2.59 GB free RAM, and 113.07 GB free disk. A local 1M validation and account-staging run verified 1,000,660 transactions and 1,648,762 accounts with a peak Python working set of 337.6 MiB. This measurement covers the local process. No memory configuration was changed. The 10K and 100K formal workflows completed. Live 1M import memory and 1M query resource use remain unmeasured.

The bounded importer writes an unfinished-import marker before sending its first batch. It publishes a successful receipt only after all batches commit and the complete graph passes verification. Import and benchmark preflight reject a leftover marker. A failure leaves committed data in place and reports acknowledged writes. The authorized reset workflow archives the marker after both database resets complete. PostgreSQL deletion is transactional, while Neo4j deletion commits individual batches. If reset fails in one engine, inspect both databases before retrying.

Benchmarking assumes no concurrent writers. PostgreSQL uses a read-only repeatable-read transaction, and Neo4j uses read access. Their snapshots are independent. Import timings record a separate operation with different commit and staging costs. Formal detection measurements start after both databases have been loaded and independently verified.

## Commands

Run from the project root. A process-scoped `RemoteSigned` policy can run the local workflow when script execution is disabled by default.

```powershell
# Currently loaded dataset. No reset.
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\run_benchmark.ps1 -Size 10000

# After separate approval to delete and reload project records.
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\run_benchmark.ps1 -Size 100000 -Reload -ConfirmDelete
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\run_benchmark.ps1 -Size 1000000 -Reload -ConfirmDelete

# Timings only, with fresh preflight on the already-loaded and verified dataset.
.\.venv\Scripts\python.exe .\src\run_benchmarks.py --size 10000 --warmups 2 --repetitions 5
```
