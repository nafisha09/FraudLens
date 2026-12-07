"""Render dashboard charts and bounded transaction diagrams."""

from math import cos, pi, sin

from matplotlib.figure import Figure
from matplotlib.patches import FancyArrowPatch
import plotly.graph_objects as go

from .dashboard_data import ENGINES


DATASET_LABELS = {10000: "10K", 100000: "100K", 1000000: "1M"}
ENGINE_COLORS = {"postgresql": "#3B82F6", "neo4j": "#10B981"}
CHART_COLORS = ("#60A5FA", "#22D3EE", "#A78BFA")
CHART_CONFIG = {"displaylogo": False, "responsive": True}
RATIO = "postgresql_over_neo4j"


def match_geometry(pattern, match, max_recipients=12):
    if pattern == "fanout":
        recipients = match.recipient_ids[:max_recipients]
        others = [item for item in recipients if item != match.sender]
        points = {match.sender: (0, 0)}
        points.update({item: (cos(2 * pi * i / len(others)), sin(2 * pi * i / len(others)))
                       for i, item in enumerate(others)})
        return points, [(match.sender, receiver, "") for receiver in recipients], len(match.recipient_ids) - len(recipients)
    accounts = tuple(dict.fromkeys(match.account_ids))
    if pattern == "cycle":
        points = {account: (cos(2 * pi * i / len(accounts)), sin(2 * pi * i / len(accounts)))
                  for i, account in enumerate(accounts)}
    else:
        points = {account: (i, 0) for i, account in enumerate(accounts)}
    edges = [(sender, receiver, f"{identifier}\nStep {step}")
             for sender, receiver, identifier, step in zip(
                 match.account_ids[:-1], match.account_ids[1:], match.transaction_ids,
                 match.transaction_steps, strict=True)]
    return points, edges, 0


