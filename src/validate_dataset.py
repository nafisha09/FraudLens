"""Validate a prepared PaySim dataset and share its parsing rules with importers."""

import argparse
import csv
import hashlib
import io
import json
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .generate_patterns import UNAVAILABLE
    from .sample_dataset import OUTPUT_COLUMNS
else:
    from generate_patterns import UNAVAILABLE
    from sample_dataset import OUTPUT_COLUMNS


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SIZE = 10_000
SOURCES = ("paysim", "synthetic")
TRANSACTION_TYPES = {"CASH_IN", "CASH_OUT", "DEBIT", "PAYMENT", "TRANSFER"}
BALANCE_COLUMNS = UNAVAILABLE[:4]
LABEL_COLUMNS = UNAVAILABLE[4:]
MONEY_COLUMNS = ("amount", *BALANCE_COLUMNS)
NEO4J_SCALE = 100


@dataclass(frozen=True, slots=True)
class Transaction:
    transaction_id: str
    step: int
    transaction_type: str
    amount: Decimal
    sender_id: str
    sender_old_balance: Decimal | None
    sender_new_balance: Decimal | None
    receiver_id: str
    receiver_old_balance: Decimal | None
    receiver_new_balance: Decimal | None
    is_fraud: int | None
    is_flagged_fraud: int | None
    data_source: str

    @property
    def monetary_values(self) -> tuple[Decimal | None, ...]:
        return (self.amount, self.sender_old_balance, self.sender_new_balance,
                self.receiver_old_balance, self.receiver_new_balance)


@dataclass(frozen=True, slots=True)
class ValidatedDataset:
    path: Path
    sha256: str
    summary: dict[str, object]


def resolve_dataset_paths(size: int = DEFAULT_SIZE, project_root: Path = PROJECT_ROOT) -> tuple[Path, Path]:
    if size <= 0:
        raise ValueError("Background sample size must be positive.")
    name = f"paysim_{size}_augmented"
    return (project_root / "data/processed/augmented" / f"{name}.csv",
            project_root / "results/preparation" / f"{name}_summary.json")


def to_neo4j_scaled_integer(value: Decimal | None) -> int | None:
    """Scale exactly by 100 using integer arithmetic and the Decimal coefficient."""
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError("Monetary value must be finite.")
    if value.is_zero():
        return 0
    sign, digits, exponent = value.as_tuple()
    shift = exponent + 2
    if shift < 0:
        # Discard only zero digits. A nonzero discarded digit would require rounding.
        if -shift >= len(digits) or any(digits[shift:]):
            raise ValueError("Monetary value cannot be represented exactly at scale 100.")
        digits = digits[:shift]
        shift = 0
    # This also avoids creating huge integers for input with large exponents.
    if len(digits) + shift > 19:
        raise ValueError("Scaled monetary value is outside the signed 64-bit range.")
    magnitude = 0
    for digit in digits:
        magnitude = magnitude * 10 + digit
    scaled = magnitude * 10 ** shift
    if sign:
        scaled = -scaled
    if not -(2 ** 63) <= scaled < 2 ** 63:
        raise ValueError("Scaled monetary value is outside the signed 64-bit range.")
    return scaled


def _parse_money(text: str, column: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"Invalid monetary value in {column}.") from error
    if not value.is_finite():
        raise ValueError(f"Monetary value in {column} must be finite.")
    return value


