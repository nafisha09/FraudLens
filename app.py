"""FraudLens, the CSE311 Team 6 transaction analytics dashboard."""

from pathlib import Path

import pandas as pd
import streamlit as st

from src.dashboard_data import (
    CONDITION_LABELS, ENGINES, FOLDERS, PATTERNS, DashboardError, current_dataset, dataset_info,
    filter_performance, live_detection, load_correctness, load_formal_results, load_plans,
    match_records, matches_csv, saved_detection,
)
from src.dashboard_plots import (
    CHART_CONFIG, DATASET_LABELS, RATIO, agreement_chart, interactive_match, runtime_chart, speedup_chart,
)
from src.dashboard_ui import card, card_grid, header, hero, load_styles, navigation, page_title, query_code, section
from src.generate_patterns import HOPS, THRESHOLDS
from src.run_benchmarks import SIZES


ROOT = Path(__file__).resolve().parent
TITLE = "Graph vs Relational Detection of Fraud Rings in Mobile Financial Transactions"
COMPARISONS = {
    "ground_truth_vs_postgresql": "Ground truth vs PostgreSQL",
    "ground_truth_vs_neo4j": "Ground truth vs Neo4j",
    "postgresql_vs_neo4j": "PostgreSQL vs Neo4j",
}
PATTERN_EXPLANATIONS = {
    "chain": "PostgreSQL expands a recursive CTE and tracks visited accounts. Neo4j traverses a bounded directed path and enforces distinct nodes. Both apply the selected step condition.",
    "cycle": "Both engines require a closed path and keep the smallest transaction-ID rotation. A temporal cycle qualifies when any rotation satisfies the step condition before closure.",
    "fanout": "Both engines aggregate distinct outgoing recipient IDs and apply the minimum threshold to the complete recipient count.",
}
QUERY_LANGUAGES = {"postgresql": ("sql", "blue"), "neo4j": ("cypher", "emerald")}


def show_chart(figure, key, *, scroll_zoom=False):
    st.plotly_chart(figure, theme=None, key=key, config={**CHART_CONFIG, "scrollZoom": scroll_zoom})


def overview():
    hero(TITLE, "Two database engines, one PaySim transaction workload. Explore the patterns, compare measured runtimes, and inspect the evidence behind each result.")
    formal = load_formal_results(ROOT)
    datasets = [dataset_info(ROOT, size) for size in SIZES]
    card_grid([
        ("Largest validated dataset", f"{max(info.transactions for info in datasets):,}", "Augmented transactions in the largest PaySim sample", "blue"),
        ("Measured executions", f"{formal['measured']:,}", "From completed formal benchmark runs", "cyan"),
        ("Warm-up executions", f"{formal['warmups']:,}", "Recorded separately from runtime statistics", "violet"),
        ("Formal executions", f"{formal['measured'] + formal['warmups']:,}", "Measured executions and warm-ups combined", "emerald"),
    ])

    section("Key experimental findings", "Lower median runtime determines which engine led each query group.")
    ratios = formal["speedup"]
    strongest = ratios.loc[ratios[RATIO].idxmax()]
    small = ratios[ratios["size"].eq(min(SIZES))]
    large_paths = ratios[ratios["size"].eq(max(SIZES)) & ratios["pattern"].isin(("chain", "cycle"))]
    strongest_pattern = PATTERNS[strongest["pattern"]].lower()
    strongest_group = (f"{strongest['threshold']} recipients" if strongest["pattern"] == "fanout"
                       else f"{strongest['hops']}-hop {CONDITION_LABELS[strongest['condition']].lower()} {strongest_pattern}")
    card_grid([
        ("Peak Neo4j median speedup", f"{strongest[RATIO]:.2f}×",
         f"{DATASET_LABELS[strongest['size']]} · {strongest_group.capitalize()}",
         "emerald"),
        (f"PostgreSQL leads at {DATASET_LABELS[min(SIZES)]}", f"{small[RATIO].lt(1).sum()} / {len(small)}",
         "Query groups with a lower PostgreSQL median", "blue"),
        (f"Neo4j leads traversals at {DATASET_LABELS[max(SIZES)]}", f"{large_paths[RATIO].gt(1).sum()} / {len(large_paths)}",
         "Chain and cycle groups with a lower Neo4j median", "violet"),
    ])
    fanout = ratios[ratios["pattern"].eq("fanout")]
    fanout_leaders = []
    for size, group in fanout.groupby("size"):
        if group[RATIO].lt(1).all():
            fanout_leaders.append(f"{DATASET_LABELS[size]} PostgreSQL")
        elif group[RATIO].gt(1).all():
            fanout_leaders.append(f"{DATASET_LABELS[size]} Neo4j")
    if fanout_leaders:
        st.caption("Fan-out leader at every threshold by background size · " + " · ".join(fanout_leaders))

    section("Validated datasets", "Each background sample includes the same planted transaction patterns.")
    datasets_table = []
    for info in datasets:
        try:
            report, historical = load_correctness(ROOT, info.size)
            status = f"{report['status'].capitalize()} · {'historical' if historical else 'active receipts'}"
        except DashboardError:
            status = "Verification report unavailable"
        datasets_table.append({"PaySim background": info.size, "Augmented transactions": info.transactions,
                               "Unique accounts": info.accounts, "Detection equivalence": status})
    st.dataframe(datasets_table, hide_index=True, width="stretch", column_config={
        column: st.column_config.NumberColumn(format="localized")
        for column in ("PaySim background", "Augmented transactions", "Unique accounts")
    })

    section("Pattern library")
    card_grid([
        ("Traversal", "Chain", "A directed path of 2–5 transactions with distinct accounts.", "cyan"),
        ("Traversal", "Cycle", "A directed loop of 2–5 transactions. The first account repeats at closure.", "violet"),
        ("Aggregation", "Fan-out", "One sender reaches at least 3, 5, 10, or 20 distinct recipients.", "emerald"),
    ])
    st.caption("Structural matches can flag transactions for review. The study measures pattern agreement.")

    section("Database implementations")
    card_grid([
        ("Relational database", f"PostgreSQL {formal['versions']['postgresql']['database_version']}",
         "Indexes and recursive SQL support lookups and traversal over sender and receiver IDs.", "blue"),
        ("Graph database", f"Neo4j {formal['versions']['neo4j']['database_version']}",
         "Cypher follows directed transfer relationships between account nodes.", "emerald"),
    ])
    section("Benchmark coverage")
    st.write(f"{len(formal['run_ids'])} formal runs span {len(formal['versions'])} engines and "
             f"{len(formal['runtime']):,} engine-specific query groups. "
             "Runtime comparisons use measured repetitions from the published run manifest.")


