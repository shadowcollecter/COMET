#!/usr/bin/env python3
import hashlib, json, sys
from pathlib import Path

KPP, ROW, PAGE, MIB = 16, 256, 4096, 1 << 20
HEADER = b"batch_id,table_id,phase,num_indices,indices"


class Segment:
    def __init__(self, path, first):
        self.f = open(path, "wb"); self.h = hashlib.sha256(); self.first = first
        self.requests = self.lines = self.lookups = 0

    def put(self, data):
        self.f.write(data); self.h.update(data)

    def manifest(self, source_sha):
        self.f.close()
        return {"artifact": "trace_segment", "schema_version": 1, "batch_count": self.requests,
                "row_count": self.lines, "lookup_occurrences": self.lookups, "source_start_batch": self.first,
                "source_end_batch": self.first + self.requests - 1, "output_start_batch": 0,
                "output_end_batch": self.requests - 1, "source_trace_sha256": source_sha,
                "trace_sha256": self.h.hexdigest()}


def main():
    if len(sys.argv) != 4: sys.exit("usage: split_trace.py TRACE.csv METADATA.json OUT_DIR")
    trace, out = sys.argv[1], Path(sys.argv[3]); meta_text = Path(sys.argv[2]).read_text(); meta = json.loads(meta_text)
    out.mkdir(parents=True, exist_ok=True)
    total = int(meta["num_batches"])
    n_build = total * 4 // 5
    build, evaluation = Segment(out / "build_trace.csv", 0), Segment(out / "eval_trace.csv", n_build)
    source = hashlib.sha256(); seen, last = -1, None
    with open(trace, "rb") as f:
        head = f.readline(); assert head.rstrip(b"\r\n") == HEADER, "unexpected header"; source.update(head)
        build.put(HEADER + b"\n"); evaluation.put(HEADER + b"\n")
        for line in f:
            source.update(line); line = line.rstrip(b"\r\n") + b"\n"; cut = line.index(b","); b = line[:cut]
            if b != last: seen += 1; last = b
            seg = build if seen < n_build else evaluation
            if seg.lines == 0 or b != seg.last: seg.requests += 1; seg.last = b
            seg.lines += 1; seg.lookups += int(line.split(b",", 4)[3])
            seg.put(line if seg is build and int(b) == seen else str(seen - seg.first).encode() + line[cut:])
    if seen + 1 != total: sys.exit(f"the trace has {seen + 1} requests, metadata.json says {total}")
    digest = source.hexdigest()
    for name, seg in (("build", build), ("eval", evaluation)):
        (out / f"{name}_manifest.json").write_text(json.dumps(seg.manifest(digest), indent=2, sort_keys=True) + "\n")

    rows = [int(t["num_rows"]) for t in meta["tables"]]; pages = sum(-(-r // KPP) for r in rows)
    budget = sum(rows) * ROW // 10 // PAGE // 4 * 4
    device_mib = int(pages * PAGE * 0.047 / MIB + 0.5)
    device = device_mib * MIB // PAGE; host = budget - device
    if host < 0: sys.exit("the on-device DRAM is larger than the budget")
    (out / "budget.json").write_text(json.dumps({
        "kpp": KPP, "total_pages": pages, "page_size_bytes": PAGE, "row_bytes": ROW,
        "budget_ratio": {"numerator": 1, "denominator": 10},
        "methods": {"compiled": {"host_l0_pages": host, "actual_device_cache_pages": device,
                                 "host_l0_bytes": host * PAGE, "actual_device_cache_bytes": device * PAGE,
                                 "aggregate_fast_memory_bytes": budget * PAGE}}}, indent=2, sort_keys=True) + "\n")
    (out / "metadata.json").write_text(meta_text)
    print(f"requests: build {build.requests}, eval {evaluation.requests}; pages {pages}, host DRAM {host}, on-device DRAM {device} ({device_mib} MiB)")


if __name__ == "__main__":
    main()
