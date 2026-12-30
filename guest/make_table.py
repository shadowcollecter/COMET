#!/usr/bin/env python3
import json, sys
from array import array

if len(sys.argv) != 5: sys.exit("usage: make_table.py REMAP.json METADATA.json RUNTIME_LAYOUT.json TABLE.bin")
remap, metadata, layout = (json.load(open(p)) for p in sys.argv[1:4])
slots = layout["total_pages"] * 16
table = array("I", [0xFFFFFFFF]) * slots
compiled = {t["id"]: t["remap"] for t in remap["tables"]}
offset = rows = 0
for t in metadata["tables"]:
    for row, slot in enumerate(compiled.get(t["id"], ())):
        if 0 <= slot < slots: table[slot] = offset + row; rows += 1
    offset += t["num_rows"]
with open(sys.argv[4], "wb") as f: table.tofile(f)
print(f"table: {layout['total_pages']} pages, {rows} rows")
