# /// script
# requires-python = ">=3.12"
# dependencies = ["botocore>=1.35", "defusedxml>=0.7"]
# ///
"""S3 RAM: an unfinished multipart upload used as byte-addressable memory.

Each address is one part (part number = address + 1). UploadPart writes it, GetPart reads it.
A part never written reads as 0. The upload is never completed; it is aborted on exit unless
--keep is given.
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import defusedxml.ElementTree as ET
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.httpsession import URLLib3Session

NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
MAX_PARTS = 10_000


class S3Error(Exception):
    def __init__(self, status: int, code: str, body: bytes) -> None:
        super().__init__(f"{status} {code}: {body[:200]!r}")
        self.status = status
        self.code = code


@dataclass
class Client:
    endpoint: str
    region: str
    creds: Credentials
    session: URLLib3Session = field(default_factory=URLLib3Session)

    def call(
        self,
        method: str,
        bucket: str,
        key: str = "",
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        path = f"/{bucket}" + (f"/{quote(key, safe='/')}" if key else "")
        url = f"{self.endpoint}{path}" + (f"?{query}" if query else "")
        request = AWSRequest(method=method, url=url, data=body, headers=dict(headers or {}))
        request.headers["x-amz-content-sha256"] = "UNSIGNED-PAYLOAD" if not body else _sha256(body)
        SigV4Auth(self.creds, "s3", self.region).add_auth(request)
        response = self.session.send(request.prepare())
        content = response.content
        if response.status_code >= 300:
            code = "Unknown"
            try:
                code = ET.fromstring(content).findtext("Code") or code
            except ET.ParseError:  # type: ignore[attr-defined]
                pass
            raise S3Error(response.status_code, code, content)
        return response.status_code, dict(response.headers), content


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


class S3Ram:
    """Byte-addressable memory backed by the parts of one unfinished multipart upload."""

    def __init__(self, client: Client, bucket: str, key: str, size: int) -> None:
        if not 0 < size <= MAX_PARTS:
            raise ValueError(f"size must be 1..{MAX_PARTS} (one part per byte)")
        self.client, self.bucket, self.key, self.size = client, bucket, key, size
        _, _, body = client.call("POST", bucket, key, "uploads")
        self.upload_id = ET.fromstring(body).findtext(f"{NS}UploadId") or ET.fromstring(body).findtext("UploadId")
        if not self.upload_id:
            raise RuntimeError(f"no UploadId in {body!r}")
        self.reads: list[float] = []
        self.writes: list[float] = []

    def _check(self, address: int) -> int:
        if not 0 <= address < self.size:
            raise IndexError(f"address {address:#x} outside 0..{self.size - 1:#x}")
        return address + 1

    def poke(self, address: int, value: int) -> None:
        part = self._check(address)
        started = time.perf_counter()
        query = f"partNumber={part}&uploadId={quote(self.upload_id, safe='')}"
        self.client.call("PUT", self.bucket, self.key, query, bytes([value & 0xFF]))
        self.writes.append(time.perf_counter() - started)

    def peek(self, address: int) -> int:
        part = self._check(address)
        started = time.perf_counter()
        query = f"part&partNumber={part}&uploadId={quote(self.upload_id, safe='')}"
        try:
            _, _, body = self.client.call("GET", self.bucket, self.key, query)
        except S3Error as error:
            if error.code == "NoSuchPart":
                self.reads.append(time.perf_counter() - started)
                return 0
            raise
        self.reads.append(time.perf_counter() - started)
        if len(body) != 1:
            raise RuntimeError(f"part {part} holds {len(body)} bytes, expected 1")
        return body[0]

    def peek_range(self, address: int, header: str) -> bytes:
        part = self._check(address)
        query = f"part&partNumber={part}&uploadId={quote(self.upload_id, safe='')}"
        return self.client.call("GET", self.bucket, self.key, query, headers={"Range": header})[2]

    def free(self) -> None:
        self.client.call("DELETE", self.bucket, self.key, f"uploadId={quote(self.upload_id, safe='')}")


def ms(samples: list[float]) -> str:
    if not samples:
        return "n/a"
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    return f"n={len(samples)} median={statistics.median(samples) * 1e3:.2f}ms p95={p95 * 1e3:.2f}ms"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.environ.get("S3RAM_ENDPOINT", "http://127.0.0.1:9000"))
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--bucket", default="s3ram")
    parser.add_argument("--key", default="core")
    parser.add_argument("--size", type=int, default=4096)
    parser.add_argument("--random-ops", type=int, default=200)
    parser.add_argument("--keep", action="store_true", help="do not abort the upload on exit")
    args = parser.parse_args()

    creds = Credentials(
        os.environ.get("AWS_ACCESS_KEY_ID", "rustfsadmin"),
        os.environ.get("AWS_SECRET_ACCESS_KEY", "rustfsadmin"),
    )
    client = Client(args.endpoint.rstrip("/"), args.region, creds)
    try:
        client.call("PUT", args.bucket)
    except S3Error as error:
        if error.code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise

    ram = S3Ram(client, args.bucket, args.key, args.size)
    print(f"RAM: {args.size} bytes in upload {ram.upload_id}")
    failures = 0
    try:
        message = b"HELLO S3 RAM"
        base = 0x200 % args.size
        for offset, byte in enumerate(message):
            ram.poke(base + offset, byte)
        read_back = bytes(ram.peek(base + offset) for offset in range(len(message)))
        print(f"string round trip at {base:#x}: {read_back!r}", "OK" if read_back == message else "MISMATCH")
        failures += read_back != message

        untouched = (base + len(message) + 7) % args.size
        zero = ram.peek(untouched)
        print(f"unwritten address {untouched:#x} reads {zero}", "OK" if zero == 0 else "MISMATCH")
        failures += zero != 0

        ram.poke(base, 0x42)
        overwritten = ram.peek(base)
        print(f"overwrite {base:#x} -> {overwritten:#x}", "OK" if overwritten == 0x42 else "MISMATCH")
        failures += overwritten != 0x42

        ranged = ram.peek_range(base, "bytes=0-0")
        print(f"ranged read bytes=0-0 -> {ranged!r}", "OK" if ranged == b"\x42" else "MISMATCH")
        failures += ranged != b"\x42"

        try:
            ram.peek_range(base, "bytes=5-9")
            print("unsatisfiable range accepted: MISMATCH")
            failures += 1
        except S3Error as error:
            print(f"unsatisfiable range -> {error.status} {error.code}", "OK" if error.status == 416 else "MISMATCH")
            failures += error.status != 416

        shadow = {base + offset: byte for offset, byte in enumerate(message)}
        shadow[base] = 0x42
        rng = random.Random(1716)
        for _ in range(args.random_ops):
            address = rng.randrange(args.size)
            if rng.random() < 0.5:
                value = rng.randrange(256)
                ram.poke(address, value)
                shadow[address] = value
            elif ram.peek(address) != shadow.get(address, 0):
                failures += 1
        print(f"random ops: {args.random_ops}, mismatches so far: {failures}")
        print(f"writes (UploadPart): {ms(ram.writes)}")
        print(f"reads  (GetPart):    {ms(ram.reads)}")
    finally:
        if args.keep:
            print(f"kept upload {ram.upload_id}")
        else:
            ram.free()
            try:
                ram.peek(0)
                print("read after free succeeded: MISMATCH")
                failures += 1
            except S3Error as error:
                print(f"read after free -> {error.status} {error.code}")
    print("PASS" if failures == 0 else f"FAIL ({failures})")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
