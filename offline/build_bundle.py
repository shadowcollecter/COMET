#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import mmap
import struct
from pathlib import Path

from cxl_role_assignment import AccessPathCosts, assign_observed_page_roles, score_page_behaviors_fast
from global_canonical_placement import build_global_canonical_placement
from compile_ids import (
    build_compact_runtime_descriptor,
    build_role_permutation,
    canonical_json_text,
    materialize_compiled_trace,
    sha256_file,
)

VARIANT = "comet"


def load_metadata_tables(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        {
            "id": table["id"],
            "rows": table["num_rows"],
            "row_stride_bytes": table["embedding_dim"] * 4,
        }
        for table in data["tables"]
    ]


def _load_budget(path, kpp, total_pages):
    budget = json.loads(Path(path).read_text(encoding="utf-8"))
    if int(budget.get("kpp", -1)) != kpp:
        raise ValueError("budget KPP does not match metadata")
    if int(budget.get("total_pages", -1)) != total_pages:
        raise ValueError("budget total_pages does not match padded image")
    compiled = budget.get("methods", {}).get("compiled", {})
    host_pages = int(compiled.get("host_l0_pages", -1))
    device_pages = int(compiled.get("actual_device_cache_pages", -1))
    if host_pages < 0 or device_pages < 0:
        raise ValueError("budget is missing compiled fast-memory page counts")
    return host_pages, device_pages


def _assert_vertices_unobserved(hypergraph_path, vertices):
    vertices = tuple(int(vertex) for vertex in vertices)
    if not vertices:
        return
    with Path(hypergraph_path).open("rb") as handle:
        graph = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            if len(graph) < 24:
                raise ValueError("construction hypergraph is truncated")
            edge_count, vertex_count = struct.unpack_from("<QQ", graph, 0)
            pins_offset = 16 + (edge_count + 1) * 8
            if pins_offset > len(graph):
                raise ValueError("construction hypergraph offsets are truncated")
            pin_count = struct.unpack_from("<Q", graph, 16 + edge_count * 8)[0]
            if pins_offset + pin_count * 4 != len(graph):
                raise ValueError("construction hypergraph pin array is malformed")
            for vertex in vertices:
                if vertex < 0 or vertex >= vertex_count:
                    raise ValueError(
                        f"compacted vertex {vertex} outside hypergraph vertex range"
                    )
                pattern = struct.pack("<I", vertex)
                position = graph.find(pattern, pins_offset)
                while position >= 0:
                    if (position - pins_offset) % 4 == 0:
                        raise ValueError(
                            f"cannot compact observed construction vertex {vertex}"
                        )
                    position = graph.find(pattern, position + 1)
        finally:
            graph.close()


def _page_order_sha256(page_ids):
    digest = hashlib.sha256()
    for page_id in page_ids:
        digest.update(int(page_id).to_bytes(4, "little"))
    return digest.hexdigest()


def _complete_role_page_order_sha256(total_pages, pages_by_role):
    assigned = {
        int(page_id)
        for page_ids in pages_by_role.values()
        for page_id in page_ids
    }
    result = {
        role: _page_order_sha256(pages_by_role.get(role, ()))
        for role in ("host_l0", "cxl_mem", "cxl_io_cofetch")
    }
    cold_digest = hashlib.sha256()
    for page_id in pages_by_role.get("cxl_io_cold", ()):
        cold_digest.update(int(page_id).to_bytes(4, "little"))
    for page_id in range(total_pages):
        if page_id not in assigned:
            cold_digest.update(page_id.to_bytes(4, "little"))
    result["cxl_io_cold"] = cold_digest.hexdigest()
    return result