def draw_match(pattern, match):
    points, edges, omitted = match_geometry(pattern, match)
    figure = Figure(figsize=(10, 2.65 if pattern == "chain" else 5), layout="constrained")
    axis = figure.subplots()
    axis.set_axis_off()
    for sender, receiver, label in edges:
        a, b = points[sender], points[receiver]
        if sender == receiver:
            axis.add_patch(FancyArrowPatch((a[0] - .05, a[1] + .09), (a[0] + .08, a[1] + .1),
                                           connectionstyle="arc3,rad=-2.4", arrowstyle="-|>",
                                           mutation_scale=13, color="#31776d"))
            continue
        curved = pattern == "cycle" and len(points) == 2
        axis.add_patch(FancyArrowPatch(a, b, arrowstyle="-|>", mutation_scale=15, shrinkA=12, shrinkB=12,
                                       connectionstyle=f"arc3,rad={0.28 if curved else 0}",
                                       linewidth=1.45, color="#31776d"))
        if label:
            offset = .28 * (1 if a[0] > b[0] else -1) if curved else .14
            if pattern == "cycle" and not curved:
                offset = .11 if (a[1] + b[1]) >= 0 else -.16
            axis.text((a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + offset, label,
                      ha="center", va="center", fontsize=8.5, color="#20463f")
    for account, (x, y) in points.items():
        axis.scatter(x, y, s=225, c="#114c45", edgecolors="#ffffff", linewidths=1.7, zorder=4)
        offset = -.18 if pattern != "fanout" or y <= 0 else .12
        axis.text(x, y + offset, account, ha="center", va="center", color="#192c28", fontsize=8)
    if pattern == "chain":
        axis.set(xlim=(-.55, len(points) - .45), ylim=(-.4, .42))
    else:
        axis.set(xlim=(-1.48, 1.48), ylim=(-1.4, 1.35), aspect="equal")
    return figure, omitted


def _figure(x_title="", y_title="", height=330, *, legend=True):
    figure = go.Figure()
    figure.update_layout(
        template="plotly_dark", height=height, paper_bgcolor="#111827", plot_bgcolor="#111827",
        font={"color": "#CBD5E1", "family": "system-ui, sans-serif", "size": 12},
        margin={"l": 18, "r": 20, "t": 20, "b": 16},
        xaxis={"title": x_title, "gridcolor": "#24334C", "automargin": True},
        yaxis={"title": y_title, "gridcolor": "#24334C", "automargin": True},
        legend={"orientation": "h", "x": 0, "y": 1, "yanchor": "bottom"},
        hoverlabel={"bgcolor": "#1E293B", "font_color": "#F8FAFC"}, showlegend=legend,
        modebar={"bgcolor": "#111827", "color": "#94A3B8", "activecolor": "#22D3EE"},
    )
    return figure


def _set_categories(figure, categories):
    figure.update_xaxes(type="category", categoryorder="array", categoryarray=categories, showgrid=False)


def runtime_chart(rows, axis, axis_title, *, variability=False):
    """Plot formal medians or per-group sample standard deviations in milliseconds."""
    metric = "stdev_seconds" if variability else "median_seconds"
    title = "Standard deviation" if variability else "Median runtime"
    figure = _figure(axis_title, f"{title} (ms)")
    axis_labels = DATASET_LABELS if axis == "size" else {}
    categories = [str(axis_labels.get(value, value)) for value in sorted(rows[axis].unique())]
    _set_categories(figure, categories)
    figure.update_yaxes(rangemode="tozero")
    for engine, group in rows.sort_values(axis).groupby("engine", sort=False):
        samples = group[["mean_seconds", "min_seconds", "max_seconds", "stdev_seconds"]] * 1000
        samples["samples"] = group["samples"]
        figure.add_scatter(
            x=[str(axis_labels.get(value, value)) for value in group[axis]],
            y=(group[metric] * 1000).tolist(), name=ENGINES[engine],
            mode="lines+markers", line={"color": ENGINE_COLORS[engine], "width": 3},
            marker={"size": 8}, customdata=samples.to_numpy(),
            hovertemplate=(
                f"%{{x}}<br>{title} %{{y:,.3f}} ms<br>Mean %{{customdata[0]:,.3f}} ms"
                "<br>Range %{customdata[1]:,.3f} – %{customdata[2]:,.3f} ms"
                "<br>Std. dev. %{customdata[3]:,.3f} ms<br>%{customdata[4]:.0f} measured runs"
            ),
        )
    return figure


def speedup_chart(rows, parameter, axis_title):
    figure = _figure(axis_title, "PostgreSQL / Neo4j median (×)")
    sizes = sorted(rows["size"].unique())
    _set_categories(figure, [str(value) for value in sorted(rows[parameter].unique())])
    ticks = [.25, .5, 1, 2, 4, 8]
    figure.update_yaxes(type="log", tickmode="array", tickvals=ticks,
                        ticktext=[f"{tick:g}×" for tick in ticks])
    figure.add_hline(y=1, line_dash="dot", line_color="#94A3B8")
    dataset_colors = dict(zip(DATASET_LABELS, CHART_COLORS, strict=True))
    for size in sizes:
        group = rows[rows["size"].eq(size)].sort_values(parameter)
        figure.add_scatter(
            x=group[parameter].astype(str).tolist(), y=group[RATIO].tolist(), name=DATASET_LABELS[size],
            mode="lines+markers", line={"color": dataset_colors[size], "width": 3}, marker={"size": 8},
            hovertemplate="%{x}<br>PostgreSQL / Neo4j %{y:.3f}×",
        )
    return figure


def agreement_chart(rows, groups):
    figure = _figure("Query group", "Score", height=350)
    _set_categories(figure, groups)
    figure.update_layout(barmode="group")
    figure.update_yaxes(range=[0, 1.05], tickformat=".0%")
    scores = {"precision": "Precision", "recall": "Recall", "f1_score": "F1"}
    for (key, label), color in zip(scores.items(), CHART_COLORS, strict=True):
        figure.add_bar(x=groups, y=rows[key].tolist(), name=label, marker_color=color,
                       hovertemplate="%{x}<br>%{y:.2%}")
    return figure


def _edge_curve(a, b, curved):
    """Return the points of a directed edge, including reciprocal edges and self-loops."""
    if a == b:
        # A loop starts and ends on the sender. Its midpoint stays clear of the node.
        return [(a[0] + .22 * sin(2 * pi * i / 24), a[1] + .22 * (1 - cos(2 * pi * i / 24)))
                for i in range(25)]
    dx, dy = b[0] - a[0], b[1] - a[1]
    bend = .68 if curved else 0
    return [(a[0] + t * dx - bend * t * (1 - t) * dy,
             a[1] + t * dy + bend * t * (1 - t) * dx)
            for t in (i / 24 for i in range(25))]


def interactive_match(pattern, match):
    points, edges, omitted = match_geometry(pattern, match)
    chain = pattern == "chain"
    figure = _figure(height=290 if chain else 430, legend=False)
    figure.update_layout(dragmode="pan", margin={"l": 10, "r": 10, "t": 15, "b": 10})
    figure.update_xaxes(visible=False, range=[-.55, len(points) - .45] if chain else [-1.55, 1.55])
    figure.update_yaxes(visible=False, range=[-.8, .9] if chain else [-1.35, 1.35])
    if not chain:
        figure.update_yaxes(scaleanchor="x", scaleratio=1)

    line_x, line_y, edge_x, edge_y, edge_text, edge_labels = [], [], [], [], [], []
    for sender, receiver, label in edges:
        curve = _edge_curve(points[sender], points[receiver], pattern == "cycle" and len(points) == 2)
        xs, ys = zip(*curve, strict=True)
        line_x.extend((*xs, None))
        line_y.extend((*ys, None))
        figure.add_annotation(
            x=xs[18], y=ys[18], ax=xs[15], ay=ys[15], xref="x", yref="y", axref="x", ayref="y",
            text="", arrowhead=3, arrowsize=1.35, arrowwidth=1.5, arrowcolor="#67E8F9",
        )
        edge_x.append(xs[12])
        edge_y.append(ys[12])
        summary = f"{sender} → {receiver}"
        step = ""
        if label:
            identifier, step = label.split("\n", 1)
            summary += f"<br>Transaction {identifier}<br>{step}"
        edge_text.append(summary)
        edge_labels.append(step)

    figure.add_scatter(x=line_x, y=line_y, mode="lines", line={"color": "#22D3EE", "width": 1.7},
                       opacity=.75, hoverinfo="skip")
    if edge_text:
        figure.add_scatter(x=edge_x, y=edge_y, mode="markers+text", customdata=edge_text,
                           text=edge_labels, textposition="top center", textfont={"size": 11, "color": "#CFFAFE"},
                           marker={"size": 7, "symbol": "diamond", "color": "#67E8F9"},
                           hovertemplate="%{customdata}<extra></extra>")

    first = next(iter(points))
    last = next(reversed(points))
    roles = {node: "Account" for node in points}
    roles[first] = "Cycle start / return" if pattern == "cycle" else "Sender"
    if chain:
        roles[last] = "Final receiver"
    elif pattern == "fanout":
        roles.update({node: "Recipient" for node in points if node != first})
        if first in match.recipient_ids:
            roles[first] = "Sender and recipient"
    colors = ["#A78BFA" if node == first else "#10B981" if roles[node] != "Account" else "#60A5FA"
              for node in points]
    xs, ys = zip(*points.values(), strict=True)
    figure.add_scatter(
        x=xs, y=ys, mode="markers+text", text=list(points), customdata=list(roles.values()),
        textposition=["top center" if not chain and y > .15 else "bottom center" for y in ys],
        textfont={"color": "#E2E8F0", "size": 11},
        marker={"size": 16, "color": colors, "line": {"width": 1.5, "color": "#F8FAFC"}},
        hovertemplate="%{text}<br>%{customdata}<extra></extra>",
    )
    return figure, omitted
