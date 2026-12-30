#!/usr/bin/env python3
import argparse
import struct
import time
from collections import Counter


NUM_CAT = 26


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="train.txt from Criteo Kaggle")
    ap.add_argument("--output-query", required=True, help="MaxEmbed query binary")
    ap.add_argument("--output-meta", required=True, help="metadata JSON")
    args = ap.parse_args()

    print("[Pass 1] Counting per-column value frequencies...")
    t0 = time.time()
    counters = [Counter() for _ in range(NUM_CAT)]
    n_samples = 0
    with open(args.src) as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if len(fields) != 40:
                continue
            cat_feats = fields[14:]
            for i, v in enumerate(cat_feats):
                if not v:
                    v = "__missing__"
                counters[i][v] += 1
            n_samples += 1
            if n_samples % 1000000 == 0:
                print(f"  scanned {n_samples/1e6:.1f}M samples, "
                      f"unique [0]={len(counters[0])} [25]={len(counters[25])}")
    print(f"Pass 1 done in {time.time()-t0:.1f}s. {n_samples:,} samples.")

    print("\n[Sort] Building descending-frequency ID mapping per column...")
    t_sort = time.time()
    vocabs = []
    vocab_sizes = []
    for i in range(NUM_CAT):
        items = sorted(counters[i].items(), key=lambda kv: (-kv[1], kv[0]))
        mapping = {k: idx for idx, (k, _c) in enumerate(items)}
        vocabs.append(mapping)
        vocab_sizes.append(len(mapping))
    total_features = sum(vocab_sizes)
    print(f"Sort done in {time.time()-t_sort:.1f}s.")
    print(f"Total features (sum of vocab sizes): {total_features:,}")
    print(f"Vocab size per col: min={min(vocab_sizes)}, max={max(vocab_sizes)}, "
          f"median={sorted(vocab_sizes)[NUM_CAT//2]}")

    feat_offsets = [0]
    for s in vocab_sizes:
        feat_offsets.append(feat_offsets[-1] + s)

    del counters

    print("\n[Pass 2] Writing queries (desc-freq mapping)...")
    t0 = time.time()
    queries_data = []
    n_queries = 0
    with open(args.src) as f:
        for line in f:
            fields = line.rstrip("\n").split("\t")
            if len(fields) != 40:
                continue
            cat_feats = fields[14:]
            q = []
            for i, v in enumerate(cat_feats):
                if not v:
                    v = "__missing__"
                gid = feat_offsets[i] + vocabs[i][v]
                q.append(gid)
            queries_data.append(q)
            n_queries += 1
            if n_queries % 1000000 == 0:
                print(f"  processed {n_queries/1e6:.1f}M queries")

    total_pins = sum(len(q) for q in queries_data)
    print(f"Pass 2 done in {time.time()-t0:.1f}s. {n_queries:,} queries, "
          f"{total_pins:,} total pins.")

    print("\n[Writing] ...")
    t0 = time.time()
    xpins = [0]
    for q in queries_data:
        xpins.append(xpins[-1] + len(q))

    with open(args.output_query, "wb") as f:
        f.write(struct.pack("Q", n_queries))
        f.write(struct.pack("Q", total_features))
        f.write(struct.pack(f"{n_queries+1}Q", *xpins))
        chunk_size = 1_000_000
        flat = []
        for q in queries_data:
            flat.extend(q)
            if len(flat) >= chunk_size:
                f.write(struct.pack(f"{len(flat)}I", *flat))
                flat = []
        if flat:
            f.write(struct.pack(f"{len(flat)}I", *flat))
    print(f"Binary write done in {time.time()-t0:.1f}s.")

    import json
    meta = {
        "dataset": "criteo_kaggle_raw",
        "encoding": "descending_frequency_ordinal",
        "num_tables": NUM_CAT,
        "total_features": total_features,
        "tables": [
            {"id": i, "num_rows": vocab_sizes[i], "embedding_dim": 64}
            for i in range(NUM_CAT)
        ],
        "table_offsets": feat_offsets[:-1],
        "n_queries": n_queries,
        "total_pins": total_pins,
    }
    with open(args.output_meta, "w") as f:
        json.dump(meta, f, indent=2)
    print(f"Wrote {args.output_meta}")


if __name__ == "__main__":
    main()
