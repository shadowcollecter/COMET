#!/usr/bin/env python3
import argparse
import json
import os
import itertools
import subprocess
import sys
import time
from pathlib import Path


MAXEMBED = Path(__file__).resolve().parents[3] / "MaxEmbed"
PROCESS_PY = f"{MAXEMBED}/partition/preprocess/amazon_m2/process.py"
PY = sys.executable
KPP = 16
EMB_DIM = 64
BATCH_SIZE = 128


def run(cmd, **kw):
    print(">> " + " ".join(str(x) for x in cmd), flush=True)
    t0 = time.time()
    rc = subprocess.run(cmd, **kw).returncode
    print(f"   exit={rc}  elapsed={time.time()-t0:.1f}s", flush=True)
    if rc != 0:
        raise SystemExit(f"Command failed: {cmd}")


def process_sessions(tsv_path, remap_path):
    print(f"process.py: {tsv_path} -> {remap_path}", flush=True)
    run([PY, PROCESS_PY, tsv_path, remap_path])


def write_trace(ds_name, remap_path, traces_dir):
    trace_csv = os.path.join(traces_dir, "inference_trace.csv")
    meta_json = os.path.join(traces_dir, "inference_metadata.json")
    n_batches = 0
    total_accesses = 0
    max_id = -1
    with open(remap_path) as f, open(trace_csv, "w") as out:
        out.write("batch_id,table_id,phase,num_indices,indices\n")
        it = (line.split() for line in f if line.strip())
        while group := list(itertools.islice(it, BATCH_SIZE)):
            toks = list(itertools.chain.from_iterable(group))
            max_id = max(max_id, max(map(int, toks)))
            total_accesses += len(toks)
            idx_str = ";".join(toks)
            out.write(f"{n_batches},0,forward,{len(toks)},{idx_str}\n")
            n_batches += 1
    num_rows = max_id + 1
    avg_q = total_accesses / max(1, n_batches)
    meta = {
        "model": "DLRM",
        "dataset": ds_name,
        "num_tables": 1,
        "tables": [{"id": 0, "num_rows": int(num_rows), "embedding_dim": EMB_DIM}],
        "num_batches": int(n_batches),
        "batch_size": BATCH_SIZE,
        "mode": "inference",
        "keys_per_page": KPP,
        "total_accesses": int(total_accesses),
        "avg_query_length": round(avg_q, 2),
        "source": f"{ds_name} session-level (prev_items + next_item concatenated)",
    }
    with open(meta_json, "w") as f:
        json.dump(meta, f, indent=2)
    print(f"  wrote {meta_json}", flush=True)


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tsv", required=True)
    ap.add_argument("--output-dir", required=True)
    return ap.parse_args()


def main():
    args = parse_args()
    ds = Path(args.output_dir).resolve().name
    os.makedirs(args.output_dir, exist_ok=True)
    remap_txt = os.path.join(args.output_dir, f"{ds}_session_remapped.txt")
    process_sessions(args.tsv, remap_txt)
    write_trace(ds, remap_txt, args.output_dir)


if __name__ == "__main__":
    main()
