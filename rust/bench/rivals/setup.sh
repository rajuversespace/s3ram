#!/usr/bin/env bash
# Build the rivals at pinned versions into $PREFIX (default ~/rivals): s3backer from its release
# tag (the Ubuntu package is 1.5.4, years old) and mmapurl with mmapurl.patch applied.
# Needs: build-essential autoconf automake libtool pkg-config libfuse3-dev fuse3
#        libcurl4-openssl-dev libexpat1-dev libssl-dev libzstd-dev zlib1g-dev, cargo.
set -euo pipefail

S3BACKER_SHA=51177551f326f965119257e5477565d9a75d4ac0 # tag 2.1.6
MMAPURL_SHA=29421b5d0e98a0c850f8afe7a9c4b58b72940456
PREFIX=${PREFIX:-$HOME/rivals}
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$PREFIX/src" "$PREFIX/bin" "$PREFIX/lib"

if [ ! -x "$PREFIX/bin/s3backer" ]; then
  rm -rf "$PREFIX/src/s3backer"
  git init -q "$PREFIX/src/s3backer"
  (
    cd "$PREFIX/src/s3backer"
    git fetch -q --depth 1 https://github.com/archiecobbs/s3backer "$S3BACKER_SHA"
    git checkout -q FETCH_HEAD
    mkdir -p m4 && autoreconf -i > /dev/null 2>&1
    # NBD mode is not benchmarked; FUSE only.
    ./configure -q --prefix="$PREFIX" --disable-nbd > /dev/null
    make -s -j"$(nproc)"
    cp s3backer "$PREFIX/bin/"
  )
fi

if [ ! -f "$PREFIX/lib/libmmapurl.so" ]; then
  rm -rf "$PREFIX/src/mmapurl"
  git init -q "$PREFIX/src/mmapurl"
  (
    cd "$PREFIX/src/mmapurl"
    git fetch -q --depth 1 https://github.com/Noeda/mmapurl "$MMAPURL_SHA"
    git checkout -q FETCH_HEAD
    git apply "$HERE/mmapurl.patch"
    # the 2019 lockfile predates OpenSSL 3 (openssl-sys 0.9.41) and Rust 1.64's SocketAddr
    # layout change (net2 0.2.33 connect() fails with EINVAL). mmapurl.Cargo.lock is it after
    # `cargo update -p openssl-sys -p openssl -p net2 -p mio` (semver-compatible updates).
    cp "$HERE/mmapurl.Cargo.lock" Cargo.lock
    cargo build -q --release --locked
    cp target/release/libmmapurl.so "$PREFIX/lib/"
  )
fi

"$PREFIX/bin/s3backer" --version 2>&1 | head -1
ls -l "$PREFIX/lib/libmmapurl.so"
