#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import struct
import sys
from pathlib import Path
from typing import Iterable


class TraceError(ValueError):
	pass


def parse_args() -> argparse.Namespace:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--trace", required=True, type=Path)
	parser.add_argument("--metadata", required=True, type=Path)
	parser.add_argument("--output", required=True, type=Path)
	return parser.parse_args()


def load_table_offsets(metadata: Path) -> tuple[dict[int, tuple[int, int]], int]:
	with metadata.open() as fh:
		meta = json.load(fh)
	tables = meta.get("tables")
	if not isinstance(tables, list) or not tables:
		raise TraceError("metadata missing non-empty tables")
	offsets: dict[int, tuple[int, int]] = {}
	offset = 0
	for pos, table in enumerate(tables):
		tid = int(table.get("id", pos))
		rows = int(table["num_rows"])
		if rows < 0:
			raise TraceError(f"table {tid} has negative num_rows")
		if tid in offsets:
			raise TraceError(f"duplicate table id in metadata: {tid}")
		offsets[tid] = (offset, rows)
		offset += rows
		if offset > 0x100000000:
			raise TraceError("total row count exceeds the 32-bit pin format")
	return offsets, offset


def parse_indices(raw: str) -> list[int]:
	if raw == "":
		return []
	return [int(tok) for tok in raw.split(";") if tok != ""]


def row_global_ids(row: dict[str, str], table_offsets: dict[int, tuple[int, int]]) -> tuple[int, list[int]]:
	try:
		batch_id = int(row["batch_id"])
		table_id = int(row["table_id"])
		phase = row["phase"]
		declared = int(row["num_indices"])
	except KeyError as exc:
		raise TraceError(f"missing required trace column: {exc}") from exc
	except ValueError as exc:
		raise TraceError(f"bad integer field in row: {row}") from exc

	if phase != "forward":
		return batch_id, []
	if table_id not in table_offsets:
		raise TraceError(f"table_id {table_id} not in metadata")
	offset, rows = table_offsets[table_id]
	indices = parse_indices(row.get("indices", ""))
	if declared != len(indices):
		raise TraceError(
			f"num_indices mismatch for batch {batch_id} table {table_id}: "
			f"declared {declared}, parsed {len(indices)}"
		)
	global_ids: list[int] = []
	for idx in indices:
		if idx < 0 or idx >= rows:
			raise TraceError(
				f"index {idx} outside table row count {rows} for table_id {table_id}"
			)
		global_ids.append(offset + idx)
	return batch_id, global_ids


def iter_edges(
	trace: Path,
	table_offsets: dict[int, tuple[int, int]],
) -> Iterable[list[int]]:
	current_batch: int | None = None
	current: list[int] = []
	with trace.open(newline="") as fh:
		reader = csv.DictReader(fh)
		for row in reader:
			batch_id, ids = row_global_ids(row, table_offsets)
			if current_batch is None:
				current_batch = batch_id
			if batch_id != current_batch:
				yield sorted(set(current))
				current_batch = batch_id
				current = []
			current.extend(ids)
		if current_batch is not None:
			yield sorted(set(current))


def scan_edges(edges: Iterable[list[int]], vertices: int) -> tuple[int, int]:
	n = 0
	pins = 0
	for edge in edges:
		for pin in edge:
			if pin < 0 or pin >= vertices:
				raise TraceError(f"global pin {pin} outside vertex count {vertices}")
		n += 1
		pins += len(edge)
	if n == 0:
		raise TraceError("no batches in the build trace")
	return n, pins


def write_binary(
	output: Path,
	trace: Path,
	table_offsets: dict[int, tuple[int, int]],
	vertices: int,
	edge_count: int,
) -> None:
	output.parent.mkdir(parents=True, exist_ok=True)
	tmp = output.with_suffix(output.suffix + ".tmp")
	try:
		with tmp.open("wb") as fh:
			fh.write(struct.pack("<Q", edge_count))
			fh.write(struct.pack("<Q", vertices))
			xpins_pos = fh.tell()
			fh.write(b"\x00" * (8 * (edge_count + 1)))
			xpins = [0]
			cursor = 0
			for edge in iter_edges(trace, table_offsets):
				if edge:
					fh.write(struct.pack(f"<{len(edge)}I", *edge))
				cursor += len(edge)
				xpins.append(cursor)
			if len(xpins) != edge_count + 1:
				raise TraceError(f"edge count changed while writing: {len(xpins) - 1} != {edge_count}")
			fh.seek(xpins_pos)
			fh.write(struct.pack(f"<{len(xpins)}Q", *xpins))
		tmp.replace(output)
	except Exception:
		tmp.unlink(missing_ok=True)
		raise


def main() -> int:
	args = parse_args()
	try:
		if not args.trace.is_file():
			raise TraceError(f"missing trace: {args.trace}")
		if not args.metadata.is_file():
			raise TraceError(f"missing metadata: {args.metadata}")
		table_offsets, vertices = load_table_offsets(args.metadata)

		edge_count, pin_count = scan_edges(
			iter_edges(args.trace, table_offsets),
			vertices,
		)
		write_binary(
			args.output,
			args.trace,
			table_offsets,
			vertices,
			edge_count,
		)
	except (OSError, TraceError, ValueError) as exc:
		print(str(exc), file=sys.stderr)
		args.output.unlink(missing_ok=True)
		return 2
	print(f"wrote {args.output} vertices={vertices} edges={edge_count} pins={pin_count}")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
