import csv, gzip, sys
from pathlib import Path

WORKLOADS = [("alibaba", "Alibaba"), ("amazon_m2", "Amazon M2"), ("avazu", "Avazu"), ("criteo", "Criteo"), ("criteotb", "Criteo TB")]
SYSTEMS = {
    "maxembed": ("MaxEmbed", "#9aa0a6", "//"),
    "all-cxl-io": ("COMET, CXL.io only", "#7fb3d5", "xx"),
    "no-path-switching": ("COMET w/o path switching", "#a569bd", "\\\\"),
    "comet": ("COMET", "#c0392b", ""),
}
PAGES = [("traffic_l0_pages", "Host DRAM"), ("traffic_cxl_mem_hit_pages", "CXL.mem hit"),
         ("traffic_cxl_mem_refill_miss_pages", "CXL.mem refill"), ("traffic_cxl_io_pages", "CXL.io")]


def load(path):
    with (gzip.open(path, "rt", newline="") if str(path).endswith(".gz") else open(path, newline="")) as f:
        reader = csv.reader(f); header = next(reader); cols = list(zip(*reader))
    by = dict(zip(header, cols)); total = [float(x) for x in by["total_ms"]]; n = len(total)
    return {"total": total, "pages": {c: sum(map(int, by[c])) / n for c, _ in PAGES if c in by}}


def stats(total):
    s = sorted(total); n = len(s); mean = sum(s) / n
    return {"requests": n, "mean_ms": mean, "p99_ms": s[(99 * n + 99) // 100 - 1], "requests_per_s": 1000 / mean}


def records(directory, systems):
    out = {}
    for w, _ in WORKLOADS:
        for s in systems:
            path = next((p for p in (Path(directory) / f"{w}-{s}.csv.gz", Path(directory) / f"{w}-{s}.csv") if p.exists()), None)
            if path: out.setdefault(w, {})[s] = load(path)
            else: print(f"  no record {w}-{s}: left out of the figure", file=sys.stderr)
    return out


def write_table(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0])); w.writeheader(); w.writerows(rows)
