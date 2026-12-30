#!/usr/bin/env python3
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import tempfile
from array import array
from pathlib import Path

GLOBAL_ID_SCOPE = "global_physical"
GLOBAL_ID_FORMULA = "global_page_id * id_slots_per_page + slot"
ROLE_NAMES = ("host_l0", "cxl_mem", "cxl_io_cofetch", "cxl_io_cold")


TRACE_FIELDS = ("batch_id", "table_id", "phase", "num_indices", "indices")


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json_text(value):
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def build_role_permutation(total_pages, pages_by_role):
    if total_pages <= 0:
        raise ValueError("total_pages must be positive")
    unknown = set(pages_by_role) - set(ROLE_NAMES)
    if unknown:
        raise ValueError(f"unknown roles: {sorted(unknown)}")

    ordered = []
    seen = set()
    role_counts = {}
    for role in ROLE_NAMES:
        pages = tuple(pages_by_role.get(role, ()))
        for page_id in pages:
            if type(page_id) is not int or page_id < 0 or page_id >= total_pages:
                raise ValueError(f"invalid page {page_id!r} in role {role}")
            if page_id in seen:
                raise ValueError(f"page {page_id} is assigned more than once")
            seen.add(page_id)
            ordered.append(page_id)
        role_counts[role] = len(pages)

    ordered.extend(page_id for page_id in range(total_pages) if page_id not in seen)
    if len(ordered) != total_pages:
        raise ValueError("role permutation does not cover the page image")

    old_to_new = array("I", [0]) * total_pages
    for new_page, old_page in enumerate(ordered):
        old_to_new[old_page] = new_page

    host_end = role_counts["host_l0"]
    mem_end = host_end + role_counts["cxl_mem"]
    io_end = mem_end + role_counts["cxl_io_cofetch"]
    boundaries = {
        "host_end": host_end,
        "mem_end": mem_end,
        "io_cofetch_end": io_end,
        "secondary_end": io_end,
        "total_pages": total_pages,
    }
    return old_to_new, boundaries


