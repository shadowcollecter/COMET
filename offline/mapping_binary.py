#!/usr/bin/env python3
import mmap
import struct
from pathlib import Path


class MappingBinary:
    HEADER_BYTES = 16
    U32_BYTES = 4

    def __init__(self, path):
        self.path = Path(path)
        self._file = None
        self._map = None
        try:
            self._file = self.path.open("rb")
            if self.path.stat().st_size < self.HEADER_BYTES:
                raise ValueError(f"mapping header is truncated: {self.path}")
            self._map = mmap.mmap(
                self._file.fileno(), 0, access=mmap.ACCESS_READ
            )
            self.vertex_count, self.assignment_count = struct.unpack_from(
                "<QQ", self._map, 0
            )
            self._idx_offset = self.HEADER_BYTES
            self._count_offset = (
                self._idx_offset + self.vertex_count * self.U32_BYTES
            )
            self._data_offset = (
                self._count_offset + self.vertex_count * self.U32_BYTES
            )
            expected = self._data_offset + self.assignment_count * self.U32_BYTES
            if len(self._map) != expected:
                actual = len(self._map)
                raise ValueError(
                    f"mapping size mismatch: got {actual} bytes, expected {expected}"
                )
            self._validate_csr_structure()
        except Exception:
            self.close()
            raise

    def _u32(self, offset):
        return struct.unpack_from("<I", self._map, offset)[0]

    def _check_vertex(self, vertex):
        if vertex < 0 or vertex >= self.vertex_count:
            raise IndexError(
                f"vertex {vertex} outside [0, {self.vertex_count})"
            )

    def _validate_csr_structure(self):
        expected_start = 0
        for vertex in range(self.vertex_count):
            start = self._u32(self._idx_offset + vertex * self.U32_BYTES)
            count = self._u32(self._count_offset + vertex * self.U32_BYTES)
            if start != expected_start:
                raise ValueError(
                    f"mapping candidate ranges are not contiguous at vertex {vertex}"
                )
            if count == 0:
                raise ValueError(f"vertex {vertex} has zero candidates")
            expected_start += count
        if expected_start != self.assignment_count:
            raise ValueError(
                "mapping candidate ranges do not span assignment_count"
            )

    def candidate_count(self, vertex):
        self._check_vertex(vertex)
        return self._u32(self._count_offset + vertex * self.U32_BYTES)

    def candidates(self, vertex):
        self._check_vertex(vertex)
        start = self._u32(self._idx_offset + vertex * self.U32_BYTES)
        count = self.candidate_count(vertex)
        if count == 0:
            raise ValueError(f"vertex {vertex} has zero candidates")
        if start + count > self.assignment_count:
            raise ValueError(
                f"vertex {vertex} candidate range exceeds final_result"
            )
        return tuple(
            self._u32(self._data_offset + (start + index) * self.U32_BYTES)
            for index in range(count)
        )

    def close(self):
        mapping = getattr(self, "_map", None)
        if mapping is not None:
            mapping.close()
            self._map = None
        file_obj = getattr(self, "_file", None)
        if file_obj is not None:
            file_obj.close()
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
