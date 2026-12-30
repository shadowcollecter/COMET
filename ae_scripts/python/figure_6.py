#!/usr/bin/env python3
import sys
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from common import PAGES, SYSTEMS, WORKLOADS, records, stats, write_table

ORDER = ["all-cxl-io", "no-path-switching", "comet"]
SHADES = ["#f2d7d5", "#58d68d", "#f4d03f", "#5d6d7e"]


def main():
    log = Path(sys.argv[1]); data = {w: r for w, r in records(log / "exp2", ORDER).items() if "comet" in r}
    if not data: sys.exit(f"no COMET records in {log / 'exp2'}")
    names = [(w, label) for w, label in WORKLOADS if w in data]; table = []
    for w, runs in data.items():
        base = stats(runs["comet"]["total"])
        for s, r in runs.items():
            st = stats(r["total"])
            table.append({"workload": w, "system": s, "requests": st["requests"], "mean_ms": f"{st['mean_ms']:.4f}", "p99_ms": f"{st['p99_ms']:.4f}",
                          "mean_vs_comet": f"{st['mean_ms'] / base['mean_ms']:.4f}", "p99_vs_comet": f"{st['p99_ms'] / base['p99_ms']:.4f}",
                          **{label: f"{r['pages'].get(c, 0):.3f}" for c, label in PAGES}})
    value = {(t["workload"], t["system"]): t for t in table}; order = [s for s in ORDER if any(t["system"] == s for t in table)]
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.4)); width = 0.8 / len(order)
    for ax, key, label, tag in ((axes[0], "mean_vs_comet", "Mean latency relative to COMET", "(a)"), (axes[1], "p99_vs_comet", "P99 latency relative to COMET", "(b)")):
        for i, s in enumerate(order):
            xs = [g + i * width for g, (w, _) in enumerate(names) if (w, s) in value]
            ax.bar(xs, [float(value[w, s][key]) for w, _ in names if (w, s) in value], width, label=SYSTEMS[s][0], color=SYSTEMS[s][1], hatch=SYSTEMS[s][2], edgecolor="black", linewidth=0.5)
        ax.axhline(1.0, color="black", linewidth=0.8, linestyle="--"); ax.set_ylabel(label); ax.set_xlabel(tag, fontsize=9)
        ax.set_xticks([g + 0.4 - width / 2 for g in range(len(names))]); ax.set_xticklabels([l for _, l in names], fontsize=8)
    axes[0].legend(fontsize=7, frameon=False, ncol=len(order), loc="lower center", bbox_to_anchor=(0.5, 1.0))
    ax = axes[2]
    for i, s in enumerate(order):
        for g, (w, _) in enumerate(names):
            if (w, s) not in value: continue
            share = [float(value[w, s][label]) for _, label in PAGES]; total = sum(share) or 1; bottom = 0
            for k, v in enumerate(share):
                ax.bar(g + i * width, v / total, width, bottom=bottom, color=SHADES[k], edgecolor="black", linewidth=0.4, label=PAGES[k][1] if (i, g) == (len(order) - 1, 0) else None); bottom += v / total
    ax.set_ylabel("Share of pages per request"); ax.set_xlabel("(c) bars of a workload, left to right:\n" + "; ".join(SYSTEMS[s][0] for s in order), fontsize=8)
    ax.set_xticks([g + 0.4 - width / 2 for g in range(len(names))]); ax.set_xticklabels([l for _, l in names], fontsize=8); ax.legend(fontsize=7, frameon=False, ncol=4, loc="lower center", bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(); out = log / "figures"; out.mkdir(exist_ok=True)
    fig.savefig(out / "figure_6.pdf"); write_table(out / "figure_6.csv", table); print(f"wrote {out / 'figure_6.pdf'} and figure_6.csv")


if __name__ == "__main__":
    main()
