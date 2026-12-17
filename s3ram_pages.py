# /// script
# requires-python = ">=3.12"
# dependencies = ["botocore>=1.35", "defusedxml>=0.7"]
# ///
"""Paged S3 RAM: one unfinished multipart upload as page-addressable memory.

Each page is one part (part number = page + 1). Pages live in a local LRU cache; dirty pages
go back with UploadPart (in parallel on flush), cold pages come in with GetPart. A small read
of a page that is not cached uses a ranged GetPart instead of pulling the whole page.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import defusedxml.ElementTree as ET
from botocore.credentials import Credentials

from s3ram import MAX_PARTS, NS, Client, S3Error


class PagedRam:
    def __init__(self, make_client, bucket: str, key: str, size: int, page_size: int, cache_pages: int, workers: int) -> None:
        pages = -(-size // page_size)
        if not 0 < pages <= MAX_PARTS:
            raise ValueError(f"{pages} pages; at most {MAX_PARTS}")
        self._local = threading.local()
        self._make_client = make_client
        self.bucket, self.key, self.size, self.page_size, self.pages = bucket, key, size, page_size, pages
        self.cache_pages, self.workers = cache_pages, workers
        self.cache: OrderedDict[int, bytearray] = OrderedDict()
        self.dirty: set[int] = set()
        self.stored: set[int] = set()
        _, _, body = self._client().call("POST", bucket, key, "uploads")
        root = ET.fromstring(body)
        self.upload_id = root.findtext(f"{NS}UploadId") or root.findtext("UploadId")
        if not self.upload_id:
            raise RuntimeError(f"no UploadId in {body!r}")
        self._uid = quote(self.upload_id, safe="")
        self.pool = ThreadPoolExecutor(workers)

    def _client(self) -> Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = self._make_client()
        return client

    # --- remote page I/O -------------------------------------------------------------------
    def _put(self, page: int, data: bytes) -> None:
        self._client().call("PUT", self.bucket, self.key, f"partNumber={page + 1}&uploadId={self._uid}", bytes(data))

    def _get(self, page: int, range_header: str | None = None) -> bytes | None:
        headers = {"Range": range_header} if range_header else None
        try:
            return self._client().call("GET", self.bucket, self.key, f"part&partNumber={page + 1}&uploadId={self._uid}", headers=headers)[2]
        except S3Error as error:
            if error.code == "NoSuchPart":
                return None
            raise

    # --- cache -----------------------------------------------------------------------------
    def _admit(self, page: int, data: bytearray) -> bytearray:
        self.cache[page] = data
        self.cache.move_to_end(page)
        while len(self.cache) > self.cache_pages:
            victim, victim_data = self.cache.popitem(last=False)
            if victim in self.dirty:
                self._put(victim, victim_data)
                self.dirty.discard(victim)
                self.stored.add(victim)
        return data

    def _page(self, page: int) -> bytearray:
        if page in self.cache:
            self.cache.move_to_end(page)
            return self.cache[page]
        data = self._get(page) if page in self.stored else None
        return self._admit(page, bytearray(data) if data is not None else bytearray(self.page_size))

    def _spans(self, address: int, length: int):
        if address < 0 or length < 0 or address + length > self.size:
            raise IndexError(f"{address:#x}+{length} outside 0..{self.size:#x}")
        while length:
            page, offset = divmod(address, self.page_size)
            take = min(length, self.page_size - offset)
            yield page, offset, take
            address += take
            length -= take

    def write(self, address: int, data: bytes) -> None:
        done = 0
        for page, offset, take in self._spans(address, len(data)):
            self._page(page)[offset : offset + take] = data[done : done + take]
            self.dirty.add(page)
            done += take

    def read(self, address: int, length: int) -> bytes:
        out = bytearray()
        for page, offset, take in self._spans(address, length):
            if page not in self.cache and take < self.page_size and page in self.stored:
                out += self._get(page, f"bytes={offset}-{offset + take - 1}") or bytes(take)
            elif page not in self.cache and page not in self.stored:
                out += bytes(take)
            else:
                out += self._page(page)[offset : offset + take]
        return bytes(out)

    def flush(self) -> int:
        dirty = sorted(self.dirty)
        list(self.pool.map(lambda p: self._put(p, self.cache[p]), dirty))
        self.stored.update(dirty)
        self.dirty.clear()
        return len(dirty)

    def drop_cache(self) -> None:
        self.flush()
        self.cache.clear()

    def prefetch(self, pages: list[int]) -> None:
        wanted = [p for p in pages if p not in self.cache and p in self.stored]
        for page, data in zip(wanted, self.pool.map(self._get, wanted)):
            self._admit(page, bytearray(data) if data is not None else bytearray(self.page_size))

    def free(self) -> None:
        self.pool.shutdown()
        self._client().call("DELETE", self.bucket, self.key, f"uploadId={self._uid}")


def mbps(nbytes: int, seconds: float) -> str:
    return f"{nbytes / seconds / 2**20:8.1f} MiB/s ({seconds * 1e3:.0f} ms)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.environ.get("S3RAM_ENDPOINT", "http://127.0.0.1:9000"))
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--bucket", default="s3ram")
    parser.add_argument("--key", default="paged")
    parser.add_argument("--size-mib", type=int, default=256)
    parser.add_argument("--page-kib", type=int, default=1024)
    parser.add_argument("--cache-pages", type=int, default=64)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--random-ops", type=int, default=2000)
    args = parser.parse_args()

    creds = Credentials(os.environ.get("AWS_ACCESS_KEY_ID", "rustfsadmin"), os.environ.get("AWS_SECRET_ACCESS_KEY", "rustfsadmin"))
    make_client = lambda: Client(args.endpoint.rstrip("/"), args.region, creds)
    try:
        make_client().call("PUT", args.bucket)
    except S3Error as error:
        if error.code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise

    size, page = args.size_mib * 2**20, args.page_kib * 1024
    ram = PagedRam(make_client, args.bucket, args.key, size, page, args.cache_pages, args.workers)
    print(f"RAM: {args.size_mib} MiB as {ram.pages} pages of {args.page_kib} KiB, cache {args.cache_pages} pages, {args.workers} workers")
    failures = 0
    shadow = bytearray(size)
    rng = random.Random(1716)
    try:
        # 1. sequential write of the whole RAM, then flush (UploadPart in parallel)
        blob = rng.randbytes(size)
        started = time.perf_counter()
        for address in range(0, size, page):
            ram.write(address, blob[address : address + page])
            if len(ram.dirty) >= args.cache_pages:
                ram.flush()
        ram.flush()
        print(f"seq write  (UploadPart x{args.workers}): {mbps(size, time.perf_counter() - started)}")
        shadow[:] = blob

        # 2. cold sequential read of the whole RAM (GetPart in parallel)
        ram.drop_cache()
        started = time.perf_counter()
        ok = True
        for first in range(0, ram.pages, args.cache_pages):
            batch = list(range(first, min(first + args.cache_pages, ram.pages)))
            ram.prefetch(batch)
            for p in batch:
                ok &= ram.read(p * page, min(page, size - p * page)) == shadow[p * page : (p + 1) * page]
        print(f"cold read  (GetPart x{args.workers}):    {mbps(size, time.perf_counter() - started)}", "OK" if ok else "MISMATCH")
        failures += not ok

        # 3. small cold reads: ranged GetPart of 4 KiB
        ram.drop_cache()
        lat = []
        for _ in range(200):
            address = rng.randrange(0, size - 4096)
            t = time.perf_counter()
            got = ram.read(address, 4096)
            lat.append(time.perf_counter() - t)
            failures += got != shadow[address : address + 4096]
        lat.sort()
        print(f"4 KiB cold ranged read: median {lat[len(lat) // 2] * 1e3:.2f} ms p95 {lat[int(len(lat) * 0.95)] * 1e3:.2f} ms")

        # 4. random byte ops through the cache (hot working set), checked against the shadow
        hot = list(range(min(args.cache_pages // 2, ram.pages)))
        ram.prefetch(hot)
        started = time.perf_counter()
        for _ in range(args.random_ops):
            address = rng.choice(hot) * page + rng.randrange(page)
            address = min(address, size - 1)
            if rng.random() < 0.5:
                value = rng.randrange(256)
                ram.write(address, bytes([value]))
                shadow[address] = value
            elif ram.read(address, 1)[0] != shadow[address]:
                failures += 1
        per = (time.perf_counter() - started) / args.random_ops
        print(f"hot cached byte op: {per * 1e6:.2f} us/op ({args.random_ops} ops)")

        # 5. everything written survives a flush and a cold reload
        ram.drop_cache()
        whole = bytearray()
        for first in range(0, ram.pages, args.cache_pages):
            batch = list(range(first, min(first + args.cache_pages, ram.pages)))
            ram.prefetch(batch)
            for p in batch:
                whole += ram.read(p * page, min(page, size - p * page))
        ok = whole == shadow
        print("full verify after reload:", "OK" if ok else "MISMATCH")
        failures += not ok
    finally:
        ram.free()
    print("PASS" if failures == 0 else f"FAIL ({failures})")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
