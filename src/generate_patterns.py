"""Generate isolated synthetic transaction patterns and reference query matches."""

import argparse
import csv
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

if __package__:
    from .sample_dataset import OUTPUT_COLUMNS, publish_outputs, sha256_file
else:
    from sample_dataset import OUTPUT_COLUMNS, publish_outputs, sha256_file


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data/processed/synthetic"
REPORT_DIR = PROJECT_ROOT / "results/synthetic"
HOPS = (2, 3, 4, 5)
THRESHOLDS = (3, 5, 10, 20)
CONFIGURATIONS = {"cycle": HOPS, "chain": HOPS, "fanout": THRESHOLDS}
CONDITIONS = ("structural", "non_decreasing", "strictly_increasing")
UNAVAILABLE = ("oldbalanceOrg", "newbalanceOrig", "oldbalanceDest", "newbalanceDest",
               "isFraud", "isFlaggedFraud")
DATA_FILES = ("synthetic_transactions.csv", "planted_patterns.json", "expected_chain_matches.csv",
              "expected_cycle_matches.csv", "expected_fanout_matches.csv")
REPORT_FILES = ("expected_chain_counts.csv", "expected_cycle_counts.csv",
                "expected_fanout_counts.csv", "synthetic_generation_summary.json")


class Transaction(NamedTuple):
    transaction_id: str
    sender: str
    receiver: str
    step: int
    amount: str


def plant_patterns(seed, instances_per_config):
    rng = random.Random(seed)
    transactions = []
    manifest = []
    for kind, sizes in CONFIGURATIONS.items():
        for size in sizes:
            for instance in range(1, instances_per_config + 1):
                pattern_id = f"{kind.upper()}_{size}_{instance:03d}"
                account_count = size if kind == "cycle" else size + 1
                accounts = [f"SYN_{pattern_id}_{number:02d}" for number in range(1, account_count + 1)]
                if kind == "cycle":
                    accounts.append(accounts[0])
                if kind == "fanout":
                    endpoints = [(accounts[0], recipient) for recipient in accounts[1:]]
                    steps = [rng.randint(1, 743)] * size
                else:
                    endpoints = list(zip(accounts, accounts[1:]))
                    first_step = rng.randint(1, 744 - size)
                    steps = list(range(first_step, first_step + size))

                ids = []
                for (sender, receiver), step in zip(endpoints, steps, strict=True):
                    identifier = f"SYN_{len(transactions) + 1:08d}"
                    cents = rng.randint(1, 100_000)
                    transactions.append(Transaction(
                        identifier, sender, receiver, step, f"{cents // 100}.{cents % 100:02d}",
                    ))
                    ids.append(identifier)
                pattern = {
                    "pattern_id": pattern_id, "pattern_type": kind, "configured_size": size,
                    "account_ids": accounts, "transaction_ids": ids, "transaction_steps": steps,
                }
                if kind == "fanout":
                    pattern.update(sender=accounts[0], recipient_ids=accounts[1:])
                manifest.append(pattern)
    return transactions, manifest


def reference_matches(transactions):
    """Extend simple paths using the transactions alone, independently of the manifest."""
    outgoing = defaultdict(list)
    for edge in transactions:
        outgoing[edge.sender].append(edge)
    matches = {"chain": [], "cycle": [], "fanout": []}

    def record(kind, accounts, edges):
        ids = tuple(edge.transaction_id for edge in edges)
        steps = tuple(edge.step for edge in edges)
        step_orders = [steps]
        if kind == "cycle":
            rotations = [ids[index:] + ids[:index] for index in range(len(ids))]
            if ids != min(rotations):
                return
            step_orders = [steps[index:] + steps[:index] for index in range(len(ids))]
        qualifies = (
            True,
            any(all(a <= b for a, b in zip(order, order[1:])) for order in step_orders),
            any(all(a < b for a, b in zip(order, order[1:])) for order in step_orders),
        )
        for condition, matched in zip(CONDITIONS, qualifies):
            if matched:
                matches[kind].append((len(edges), condition, ids, accounts, steps))

    for sender, edges in outgoing.items():
        recipients = sorted({edge.receiver for edge in edges})
        for threshold in THRESHOLDS:
            if len(recipients) >= threshold:
                matches["fanout"].append((threshold, sender, len(recipients), recipients))

        frontier = [((sender,), ())]
        for hop in range(1, max(HOPS) + 1):
            next_frontier = []
            for accounts, path in frontier:
                for edge in outgoing.get(accounts[-1], ()):
                    receiver = edge.receiver
                    extended = path + (edge,)
                    if receiver == sender and hop in HOPS:
                        record("cycle", accounts + (receiver,), extended)
                    elif receiver not in accounts:
                        next_accounts = accounts + (receiver,)
                        if hop in HOPS:
                            record("chain", next_accounts, extended)
                        next_frontier.append((next_accounts, extended))
            frontier = next_frontier
            if not frontier:
                break
    return matches