def match_details(pattern, rows, dataset_size):
    section("Matched transactions")
    st.download_button("Download full CSV", matches_csv(pattern, rows),
                       file_name=f"paysim_{dataset_size}_{pattern}_matches.csv", mime="text/csv",
                       icon=":material/download:", on_click="ignore")
    if not rows:
        st.info("No matches were found for this query group.")
        return
    section("Inspect an individual match", "Drag to pan. Use the chart toolbar to zoom or reset. Hover over accounts and transfers for details.")
    selected = st.number_input("Match number", 1, len(rows), key=f"match_number_{dataset_size}_{pattern}_{len(rows)}",
                               help="The number is the match’s position in the sorted CSV.")
    match = rows[selected - 1]
    figure, omitted = interactive_match(pattern, match)
    show_chart(figure, "transaction_graph")
    if omitted:
        st.caption(f"The diagram shows the first {len(match.recipient_ids) - omitted} recipients. "
                   f"All {len(match.recipient_ids)} are listed below.")
    if pattern == "fanout":
        st.dataframe({"Recipient account": list(match.recipient_ids)}, hide_index=True, height=230, width="stretch")
    else:
        st.dataframe({
            "Sender": list(match.account_ids[:-1]), "Receiver": list(match.account_ids[1:]),
            "Transaction ID": list(match.transaction_ids), "Step": list(match.transaction_steps),
        }, hide_index=True, width="stretch")
    section("Result table", f"Showing {min(len(rows), 50):,} of {len(rows):,} matches. The CSV contains the complete group.")
    sample = pd.DataFrame(match_records(pattern, rows[:50]))
    st.dataframe(sample.rename(columns=lambda name: name.replace("_", " ").capitalize()),
                 hide_index=True, width="stretch")