def parse_transaction_row(row: Sequence[str]) -> Transaction:
    """Parse an ordered CSV record and enforce row-level domain and source rules."""
    if len(row) != len(OUTPUT_COLUMNS):
        raise ValueError("Expected exactly 13 fields.")
    fields = dict(zip(OUTPUT_COLUMNS, row))
    source = fields["data_source"]
    if source not in SOURCES:
        raise ValueError("Expected data_source to be paysim or synthetic.")
    synthetic = source == "synthetic"
    for column, value in fields.items():
        if synthetic and column in UNAVAILABLE:
            if value != "":
                raise ValueError(f"Expected empty synthetic attribute {column}.")
        elif not value.strip():
            raise ValueError(f"Unexpected missing value in {column}.")

    sender = fields["nameOrig"]
    receiver = fields["nameDest"]
    if any(account.startswith("SYN_") != synthetic for account in (sender, receiver)):
        raise ValueError("Account namespace violation for the transaction's provenance.")

    step_text = fields["step"]
    if not (step_text.isascii() and step_text.isdecimal()):
        raise ValueError("Expected step to be a positive integer.")
    step = int(step_text)
    if not 1 <= step <= 2 ** 31 - 1:
        raise ValueError("Expected step to be a positive PostgreSQL INTEGER.")
    kind = fields["type"]
    if kind not in TRANSACTION_TYPES:
        raise ValueError("Invalid transaction category.")

    amount = _parse_money(fields["amount"], "amount")
    if amount < 0:
        raise ValueError("Transaction amount must be non-negative.")
    if synthetic:
        balances = (None, None, None, None)
        fraud = flagged = None
    else:
        balances = tuple(_parse_money(fields[column], column) for column in BALANCE_COLUMNS)
        for column in LABEL_COLUMNS:
            if fields[column] not in ("0", "1"):
                raise ValueError(f"Expected binary PaySim label in {column}.")
        fraud, flagged = (int(fields[column]) for column in LABEL_COLUMNS)

    return Transaction(fields["transaction_id"], step, kind, amount, sender, balances[0], balances[1],
                       receiver, balances[2], balances[3], fraud, flagged, source)


def _read_verified_transactions(path: Path, expected_hash: str) -> Iterator[tuple[int, Transaction]]:
    # Check the bytes of the same open file that will be parsed.
    with path.open("rb") as raw:
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
        if digest != expected_hash:
            raise ValueError(f"SHA-256 mismatch for {path.name}.")
        raw.seek(0)
        with io.TextIOWrapper(raw, encoding="utf-8", newline="") as source:
            reader = csv.reader(source, strict=True)
            if next(reader, None) != OUTPUT_COLUMNS:
                raise ValueError(f"Expected the exact 13-column header in {path.name}.")
            for number, row in enumerate(reader, start=1):
                try:
                    parsed = parse_transaction_row(row)
                except ValueError as error:
                    raise ValueError(f"{path.name}, record {number:,}: {error}") from error
                yield number, parsed


def iter_validated_transactions(dataset: ValidatedDataset) -> Iterator[Transaction]:
    """Stream transactions from the verified CSV after rechecking its digest."""
    for _, transaction in _read_verified_transactions(dataset.path, dataset.sha256):
        yield transaction


def extract_unique_accounts(transactions: Iterable[Transaction]) -> set[str]:
    """Collect the distinct endpoints of an iterable of parsed transactions."""
    return {account for transaction in transactions
            for account in (transaction.sender_id, transaction.receiver_id)}


@contextmanager
def disk_backed_accounts(dataset: ValidatedDataset) -> Iterator[Iterator[str]]:
    """Stage exact unique endpoints on disk and yield them in account-ID order."""
    try:
        with TemporaryDirectory(prefix="import-accounts-") as directory, closing(
            sqlite3.connect(Path(directory) / "accounts.sqlite3")
        ) as ledger:
            ledger.execute("PRAGMA cache_size = -16384")
            ledger.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY) WITHOUT ROWID")
            with ledger:
                ledger.executemany("INSERT OR IGNORE INTO accounts (id) VALUES (?)", (
                    (account,) for tx in iter_validated_transactions(dataset) for account in (tx.sender_id, tx.receiver_id)
                ))
            with closing(ledger.execute("SELECT id FROM accounts ORDER BY id")) as cursor:
                yield (row[0] for row in cursor)
    except sqlite3.Error:
        raise OSError("Temporary account staging failed. Check available disk space and temp-directory access.") from None


