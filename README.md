# Graph vs Relational Detection of Fraud Rings in Mobile Financial Transactions

**CSE311 Database Management Systems · Team 6**

This project compares PostgreSQL 17.12 and Neo4j 2026.10.2 on directed transaction chains, cycles, and fan-out. Both implementations operate on the same PaySim-based data and are checked against complete reference result sets. A pattern can warrant investigation. It does not establish real-world fraud.

## Findings

- PostgreSQL had the lower median in all 28 query groups at 10K.
- Neo4j led all 12 cycle groups at 100K and all 24 chain and cycle groups at 1M. The strongest Neo4j advantage was **6.13×** for a structural five-hop cycle at 1M.
- Fan-out favored PostgreSQL at 10K and 1M and Neo4j at 100K.
- All 840 measured executions and 336 warm-ups passed their ground-truth checks. Across both engines, all three dataset sizes passed complete detection equivalence.

The results describe this workload, implementation, and laptop. See [final findings](docs/final_experimental_findings.md), [benchmark methodology](docs/benchmark_methodology.md), and the [formal run manifest](results/analysis/formal-4558aabe16d9/source_runs.json).

## Architecture

```mermaid
flowchart LR
    R[Raw PaySim CSV] --> P[Sampling and augmentation]
    P --> V[Hash and exact-value validation]
    V --> PG[PostgreSQL]
    V --> N[Neo4j]
    PG --> Q[Detection and benchmark runners]
    N --> Q
    P --> T[Reference ground truth]
    T --> Q
    Q --> O[Verified reports and plans]
    O --> A[FraudLens dashboard]
    PG -. Read-only live query .-> A
    N -. Read-only live query .-> A
```

| Path | Purpose |
| --- | --- |
| `src/` | Python preparation, validation, database, detection, benchmark, and dashboard modules |
| `database/` | PostgreSQL SQL and Neo4j Cypher schemas and verified queries |
| `scripts/` | Guarded Windows reload, detection, and benchmark workflows |
| `experiments/` | Benchmark configuration |
| `results/` | Sampling, validation, detection, benchmark, analysis, query plan, and verification evidence |
| `tests/`, `docs/` | Automated tests and project documentation |
| `app.py`, `.streamlit/`, `assets/` | FraudLens entry point, theme, and styles |

The stack is Python 3.12.10, Psycopg 3, the Neo4j Python driver, Pandas, Matplotlib, Streamlit, Plotly, and Python's standard library. FraudLens uses Plotly for interactive charts and transaction diagrams, and Pygments for SQL and Cypher syntax highlighting. SQLite is local scratch storage for exact validation or staging where needed.

## Data and setup

| PaySim background | Augmented transactions | Unique accounts |
| ---: | ---: | ---: |
| 10,000 | 10,660 | 20,685 |
| 100,000 | 100,660 | 193,642 |
| 1,000,000 | 1,000,660 | 1,648,762 |

The background samples are deterministic and nested, with seed 42. Each includes the same 660 disjoint synthetic transactions. Ground truth includes natural matches in larger samples. Raw and processed CSVs are ignored by Git, so regenerate them locally when needed. Saved dashboard pages use published reports and do not require either database or the raw CSV.

From the project root on Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
Copy-Item .env.example .env
. .\.venv\Scripts\Activate.ps1
```

On macOS or Linux, use `python3.12 -m venv .venv`, `source .venv/bin/activate`, `python -m pip install -r requirements-lock.txt`, and `cp .env.example .env`. Use the activated `python` for the Python commands below. Supply your own connection settings in `.env`. The placeholders and variable names are in [.env.example](.env.example).

### Set up the databases

1. In PostgreSQL, create the `fraud_user` login and the `fraud_detection` database owned by that login. Set the password privately. Connect to that database and apply [schema.sql](database/postgresql/schema.sql), then [indexes.sql](database/postgresql/indexes.sql) with `psql -f` or your SQL client.
2. In Neo4j Desktop or an equivalent local Neo4j 2026.10.2 instance, start the DBMS and select its `neo4j` database. Apply both constraints in [schema.cypher](database/neo4j/schema.cypher). Those constraints provide the required indexes. See [Neo4j schema](docs/neo4j_schema.md).
3. Put your connection details in `.env`. Use a private password and keep the file local.

### Prepare and load

Obtain the PaySim CSV and place it at `data/raw/PS_20174392719_1491204439457_log.csv`. The preparation scripts protect existing reports. A checkout with published reports but without processed CSVs should reproduce the pipeline in a separate source-only workspace with an empty `results/` directory. Copy the source, schema and query files, workflows, configuration, and dependency files there, then configure the virtual environment and raw CSV. In that workspace, run these commands in order.

```powershell
python src/sample_dataset.py --seed 42 --sizes 10000 100000 1000000
python src/generate_patterns.py
python src/prepare_datasets.py --size 10000
python src/validate_dataset.py --size 10000
python src/prepare_benchmark_dataset.py --size 100000
python src/prepare_benchmark_dataset.py --size 1000000
```

The importers require empty dedicated project databases. For an initial empty 10K load:

```powershell
python src/import_postgresql.py --size 10000
python src/import_neo4j.py --size 10000
python src/verify_database_equivalence.py --size 10000
```

Switching datasets **deletes existing project records** and requires explicit authorization. On Windows, use `scripts/load_dataset.ps1 -Size <size> -ConfirmDelete` after approval. On other platforms, run `python src/reset_databases.py --size <size> --confirm-delete` only after approval, then run both importers and the database equivalence verifier for that size. For 1M, pass `--batch-size 1000 --transaction-size 2000` to the Neo4j importer. The loader does this automatically. A failed bounded import requires authorized reset before retrying. [Import and reset methodology](docs/benchmark_methodology.md)

### Detection, benchmarking, and dashboard

Run all detection groups for the loaded dataset on Windows:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\run_all_detection.ps1 -Size 10000
```

On macOS/Linux, run each of the six `src/detect_*_postgresql.py` and `src/detect_*_neo4j.py` scripts with the same `--size` and `--all`, then run `python src/verify_detection_equivalence.py --size 10000`. Record-level database equivalence must already have passed. For a single group, use `--hops 3 --condition structural` for chains or cycles, or `--threshold 5` for fan-out.

The Windows workflow below benchmarks the currently loaded and verified size without a reset. With equivalent artifacts and active receipts on other platforms, run `python src/run_benchmarks.py --size 10000 --warmups 2 --repetitions 5`, `python src/analyze_benchmarks.py`, and `python src/collect_query_plans.py --size 10000` after detection and equivalence verification.

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\run_benchmark.ps1 -Size 10000
streamlit run app.py
python -m unittest discover -s tests -q
```

Without PowerShell activation, launch FraudLens with `.\.venv\Scripts\python.exe -m streamlit run app.py` from the root. Open the local URL printed by Streamlit and use the top navigation to explore Overview, Pattern Explorer, Performance, Correctness, and SQL vs Cypher. Saved evidence works offline. A live database query runs when you select **Live detection** and press **Run Detection**. See the [user guide](docs/user_guide.md) and [demonstration guide](docs/demonstration_guide.md).

## Reproducibility and limitations

Retain the original source bytes, dataset hashes, the seed and master sample, database versions, formal run manifest, and query files. Rerun the complete correctness checks for each reload. The benchmark measured client-side query execution and complete fetching with warm caches on one machine. Live UI timing, import duration, and execution-plan counters answer separate questions. Dataset density, cache state, resource limits, driver overhead, and implementation choices can change the results. The formal runs test structural detection against reference matches and provide no estimate of fraud classification accuracy.
