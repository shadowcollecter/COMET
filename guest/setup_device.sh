#!/bin/bash

set -e

if [ $# -ne 1 ]; then
    echo "Usage: $0 <workload>"
    exit 1
fi
cd "$(dirname "$0")/.."
table=inputs/$1/table.bin

cxl create-region -d decoder0.0 -t ram -m mem0
daxctl offline-memory dax0.0 || true
daxctl reconfigure-device --mode=devdax --force dax0.0
udevadm settle
test -c /dev/dax0.0
echo 1024 > /proc/sys/vm/nr_hugepages
PCI_ALLOWED=0000:00:04.0 ../spdk/scripts/setup.sh

python3 guest/premap.py "${table}"
./build/fill_rows "${table}" fill
./build/fill_rows "${table}" check
sleep 5