def explorer():
    page_title("Pattern Explorer", "Inspect saved patterns or run a read-only query against the active dataset.")
    with st.container(key="fl_controls"):
        section("Detection settings")
        mode = st.radio("Evidence source", ("Saved results", "Live detection"), horizontal=True, key="explore_mode")
        dataset, left, right = st.columns(3)
        if mode == "Saved results":
            st.session_state.pop("live_matches", None)
            size = dataset.selectbox("Background dataset", SIZES, format_func=DATASET_LABELS.get, key="explore_size",
                                     help="Published results are available offline.")
        else:
            try:
                loaded, _ = current_dataset(ROOT)
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                st.warning(str(error) if isinstance(error, DashboardError) else "Active import receipts are missing or invalid.")
                return
            size = loaded.size
            dataset.selectbox("Active background dataset", (size,), format_func=DATASET_LABELS.get, disabled=True,
                              help="Run Detection checks the selected database identity and counts.")
        engine = left.selectbox("Database engine", ENGINES, format_func=ENGINES.get, key="explore_engine")
        pattern = right.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="explore_pattern")
        if pattern == "fanout":
            parameter = left.selectbox("Minimum distinct recipients", THRESHOLDS)
            condition = ""
        else:
            parameter = left.selectbox("Exact hops", HOPS)
            condition = right.selectbox("Temporal condition", CONDITION_LABELS, format_func=CONDITION_LABELS.get)
        run = mode == "Live detection" and st.button("Run Detection", type="primary", icon=":material/play_arrow:")

    if mode == "Saved results":
        rows, stats = saved_detection(ROOT, size, engine, pattern, parameter, condition)
        card_grid([
            ("Saved matches", f"{len(rows):,}", f"{ENGINES[engine]} · {DATASET_LABELS[size]} background", "cyan"),
            ("Group verification", stats["status"].capitalize(), "Published detection result", "emerald"),
        ])
    else:
        key = (loaded.sha256, engine, pattern, parameter, condition)
        if st.session_state.get("live_selection") != key:
            st.session_state["live_selection"] = key
            st.session_state.pop("live_matches", None)
        if run:
            st.session_state.pop("live_matches", None)
            with st.spinner("Running a read-only query and checking ground truth…", show_time=True):
                info, rows, duration = live_detection(ROOT, engine, pattern, parameter, condition)
                if info.sha256 != loaded.sha256:
                    raise DashboardError("The active dataset changed. Select the query again.")
            st.session_state["live_matches"] = (key, rows, duration)
        result = st.session_state.get("live_matches")
        if result is None or result[0] != key:
            st.info("Choose your parameters and press Run Detection to query the active database.")
            return
        _, rows, duration = result
        card_grid([
            ("Live matches", f"{len(rows):,}", f"{ENGINES[engine]} result checked against ground truth", "emerald"),
            ("Interactive query time", f"{duration * 1000:,.1f} ms", "From your last run with these settings", "violet"),
        ])
        st.caption("Interactive timings are separate from the formal benchmark.")
    match_details(pattern, rows, size)


