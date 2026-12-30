#!/usr/bin/env python3
import json, mmap, os, sys, time
pages = os.path.getsize(sys.argv[1]) // 64
length = -(-pages * 4096 // (2 << 20)) * (2 << 20)
fd = os.open("/dev/dax0.0", os.O_RDONLY)
view = mmap.mmap(fd, length, mmap.MAP_SHARED, mmap.PROT_READ)
start = time.monotonic()
checksum = 0
for offset in range(0, pages * 4096, 4096):
    checksum += view[offset]
print(json.dumps({"pages": pages, "mapped_bytes": length, "guest_seconds": time.monotonic() - start, "checksum": checksum}))
