"""CSE311 Team 6 transaction-pattern and benchmark dashboard."""

from pathlib import Path

import pandas as pd
import streamlit as st

from src.dashboard_data import (
    CONDITION_LABELS, ENGINES, FOLDERS, PATTERNS, DashboardError, current_dataset, dataset_info,
    filter_performance, live_detection, load_correctness, load_formal_results, load_plans,
    match_records, matches_csv, saved_detection,
)
from src.dashboard_plots import draw_match
from src.generate_patterns import HOPS, THRESHOLDS
from src.run_benchmarks import SIZES


ROOT = Path(__file__).resolve().parent
TITLE = "Graph vs Relational Detection of Fraud Rings in Mobile Financial Transactions"
SIZES_LABELS = {10000: "10K", 100000: "100K", 1000000: "1M"}
PAGES = ("Overview", "Pattern explorer", "Performance", "Correctness", "SQL vs Cypher")
DEFINITIONS = {
    "Chain": "A directed path of 2–5 transactions with no repeated accounts.",
    "Cycle": "A directed loop of 2–5 transactions. The first account repeats only at closure.",
    "Fan-out": "One sender reaches at least 3, 5, 10, or 20 distinct recipients.",
}


def overview():
    formal = load_formal_results(ROOT)
    left, middle, right = st.columns(3)
    left.metric("Measured executions", f"{formal['measured']:,}", border=True)
    middle.metric("Warm-up executions", f"{formal['warmups']:,}", border=True)
    right.metric("Total formal executions", f"{formal['measured'] + formal['warmups']:,}", border=True)
    st.subheader("One transaction graph, two implementations")
    st.write("This project measures how two databases find directed transaction patterns on the same PaySim-based datasets.")
    for engine, column in zip(ENGINES, st.columns(2), strict=True):
        with column.container(border=True):
            st.markdown(f"**{ENGINES[engine]} {formal['versions'][engine]['database_version']}**")
            st.write("Relational tables link sender and receiver IDs. Recursive SQL expands paths." if engine == "postgresql"
                     else "Directed relationships connect account nodes. Cypher follows those relationships.")
    st.subheader("Validated dataset sizes")
    rows = []
    for size in SIZES:
        info = dataset_info(ROOT, size)
        try:
            report, historical = load_correctness(ROOT, size)
            status = f"{report['status'].capitalize()} · {'historical' if historical else 'active receipt'}"
        except DashboardError as error:
            st.warning(str(error))
            status = "Unavailable"
        rows.append({"PaySim background": f"{size:,}", "Augmented transactions": f"{info.transactions:,}",
                     "Unique accounts": f"{info.accounts:,}", "Detection equivalence": status})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.subheader("Patterns")
    for (name, definition), column in zip(DEFINITIONS.items(), st.columns(3), strict=True):
        with column.container(border=True):
            st.markdown(f"**{name}**")
            st.write(definition)
    st.info("These structures can flag suspicious activity for review. They do not establish real-world fraud.")


def match_details(pattern, rows, dataset_size):
    st.download_button("Download full CSV", matches_csv(pattern, rows),
                       file_name=f"paysim_{dataset_size}_{pattern}_matches.csv", mime="text/csv")
    if not rows:
        st.info("This group returned no matches.")
        return
    sample = pd.DataFrame(match_records(pattern, rows[:50]))
    st.caption(f"Showing {min(len(rows), 50):,} of {len(rows):,} rows. The download contains the full group.")
    st.dataframe(sample, hide_index=True, width="stretch")
    st.subheader("Inspect an individual match")
    selected = st.number_input("Match number", 1, len(rows), key=f"match_number_{dataset_size}_{pattern}_{len(rows)}",
                               help="The number refers to the match’s position in the sorted CSV.")
    match = rows[selected - 1]
    fig, omitted = draw_match(pattern, match)
    st.pyplot(fig, width="stretch")
    if omitted:
        st.caption(f"{omitted} additional recipients are listed in the complete recipient table below.")
    if pattern == "fanout":
        st.dataframe({"Recipient account": list(match.recipient_ids)}, hide_index=True, height=230, width="stretch")
    else:
        st.dataframe({
            "Sender": list(match.account_ids[:-1]), "Receiver": list(match.account_ids[1:]),
            "Transaction ID": list(match.transaction_ids), "Step": list(match.transaction_steps),
        }, hide_index=True, width="stretch")