def validate_generation(transactions, manifest, matches, instances):
    accounts = {account for edge in transactions for account in (edge.sender, edge.receiver)}
    transaction_ids = {edge.transaction_id for edge in transactions}
    covered_ids = Counter(identifier for pattern in manifest for identifier in pattern["transaction_ids"])
    account_memberships = Counter(account for pattern in manifest for account in set(pattern["account_ids"]))
    if (len(transactions) != 66 * instances or len(accounts) != 74 * instances
            or len(manifest) != 12 * instances or len(transaction_ids) != len(transactions)
            or set(covered_ids) != transaction_ids or any(count != 1 for count in covered_ids.values())
            or set(account_memberships) != accounts or any(count != 1 for count in account_memberships.values())):
        raise ValueError("Generated transactions or manifest failed the count, coverage, or isolation checks.")

    counts = {}
    for kind in ("chain", "cycle"):
        frequencies = Counter((hop, condition) for hop, condition, *_ in matches[kind])
        counts[kind] = []
        for hop in HOPS:
            structural, non_decreasing, strict = (frequencies[hop, name] for name in CONDITIONS)
            if kind == "chain":
                # A chain of length L has L-h+1 windows of length h.
                # A cycle of length L has L such windows when h is strictly below L.
                expected = instances * (
                    sum(max(length - hop + 1, 0) for length in HOPS)
                    + sum(length for length in HOPS if length > hop)
                )
            else:
                expected = instances
            if structural != expected or not 0 <= strict <= non_decreasing <= structural:
                raise ValueError(f"Unexpected match counts for {kind} at {hop} hops.")
            counts[kind].append(dict(zip(("hops", *CONDITIONS), (hop, structural, non_decreasing, strict))))

    frequencies = Counter(threshold for threshold, *_ in matches["fanout"])
    counts["fanout"] = []
    for threshold in THRESHOLDS:
        expected = instances * sum(size >= threshold for size in THRESHOLDS)
        if frequencies[threshold] != expected:
            raise ValueError(f"Unexpected fan-out match count at threshold {threshold}.")
        counts["fanout"].append({"minimum_distinct_recipients": threshold, "matches": expected})
    return counts, len(accounts)


def write_csv(path, header, rows):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(header)
        writer.writerows(rows)


def write_json(path, payload):
    with path.open("w", encoding="utf-8") as output:
        json.dump(payload, output, indent=2)
        output.write("\n")


