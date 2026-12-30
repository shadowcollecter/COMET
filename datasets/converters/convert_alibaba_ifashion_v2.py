#!/usr/bin/env python3
import argparse
import os
import random
import sys
import time
from collections import Counter

DEFAULT_TARGET = 999_000
DEFAULT_MIN_FREQ = 2
DEFAULT_MIN_SESSION_LEN = 2
DEFAULT_SEED = 1


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True,
                    help="Path to user_data.txt")
    ap.add_argument("--output", required=True,
                    help="Output TSV path")
    return ap.parse_args()


def pass1_count_frequencies(src, progress_every):
    print(f"[Pass 1] Counting item frequency in {src}", flush=True)
    freq = Counter()
    n_lines = 0
    n_malformed = 0
    t0 = time.time()

    with open(src, "r") as f:
        for line in f:
            try:
                first = line.index(",")
                last = line.rindex(",")
            except ValueError:
                n_malformed += 1
                continue
            if first >= last:
                n_malformed += 1
                continue
            items_field = line[first + 1:last]
            for it in items_field.split(";"):
                if it:
                    freq[it] += 1
            n_lines += 1
            if n_lines % progress_every == 0:
                elapsed = time.time() - t0
                print(f"    {n_lines:>12,} lines  "
                      f"unique_items={len(freq):>10,}  "
                      f"elapsed={elapsed:7.1f}s", flush=True)

    elapsed = time.time() - t0
    print(f"[Pass 1] done: lines={n_lines:,}  malformed={n_malformed:,}  "
          f"unique_items={len(freq):,}  elapsed={elapsed:.1f}s", flush=True)
    return freq, n_lines


def pass2_sample_and_write(src, kept_items, args, total_lines):
    rng = random.Random(DEFAULT_SEED)
    reservoir = []
    reservoir_cap = DEFAULT_TARGET
    n_survive = 0
    n_survive_short = 0
    n_malformed = 0
    n_lines = 0
    t0 = time.time()
    progress_every = 2_000_000
    min_session = DEFAULT_MIN_SESSION_LEN

    print(f"[Pass 2] Filtering + reservoir sampling (target={DEFAULT_TARGET:,})",
          flush=True)

    with open(src, "r") as f:
        for line in f:
            n_lines += 1
            try:
                first = line.index(",")
                last = line.rindex(",")
            except ValueError:
                n_malformed += 1
                continue
            if first >= last:
                n_malformed += 1
                continue
            items_field = line[first + 1:last]

            seen = set()
            filtered = []
            for it in items_field.split(";"):
                if not it:
                    continue
                if it not in kept_items:
                    continue
                if it in seen:
                    continue
                seen.add(it)
                filtered.append(it)

            if len(filtered) < min_session:
                n_survive_short += 1
                if n_lines % progress_every == 0:
                    elapsed = time.time() - t0
                    print(f"    {n_lines:>12,}/{total_lines:,} lines  "
                          f"survived={n_survive:>10,}  "
                          f"elapsed={elapsed:7.1f}s", flush=True)
                continue

            n_survive += 1
            if len(reservoir) < reservoir_cap:
                reservoir.append((filtered[:-1], filtered[-1]))
            else:
                j = rng.randint(0, n_survive - 1)
                if j < reservoir_cap:
                    reservoir[j] = (filtered[:-1], filtered[-1])

            if n_lines % progress_every == 0:
                elapsed = time.time() - t0
                print(f"    {n_lines:>12,}/{total_lines:,} lines  "
                      f"survived={n_survive:>10,}  "
                      f"reservoir={len(reservoir):>7,}  "
                      f"elapsed={elapsed:7.1f}s", flush=True)

    elapsed = time.time() - t0
    print(f"[Pass 2] done: lines={n_lines:,}  "
          f"malformed={n_malformed:,}  "
          f"short={n_survive_short:,}  "
          f"survived={n_survive:,}  "
          f"reservoir={len(reservoir):,}  "
          f"elapsed={elapsed:.1f}s", flush=True)

    print(f"[Write] {args.output}", flush=True)
    dst_items = set()
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w") as fout:
        fout.write("prev_items\tnext_item\n")
        for prev_items, target in reservoir:
            fout.write(" ".join(prev_items))
            fout.write("\t")
            fout.write(target)
            fout.write("\n")
            dst_items.update(prev_items)
            dst_items.add(target)

    return {
        "rows_written": len(reservoir),
        "unique_items_in_tsv": len(dst_items),
        "n_survive_total": n_survive,
        "n_survive_short": n_survive_short,
        "n_malformed": n_malformed,
    }


def main():
    args = parse_args()
    print("=" * 72, flush=True)
    print("convert_alibaba_ifashion_v2.py", flush=True)
    print(f"  input:      {args.input}", flush=True)
    print(f"  output:     {args.output}", flush=True)
    print(f"  target:     {DEFAULT_TARGET:,} queries", flush=True)
    print(f"  min_freq:   {DEFAULT_MIN_FREQ}", flush=True)
    print(f"  min_session:{DEFAULT_MIN_SESSION_LEN}", flush=True)
    print(f"  seed:       {DEFAULT_SEED}", flush=True)
    print("=" * 72, flush=True)

    if not os.path.exists(args.input):
        sys.exit(f"ERROR: input not found: {args.input}")

    freq, n_lines = pass1_count_frequencies(args.input, 2_000_000)

    kept = {it for it, c in freq.items() if c >= DEFAULT_MIN_FREQ}
    n_total_items = len(freq)
    n_kept_items = len(kept)
    print(f"[Filter] total unique items      : {n_total_items:>12,}", flush=True)
    print(f"[Filter] items with freq >= {DEFAULT_MIN_FREQ:<2}    : "
          f"{n_kept_items:>12,}", flush=True)
    print(f"[Filter] singletons removed      : "
          f"{n_total_items - n_kept_items:>12,}", flush=True)
    del freq

    stats = pass2_sample_and_write(args.input, kept, args, n_lines)

    print(flush=True)
    print("=" * 72, flush=True)
    print("RESULT", flush=True)
    print("=" * 72, flush=True)
    print(f"  rows written (queries)      : {stats['rows_written']:>12,}", flush=True)
    print(f"  unique items in TSV         : {stats['unique_items_in_tsv']:>12,}", flush=True)
    print(f"  sessions surviving filter   : {stats['n_survive_total']:>12,}",
          flush=True)
    print(f"  sessions dropped (short)    : {stats['n_survive_short']:>12,}",
          flush=True)
    print(f"  sessions malformed          : {stats['n_malformed']:>12,}",
          flush=True)
    print(f"  unique items in universe    : {n_kept_items:>12,}",
          flush=True)
    print(flush=True)
    print(f"Output TSV: {args.output}", flush=True)


if __name__ == "__main__":
    main()