def explorer():
    mode = st.radio("Evidence source", ("Saved results", "Live detection"), horizontal=True, key="explore_mode")
    if mode == "Saved results":
        st.session_state.pop("live_matches", None)
        size = st.selectbox("Background dataset", SIZES, format_func=SIZES_LABELS.get, key="explore_size")
        st.caption("Saved result files can be explored with both databases offline.")
    else:
        try:
            loaded, _ = current_dataset(ROOT)
            size = loaded.size
            st.caption(f"Active import receipts identify the {SIZES_LABELS[size]} dataset. "
                       "Database identity and counts are checked on Run Detection.")
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            st.warning(str(error) if isinstance(error, DashboardError) else "Active import receipts are missing or invalid.")
            return
    left, right = st.columns(2)
    engine = left.selectbox("Database engine", ENGINES, format_func=ENGINES.get, key="explore_engine")
    pattern = right.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="explore_pattern")
    if pattern == "fanout":
        parameter = left.selectbox("Minimum distinct recipients", THRESHOLDS)
        condition = ""
    else:
        parameter = left.selectbox("Exact hops", HOPS)
        condition = right.selectbox("Temporal condition", CONDITION_LABELS, format_func=CONDITION_LABELS.get)
    if mode == "Saved results":
        rows, stats = saved_detection(ROOT, size, engine, pattern, parameter, condition)
        left.metric("Saved matches", len(rows), border=True)
        right.metric("Correctness", stats["status"].capitalize(), border=True)
    else:
        key = (loaded.sha256, engine, pattern, parameter, condition)
        if st.session_state.get("live_selection") != key:
            st.session_state["live_selection"] = key
            st.session_state.pop("live_matches", None)
        if st.button("Run Detection", type="primary"):
            st.session_state.pop("live_matches", None)
            with st.spinner("Running a read-only query and checking ground truth…"):
                info, rows, duration = live_detection(ROOT, engine, pattern, parameter, condition)
                if info.sha256 != loaded.sha256:
                    raise DashboardError("The active dataset changed. Select the query again.")
            st.session_state["live_matches"] = (key, rows, duration)
        result = st.session_state.get("live_matches")
        if result is None or result[0] != key:
            st.info("Choose the pattern parameters and press Run Detection to query the active database.")
            return
        _, rows, duration = result
        left.metric("Live matches", len(rows), border=True)
        right.metric("Interactive query time", f"{duration * 1000:,.1f} ms", border=True)
        st.caption("The displayed result is from your last explicit run for these parameters. "
                   "Interactive timings are separate from the formal benchmark.")
    match_details(pattern, rows, size)


def performance():
    formal = load_formal_results(ROOT)
    st.caption(f"{formal['measured']:,} measured executions from the published formal run manifest.")
    left, right = st.columns(2)
    sizes = left.multiselect("Background sizes", SIZES, SIZES, format_func=SIZES_LABELS.get, key="performance_sizes")
    engines = right.multiselect("Engines", ENGINES, list(ENGINES), format_func=ENGINES.get)
    pattern = left.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="performance_pattern")
    if pattern == "fanout":
        parameters = right.multiselect("Recipient thresholds", THRESHOLDS, THRESHOLDS)
        condition = ""
        dimension = "threshold"
    else:
        parameters = right.multiselect("Exact hop lengths", HOPS, HOPS)
        condition = left.selectbox("Temporal condition", CONDITION_LABELS, format_func=CONDITION_LABELS.get,
                                   key="performance_condition")
        dimension = "hops"
    if not sizes or not parameters or not engines:
        st.info("Select at least one size, parameter, and engine.")
        return
    rows = filter_performance(formal["runtime"], sizes=sizes, pattern=pattern, parameters=parameters,
                              conditions=[condition], engines=engines)
    if rows.empty:
        st.info("No completed formal measurements match these filters.")
        return
    metrics = ["median_seconds", "mean_seconds", "stdev_seconds", "min_seconds", "max_seconds"]
    display = rows[["size", "engine", dimension, "samples", *metrics]].copy()
    display["engine"] = display["engine"].map(ENGINES)
    display[metrics] *= 1000
    labels = {"size": "Background rows", "engine": "Engine", dimension: dimension.capitalize(),
              "samples": "Runs", **{column: f"{column.split('_')[0].title()} (ms)" for column in metrics}}
    display = display.rename(columns=labels)
    st.subheader("Runtime summary")
    st.dataframe(display.round(3), hide_index=True, width="stretch")
    xleft, xright = st.columns(2)
    chart_size = xleft.selectbox("Size for the parameter chart", sizes, format_func=SIZES_LABELS.get)
    chart_parameter = xright.selectbox("Parameter for the dataset-size chart", parameters)
    for column, title, filtered, x_label in (
        (xleft, f"Runtime by {dimension}", display[display["Background rows"].eq(chart_size)], dimension.capitalize()),
        (xright, "Runtime by dataset size", display[display[dimension.capitalize()].eq(chart_parameter)], "Background rows"),
    ):
        column.markdown(f"**{title}**")
        column.line_chart(filtered.sort_values(x_label), x=x_label, y="Median (ms)", color="Engine", height=260)
    if len(engines) == 2:
        ratios = filter_performance(formal["speedup"], sizes=sizes, pattern=pattern, parameters=parameters,
                                    conditions=[condition])
        st.subheader("Median speedup")
        st.caption("PostgreSQL median ÷ Neo4j median. Values above 1 favor Neo4j for the selected group.")
        table = ratios[["size", dimension, "postgresql_over_neo4j"]].rename(
            columns={"size": "Background rows", dimension: dimension.capitalize(),
                     "postgresql_over_neo4j": "PostgreSQL / Neo4j"})
        st.dataframe(table.round(3), hide_index=True, width="stretch")
        st.download_button("Download filtered speedups", ratios.to_csv(index=False), "speedup.csv", "text/csv")
    st.download_button("Download filtered runtime statistics", rows.to_csv(index=False), "runtime.csv", "text/csv")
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
                st.download_button(f"Download {filename}", path.read_bytes(), filename, "text/csv")


