#!/usr/bin/env python3
import argparse
import csv
import json
import mmap
import os
import struct
from bisect import bisect_right
from pathlib import Path


def read_u64(buf, offset):
    return struct.unpack_from("<Q", buf, offset)[0]


def read_u32(buf, offset):
    return struct.unpack_from("<I", buf, offset)[0]


def table_for_gid(table_offsets, gid):
    tid = bisect_right(table_offsets, gid) - 1
    if tid < 0 or tid >= len(table_offsets):
        raise ValueError(f"global feature id out of range: {gid}")
    return tid


def convert(query_path, meta_path, output_dir):
    batch_size = 128
    embedding_dim = 64
    mode = "inference"
    query_path = Path(query_path)
    meta_path = Path(meta_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    with meta_path.open() as f:
        src_meta = json.load(f)
    tables = src_meta["tables"]
    num_tables = int(src_meta.get("num_tables", len(tables)))
    table_offsets = [int(x) for x in src_meta["table_offsets"]]
    if len(table_offsets) != num_tables:
        raise ValueError("table_offsets length does not match num_tables")
    if len(tables) != num_tables:
        raise ValueError("tables length does not match num_tables")

    kpp = 16
    trace_path = output_dir / f"{mode}_trace.csv"
    out_meta_path = output_dir / f"{mode}_metadata.json"

    with query_path.open("rb") as fh, trace_path.open("w", newline="") as out:
        mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            n_queries = read_u64(mm, 0)
            item_count = read_u64(mm, 8)
            expected_items = int(src_meta.get("total_features", item_count))
            if item_count != expected_items:
                raise ValueError(
                    f"query item_count={item_count} != meta total_features={expected_items}"
                )
            full_batches = n_queries // batch_size
            offsets_base = 16
            pins_base = offsets_base + (n_queries + 1) * 8
            writer = csv.writer(out)
            writer.writerow(["batch_id", "table_id", "phase", "num_indices", "indices"])

            total_accesses = 0
            for bid in range(full_batches):
                per_table = [[] for _ in range(num_tables)]
                q0 = bid * batch_size
                for qid in range(q0, q0 + batch_size):
                    start = read_u64(mm, offsets_base + qid * 8)
                    end = read_u64(mm, offsets_base + (qid + 1) * 8)
                    if end - start != num_tables:
                        raise ValueError(
                            f"query {qid} has {end - start} pins; expected {num_tables}"
                        )
                    for pos in range(start, end):
                        gid = read_u32(mm, pins_base + pos * 4)
                        tid = table_for_gid(table_offsets, gid)
                        per_table[tid].append(gid - table_offsets[tid])

                for tid, indices in enumerate(per_table):
                    if len(indices) != batch_size:
                        raise ValueError(
                            f"batch {bid} table {tid} has {len(indices)} indices; "
                            f"expected {batch_size}"
                        )
                    writer.writerow([
                        bid,
                        tid,
                        "forward",
                        len(indices),
                        ";".join(str(x) for x in indices),
                    ])
                    total_accesses += len(indices)
        finally:
            mm.close()

    out_tables = []
    for t in tables:
        tt = dict(t)
        tt["embedding_dim"] = embedding_dim
        out_tables.append(tt)

    out_meta = {
        "model": "DLRM",
        "dataset": "criteo",
        "source_query": str(query_path),
        "source_meta": str(meta_path),
        "num_tables": num_tables,
        "tables": out_tables,
        "num_batches": full_batches,
        "batch_size": batch_size,
        "mode": mode,
        "keys_per_page": kpp,
        "total_accesses": total_accesses,
        "source_num_queries": n_queries,
        "dropped_tail_queries": n_queries - full_batches * batch_size,
    }
    with out_meta_path.open("w") as f:
        json.dump(out_meta, f, indent=2)

    return trace_path, out_meta_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", required=True, help="MaxEmbed binary query file")
    parser.add_argument("--meta", required=True, help="MaxEmbed metadata JSON")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    trace_path, meta_path = convert(
        query_path=args.query,
        meta_path=args.meta,
        output_dir=args.output_dir,
    )
    print(f"wrote {trace_path} ({os.path.getsize(trace_path)} bytes)")
    print(f"wrote {meta_path} ({os.path.getsize(meta_path)} bytes)")


if __name__ == "__main__":
    main()
