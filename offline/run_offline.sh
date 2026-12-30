#!/bin/bash

set -e

project_path=$(cd "$(dirname "$0")/.." && pwd)

if [ $# -ne 2 ]; then
    echo "Usage: $0 <input_dir> <output_dir>"
    exit 1
fi
in=$(cd "$1" && pwd)
mkdir -p "$2"
cd "$2"

python3 "${project_path}/offline/training_trace_to_binary_hg.py" --trace "${in}/build_trace.csv" --metadata "${in}/metadata.json" --output hypergraph.bin

"${project_path}/../MaxEmbed/build/partition/partition_step" 16 hypergraph.bin mapping.bin 1 > partition.log 2>&1

python3 "${project_path}/offline/build_bundle.py" \
    --construction-trace "${in}/build_trace.csv" --construction-manifest "${in}/build_manifest.json" \
    --eval-trace "${in}/eval_trace.csv" --eval-manifest "${in}/eval_manifest.json" \
    --metadata "${in}/metadata.json" --budget "${in}/budget.json" --mapping mapping.bin --global-hypergraph hypergraph.bin \
    --output-dir layout \
    --explicit-remap-output layout/remap.json

python3 "${project_path}/guest/make_table.py" layout/remap.json "${in}/metadata.json" layout/runtime_layout.json table.bin

cp "${in}/metadata.json" "${in}/budget.json" "${in}/eval_manifest.json" .
echo "done: $(pwd)"