def correctness():
    size = st.selectbox("Background dataset", SIZES, format_func=SIZES_LABELS.get, key="correctness_size")
    report, historical = load_correctness(ROOT, size)
    st.caption("Historical archived evidence." if historical else
               "Saved verification associated with the active import receipts.")
    left, middle, right = st.columns(3)
    left.metric("Equivalence", report["status"].capitalize(), border=True)
    middle.metric("Groups compared", report["combined_group_count"], border=True)
    right.metric("Expected records", f"{report['combined_record_counts']['ground_truth']:,}", border=True)
    pattern = st.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="correctness_pattern")
    comparisons = report["patterns"][pattern]["comparisons"]
    labels = {"ground_truth_vs_postgresql": "Ground truth vs PostgreSQL", "ground_truth_vs_neo4j": "Ground truth vs Neo4j",
              "postgresql_vs_neo4j": "PostgreSQL vs Neo4j"}
    pair = st.selectbox("Comparison", labels, format_func=labels.get)
    columns = ["minimum_distinct_recipients"] if pattern == "fanout" else ["hops", "condition"]
    columns += ["expected_count", "detected_count", "true_positives", "false_positives", "false_negatives",
                "precision", "recall", "f1_score", "duplicate_rows", "payload_mismatches", "exact_match_set_equality"]
    frame = pd.DataFrame(comparisons[pair])[columns]
    st.dataframe(frame.rename(columns=lambda name: name.replace("_", " ").capitalize()), hide_index=True, width="stretch")
    st.caption("Scores measure agreement on structural pattern results. They do not measure fraud classification accuracy.")


def queries():
    pattern = st.selectbox("Pattern", PATTERNS, format_func=PATTERNS.get, key="query_pattern")
    for engine, column in zip(ENGINES, st.columns(2), strict=True):
        column.subheader(ENGINES[engine])
        extension = "sql" if engine == "postgresql" else "cypher"
        path = ROOT / "database" / engine / "queries" / f"detect_{FOLDERS[pattern]}.{extension}"
        column.code(path.read_text(encoding="utf-8"), language="sql" if engine == "postgresql" else "text")
    explanations = {
        "chain": "PostgreSQL expands a recursive CTE and tracks visited accounts. Neo4j traverses a bounded directed path and enforces distinct nodes. Both apply the selected step condition.",
        "cycle": "Each engine requires a closed path and keeps the smallest transaction-ID rotation. A temporal cycle qualifies when any rotation satisfies the step condition before closure.",
        "fanout": "Both queries aggregate distinct outgoing recipient IDs and apply the minimum threshold to the complete recipient count.",
    }
    st.write(explanations[pattern])
    st.subheader("Representative execution plans")
    size = st.selectbox("Plan dataset", SIZES, format_func=SIZES_LABELS.get)
    plans = load_plans(ROOT, size)
    for engine, column in zip(ENGINES, st.columns(2), strict=True):
        plan = plans[engine][pattern]
        with column.container(border=True):
            st.markdown(f"**{ENGINES[engine]}**")
            group = plan["group"]
            st.caption(f"{group[1]} recipients" if pattern == "fanout"
                       else f"{group[1]} hops · {CONDITION_LABELS[group[2]]}")
            st.write("Operators · " + ", ".join(plan["operators"]))
            observed = plan.get("indexes", plan.get("index_operators", []))
            st.write("Observed index use · " + (", ".join(observed) if observed else "No index operator in this plan"))
            with st.expander("View plan details"):
                st.json(plan.get("plan", plan.get("profile")), expanded=False)
    st.caption("EXPLAIN ANALYZE buffer statistics and PROFILE database hits describe different engine operations.")


def main():
    st.set_page_config(page_title="CSE311 Team 6 · Transaction patterns", layout="wide")
    st.sidebar.markdown("### CSE311 · Team 6")
    page = st.sidebar.radio("Project sections", PAGES, label_visibility="collapsed", key="page")
    st.sidebar.caption("PostgreSQL and Neo4j")
    if page == "Overview":
        st.title(TITLE)
        st.caption("CSE311 Database Management Systems · Team 6")
    else:
        st.title(page)
    try:
        dict(zip(PAGES, (overview, explorer, performance, correctness, queries), strict=True))[page]()
    except DashboardError as error:
        st.error(str(error))
    except FileNotFoundError as error:
        st.error(f"Required project file {Path(error.filename or '').name} is missing.")
    except (ValueError, OSError, KeyError, RuntimeError):
        st.error("The selected evidence could not be loaded. Check the corresponding project files and reports.")


if __name__ == "__main__":
    main()
