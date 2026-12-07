# FraudLens user guide

From the project root, install or refresh the virtual environment with `python -m pip install -r requirements-lock.txt`, then run `streamlit run app.py`. In PowerShell, `.\.venv\Scripts\python.exe -m streamlit run app.py` works without activation. The app uses Plotly for interactive charts and Pygments for query panels.

Switch pages in the horizontal navigation beneath the FraudLens header. The dataset badge reports the state of the active import and equivalence receipts. Database availability is checked when you explicitly run live detection.

## Explore saved evidence

1. Open **Overview** for key experimental findings, validated dataset counts, database versions, formal execution totals, and pattern definitions.
2. In **Pattern Explorer**, choose **Saved results**, then a background size, engine, and pattern. Choose an exact hop length and step condition for chains and cycles, or a minimum distinct-recipient threshold for fan-out.
3. Use **Match number** to inspect a directed graph. Drag to pan, use the chart toolbar to zoom or reset, and hover over transfer markers for transaction IDs and steps on chains and cycles. Fan-out diagrams show up to 12 recipients, with every recipient listed in the table. **Download full CSV** exports every match in the selected group, including rows outside the 50-row preview.
4. In **Performance**, filter by sizes, engines, pattern, and query parameters. Median and variability charts use milliseconds. Hover over a point to see its statistics and click a legend item to toggle a series. Speedup divides the PostgreSQL median by the Neo4j median. Ratios above one favor Neo4j. Expand the published figures or download the filtered CSVs. Runtime CSVs retain seconds as their source unit.
5. In **Correctness**, choose a size, pattern, and comparison pair. The dataset cards identify archived evidence and evidence associated with active receipts. Precision, recall, and F1 measure structural pattern agreement with the selected reference. Real-world fraud classification is outside the study.
6. In **SQL vs Cypher**, choose a pattern and plan dataset. The syntax-highlighted panels show the actual project query files. Expand **View plan details** to inspect the recorded execution plans and index observations.

## Run a live query

Choose **Live detection** in the explorer. The app uses the active import and database-equivalence receipts to identify the loaded dataset. It checks the selected database identity and counts after you press **Run Detection**, then compares the complete result with the local ground truth. The elapsed time is an interactive measurement, separate from the formal benchmark. Another query requires another button press.

Live detection requires the configured server, a valid current receipt pair, and local ground truth. If a database is offline, switch to saved results. If a receipt is missing, mismatched, or blocked by an unfinished import, ask the project operator to complete the guarded verification workflow. The dashboard has no reload controls. Launch it locally because enabled live queries use the credentials from the operator’s `.env`.