def build_compact_runtime_descriptor(
    metadata_tables,
    kpp,
    boundaries,
    source_layout_sha256,
    contract_seed,
):
    if kpp <= 0:
        raise ValueError("kpp must be positive")
    tables = []
    total_pages = 0
    for expected_id, table in enumerate(sorted(metadata_tables, key=lambda item: item["id"])):
        table_id = int(table["id"])
        rows = int(table["rows"])
        stride = int(table["row_stride_bytes"])
        if table_id != expected_id:
            raise ValueError("table IDs must be ordered and contiguous from zero")
        if rows < 0 or stride <= 0 or kpp * stride > 4096:
            raise ValueError(f"invalid geometry for table {table_id}")
        page_count = math.ceil(rows / kpp) if rows else 0
        total_pages += page_count
        tables.append(
            {
                "id": table_id,
                "rows": rows,
                "row_stride_bytes": stride,
                "page_count": page_count,
            }
        )
    if boundaries.get("total_pages") != total_pages:
        raise ValueError("role boundaries do not match table page geometry")
    host_end = int(boundaries["host_end"])
    mem_end = int(boundaries["mem_end"])
    io_end = int(boundaries["io_cofetch_end"])
    if not 0 <= host_end <= mem_end <= io_end <= total_pages:
        raise ValueError("role boundaries are not monotonic")
    if boundaries.get("secondary_end") != io_end:
        raise ValueError("secondary_end must match io_cofetch_end")

    contract_payload = {
        "contract_seed": str(contract_seed),
        "kpp": kpp,
        "boundaries": boundaries,
        "tables": tables,
    }
    contract_digest = hashlib.sha256(
        json.dumps(contract_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    role_ranges = [
        {"role": "host_l0", "start_page": 0, "end_page": host_end},
        {"role": "cxl_mem", "start_page": host_end, "end_page": mem_end},
        {"role": "cxl_io_cofetch", "start_page": mem_end, "end_page": io_end},
        {"role": "cxl_io_cold", "start_page": io_end, "end_page": total_pages},
    ]
    return {
        "schema_version": 1,
        "artifact": "compiled_id_runtime_descriptor",
        "layout": "compiled_id_runtime",
        "layout_version": f"cid-v1-{contract_digest}",
        "contract_sha256": contract_digest,
        "source_layout_sha256": source_layout_sha256,
        "page_size_bytes": 4096,
        "id_slots_per_page": kpp,
        "kpp": kpp,
        "total_pages": total_pages,
        "compiled_id_upper_bound_exclusive": total_pages * kpp,
        "id_compilation": {
            "mode": "compiled_id",
            "new_id_formula": GLOBAL_ID_FORMULA,
            "new_id_scope": GLOBAL_ID_SCOPE,
            "no_replica": True,
        },
        "tier_boundaries": dict(boundaries),
        "role_ranges": role_ranges,
        "tables": tables,
    }


def materialize_compiled_trace(
    source_path,
    output_path,
    manifest_path,
    runtime_layout_path,
    layout_spec_path,
    metadata_path,
    kpp,
    old_to_new_page,
    page_slot_lookup,
    variant,
):
    source_path = Path(source_path)
    output_path = Path(output_path)
    manifest_path = Path(manifest_path)
    runtime_layout_path = Path(runtime_layout_path)
    layout_spec_path = Path(layout_spec_path)
    metadata_path = Path(metadata_path)
    runtime = json.loads(runtime_layout_path.read_text(encoding="utf-8"))
    total_pages = int(runtime["total_pages"])
    if len(old_to_new_page) != total_pages:
        raise ValueError("page permutation length does not match total_pages")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline="",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as destination:
            output_tmp = Path(destination.name)
            writer = csv.writer(destination, lineterminator="\n")
            writer.writerow(TRACE_FIELDS)
            row_count = 0
            batch_count = 0
            previous_batch_id = None
            access_count = 0
            compiled_min = None
            compiled_max = None
            table_ids = set()
            with source_path.open(newline="", encoding="utf-8") as source:
                reader = csv.reader(source, strict=True)
                try:
                    header = next(reader)
                except StopIteration as exc:
                    raise ValueError("source trace is empty") from exc
                if tuple(header) != TRACE_FIELDS:
                    raise ValueError("source trace has an unsupported CSV schema")
                for row_number, row in enumerate(reader, start=2):
                    if len(row) != len(TRACE_FIELDS):
                        raise ValueError(f"row {row_number} has an invalid field count")
                    batch_id, table_text, phase, count_text, indices_text = row
                    numeric_batch_id = int(batch_id)
                    if previous_batch_id is None or numeric_batch_id != previous_batch_id:
                        if previous_batch_id is not None and numeric_batch_id < previous_batch_id:
                            raise ValueError(f"row {row_number} batch order decreased")
                        batch_count += 1
                        previous_batch_id = numeric_batch_id
                    table_id = int(table_text)
                    source_ids = [int(token) for token in indices_text.split(";") if token]
                    if int(count_text) != len(source_ids):
                        raise ValueError(f"row {row_number} num_indices mismatch")
                    compiled_ids = []
                    for feature_id in source_ids:
                        old_page, slot = page_slot_lookup(table_id, feature_id)
                        if old_page < 0 or old_page >= total_pages:
                            raise ValueError(f"row {row_number} resolves outside page image")
                        if slot < 0 or slot >= kpp:
                            raise ValueError(f"row {row_number} resolves to invalid slot")
                        compiled_id = int(old_to_new_page[old_page]) * kpp + slot
                        compiled_ids.append(compiled_id)
                    if compiled_ids:
                        row_min = min(compiled_ids)
                        row_max = max(compiled_ids)
                        compiled_min = row_min if compiled_min is None else min(compiled_min, row_min)
                        compiled_max = row_max if compiled_max is None else max(compiled_max, row_max)
                    writer.writerow(
                        [
                            batch_id,
                            table_text,
                            phase,
                            count_text,
                            ";".join(str(value) for value in compiled_ids),
                        ]
                    )
                    row_count += 1
                    access_count += len(compiled_ids)
                    table_ids.add(table_id)
        os.replace(output_tmp, output_path)
        output_tmp = None
    finally:
        if output_tmp is not None:
            output_tmp.unlink(missing_ok=True)

    manifest = {
        "schema_version": 1,
        "artifact": "compiled_id_eval_trace",
        "variant": variant,
        "layout_version": runtime["layout_version"],
        "contract_sha256": runtime["contract_sha256"],
        "layout_spec_sha256": sha256_file(layout_spec_path),
        "runtime_layout_file_sha256": sha256_file(runtime_layout_path),
        "source_metadata_sha256": sha256_file(metadata_path),
        "source_trace_sha256": sha256_file(source_path),
        "compiled_trace_sha256": sha256_file(output_path),
        "row_count": row_count,
        "batch_count": batch_count,
        "access_count": access_count,
        "compiled_id_min": compiled_min,
        "compiled_id_max": compiled_max,
        "table_ids": sorted(table_ids),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(canonical_json_text(manifest), encoding="utf-8")
    return manifest
