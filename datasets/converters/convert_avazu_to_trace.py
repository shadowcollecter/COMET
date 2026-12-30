#!/usr/bin/env python3
import argparse
import json
import logging
import numpy as np
import os
import pandas as pd
import time

logging.basicConfig(format='%(asctime)s %(message)s', level=logging.INFO)
log = logging.info

NUM_CATEGORICAL_COLUMNS = 21
SCRIPT_COLS = ['label', 'I1'] + [f'C{i}' for i in range(1, NUM_CATEGORICAL_COLUMNS + 1)]
CAT_COLS = SCRIPT_COLS[2:]
CAT_NAN_VALUE = '80000000'
BATCH_SIZE = 128
EMB_DIM = 64
KPP = 16


def encode_avazu(src_csv_path):
    log(f'Reading CSV from {src_csv_path}')
    t0 = time.time()

    src_cols_total = 1 + 1 + 1 + NUM_CATEGORICAL_COLUMNS
    usecols = list(range(1, src_cols_total))
    dtype_map = {c: 'string' for c in SCRIPT_COLS}

    df = pd.read_csv(src_csv_path,
                     header=0,
                     names=SCRIPT_COLS,
                     usecols=usecols,
                     dtype=dtype_map,
                     engine='c',
                     low_memory=True)
    log(f'CSV loaded: shape={df.shape} in {time.time()-t0:.1f}s')

    df = df[CAT_COLS]
    log('Dropped label + I1')

    for c in CAT_COLS:
        df[c] = df[c].fillna(CAT_NAN_VALUE)

    num_rows = len(df)
    ids_matrix = np.empty((num_rows, NUM_CATEGORICAL_COLUMNS), dtype=np.int64)
    vocab_sizes = []
    for j, c in enumerate(CAT_COLS):
        tt = time.time()
        codes, uniques = pd.factorize(df[c], sort=False)
        counts = np.bincount(codes.astype(np.int64, copy=False))
        order = np.argsort(-counts, kind='stable')
        new_rank = np.empty_like(order)
        new_rank[order] = np.arange(len(order))
        ids_matrix[:, j] = new_rank[codes].astype(np.int64)
        vocab_sizes.append(len(uniques))
        log(f'  col {c}: unique={len(uniques):>10,}  in {time.time()-tt:.1f}s')
        df[c] = pd.NA

    del df
    log(f'Encoding done. vocab total = {sum(vocab_sizes):,}, rows = {num_rows:,}')
    return ids_matrix, vocab_sizes


def write_trace(ids_matrix, out_csv_path):
    log(f'Writing trace to {out_csv_path}')
    t0 = time.time()
    num_rows = ids_matrix.shape[0]
    num_batches = (num_rows + BATCH_SIZE - 1) // BATCH_SIZE
    n_tables = NUM_CATEGORICAL_COLUMNS
    total_accesses = 0

    os.makedirs(os.path.dirname(out_csv_path) or '.', exist_ok=True)
    with open(out_csv_path, 'w') as f:
        f.write('batch_id,table_id,phase,num_indices,indices\n')
        for b in range(num_batches):
            start = b * BATCH_SIZE
            end = min(start + BATCH_SIZE, num_rows)
            block = ids_matrix[start:end]
            actual_b = block.shape[0]
            total_accesses += actual_b * n_tables
            for tid in range(n_tables):
                col = block[:, tid]
                indices_str = ';'.join(str(int(x)) for x in col)
                f.write(f'{b},{tid},forward,{actual_b},{indices_str}\n')
            if b % 10000 == 0:
                elapsed = time.time() - t0
                log(f'  batch {b:,}/{num_batches:,}  elapsed={elapsed:.0f}s')

    log(f'Wrote {out_csv_path}  in {time.time()-t0:.0f}s  total_accesses={total_accesses:,}')
    return num_batches, total_accesses


def write_metadata(out_meta_path, vocab_sizes, num_batches, total_accesses):
    log(f'Writing metadata to {out_meta_path}')
    meta = {
        'model': 'DLRM',
        'dataset': 'avazu',
        'num_tables': NUM_CATEGORICAL_COLUMNS,
        'tables': [
            {'id': i, 'num_rows': vocab_sizes[i], 'embedding_dim': EMB_DIM}
            for i in range(NUM_CATEGORICAL_COLUMNS)
        ],
        'num_batches': int(num_batches),
        'batch_size': BATCH_SIZE,
        'mode': 'inference',
        'keys_per_page': KPP,
        'total_accesses': int(total_accesses),
        'total_features': int(sum(vocab_sizes)),
        'source': f'Avazu raw train.csv, {sum(vocab_sizes):,} unique cat features across 21 columns',
    }
    with open(out_meta_path, 'w') as f:
        json.dump(meta, f, indent=2)
    log(f'Wrote {out_meta_path}')
    return meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src-csv', required=True)
    ap.add_argument('--out-trace-dir', required=True)
    args = ap.parse_args()

    os.makedirs(args.out_trace_dir, exist_ok=True)

    out_trace = os.path.join(args.out_trace_dir, 'inference_trace.csv')
    out_meta = os.path.join(args.out_trace_dir, 'inference_metadata.json')
    ids_matrix, vocab_sizes = encode_avazu(args.src_csv)
    num_batches, total_accesses = write_trace(ids_matrix, out_trace)
    write_metadata(out_meta, vocab_sizes, num_batches, total_accesses)


if __name__ == '__main__':
    main()
