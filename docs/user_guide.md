# Dashboard user guide

From the project root, activate the project virtual environment and run `streamlit run app.py`. In PowerShell, `.\.venv\Scripts\python.exe -m streamlit run app.py` also works without activation.

## Explore saved evidence

1. Open **Overview** for dataset counts, database versions, the formal run totals, and pattern definitions.
2. In **Pattern explorer**, choose **Saved results**, then a background size, engine, and pattern. For chains and cycles choose an exact hop length and step condition. For fan-out choose a minimum distinct-recipient threshold.
3. Use **Match number** to inspect a directed graph and its details. Transaction IDs and steps are shown for paths and cycles. Larger fan-outs are capped in the diagram and displayed in full in the recipient table. **Download full CSV** exports every match in the selected group, including rows outside the 50-row preview.
4. In **Performance**, choose sizes, engines, a pattern, and the relevant parameters. The median charts use milliseconds. Download the filtered tables or expand the published figures. Speedup is PostgreSQL median divided by Neo4j median. Ratios above one favor Neo4j.
5. In **Correctness**, choose a size, pattern, and comparison pair. Historical archived reports describe prior loads. The metrics describe reference-pattern agreement.
6. In **SQL vs Cypher**, choose a pattern and plan dataset. The queries are the actual project files. Index information comes from the selected representative plans.

## Run a live query

Choose **Live detection** in the explorer. The app uses the active import and database-equivalence receipts to identify the loaded dataset. It checks the selected database identity and counts after you press **Run Detection**, then compares the complete result with the local ground truth. The elapsed time is an interactive measurement, separate from the formal benchmark. Another query requires another button press.

Live detection requires the configured server, a valid current receipt pair, and local ground truth. If a database is offline, switch to saved results. If a receipt is missing, mismatched, or blocked by an unfinished import, ask the project operator to complete the guarded verification workflow. The dashboard has no reload controls. Launch it locally because enabled live queries use the credentials from the operator’s `.env`.
