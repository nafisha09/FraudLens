"""Create tables and figures from complete benchmark runs."""

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator

if __package__:
    from .run_benchmarks import GROUP_COLUMNS, SUMMARY_COLUMNS, aggregate, speedup_rows, write_table
    from .validate_dataset import PROJECT_ROOT
else:
    from run_benchmarks import GROUP_COLUMNS, SUMMARY_COLUMNS, aggregate, speedup_rows, write_table
    from validate_dataset import PROJECT_ROOT


SPEEDUP_COLUMNS = (*GROUP_COLUMNS, "postgresql_median_seconds", "neo4j_median_seconds", "postgresql_over_neo4j")
PATTERNS = {"chain": "Chains", "cycle": "Cycles", "fanout": "Fan-out"}
COLORS = {"postgresql": "#315b86", "neo4j": "#a84c22"}


def read_completed_run(directory):
    metadata = json.loads((directory / "metadata.json").read_bytes())
    if metadata["status"] != "complete":
        raise ValueError(f"Benchmark run {directory.name} is incomplete.")
    config = metadata["configuration"]
    groups = {(pattern, parameter, condition) for pattern, parameter, condition in metadata["query_groups"]}
    rows = []
    keys = set()
    with (directory / "raw.csv").open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            for column in ("size", "transactions", "accounts", "repetition", "result_count"):
                row[column] = int(row[column])
            for column in ("hops", "threshold"):
                if row[column]:
                    row[column] = int(row[column])
            row["duration_seconds"] = float(row["duration_seconds"])
            if row["warmup"] not in ("True", "False"):
                raise ValueError(f"Invalid warm-up flag in {directory.name}.")
            row["warmup"] = row["warmup"] == "True"
            parameter = row["threshold"] if row["pattern"] == "fanout" else row["hops"]
            group = (row["pattern"], parameter, row["condition"])
            key = (row["engine"], group, row["warmup"], row["repetition"])
            limit = config["warmups"] if row["warmup"] else config["repetitions"]
            if (key in keys or group not in groups or row["engine"] not in config["engines"]
                    or row["size"] != metadata["size"] or row["dataset_sha256"] != metadata["dataset_sha256"]
                    or row["correctness"] != "passed" or not 1 <= row["repetition"] <= limit
                    or not math.isfinite(row["duration_seconds"]) or row["duration_seconds"] < 0):
                raise ValueError(f"Inconsistent benchmark row in {directory.name}.")
            keys.add(key)
            rows.append(row)
    if len(keys) != len(groups) * len(config["engines"]) * (config["warmups"] + config["repetitions"]):
        raise ValueError(f"Benchmark run {directory.name} is missing measurements.")
    return metadata, rows


def select_runs(directory):
    candidates = []
    for file in sorted(directory.glob("*/*/metadata.json"), key=lambda file: file.parent.name, reverse=True):
        metadata = json.loads(file.read_bytes())
        if metadata.get("status") == "complete" and metadata.get("kind") == "formal":
            candidates.append((file.parent, metadata))
    if not candidates:
        raise ValueError("No completed formal benchmark runs were found.")
    baseline = candidates[0][1]
    selected = {}
    for path, metadata in candidates:
        # Avoid combining measurements with different query texts, groups, or engine versions.
        same_environment = all(metadata[key] == baseline[key]
                               for key in ("query_groups", "query_sha256", "databases", "system"))
        same_protocol = all(metadata["configuration"][key] == baseline["configuration"][key]
                            for key in ("engines", "warmups", "repetitions"))
        if same_environment and same_protocol:
            selected.setdefault(metadata["size"], path)
    return [selected[size] for size in sorted(selected)]