def build_bundle(
    construction_trace,
    construction_manifest_path,
    eval_trace,
    eval_manifest_path,
    metadata_path,
    budget_path,
    mapping_path,
    output_dir,
    global_hypergraph_path,
    explicit_remap_output,
):
    construction_manifest = json.loads(construction_manifest_path.read_text())
    source_sha = construction_manifest["source_trace_sha256"]
    construction_manifest_sha = sha256_file(construction_manifest_path)
    eval_manifest_sha = sha256_file(eval_manifest_path)
    metadata_tables = load_metadata_tables(metadata_path)
    kpp = 16
    padded_total_pages = sum(math.ceil(table["rows"] / kpp) for table in metadata_tables)
    host_pages, device_pages = _load_budget(
        budget_path, kpp, padded_total_pages
    )
    variant = VARIANT
    regenerated = global_hypergraph_path
    regenerated_hypergraph_sha = sha256_file(regenerated)
    placement = build_global_canonical_placement(mapping_path, metadata_tables, kpp)
    _assert_vertices_unobserved(regenerated, placement.compacted_vertices)

    role_trace = construction_trace
    behaviors = score_page_behaviors_fast(
        trace_path=role_trace,
        page_by_vertex=placement._page_by_vertex,
        table_offsets=placement._table_offsets,
        total_pages=padded_total_pages,
    )
    access_path_costs = AccessPathCosts(hit_ns=1015, refill_ns=90584, io_page_read_ns=92385)
    assignment = assign_observed_page_roles(
        page_behaviors=behaviors.values(),
        host_pages=host_pages,
        device_pages=device_pages,
        cofetch_pages=padded_total_pages,
        access_path_costs=access_path_costs,
    )
    old_to_new, boundaries = build_role_permutation(
        total_pages=padded_total_pages,
        pages_by_role=assignment.pages_by_role,
    )
    role_page_counts = {
        "host_l0": boundaries["host_end"],
        "cxl_mem": boundaries["mem_end"] - boundaries["host_end"],
        "cxl_io_cofetch": boundaries["io_cofetch_end"] - boundaries["mem_end"],
        "cxl_io_cold": padded_total_pages - boundaries["io_cofetch_end"],
    }
    construction_trace_sha256 = sha256_file(construction_trace)
    hashes = {
        "source_trace_sha256": source_sha,
        "construction_trace_sha256": construction_trace_sha256,
        "eval_trace_sha256": sha256_file(eval_trace),
        "role_trace_sha256": construction_trace_sha256,
        "construction_window_manifest_sha256": construction_manifest_sha,
        "eval_manifest_sha256": eval_manifest_sha,
        "metadata_sha256": sha256_file(metadata_path),
        "budget_sha256": sha256_file(budget_path),
        "mapping_sha256": sha256_file(mapping_path),
        "global_hypergraph_sha256": regenerated_hypergraph_sha,
    }
    layout_spec = {
        "schema_version": 1,
        "artifact": "compiled_id_layout",
        "variant": variant,
        "no_replica": True,
        "partition_source": "maxembed_partition_step",
        "page_scope": "global_uniform_stride",
        "kpp": kpp,
        "raw_global_pages": placement.raw_global_pages,
        "padded_total_pages": padded_total_pages,
        "mixed_table_page_count": placement.mixed_table_page_count,
        "compacted_unobserved_vertex_count": len(placement.compacted_vertices),
        "recent_reuse_window": 256,
        "role_policy": "cost_aware",
        "role_trace_window": "construction",
        "role_boundaries": boundaries,
        "role_page_counts": role_page_counts,
        "role_page_order_sha256": _complete_role_page_order_sha256(
            padded_total_pages, assignment.pages_by_role
        ),
        "hashes": hashes,
        "mapping_profile": {
            "window": "construction",
            "global_hypergraph_supplied": True,
            "global_hypergraph_sha256": regenerated_hypergraph_sha,
            "mapping_sha256": hashes["mapping_sha256"],
        },
    }
    layout_spec["access_path_costs_ns"] = {
        "cxl_mem_hit": access_path_costs.hit_ns,
        "cxl_mem_refill": access_path_costs.refill_ns,
        "cxl_io_page_read": access_path_costs.io_page_read_ns,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    spec_path = output_dir / "layout_spec.json"
    spec_path.write_text(canonical_json_text(layout_spec), encoding="utf-8")
    source_layout_sha256 = sha256_file(spec_path)
    runtime = build_compact_runtime_descriptor(
        metadata_tables=metadata_tables,
        kpp=kpp,
        boundaries=boundaries,
        source_layout_sha256=source_layout_sha256,
        contract_seed=source_layout_sha256,
    )
    runtime_path = output_dir / "runtime_layout.json"
    explicit_runtime = dict(runtime)
    runtime["host_pages"] = host_pages
    runtime["device_pages"] = device_pages
    runtime_path.write_text(canonical_json_text(runtime), encoding="utf-8")
    explicit_runtime["artifact"] = "compiled_id_explicit_remap_descriptor"
    explicit_runtime["layout"] = "compiled_id"
    explicit_tables = []
    for table in metadata_tables:
        table_id = int(table["id"])
        rows = int(table["rows"])
        remap = []
        for feature_id in range(rows):
            page_id, slot = placement.page_slot(table_id, feature_id)
            remap.append(int(old_to_new[page_id]) * kpp + slot)
        explicit_tables.append(
            {
                "id": table_id,
                "page_count": math.ceil(rows / kpp),
                "remap": remap,
                "row_stride_bytes": int(table["row_stride_bytes"]),
                "rows": rows,
            }
        )
    explicit_runtime["tables"] = explicit_tables
    explicit_remap_output = Path(explicit_remap_output)
    explicit_remap_output.parent.mkdir(parents=True, exist_ok=True)
    explicit_remap_output.write_text(
        canonical_json_text(explicit_runtime), encoding="utf-8"
    )
    trace_path = output_dir / "compiled.csv"
    manifest_path = output_dir / "compiled.csv.manifest.json"
    manifest = materialize_compiled_trace(
        source_path=eval_trace,
        output_path=trace_path,
        manifest_path=manifest_path,
        runtime_layout_path=runtime_path,
        layout_spec_path=spec_path,
        metadata_path=metadata_path,
        kpp=kpp,
        old_to_new_page=old_to_new,
        page_slot_lookup=placement.page_slot,
        variant=variant,
    )
    result = {
        "variant": variant,
        "total_pages": padded_total_pages,
        "raw_global_pages": placement.raw_global_pages,
        "compacted_unobserved_vertex_count": len(placement.compacted_vertices),
        "role_page_counts": role_page_counts,
        "row_count": manifest["row_count"],
        "access_count": manifest["access_count"],
        "hashes": hashes,
        "layout_spec_sha256": manifest["layout_spec_sha256"],
        "runtime_layout_sha256": manifest["runtime_layout_file_sha256"],
        "compiled_trace_sha256": manifest["compiled_trace_sha256"],
    }
    (output_dir / "build_summary.json").write_text(
        canonical_json_text(result), encoding="utf-8"
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--construction-trace", required=True, type=Path)
    parser.add_argument("--construction-manifest", required=True, type=Path)
    parser.add_argument("--eval-trace", required=True, type=Path)
    parser.add_argument("--eval-manifest", required=True, type=Path)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--budget", required=True, type=Path)
    parser.add_argument("--mapping", required=True, type=Path)
    parser.add_argument("--global-hypergraph", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--explicit-remap-output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = build_bundle(
            construction_trace=args.construction_trace,
            construction_manifest_path=args.construction_manifest,
            eval_trace=args.eval_trace,
            eval_manifest_path=args.eval_manifest,
            metadata_path=args.metadata,
            budget_path=args.budget,
            mapping_path=args.mapping,
            output_dir=args.output_dir,
            global_hypergraph_path=args.global_hypergraph,
            explicit_remap_output=args.explicit_remap_output,
        )
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError, csv.Error) as exc:
        raise SystemExit(f"error: {exc}")
    print(
        "built layout: "
        f"pages={result['total_pages']} accesses={result['access_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