def performance():
    page_title("Performance", "Compare formal client-side query runtimes, scaling, and variability.")
    formal = load_formal_results(ROOT)
    with st.container(key="fl_controls"):
        section("Benchmark filters", f"{formal['measured']:,} measured executions across all formal runs. Warm-ups and smoke runs are excluded.")
        left, right = st.columns(2)
        sizes = left.multiselect("Background sizes", SIZES, SIZES, format_func=DATASET_LABELS.get, key="performance_sizes")
        engines = right.multiselect("Engines", ENGINES, list(ENGINES), format_func=ENGINES.get)
        pattern = left.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="performance_pattern")
        if pattern == "fanout":
            parameters = right.multiselect("Recipient thresholds", THRESHOLDS, THRESHOLDS)
            condition, dimension, axis_title = "", "threshold", "Minimum distinct recipients"
        else:
            parameters = right.multiselect("Exact hop lengths", HOPS, HOPS)
            condition = left.selectbox("Temporal condition", CONDITION_LABELS, format_func=CONDITION_LABELS.get,
                                       key="performance_condition")
            dimension, axis_title = "hops", "Exact hops"
    if not sizes or not parameters or not engines:
        st.info("Select at least one background size, engine, and query parameter.")
        return
    rows = filter_performance(formal["runtime"], sizes=sizes, pattern=pattern, parameters=parameters,
                              conditions=[condition], engines=engines)
    if rows.empty:
        st.info("No completed formal measurements match these filters.")
        return

    section("Runtime comparisons", "Hover over a point for the measured statistics. Click a legend item to toggle a series.")
    left, right = st.columns(2)
    chart_size = left.selectbox("Size for the parameter chart", sorted(sizes), format_func=DATASET_LABELS.get)
    chart_parameter = right.selectbox("Parameter for the dataset-size chart", sorted(parameters))
    parameter_rows = rows[rows["size"].eq(chart_size)]
    with left:
        st.markdown(f"**Median by {'recipient threshold' if dimension == 'threshold' else 'hop depth'}**")
        show_chart(runtime_chart(parameter_rows, dimension, axis_title), "runtime_parameters")
    with right:
        st.markdown("**Median by dataset size**")
        show_chart(runtime_chart(rows[rows[dimension].eq(chart_parameter)], "size", "PaySim background size"), "runtime_scaling")

    if len(engines) == len(ENGINES):
        ratios = filter_performance(formal["speedup"], sizes=sizes, pattern=pattern, parameters=parameters,
                                    conditions=[condition])
        section("Median speedup", "PostgreSQL median divided by Neo4j median on a log scale. Above 1× favors Neo4j, below 1× favors PostgreSQL.")
        if ratios.empty:
            st.info("Both engine medians are needed to calculate speedup.")
        else:
            show_chart(speedup_chart(ratios, dimension, axis_title), "median_speedup")
            table = ratios[["size", dimension, RATIO]].rename(columns={
                "size": "Background rows", dimension: axis_title, RATIO: "PostgreSQL / Neo4j",
            })
            st.dataframe(table.round(3), hide_index=True, width="stretch")
            st.download_button("Download filtered speedups", ratios.to_csv(index=False), "speedup.csv", "text/csv",
                               icon=":material/download:", on_click="ignore")

    section("Runtime variability", f"Standard deviation across measured repetitions for the {DATASET_LABELS[chart_size]} background.")
    show_chart(runtime_chart(parameter_rows, dimension, axis_title, variability=True), "runtime_variability")

    section("Runtime statistics")
    metrics = ["median_seconds", "mean_seconds", "stdev_seconds", "min_seconds", "max_seconds"]
    display = rows[["size", "engine", dimension, "samples", *metrics]].copy()
    display["engine"] = display["engine"].map(ENGINES)
    display[metrics] *= 1000
    labels = {"size": "Background rows", "engine": "Engine", dimension: axis_title, "samples": "Runs",
              **{column: f"{column.split('_')[0].title()} (ms)" for column in metrics}}
    st.dataframe(display.rename(columns=labels).round(3), hide_index=True, width="stretch")
    st.download_button("Download filtered runtime statistics", rows.to_csv(index=False), "runtime.csv", "text/csv",
                       icon=":material/download:", on_click="ignore",
                       help="The downloadable source statistics retain their original units in seconds.")
    with st.expander("Published benchmark figures and tables"):
        figures = sorted(formal["directory"].glob("*.png"))
        if figures:
            figure = st.selectbox("Figure", figures, format_func=lambda path: path.stem.replace("_", " ").title())
            st.image(str(figure), width="stretch")
        else:
            st.warning("No published figures are available.")
        for filename in ("runtime_summary.csv", "runtime_variability.csv", "speedup.csv"):
            path = formal["directory"] / filename
            if path.is_file():
                st.download_button(f"Download {filename}", path.read_bytes(), filename, "text/csv", on_click="ignore")


