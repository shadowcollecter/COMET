#!/usr/bin/env python3
import sys
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from common import SYSTEMS, WORKLOADS, records, stats, write_table

ORDER = ["maxembed", "comet"]


def main():
    log = Path(sys.argv[1]); data = records(log / "exp1", ORDER)
    if not data: sys.exit(f"no records in {log / 'exp1'}")
    table = [{"workload": w, "system": s, **{k: (v if k == "requests" else f"{v:.4f}") for k, v in stats(r["total"]).items()}}
             for w, sys_ in data.items() for s, r in sys_.items()]
    value = {(t["workload"], t["system"]): t for t in table}
    names = [(w, label) for w, label in WORKLOADS if w in data]
    fig = plt.figure(figsize=(13, 5.6)); grid = fig.add_gridspec(2, 15); width = 0.8 / len(ORDER)
    for k, (key, label) in enumerate((("mean_ms", "Mean latency (ms)"), ("p99_ms", "P99 latency (ms)"), ("requests_per_s", "Throughput (requests/s)"))):
        ax = fig.add_subplot(grid[0, 5 * k:5 * k + 5])
        for i, s in enumerate(ORDER):
            xs = [g + i * width for g, (w, _) in enumerate(names) if (w, s) in value]
            ys = [float(value[w, s][key]) for w, _ in names if (w, s) in value]
            ax.bar(xs, ys, width, label=SYSTEMS[s][0], color=SYSTEMS[s][1], hatch=SYSTEMS[s][2], edgecolor="black", linewidth=0.5)
        ax.set_yscale("log"); ax.set_ylabel(label); ax.set_xticks([g + 0.4 - width / 2 for g in range(len(names))]); ax.set_xticklabels([l for _, l in names], fontsize=8)
        ax.set_title(f"({'abc'[k]})", fontsize=9, loc="left")
        if k == 0: ax.legend(fontsize=7, frameon=False)
    for k, (w, label) in enumerate(names):
        ax = fig.add_subplot(grid[1, 3 * k:3 * k + 3])
        for s in ORDER:
            if s not in data[w]: continue
            total = sorted(data[w][s]["total"]); step = max(1, len(total) // 2000); xs = total[::step]
            ax.plot(xs, [i * step / len(total) for i in range(len(xs))], label=SYSTEMS[s][0], color=SYSTEMS[s][1], linewidth=1.4)
        ax.set_xlim(0, sorted(max(data[w].values(), key=lambda r: sum(r["total"]))["total"])[int(len(total) * 0.995)])
        ax.set_xlabel("Request latency (ms)", fontsize=8); ax.set_title(f"({'defgh'[k]}) {label}", fontsize=9, loc="left"); ax.tick_params(labelsize=7)
        if k == 0: ax.set_ylabel("Fraction of requests")
    fig.tight_layout(); out = log / "figures"; out.mkdir(exist_ok=True)
    fig.savefig(out / "figure_4.pdf"); write_table(out / "figure_4.csv", table); print(f"wrote {out / 'figure_4.pdf'} and figure_4.csv")


if __name__ == "__main__":
    main()
