"""Read dashboard evidence and run explicitly requested, read-only detection."""

import csv
import io
import json
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import pandas as pd

from .analyze_benchmarks import read_completed_run
from .benchmark_connections import neo4j_reader, postgres_reader
from .detect_chains_postgresql import COLUMNS as PATH_COLUMNS
from .detect_chains_postgresql import evaluate_matches, normalize_match, read_expected_matches, select_groups
from .detect_fanout import COLUMNS as FANOUT_COLUMNS
from .detect_fanout import PAYLOAD, normalize_match as normalize_fanout, read_matches
from .generate_patterns import CONDITIONS, HOPS, THRESHOLDS
from .import_neo4j import PENDING_IMPORT
from .run_benchmarks import SIZES, aggregate, read_query, speedup_rows
from .validate_dataset import PROJECT_ROOT
from .verify_database_equivalence import verify_import_reports
from .verify_detection_equivalence import read_correctness_report


ENGINES = {"postgresql": "PostgreSQL", "neo4j": "Neo4j"}
PATTERNS = {"chain": "Chain", "cycle": "Cycle", "fanout": "Fan-out"}
FOLDERS = {"chain": "chains", "cycle": "cycles", "fanout": "fanout"}
CONDITION_LABELS = {"structural": "Structural", "non_decreasing": "Nondecreasing",
                    "strictly_increasing": "Strictly increasing"}
FINAL_ANALYSIS = "formal-4558aabe16d9"


class DashboardError(ValueError):
    """A safe, actionable dashboard error."""


@dataclass(frozen=True, slots=True)
class DatasetInfo:
    size: int
    path: Path
    sha256: str
    transactions: int
    accounts: int


def read_report(path):
    try:
        report = json.loads(path.read_bytes())
    except FileNotFoundError:
        raise DashboardError(f"Missing report {path.name}. Check the published project results.") from None
    except (OSError, ValueError):
        raise DashboardError(f"Could not read report {path.name}.") from None
    if not isinstance(report, dict):
        raise DashboardError(f"Invalid report {path.name}.")
    return report


def dataset_info(root, size):
    if type(size) is not int or size not in SIZES:
        raise DashboardError("Choose a supported dataset size.")
    stem = f"paysim_{size}_augmented"
    path = root / "data/processed/augmented" / f"{stem}.csv"
    validation = read_report(root / "results/validation" / f"{stem}_validation.json")
    preparation = read_report(root / "results/preparation" / f"{stem}_summary.json")
    digest = validation["dataset_sha256"]
    if (validation["status"] != "passed" or validation["dataset"] != path.name
            or preparation["output_sha256"].get(path.name) != digest
            or validation["transaction_counts"] != preparation["transaction_counts"]
            or validation["account_counts"] != preparation["account_counts"]
            or validation["transaction_counts"]["paysim"] != size):
        raise DashboardError(f"Dataset receipts disagree for {path.name}.")
    return DatasetInfo(size, path, digest, validation["transaction_counts"]["total"],
                       validation["account_counts"]["total"])


def load_formal_results(root=PROJECT_ROOT, analysis_name=FINAL_ANALYSIS):
    directory = root / "results/analysis" / analysis_name
    manifest = directory / "source_runs.json"
    try:
        run_ids = json.loads(manifest.read_bytes())
    except (OSError, ValueError):
        raise DashboardError(f"Cannot read the formal run manifest {analysis_name}/source_runs.json.") from None
    if (not isinstance(run_ids, list) or not run_ids
            or any(not isinstance(run_id, str) or Path(run_id).name != run_id for run_id in run_ids)
            or len(set(run_ids)) != len(run_ids)):
        raise DashboardError("The formal run manifest is invalid.")
    run_root = root / "results/benchmarks"
    metadata_rows, raw, sizes = [], [], set()
    for run_id in run_ids:
        # Match the exact run ID from the manifest. Never infer a run from file timestamps.
        candidates = [folder / run_id for folder in run_root.iterdir()
                      if (folder / run_id / "metadata.json").is_file()] if run_root.is_dir() else []
        if len(candidates) != 1:
            raise DashboardError(f"Formal run {run_id} is missing or ambiguous.")
        metadata = read_report(candidates[0] / "metadata.json")
        if metadata.get("kind") != "formal" or metadata.get("status") != "complete":
            raise DashboardError(f"Run {run_id} is not a completed formal run.")
        metadata, rows = read_completed_run(candidates[0])
        info = dataset_info(root, metadata["size"])
        if (info.size in sizes or metadata["dataset_sha256"] != info.sha256
                or candidates[0].parent.name != info.path.stem
                or any(row["transactions"] != info.transactions or row["accounts"] != info.accounts
                       for row in rows)):
            raise DashboardError(f"Formal run {run_id} has inconsistent dataset metadata.")
        sizes.add(info.size)
        metadata_rows.append(metadata)
        raw.extend(rows)
    baseline = metadata_rows[0]
    for entry in metadata_rows[1:]:
        if (any(entry[key] != baseline[key] for key in ("databases", "query_groups", "query_sha256", "system"))
                or any(entry["configuration"][key] != baseline["configuration"][key]
                       for key in ("engines", "warmups", "repetitions"))):
            raise DashboardError("The formal run manifest mixes incompatible runs.")
    summaries = aggregate(raw)
    return {
        "directory": directory, "run_ids": run_ids, "versions": baseline["databases"],
        "measured": sum(not row["warmup"] for row in raw), "warmups": sum(row["warmup"] for row in raw),
        "runtime": pd.DataFrame(summaries), "speedup": pd.DataFrame(speedup_rows(summaries)),
    }