def _save(fig, destination):
    fig.savefig(destination, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def plot_depth(summaries, pattern, destination):
    rows = [row for row in summaries if row["pattern"] == pattern]
    if not rows:
        return
    parameter = "threshold" if pattern == "fanout" else "hops"
    conditions = sorted({row["condition"] for row in rows})
    fig, axes = plt.subplots(1, len(conditions), figsize=(4.6 * len(conditions), 4), squeeze=False)
    for axis, condition in zip(axes[0], conditions, strict=True):
        series = defaultdict(list)
        for row in rows:
            if row["condition"] == condition:
                series[row["engine"], row["size"]].append(row)
        for (engine, size), values in sorted(series.items()):
            values.sort(key=lambda row: row[parameter])
            axis.plot([row[parameter] for row in values], [row["median_seconds"] * 1000 for row in values],
                      marker="o", color=COLORS[engine], label=f"{engine} · {size:,}")
        axis.set(title=condition.replace("_", " ").capitalize() or PATTERNS[pattern],
                 xlabel="Minimum distinct recipients" if pattern == "fanout" else "Exact hops",
                 ylabel="Median elapsed time (ms)")
        axis.set_xticks(sorted({row[parameter] for row in rows}))
        axis.grid(axis="y", alpha=.22)
        axis.legend(fontsize=8, frameon=False)
    fig.tight_layout()
    _save(fig, destination)


def plot_size(summaries, destination):
    series = defaultdict(list)
    for row in summaries:
        series[row["pattern"], row["engine"], row["size"]].append(row["median_seconds"])
    fig, axes = plt.subplots(1, 3, figsize=(13, 4))
    for axis, (pattern, label) in zip(axes, PATTERNS.items(), strict=True):
        for engine, color in COLORS.items():
            points = sorted((size, median(values) * 1000) for (kind, name, size), values in series.items()
                            if kind == pattern and name == engine)
            if points:
                axis.plot([size for size, _ in points], [time for _, time in points],
                          marker="o", color=color, label=engine)
        sizes = sorted({size for kind, _, size in series if kind == pattern})
        if sizes:
            axis.set_xscale("log")
            axis.set_xticks(sizes, labels=[f"{size:,}" for size in sizes])
            axis.legend(frameon=False)
        axis.set(title=label, xlabel="Background transactions (log scale)", ylabel="Median of group medians (ms)")
        axis.grid(axis="y", alpha=.22)
    fig.tight_layout()
    _save(fig, destination)


def plot_speedup(speedups, destination):
    rows = [row for row in speedups if row["postgresql_over_neo4j"] is not None
            and row["condition"] in ("structural", "")]
    if not rows:
        return
    fig, axes = plt.subplots(1, 3, figsize=(13, 4))
    for axis, (pattern, label) in zip(axes, PATTERNS.items(), strict=True):
        selected = [row for row in rows if row["pattern"] == pattern]
        parameter = "threshold" if pattern == "fanout" else "hops"
        for size in sorted({row["size"] for row in selected}):
            values = sorted((row for row in selected if row["size"] == size), key=lambda row: row[parameter])
            axis.plot([row[parameter] for row in values], [row["postgresql_over_neo4j"] for row in values],
                      marker="o", label=f"{size:,} background")
        axis.axhline(1, color="#666666", linestyle="--", linewidth=1)
        axis.xaxis.set_major_locator(MaxNLocator(integer=True))
        axis.set(title=label, xlabel="Recipient threshold" if pattern == "fanout" else "Exact hops",
                 ylabel="PostgreSQL median / Neo4j median")
        if selected:
            axis.legend(frameon=False)
    fig.tight_layout()
    _save(fig, destination)


def analyze_benchmarks(root=PROJECT_ROOT, run=None):
    runs = [run] if run is not None else select_runs(root / "results/benchmarks")
    run_id = hashlib.sha256("|".join(path.name for path in runs).encode()).hexdigest()[:12]
    destination = root / "results/analysis" / (run.name if run is not None else f"formal-{run_id}")
    destination.mkdir(parents=True, exist_ok=True)
    summaries = []
    for path in runs:
        _, rows = read_completed_run(path)
        summaries.extend(aggregate(rows))
    speedups = speedup_rows(summaries)
    write_table(destination / "runtime_summary.csv", SUMMARY_COLUMNS, summaries)
    write_table(destination / "runtime_variability.csv",
                (*GROUP_COLUMNS, "engine", "database_version", "samples", "stdev_seconds", "iqr_seconds"),
                ({key: row[key] for key in (*GROUP_COLUMNS, "engine", "database_version", "samples",
                                            "stdev_seconds", "iqr_seconds")} for row in summaries))
    write_table(destination / "speedup.csv", SPEEDUP_COLUMNS, speedups)
    for pattern in PATTERNS:
        plot_depth(summaries, pattern, destination / f"{pattern}_runtime.png")
    plot_size(summaries, destination / "runtime_by_size.png")
    plot_speedup(speedups, destination / "speedup.png")
    (destination / "source_runs.json").write_text(json.dumps(
        [str(path.name) for path in runs], indent=2,
    ) + "\n", encoding="utf-8")
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, help="analyze a single completed run in a separate output directory")
    args = parser.parse_args()
    try:
        destination = analyze_benchmarks(run=args.run)
    except (OSError, ValueError, KeyError, csv.Error) as error:
        parser.exit(1, f"Benchmark analysis failed: {error}\n")
    print(f"Benchmark analysis saved to {destination}.")


if __name__ == "__main__":
    main()