def validate_dataset(dataset_path: Path, preparation_report: Path) -> ValidatedDataset:
    """Verify identity, rows, exact monetary conversion, and preparation counts."""
    dataset_path = dataset_path.resolve()
    preparation = json.loads(preparation_report.read_bytes())
    expected_hash = preparation["output_sha256"].get(dataset_path.name)
    if not expected_hash:
        raise ValueError(f"No SHA-256 recorded for {dataset_path.name}.")

    identifiers: set[str] = set()
    accounts: dict[str, set[str]] = {source: set() for source in SOURCES}
    transactions = dict.fromkeys(SOURCES, 0)
    fraud_counts: Counter[int | None] = Counter()
    money_counts = dict.fromkeys(MONEY_COLUMNS, 0)
    maximum_scaled = 0
    for number, transaction in _read_verified_transactions(dataset_path, expected_hash):
        identifier = transaction.transaction_id
        if identifier in identifiers:
            raise ValueError(f"{dataset_path.name}, record {number:,}: duplicate transaction ID {identifier}.")
        identifiers.add(identifier)
        transactions[transaction.data_source] += 1
        accounts[transaction.data_source].update((transaction.sender_id, transaction.receiver_id))
        fraud_counts[transaction.is_fraud] += 1
        for column, value in zip(MONEY_COLUMNS, transaction.monetary_values, strict=True):
            try:
                scaled = to_neo4j_scaled_integer(value)
            except ValueError as error:
                raise ValueError(f"{dataset_path.name}, record {number:,}, {column}: {error}") from error
            if scaled is not None:
                money_counts[column] += 1
                maximum_scaled = max(maximum_scaled, abs(scaled))

    # Source-specific prefix validation makes the two account sets disjoint.
    account_counts = {source: len(values) for source, values in accounts.items()}
    account_counts.update(total=sum(account_counts.values()), overlap=0)
    transactions["total"] = len(identifiers)
    for key, actual in (("transaction_counts", transactions), ("account_counts", account_counts),
                        ("unique_transaction_ids", len(identifiers))):
        expected = preparation.get(key)
        if actual != expected:
            raise ValueError(f"Preparation count mismatch for {key}. Expected {expected}, found {actual}.")

    intentional_empty = dict.fromkeys(UNAVAILABLE, transactions["synthetic"])
    summary = {
        "status": "passed",
        "dataset": dataset_path.name,
        "dataset_sha256": expected_hash,
        "transaction_counts": transactions,
        "account_counts": account_counts,
        "unique_transaction_ids": len(identifiers),
        "fraud_labels": {"paysim_positive": fraud_counts[1], "paysim_negative": fraud_counts[0],
                         "unavailable": fraud_counts[None]},
        "missing_attributes": {"intentional_total": sum(intentional_empty.values()),
                               "intentional_by_column": intentional_empty, "unexpected_total": 0},
        "monetary_conversion": {"neo4j_scale_factor": NEO4J_SCALE,
                                "populated_values": sum(money_counts.values()),
                                "exact_scaled_values_by_column": money_counts,
                                "unavailable_values": transactions["synthetic"] * len(BALANCE_COLUMNS),
                                "maximum_absolute_scaled_value": maximum_scaled if transactions["total"] else None},
    }
    return ValidatedDataset(dataset_path, expected_hash, summary)


def write_validation_report(dataset: ValidatedDataset, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="validation-", dir=destination.parent) as directory:
        staged = Path(directory) / destination.name
        with staged.open("w", encoding="utf-8") as output:
            json.dump(dataset.summary, output, indent=2)
            output.write("\n")
        staged.replace(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE,
                        help="prepared background sample size (default: %(default)s)")
    args = parser.parse_args()
    try:
        dataset_path, preparation = resolve_dataset_paths(args.size, PROJECT_ROOT)
        dataset = validate_dataset(dataset_path, preparation)
        destination = PROJECT_ROOT / "results/validation" / f"{dataset_path.stem}_validation.json"
        write_validation_report(dataset, destination)
    except (OSError, ValueError, KeyError, csv.Error) as error:
        parser.exit(1, f"Dataset validation failed: {error}\n")
    print(f"Validated {dataset_path.name}. Report saved to {destination}.")


if __name__ == "__main__":
    main()