def generate_patterns(data_dir, report_dir, *, seed=42, instances_per_config=10, overwrite=False):
    if instances_per_config <= 0:
        raise ValueError("Instances per configuration must be positive.")
    if 66 * instances_per_config > 99_999_999:
        raise ValueError("Instance count would exceed the eight-digit transaction ID range.")
    for directory, names in ((data_dir, DATA_FILES), (report_dir, REPORT_FILES)):
        for name in names:
            path = directory / name
            if not overwrite and (path.exists() or path.is_symlink()):
                raise FileExistsError(f"Output already exists: {path}. Use --overwrite to replace it.")

    transactions, manifest = plant_patterns(seed, instances_per_config)
    matches = reference_matches(transactions)
    counts, account_count = validate_generation(transactions, manifest, matches, instances_per_config)

    data_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="patterns-", dir=data_dir) as temp_data, \
            TemporaryDirectory(prefix="patterns-", dir=report_dir) as temp_reports:
        data_stage, report_stage = Path(temp_data), Path(temp_reports)
        write_csv(data_stage / DATA_FILES[0], OUTPUT_COLUMNS, (
            (edge.transaction_id, edge.step, "TRANSFER", edge.amount, edge.sender, "", "",
             edge.receiver, "", "", "", "", "synthetic")
            for edge in transactions
        ))
        write_json(data_stage / DATA_FILES[1], manifest)
        for kind in ("chain", "cycle"):
            write_csv(data_stage / f"expected_{kind}_matches.csv",
                      ["hops", "condition", "transaction_ids", "account_ids", "transaction_steps"], (
                          (hop, condition, json.dumps(ids), json.dumps(accounts), json.dumps(steps))
                          for hop, condition, ids, accounts, steps in sorted(matches[kind])
                      ))
        write_csv(data_stage / "expected_fanout_matches.csv",
                  ["minimum_distinct_recipients", "sender", "recipient_count", "recipient_ids"], (
                      (threshold, sender, count, json.dumps(recipients))
                      for threshold, sender, count, recipients in sorted(matches["fanout"])
                  ))
        for kind, rows in counts.items():
            write_csv(report_stage / f"expected_{kind}_counts.csv", rows[0], (row.values() for row in rows))

        staged = [(data_stage / name, data_dir / name) for name in DATA_FILES]
        staged.extend((report_stage / name, report_dir / name) for name in REPORT_FILES[:-1])
        summary = {
            "random_seed": seed,
            "instances_per_config": instances_per_config,
            "pattern_configurations": CONFIGURATIONS,
            "total_planted_instances": len(manifest),
            "total_generated_transactions": len(transactions),
            "total_unique_accounts": account_count,
            "unique_transaction_ids": len(transactions),
            "transactions_by_pattern_type": {
                kind: sum(len(pattern["transaction_ids"]) for pattern in manifest
                          if pattern["pattern_type"] == kind)
                for kind in CONFIGURATIONS
            },
            "minimum_step": min(edge.step for edge in transactions),
            "maximum_step": max(edge.step for edge in transactions),
            "unavailable_attribute_values": len(UNAVAILABLE) * len(transactions),
            "expected_match_counts": counts,
            "sha256": {path.name: sha256_file(path) for path, _ in staged},
            "intentional_missing_attributes": {
                "columns": UNAVAILABLE,
                "reason": "Balances and fraud labels are unavailable for these planted transactions.",
            },
            "account_namespace": "Each account starts with SYN_ and belongs to exactly one planted instance.",
            "limitations": "Isolated controlled structures test detection behavior. Their prevalence and "
                           "attributes do not represent observed financial behavior or confirmed fraud.",
            "reference_method": "Extend simple paths over the transaction adjacency list without using "
                                "the manifest. Count distinct recipients for each fan-out threshold.",
            "cycle_canonicalization": "Use the lexicographically smallest rotation of the ordered "
                                      "transaction IDs. Match rows show that rotation. A temporal match "
                                      "can qualify at any rotation, without a last-to-first comparison.",
        }
        summary_path = report_stage / REPORT_FILES[-1]
        write_json(summary_path, summary)
        staged.append((summary_path, report_dir / summary_path.name))
        publish_outputs(staged, overwrite)

    print(f"Generated {len(transactions):,} transactions across {account_count:,} accounts "
          f"in {len(manifest):,} planted instances.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42, help="random seed (default: %(default)s)")
    parser.add_argument("--instances-per-config", type=int, default=10,
                        help="instances per pattern configuration (default: %(default)s)")
    parser.add_argument("--overwrite", action="store_true", help="replace existing synthetic outputs")
    args = parser.parse_args()
    try:
        generate_patterns(DATA_DIR, REPORT_DIR, seed=args.seed,
                          instances_per_config=args.instances_per_config, overwrite=args.overwrite)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Synthetic generation failed: {error}\n")


if __name__ == "__main__":
    main()
