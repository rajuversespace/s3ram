#!/usr/bin/env bash
# Mount / unmount s3backer's FUSE file for the rivals benchmark.
#   s3backer.sh up | down | cycle | erase
# cycle = down + up: empties every client-side cache. erase deletes the volume's blocks.
# Settings mirror the s3ram harness: block = page size, block cache = cache pages. DIRECT_IO=1
# adds --directIO (no kernel page cache, so the block cache is the only cache); DIRECT_IO=0 is
# s3backer's default (kernel page cache in front, unbounded). Everything else is s3backer's
# default (block cache write-back, read ahead 4 after 2).
# Env: S3BACKER (binary), ENDPOINT, BUCKET, PREFIX, MNT, SIZE_MIB, PAGE_KIB, CACHE_PAGES, DIRECT_IO,
#      AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, STATE (dir for pid, log, credentials).
set -euo pipefail

: "${S3BACKER:=s3backer}" "${ENDPOINT:=http://127.0.0.1:9102}" "${BUCKET:=rivals-s3backer}"
: "${PREFIX:=r0/}" "${MNT:=/tmp/rivals-s3backer}" "${SIZE_MIB:=256}" "${PAGE_KIB:=1024}"
: "${CACHE_PAGES:=64}" "${STATE:=/tmp/rivals-s3backer-state}" "${DIRECT_IO:=1}"
: "${AWS_ACCESS_KEY_ID:=rfsdemo}" "${AWS_SECRET_ACCESS_KEY:=rfsdemo-secret-key}"

mkdir -p "$STATE"

volume() {
  (umask 077 && printf '%s:%s\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" > "$STATE/passwd")
  "$S3BACKER" --baseURL="$ENDPOINT/" --accessFile="$STATE/passwd" \
    --prefix="$PREFIX" --blockSize="${PAGE_KIB}K" --size="${SIZE_MIB}M" "$@"
}

up() {
  mkdir -p "$MNT"
  local dio=()
  [ "$DIRECT_IO" = 1 ] && dio=(--directIO)
  volume -f --blockCacheSize="$CACHE_PAGES" "${dio[@]}" "$BUCKET" "$MNT" >> "$STATE/log" 2>&1 &
  echo $! > "$STATE/pid"
  for _ in $(seq 1 300); do
    [ -f "$MNT/file" ] && return 0
    kill -0 "$(cat "$STATE/pid")" 2> /dev/null || break
    sleep 0.05
  done
  tail -20 "$STATE/log" >&2
  return 1
}

down() {
  [ -f "$STATE/pid" ] || return 0
  local pid
  pid=$(cat "$STATE/pid")
  fusermount3 -u "$MNT" 2> /dev/null || fusermount -u "$MNT" 2> /dev/null || true
  # s3backer may still be writing back dirty blocks after the unmount returns (man page, BUGS).
  # A zombie counts as exited: in a container without an init nobody reaps it.
  for _ in $(seq 1 1200); do
    case $(awk '/^State:/ {print $2}' "/proc/$pid/status" 2> /dev/null) in
      "" | Z) rm -f "$STATE/pid"; return 0 ;;
    esac
    sleep 0.05
  done
  echo "s3backer $pid did not exit" >&2
  return 1
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  cycle) down && up ;;
  erase) volume --erase --force --quiet "$BUCKET" >> "$STATE/log" 2>&1 ;;
  *) echo "usage: $0 up|down|cycle|erase" >&2; exit 2 ;;
esac
