#!/usr/bin/env python3
import pandas as pd, re, sys, os

src, dst = sys.argv[1:]

os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)

print(f"Reading {src}")
df = pd.read_csv(src)
print(f"  {len(df):,} sessions loaded")

item_re = re.compile(r"'([^']+)'")
with open(dst, "w") as f:
    f.write("prev_items\tnext_item\n")
    for _, row in df.iterrows():
        items = item_re.findall(row['prev_items'])
        next_item = str(row['next_item']).strip()
        if not items or not next_item:
            continue
        f.write(" ".join(items) + "\t" + next_item + "\n")