def correctness():
    page_title("Correctness", "Verification scores measure agreement on structural transaction patterns. Real-world fraud classification is outside the study.")
    section("Detection equivalence by dataset", "This is saved verification evidence. Server availability is checked when live detection runs.")
    reports, errors, cards = {}, {}, []
    for size in SIZES:
        try:
            report, historical = load_correctness(ROOT, size)
        except DashboardError as error:
            errors[size] = str(error)
            cards.append((f"{DATASET_LABELS[size]} background", "Unavailable", "Verification report unavailable", "warning"))
            continue
        reports[size] = report, historical
        source = "Historical archive" if historical else "Active dataset receipts"
        cards.append((f"{DATASET_LABELS[size]} · {source}", report["status"].capitalize(),
                      f"{report['combined_group_count']} groups · {report['combined_record_counts']['ground_truth']:,} reference records",
                      "emerald" if report["status"] == "passed" else "error"))
    card_grid(cards)

    with st.container(key="fl_controls"):
        section("Agreement filters")
        left, middle, right = st.columns(3)
        size = left.selectbox("Background dataset", SIZES, format_func=DATASET_LABELS.get, key="correctness_size")
        pattern = middle.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="correctness_pattern")
        pair = right.selectbox("Comparison", COMPARISONS, format_func=COMPARISONS.get)
    if size in errors:
        st.warning(errors[size])
        return
    report, historical = reports[size]
    frame = pd.DataFrame(report["patterns"][pattern]["comparisons"][pair])
    section("Structural agreement", f"{'Historical verification' if historical else 'Saved verification for active receipts'} · {len(frame)} groups in this comparison")
    card_grid([
        (label, f"{frame[metric].mean():.1%}", "Mean across the displayed groups", accent)
        for label, metric, accent in (("Precision", "precision", "blue"), ("Recall", "recall", "cyan"), ("F1 score", "f1_score", "violet"))
    ])
    if pattern == "fanout":
        groups = [f"≥ {threshold} recipients" for threshold in frame["minimum_distinct_recipients"]]
        keys = ["minimum_distinct_recipients"]
    else:
        groups = [f"{row.hops} hops · {CONDITION_LABELS[row.condition]}" for row in frame.itertuples()]
        keys = ["hops", "condition"]
    show_chart(agreement_chart(frame, groups), "structural_agreement")
    section("Group-by-group comparison")
    columns = [*keys, "expected_count", "detected_count", "true_positives", "false_positives", "false_negatives",
               "precision", "recall", "f1_score", "duplicate_rows", "payload_mismatches", "exact_match_set_equality"]
    display = frame[columns].copy()
    if "condition" in keys:
        display["condition"] = display["condition"].map(CONDITION_LABELS)
    st.dataframe(display.rename(columns=lambda name: name.replace("_", " ").capitalize()),
                 hide_index=True, width="stretch")
    with st.expander("Verification details"):
        st.write("The verification compares complete match keys and payloads across the selected pair. "
                 "Duplicate rows, extra or missing matches, and payload mismatches are counted by group.")
        st.write(f"Dataset file · {report['dataset_filename']}")
        st.code(report["dataset_sha256"], language="text")


def queries():
    page_title("SQL vs Cypher", "Compare the actual detection queries and representative execution plans.")
    with st.container(key="fl_controls"):
        left, right = st.columns(2)
        pattern = left.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="query_pattern")
        size = right.selectbox("Plan dataset", SIZES, format_func=DATASET_LABELS.get)
    section("Query implementation", PATTERN_EXPLANATIONS[pattern])
    for engine, column in zip(ENGINES, st.columns(2), strict=True):
        language, accent = QUERY_LANGUAGES[engine]
        path = ROOT / "database" / engine / "queries" / f"detect_{FOLDERS[pattern]}.{language}"
        with column:
            query_code(path.read_text(encoding="utf-8"), path.name, language, ENGINES[engine], accent)

    section("Representative execution plans", f"Recorded plan evidence for the {DATASET_LABELS[size]} background.")
    plans = load_plans(ROOT, size)
    for engine, column in zip(ENGINES, st.columns(2), strict=True):
        plan = plans[engine][pattern]
        with column.container(border=True):
            group = plan["group"]
            parameter = (f"{group[1]} recipients" if pattern == "fanout"
                         else f"{group[1]} hops · {CONDITION_LABELS[group[2]]}")
            card(ENGINES[engine], parameter, f"{len(plan['operators'])} operator types in the plan", accent=QUERY_LANGUAGES[engine][1])
            st.markdown("**Operators**")
            st.write(", ".join(plan["operators"]))
            st.markdown("**Observed index use**")
            observed = plan.get("indexes", plan.get("index_operators", []))
            st.write(", ".join(observed) if observed else "No index operator recorded.")
            with st.expander("View plan details"):
                st.json(plan.get("plan", plan.get("profile")), expanded=False)
    st.caption("PostgreSQL EXPLAIN ANALYZE buffer statistics and Neo4j PROFILE database hits describe different operations.")


def main():
    st.set_page_config(page_title="FraudLens · CSE311 Team 6", page_icon=":material/radar:", layout="wide")
    load_styles(ROOT / "assets/styles.css")
    try:
        active, _ = current_dataset(ROOT)
        header(f"{DATASET_LABELS[active.size]} dataset receipts verified", verified=True)
    except (OSError, ValueError, KeyError, RuntimeError):
        header("Live dataset receipts unverified", verified=False)
    pages = {"Overview": overview, "Pattern Explorer": explorer, "Performance": performance,
             "Correctness": correctness, "SQL vs Cypher": queries}
    page = navigation(tuple(pages))
    try:
        pages[page]()
    except DashboardError as error:
        st.error(str(error))
    except FileNotFoundError as error:
        st.error(f"Required project file {Path(error.filename or '').name} is missing.")
    except (ValueError, OSError, KeyError, RuntimeError):
        st.error("The selected evidence could not be loaded. Check the corresponding project files and reports.")


if __name__ == "__main__":
    main()