def filter_performance(frame, *, sizes, pattern, parameters, conditions=(), engines=()):
    parameter = "threshold" if pattern == "fanout" else "hops"
    selected = frame[frame["size"].isin(sizes) & frame["pattern"].eq(pattern) & frame[parameter].isin(parameters)]
    if pattern != "fanout":
        selected = selected[selected["condition"].isin(conditions)]
    if engines and "engine" in selected:
        selected = selected[selected["engine"].isin(engines)]
    return selected.copy()


def _validate_group(engine, pattern, parameter, condition):
    if engine not in ENGINES or pattern not in PATTERNS or type(parameter) is not int:
        raise DashboardError("Select a valid engine and pattern parameter.")
    if pattern == "fanout":
        if parameter not in THRESHOLDS or condition:
            raise DashboardError("Choose a supported fan-out threshold without a temporal condition.")
        return parameter
    if parameter not in HOPS or condition not in CONDITIONS:
        raise DashboardError("Choose a supported exact hop length and temporal condition.")
    return parameter, condition


def saved_detection(root, size, engine, pattern, parameter, condition=""):
    group = _validate_group(engine, pattern, parameter, condition)
    info = dataset_info(root, size)
    folder = FOLDERS[pattern]
    directory = root / "results/detection" / engine / info.path.stem / folder
    groups = THRESHOLDS if pattern == "fanout" else select_groups(None, None, True)
    status, indexed = read_correctness_report(directory / f"{folder}_all_correctness.json",
                                              info, engine, pattern, groups)
    if status != "passed" or indexed[group]["status"] != "passed":
        raise DashboardError("The saved detection group has not passed verification.")
    path = directory / f"{folder}_all.csv"
    if not path.is_file():
        raise DashboardError(f"Missing saved results {path.name} for {ENGINES[engine]} and {size:,} rows.")
    rows = (read_matches if pattern == "fanout" else read_expected_matches)(path)[group]
    if (len(rows) != indexed[group]["detected_count"] or len({row.key for row in rows}) != len(rows)):
        raise DashboardError("Saved results disagree with the verified group counts.")
    return sorted(rows), indexed[group]


def match_records(pattern, rows):
    columns = FANOUT_COLUMNS if pattern == "fanout" else PATH_COLUMNS
    return [{column: getattr(row, column) for column in columns} for row in rows]


def matches_csv(pattern, rows):
    columns = FANOUT_COLUMNS if pattern == "fanout" else PATH_COLUMNS
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for record in match_records(pattern, rows):
        writer.writerow({key: json.dumps(value) if isinstance(value, tuple) else value for key, value in record.items()})
    return output.getvalue()


