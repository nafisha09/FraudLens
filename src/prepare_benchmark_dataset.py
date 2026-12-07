"""Prepare or verify one benchmark dataset without overwriting existing artifacts."""

import argparse
import json

if __package__:
    from .prepare_datasets import prepare_datasets
    from .sample_dataset import sample_dataset, sha256_file
    from .validate_dataset import PROJECT_ROOT, resolve_dataset_paths, validate_dataset, write_validation_report
else:
    from prepare_datasets import prepare_datasets
    from sample_dataset import sample_dataset, sha256_file
    from validate_dataset import PROJECT_ROOT, resolve_dataset_paths, validate_dataset, write_validation_report


SIZES = (10000, 100000, 1000000)


def ensure_dataset(size, root=PROJECT_ROOT):
    if size not in SIZES:
        raise ValueError("Unsupported benchmark dataset size.")
    path, preparation = resolve_dataset_paths(size, root)
    samples = root / "data/processed/samples"
    reports = root / "results/sampling"
    sample_report = reports / f"paysim_{size}_summary.json"
    sample = samples / f"paysim_{size}.csv"
    needs_preparation = not path.exists() and not preparation.exists()
    if needs_preparation:
        if size == 10000:
            raise ValueError("The original development dataset is required.")
        if not sample.exists() and not sample_report.exists():
            raw = root / "data/raw/PS_20174392719_1491204439457_log.csv"
            sample_dataset(raw, samples, reports, [size], seed=42)
    sampling = json.loads(sample_report.read_bytes())
    baseline = json.loads((reports / "paysim_10000_summary.json").read_bytes())
    for key in ("original_dataset_sha256", "actual_original_row_count", "random_seed", "master_sample_size",
                "sampling_algorithm", "python_version"):
        if sampling[key] != baseline[key]:
            raise ValueError(f"Sample settings differ from the development baseline for {key}.")
    sample_hash = sha256_file(sample)
    if sample_hash != sampling["output_file_sha256"]:
        raise ValueError("Background sample hash differs from its sampling report.")
    source = root / "data/processed/synthetic/synthetic_transactions.csv"
    baseline_preparation = root / "results/preparation/paysim_10000_augmented_summary.json"
    synthetic_hash = sha256_file(source)
    if synthetic_hash != json.loads(baseline_preparation.read_bytes())["input_sha256"][source.name]:
        raise ValueError("Synthetic transactions differ from the development baseline.")
    if needs_preparation:
        prepare_datasets(root, size=size)
    dataset = validate_dataset(path, preparation)
    metadata = json.loads(preparation.read_bytes())
    if (dataset.summary["transaction_counts"]["paysim"] != size
            or dataset.summary["transaction_counts"]["synthetic"] != 660
            or sample_hash != metadata["input_sha256"][sample.name]
            or synthetic_hash != metadata["input_sha256"][source.name]):
        raise ValueError("Prepared dataset does not match the requested background and original synthetic input.")
    validation = root / "results/validation" / f"{path.stem}_validation.json"
    if not validation.exists():
        write_validation_report(dataset, validation)
    elif json.loads(validation.read_bytes()) != dataset.summary:
        raise ValueError("Existing validation report differs from the validated dataset.")
    return dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=SIZES, default=10000)
    args = parser.parse_args()
    try:
        dataset = ensure_dataset(args.size)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Dataset preparation failed: {error}\n")
    print(f"{dataset.path.name} verified. SHA-256 {dataset.sha256}")


if __name__ == "__main__":
    main()
