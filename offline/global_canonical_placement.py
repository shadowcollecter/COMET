#!/usr/bin/env python3
from __future__ import annotations

import math
from array import array
from dataclasses import dataclass
from pathlib import Path

from mapping_binary import MappingBinary


@dataclass(frozen=True)
class GlobalCanonicalPlacement:
    raw_global_pages: int
    padded_total_pages: int
    mixed_table_page_count: int
    compacted_vertices: array
    _page_by_vertex: array
    _slot_by_vertex: array
    _table_offsets: array

    def page_slot(self, table_id, feature_id):
        if type(table_id) is not int or table_id < 0 or table_id + 1 >= len(self._table_offsets):
            raise ValueError(f"unknown table_id={table_id}")
        row_count = self._table_offsets[table_id + 1] - self._table_offsets[table_id]
        if type(feature_id) is not int or feature_id < 0 or feature_id >= row_count:
            raise ValueError(
                f"unknown feature: table_id={table_id} feature_id={feature_id}"
            )
        vertex = self._table_offsets[table_id] + feature_id
        return int(self._page_by_vertex[vertex]), int(self._slot_by_vertex[vertex])

def _unsigned_array(maximum, length=0):
    if maximum <= 0xFF:
        typecode = "B"
    elif maximum <= 0xFFFF:
        typecode = "H"
    elif maximum <= 0xFFFFFFFF:
        typecode = "I"
    else:
        typecode = "Q"
    return array(typecode, [0]) * length


def _validate_tables(metadata_tables):
    tables = list(metadata_tables)
    if not tables:
        raise ValueError("metadata requires at least one table")
    strides = set()
    for expected_id, table in enumerate(tables):
        table_id = int(table["id"])
        rows = int(table["rows"])
        stride = int(table["row_stride_bytes"])
        if table_id != expected_id:
            raise ValueError("metadata table IDs must be ordered and contiguous from zero")
        if rows < 0:
            raise ValueError(f"metadata table {table_id} rows must be non-negative")
        if stride <= 0:
            raise ValueError(f"metadata table {table_id} row_stride_bytes must be positive")
        strides.add(stride)
    if len(strides) != 1:
        raise ValueError("global placement requires uniform row_stride_bytes across tables")
    return tables


def build_global_canonical_placement(
    mapping_path, metadata_tables, kpp
):
    if type(kpp) is not int or kpp <= 0:
        raise ValueError("KPP must be a positive integer")
    tables = _validate_tables(metadata_tables)
    total_rows = sum(int(table["rows"]) for table in tables)
    if total_rows > 0x7FFFFFFF:
        raise ValueError("global placement exceeds the signed 32-bit runtime row limit")
    raw_page_limit = math.ceil(total_rows / kpp) if total_rows else 0
    padded_total_pages = sum(
        math.ceil(int(table["rows"]) / kpp) for table in tables
    )

    table_offsets = array("Q", [0])
    for table in tables:
        table_offsets.append(table_offsets[-1] + int(table["rows"]))
    page_by_vertex = array("I")
    slot_by_vertex = _unsigned_array(kpp - 1)
    occupancy = _unsigned_array(kpp, raw_page_limit)
    empty_owner = len(tables)
    mixed_owner = empty_owner + 1
    owner_by_page = _unsigned_array(mixed_owner, raw_page_limit)
    for page_id in range(raw_page_limit):
        owner_by_page[page_id] = empty_owner
    overflow_occupancy = {}
    overflow_vertices = []
    compacted_vertices = array("I")
    max_page_id = -1
    with MappingBinary(Path(mapping_path)) as mapping:
        if mapping.assignment_count != mapping.vertex_count:
            raise ValueError(
                "mapping assignment_count must equal vertex_count (replicas are forbidden)"
            )
        if total_rows != mapping.vertex_count:
            raise ValueError(
                "metadata rows sum must equal mapping vertex_count: "
                f"rows={total_rows} vertices={mapping.vertex_count}"
            )

        vertex = 0
        for table in tables:
            table_id = int(table["id"])
            for feature_id in range(int(table["rows"])):
                if mapping.candidate_count(vertex) != 1:
                    raise ValueError(f"vertex {vertex} must have exactly one primary candidate")
                page_id = mapping.candidates(vertex)[0]
                if page_id < 0 or page_id >= raw_page_limit:
                    count = overflow_occupancy.get(page_id, 0) + 1
                    if count > kpp:
                        raise ValueError(
                            f"raw page {page_id} occupancy exceeds KPP={kpp}"
                        )
                    overflow_occupancy[page_id] = count
                    overflow_vertices.append((vertex, table_id))
                    page_by_vertex.append(0)
                    slot_by_vertex.append(0)
                    vertex += 1
                    continue
                slot = occupancy[page_id]
                if slot >= kpp:
                    raise ValueError(
                        f"raw page {page_id} occupancy exceeds KPP={kpp}"
                    )
                page_by_vertex.append(page_id)
                slot_by_vertex.append(slot)
                occupancy[page_id] = slot + 1
                owner = owner_by_page[page_id]
                if owner == empty_owner:
                    owner_by_page[page_id] = table_id
                elif owner != table_id and owner != mixed_owner:
                    owner_by_page[page_id] = mixed_owner
                max_page_id = max(max_page_id, page_id)
                vertex += 1

    if overflow_vertices:
        holes = (
            (page_id, slot)
            for page_id in range(raw_page_limit)
            for slot in range(occupancy[page_id], kpp)
        )
        for vertex, table_id in overflow_vertices:
            try:
                page_id, slot = next(holes)
            except StopIteration as exc:
                raise ValueError(
                    "overflow assignments exceed compact global image capacity"
                ) from exc
            page_by_vertex[vertex] = page_id
            slot_by_vertex[vertex] = slot
            occupancy[page_id] = slot + 1
            owner = owner_by_page[page_id]
            if owner == empty_owner:
                owner_by_page[page_id] = table_id
            elif owner != table_id and owner != mixed_owner:
                owner_by_page[page_id] = mixed_owner
            compacted_vertices.append(vertex)
            max_page_id = max(max_page_id, page_id)

    raw_global_pages = max_page_id + 1
    if raw_global_pages > padded_total_pages:
        raise ValueError("raw global pages exceed padded image size")
    return GlobalCanonicalPlacement(
        raw_global_pages=raw_global_pages,
        padded_total_pages=padded_total_pages,
        mixed_table_page_count=sum(owner == mixed_owner for owner in owner_by_page),
        compacted_vertices=compacted_vertices,
        _page_by_vertex=page_by_vertex,
        _slot_by_vertex=slot_by_vertex,
        _table_offsets=table_offsets,
    )
