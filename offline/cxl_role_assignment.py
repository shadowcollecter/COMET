#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import sys
import tempfile
from array import array
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PageBehavior:
    page_id: int
    page_events: int
    row_occurrences: int
    distinct_rows: int
    multirow_events: int
    cofetch_rows: int
    reuse_events: int
    recent_reuse_events: int
    singleton_recent_reuse_events: int
    mean_reuse_distance: float | None


@dataclass(frozen=True)
class AccessPathCosts:
    hit_ns: int
    refill_ns: int
    io_page_read_ns: int


@dataclass(frozen=True)
class RoleAssignment:
    pages_by_role: dict[str, tuple[int, ...]]


def _distance_key(page):
    if page.mean_reuse_distance is None:
        return float("inf")
    return page.mean_reuse_distance


def estimate_cxl_mem_gain_ns(page, costs):
    if not isinstance(costs, AccessPathCosts):
        raise ValueError("costs must be AccessPathCosts")
    for field, value in vars(costs).items():
        if type(value) is not int or value <= 0:
            raise ValueError(f"{field} must be a positive integer")
    if not 0 <= page.recent_reuse_events <= page.page_events:
        raise ValueError("recent_reuse_events must be within page_events")
    if page.distinct_rows < page.page_events:
        raise ValueError("distinct_rows must cover every page event")

    refill_events = page.page_events - page.recent_reuse_events
    hit_accesses = page.distinct_rows - refill_events
    return (
        page.page_events * costs.io_page_read_ns
        - refill_events * costs.refill_ns
        - hit_accesses * costs.hit_ns
    )


def assign_observed_page_roles(
    page_behaviors,
    host_pages,
    device_pages,
    cofetch_pages,
    access_path_costs,
):
    by_id = {}
    for page in page_behaviors:
        if page.page_id in by_id:
            raise ValueError(f"duplicate page behavior for page {page.page_id}")
        by_id[page.page_id] = page
    remaining = set(by_id)

    def select(capacity, eligible, key):
        if capacity == 0:
            return ()
        selected = sorted(
            (by_id[page_id] for page_id in remaining if eligible(by_id[page_id])),
            key=key,
        )[:capacity]
        selected_ids = tuple(page.page_id for page in selected)
        remaining.difference_update(selected_ids)
        return selected_ids

    def cxl_mem_key(page):
        return (
            -page.singleton_recent_reuse_events,
            -page.reuse_events,
            _distance_key(page),
            -page.page_events,
            page.page_id,
        )

    def recent_reuse_key(page):
        return (
            -page.recent_reuse_events,
            _distance_key(page),
            -page.page_events,
            page.page_id,
        )

    def select_cxl_mem():
        return select(
            device_pages,
            lambda page: (
                page.recent_reuse_events > 0
                and estimate_cxl_mem_gain_ns(page, access_path_costs) > 0
            ),
            lambda page: (
                -estimate_cxl_mem_gain_ns(page, access_path_costs),
                *cxl_mem_key(page),
            ),
        )

    def select_host_l0():
        return select(
            host_pages,
            lambda page: page.recent_reuse_events > 0,
            recent_reuse_key,
        )

    host_l0 = select_host_l0()
    cxl_mem = select_cxl_mem()
    cxl_io_cofetch = select(
        cofetch_pages,
        lambda page: page.cofetch_rows > 0,
        lambda page: (
            -page.cofetch_rows,
            -page.multirow_events,
            -page.row_occurrences,
            page.page_id,
        ),
    )
    cxl_io_cold = tuple(sorted(remaining))

    pages_by_role = {
        "host_l0": host_l0,
        "cxl_mem": cxl_mem,
        "cxl_io_cofetch": cxl_io_cofetch,
        "cxl_io_cold": cxl_io_cold,
    }
    return RoleAssignment(pages_by_role=pages_by_role)


def _fast_role_scorer_binary():
    source = Path(__file__).with_name("score_page_behaviors_fast.cpp")
    if not source.is_file():
        raise RuntimeError(f"fast role scorer source is missing: {source}")
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    cache = Path(tempfile.gettempdir()) / "fast-role-scorer"
    cache.mkdir(parents=True, exist_ok=True)
    binary = cache / f"score_page_behaviors_fast.{source_sha}"
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary
    temporary = cache / f".{binary.name}.{os.getpid()}.tmp"
    compile_result = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O3",
            "-DNDEBUG",
            str(source),
            "-o",
            str(temporary),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if compile_result.returncode != 0:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(
            "cannot compile fast role scorer: " + compile_result.stderr.strip()
        )
    temporary.chmod(0o755)
    try:
        temporary.replace(binary)
    except FileNotFoundError:
        if not binary.is_file():
            raise
    return binary


def score_page_behaviors_fast(
    trace_path,
    page_by_vertex,
    table_offsets,
    total_pages,
):
    if sys.byteorder != "little":
        raise RuntimeError("fast role scorer requires a little-endian host")
    if total_pages <= 0:
        raise ValueError("total_pages must be positive")
    pages = array("I", page_by_vertex)
    offsets = array("Q", table_offsets)
    if len(offsets) < 2 or offsets[0] != 0 or offsets[-1] != len(pages):
        raise ValueError("table_offsets must cover page_by_vertex")
    if any(page >= total_pages for page in pages):
        raise ValueError("page_by_vertex exceeds total_pages")

    header = struct.Struct("<8sQQ")
    record = struct.Struct("<I9Q")
    with tempfile.TemporaryDirectory(prefix="page-behaviors-fast.") as temporary:
        temporary = Path(temporary)
        page_map_path = temporary / "page_map.bin"
        offsets_path = temporary / "table_offsets.bin"
        output_path = temporary / "page_behaviors.bin"
        with page_map_path.open("wb") as handle:
            pages.tofile(handle)
        with offsets_path.open("wb") as handle:
            offsets.tofile(handle)
        result = subprocess.run(
            [
                str(_fast_role_scorer_binary()),
                str(trace_path),
                str(page_map_path),
                str(offsets_path),
                str(total_pages),
                str(output_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise ValueError(result.stderr.strip() or "fast role scorer failed")
        payload = output_path.read_bytes()

    if len(payload) < header.size:
        raise ValueError("fast role scorer output is truncated")
    magic, output_pages, observed = header.unpack_from(payload)
    if magic != b"PGBHV001" or output_pages != total_pages:
        raise ValueError("fast role scorer output header is invalid")
    if len(payload) != header.size + observed * record.size:
        raise ValueError("fast role scorer output length is invalid")

    behaviors = {}
    offset = header.size
    for _ in range(observed):
        values = record.unpack_from(payload, offset)
        offset += record.size
        (
            page_id,
            page_events,
            row_occurrences,
            distinct_rows,
            multirow_events,
            cofetch_rows,
            reuse_events,
            recent_reuse_events,
            singleton_recent_reuse_events,
            reuse_distance_sum,
        ) = values
        if page_id in behaviors or page_id >= total_pages:
            raise ValueError("fast role scorer returned an invalid page ID")
        mean_distance = (
            reuse_distance_sum / reuse_events if reuse_events else None
        )
        behaviors[page_id] = PageBehavior(
            page_id=page_id,
            page_events=page_events,
            row_occurrences=row_occurrences,
            distinct_rows=distinct_rows,
            multirow_events=multirow_events,
            cofetch_rows=cofetch_rows,
            reuse_events=reuse_events,
            recent_reuse_events=recent_reuse_events,
            singleton_recent_reuse_events=singleton_recent_reuse_events,
            mean_reuse_distance=mean_distance,
        )
    return behaviors
