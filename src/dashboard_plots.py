"""Render a single match with a bounded, deterministic layout."""

from math import cos, pi, sin

from matplotlib.figure import Figure
from matplotlib.patches import FancyArrowPatch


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
