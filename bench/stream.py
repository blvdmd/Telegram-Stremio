#!/usr/bin/env python3
"""Measure a /dl stream the way a player sees it: time to first byte, MB/s and seeks, cold vs warm.

Usage: python3 bench/stream.py URL [--rounds 2] [--mb 64] [--seek-mb 8] [--parallel 1] [--timeout 60] [--json]
URL is a stream link (/dl/<token>/<id>/<name>), e.g. from Copy link on the Edit or Files page.
Run it right after a restart: round 1 shows cold bots, later rounds warm ones. Standard library only.
The bytes read count against the token's usage limits and show up in stream analytics.
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

MB = 1024 * 1024
SEEKS = (0.25, 0.5, 0.75)


def mask(url: str) -> str:
    return re.sub(r"(/dl/)[^/]+", r"\1***", url)


def read_range(url: str, start: int, length: int, timeout: float) -> dict:
    """GET bytes start..start+length-1 and time it; `size` is the whole file from Content-Range."""
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{start + length - 1}"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 206:
            raise RuntimeError(f"expected 206 Partial Content, got {r.status}")
        size = int(r.headers["Content-Range"].rsplit("/", 1)[1])
        got = len(r.read1(64 * 1024))
        first = time.perf_counter() - t0
        while chunk := r.read(MB):
            got += len(chunk)
    total = time.perf_counter() - t0
    return {"offset": start, "bytes": got, "first_byte_s": first, "total_s": total,
            "mb_s": got / MB / max(total - first, 1e-6), "size": size}


def timed(url: str, label: str, start: int, length: int, timeout: float) -> dict:
    try:
        row = {"test": label, **read_range(url, start, length, timeout)}
        print(f"  {label}: {human(row['bytes'])} in {row['total_s']:.1f} s", file=sys.stderr, flush=True)
    except (OSError, RuntimeError, ValueError, KeyError, urllib.error.URLError) as e:
        row = {"test": label, "offset": start, "error": str(e)}
        print(f"  {label}: error: {e}", file=sys.stderr, flush=True)
    return row


def run_round(url: str, args) -> list:
    """`open` (a 1-byte read, so its first byte is the open latency) comes first and gives the file size."""
    opened = timed(url, "open", 0, 1, args.timeout)
    opened.pop("mb_s", None)
    rows = [opened]
    if "error" in opened:
        return rows
    size = opened["size"]
    timed_at = lambda label, start, mb: timed(url, label, start, min(mb * MB, size - start), args.timeout)

    starts = [i * size // args.parallel for i in range(args.parallel)]
    t0 = time.perf_counter()
    with ThreadPoolExecutor(args.parallel) as pool:
        readers = list(pool.map(lambda o: timed_at("start" if args.parallel == 1 else f"start @{o * 100 // size}%", o, args.mb), starts))
    rows += readers
    if args.parallel > 1:
        wall = time.perf_counter() - t0
        got = sum(r.get("bytes", 0) for r in readers)
        rows.append({"test": f"all {args.parallel} together", "bytes": got, "total_s": wall, "mb_s": got / MB / wall})
    for f in SEEKS:
        rows.append(timed_at(f"seek {int(f * 100)}%", int(size * f), args.seek_mb))
    return rows


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def table(rounds: list) -> str:
    out = []
    for i, rows in enumerate(rounds, 1):
        out.append(f"\nRound {i}{' (cold if the app just restarted)' if i == 1 else ''}")
        out.append(f"  {'test':<22}{'offset':>10}{'read':>10}{'first byte':>12}{'MB/s':>8}")
        for r in rows:
            if "error" in r:
                out.append(f"  {r['test']:<22}{human(r['offset']):>10}  error: {r['error']}")
                continue
            offset = human(r["offset"]) if "offset" in r else ""
            first = f"{r['first_byte_s']:.2f} s" if "first_byte_s" in r else ""
            speed = f"{r['mb_s']:.1f}" if "mb_s" in r else ""
            out.append(f"  {r['test']:<22}{offset:>10}{human(r['bytes']):>10}{first:>12}{speed:>8}")
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("url")
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument("--mb", type=int, default=64, help="MB to read from the start (default 64)")
    p.add_argument("--seek-mb", type=int, default=8, help="MB to read at each seek (default 8)")
    p.add_argument("--parallel", type=int, default=1, help="simultaneous start readers (default 1)")
    p.add_argument("--timeout", type=float, default=60, help="seconds per read (default 60)")
    p.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = p.parse_args(argv)
    if min(args.rounds, args.mb, args.seek_mb, args.parallel) < 1 or args.timeout <= 0:
        p.error("--rounds, --mb, --seek-mb and --parallel must be at least 1, --timeout above 0")

    rounds = []
    for i in range(1, args.rounds + 1):
        print(f"Round {i} of {args.rounds}: reading {mask(args.url)}", file=sys.stderr, flush=True)
        rounds.append(run_round(args.url, args))
        if "error" in rounds[-1][0]:
            print(f"Cannot read {mask(args.url)}: {rounds[-1][0]['error']}", file=sys.stderr)
            return 1
    size = rounds[0][0]["size"]
    if args.json:
        print(json.dumps({"url": mask(args.url), "size": size, "rounds": rounds}, indent=2))
    else:
        print(f"{mask(args.url)}\nFile size: {human(size)}{table(rounds)}")
    return 1 if any("error" in r for rows in rounds for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
