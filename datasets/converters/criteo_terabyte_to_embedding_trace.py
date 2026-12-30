#!/usr/bin/env python3
import os
import gzip
import csv
import json
import argparse


def main():
    parser = argparse.ArgumentParser(
        description="Criteo Terabyte → DLRM embedding trace")
    parser.add_argument("--input-dir", type=str, required=True,
                        help="Directory with day_N.gz files")
    parser.add_argument("--output-dir", type=str, required=True)
    args = parser.parse_args()

    day = 10
    days = [day]
    print("Criteo Terabyte → Embedding Trace")
    print(f"  Days: {days}")
    print(f"  Output: {args.output_dir}")

    NUM_SPARSE = 26

    vocabs = [dict() for _ in range(NUM_SPARSE)]

    records = []

    gz_path = os.path.join(args.input_dir, "day_10.gz")
    print(f"  Reading day_{day}.gz...", flush=True)
    day_count = 0
    with gzip.open(gz_path, "rt", errors="ignore") as f:
        for line in f:
            parts = line.strip().split("\t")
            if len(parts) < 1 + 13 + NUM_SPARSE:
                continue

            sparse_vals = parts[14:]
            encoded = []
            for tid in range(NUM_SPARSE):
                val = sparse_vals[tid]
                if val not in vocabs[tid]:
                    vocabs[tid][val] = len(vocabs[tid])
                encoded.append(vocabs[tid][val])

            records.append(encoded)
            day_count += 1

            if day_count % 2000000 == 0:
                print(f"    {day_count:,} rows...", flush=True)

    print(f"    day_{day}: {day_count:,} rows")

    print(f"\n  Total: {len(records):,} records")
    for tid in range(NUM_SPARSE):
        if len(vocabs[tid]) > 50000:
            print(f"    Table {tid}: {len(vocabs[tid]):,} features")

    tables = [
        {"id": tid, "num_rows": len(vocabs[tid]), "embedding_dim": 64}
        for tid in range(NUM_SPARSE)
    ]
    kpp = 16
    num_batches = len(records) // 128
    os.makedirs(args.output_dir, exist_ok=True)
    mode = "inference"
    trace_path = os.path.join(args.output_dir, f"{mode}_trace.csv")
    meta_path = os.path.join(args.output_dir, f"{mode}_metadata.json")

    print(f"\n  Generating {mode} trace ({num_batches} batches)...")

    total_accesses = 0
    with open(trace_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["batch_id", "table_id", "phase", "num_indices", "indices"])

        for batch_id in range(num_batches):
            start = batch_id * 128
            end = start + 128
            batch = records[start:end]

            for tid in range(NUM_SPARSE):
                indices = [r[tid] for r in batch]
                idx_str = ";".join(str(x) for x in indices)
                writer.writerow([batch_id, tid, "forward", len(indices), idx_str])
                total_accesses += len(indices)

    meta = {
        "model": "DLRM",
        "dataset": "criteo_terabyte",
        "num_tables": NUM_SPARSE,
        "tables": tables,
        "num_batches": num_batches,
        "batch_size": 128,
        "mode": mode,
        "keys_per_page": kpp,
        "total_accesses": total_accesses,
        "days_used": days,
        "source": f"Criteo Terabyte raw TSV, days {days}",
    }
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)

    print(f"  {trace_path}: {total_accesses:,} accesses")

    print(f"\nDone. Output: {args.output_dir}")


if __name__ == "__main__":
    main()