def current_dataset(root=PROJECT_ROOT):
    """Identify the active receipt pair without querying a database."""
    results = root / "results"
    pending = results / PENDING_IMPORT
    if pending.exists() or pending.is_symlink():
        raise DashboardError("A bounded Neo4j import is unfinished. Live detection is disabled until authorized recovery.")
    stems = []
    for engine in ENGINES:
        receipts = list((results / "import" / engine).glob("paysim_*_augmented_import.json"))
        if len(receipts) != 1:
            raise DashboardError("Live detection requires one active import receipt per engine. Archived receipts are historical.")
        stems.append(receipts[0].stem.removesuffix("_import"))
    if stems[0] != stems[1]:
        raise DashboardError("The two active import receipts refer to different datasets.")
    size = next((size for size in SIZES if stems[0] == f"paysim_{size}_augmented"), None)
    info = dataset_info(root, size)
    imports = verify_import_reports(results, info)
    eq = results / "verification" / f"{info.path.stem}_equivalence.json"
    verification = read_report(eq)
    if (verification.get("status") != "passed" or verification.get("dataset_sha256") != info.sha256
            or verification.get("dataset_filename") != info.path.name
            or verification.get("expected_accounts") != info.accounts
            or verification.get("expected_transactions") != info.transactions):
        raise DashboardError("The active database-equivalence receipt does not match the validated dataset.")
    for engine, receipt in imports.items():
        identity = verification["databases"][engine]
        if (identity["database_name"] != receipt["database_name"]
                or identity["database_version"] != receipt["database_version"]
                or receipt["imported_account_count"] != info.accounts
                or receipt["imported_transaction_count"] != info.transactions
                or eq.stat().st_mtime_ns < (results / "import" / engine / f"{info.path.stem}_import.json").stat().st_mtime_ns):
            raise DashboardError("The active import and equivalence receipts are inconsistent.")
    return info, imports


def load_correctness(root, size):
    info = dataset_info(root, size)
    results = root / "results"
    name = f"{info.path.stem}_detection_equivalence.json"
    active = results / "verification" / name
    historical = False
    if not active.is_file():
        candidates = sorted((results / "reload_archive").glob(f"*/verification/{name}"))
        if not candidates:
            raise DashboardError(f"No current or archived detection equivalence report for {size:,}.")
        active = candidates[-1]
        historical = True
    report = read_report(active)
    if report.get("dataset_sha256") != info.sha256 or report.get("dataset_filename") != info.path.name:
        raise DashboardError(f"Detection equivalence report does not match {size:,}.")
    if not historical:
        try:
            loaded, _ = current_dataset(root)
            historical = loaded.sha256 != info.sha256
        except (OSError, ValueError, RuntimeError, KeyError):
            historical = True
    return report, historical


def live_detection(root, engine, pattern, parameter, condition=""):
    group = _validate_group(engine, pattern, parameter, condition)
    info, receipts = current_dataset(root)
    receipt = receipts[engine]
    query, params = read_query(root, engine, (pattern, parameter, condition))
    preparation = read_report(root / "results/preparation" / f"{info.path.stem}_summary.json")
    truth = root / "data/processed/ground_truth" / info.path.stem / f"expected_{pattern}_matches.csv"
    expected = (read_matches if pattern == "fanout" else read_expected_matches)(
        truth, preparation["output_sha256"][truth.name],
    )[group]
    reader = postgres_reader if engine == "postgresql" else neo4j_reader
    try:
        with reader(root) as (name, version, *connection):
            if (name, version) != (receipt["database_name"], receipt["database_version"]):
                raise DashboardError("The connected database identity differs from the active receipt.")
            if engine == "postgresql":
                cursor = connection[-1]
                cursor.execute("""SELECT (SELECT count(*) FROM accounts) AS accounts,
                                         (SELECT count(*) FROM transactions) AS transactions""")
                counts = cursor.fetchone()
            else:
                graph = connection[0]
                counts = {
                    "accounts": graph.run("MATCH (n) RETURN count(n) AS total").single(strict=True)["total"],
                    "transactions": graph.run("MATCH ()-[r]->() RETURN count(r) AS total").single(strict=True)["total"],
                }
            if (counts["accounts"], counts["transactions"]) != (info.accounts, info.transactions):
                raise DashboardError("Live database counts disagree with the active receipt. Verify the loaded dataset.")
            started = perf_counter()
            if engine == "postgresql":
                cursor.execute(query, params)
                raw = cursor.fetchall()
            else:
                raw = graph.run(query, **params).data()
            elapsed = perf_counter() - started
    except DashboardError:
        raise
    except (RuntimeError, OSError, ValueError, KeyError):
        raise DashboardError(f"{ENGINES[engine]} live detection failed. Check that the configured database is running.") from None
    normalize = normalize_fanout if pattern == "fanout" else normalize_match
    rows = sorted(map(normalize, raw))
    options = {"payload_columns": PAYLOAD} if pattern == "fanout" else {}
    if evaluate_matches(expected, rows, **options)["status"] != "passed":
        raise DashboardError("Live detection disagrees with the selected dataset ground truth.")
    return info, rows, elapsed


def load_plans(root, size):
    info = dataset_info(root, size)
    for path in reversed(sorted((root / "results/query_plans" / info.path.stem).glob("*/plans.json"))):
        report = read_report(path)
        if report.get("dataset_sha256") == info.sha256:
            return report["plans"]
    raise DashboardError(f"No verified representative query plans for {size:,} background rows.")
