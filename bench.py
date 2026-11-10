#!/usr/bin/env python3
"""Benchmark on generated files (never your library).

  python bench.py WORKDIR [--files 3000] [--tracks 8] [--long-minutes 10]

Measures: tag scan rate (first scan and unchanged rescan), analysis time per minute of audio,
musical analysis time, and peak memory of one worker on a long high-resolution file.
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from musicaudit import analysis, scan  # noqa: E402
from musicaudit.config import load_config  # noqa: E402
from musicaudit.store import Store  # noqa: E402


def noise(seconds, sr, seed=0):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal((int(seconds * sr), 2)) * 0.1).astype("float32")


def peak_rss_of(path, kinds):
    import resource
    analysis.analyse_file(path, kinds)
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024   # MB on Linux


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir")
    ap.add_argument("--files", type=int, default=3000)
    ap.add_argument("--tracks", type=int, default=8)
    ap.add_argument("--long-minutes", type=int, default=10)
    a = ap.parse_args()
    work = Path(a.workdir)
    shutil.rmtree(work, ignore_errors=True)
    lib = work / "lib"
    cfg = load_config(None)
    cfg["database"] = str(work / "bench.db")
    store = Store(cfg["database"])

    short = noise(1, 44100)
    t = time.time()
    for i in range(a.files):
        d = lib / f"Artist {i // 300}" / f"Album {i // 12}"
        d.mkdir(parents=True, exist_ok=True)
        sf.write(d / f"{i % 12 + 1:02d}.flac", short, 44100)
    print(f"generated {a.files} small files in {time.time() - t:.0f} s")
    t = time.time()
    scan.scan(store, cfg, lib, log=lambda *x: None)
    first = time.time() - t
    t = time.time()
    scan.scan(store, cfg, lib, log=lambda *x: None)
    again = time.time() - t
    print(f"scan: {a.files / first:.0f} files/s first time, {a.files / again:.0f} files/s unchanged rescan "
          f"({cfg['analysis']['jobs']} workers)")

    tracks = work / "tracks"
    tracks.mkdir()
    for i in range(a.tracks):
        sf.write(tracks / f"{i}.flac", noise(240, 44100, seed=i), 44100, subtype="PCM_16")
    paths = [str(p) for p in tracks.glob("*.flac")]
    t = time.time()
    for p in paths[:2]:
        analysis.analyse_file(p, ("loudness", "spectral"))
    single = (time.time() - t) / 2
    jobs = cfg["analysis"]["jobs"]
    t = time.time()
    with ProcessPoolExecutor(jobs) as pool:
        list(pool.map(analysis.analyse_file, paths, [("loudness", "spectral")] * len(paths)))
    parallel = time.time() - t
    print(f"loudness+DR+true peak+spectral: {single:.1f} s per 4-minute track on one core "
          f"({single / 4:.2f} s per audio minute); {len(paths) / parallel * 3600:.0f} tracks/hour on {jobs} workers")
    t = time.time()
    analysis.analyse_file(paths[0], ("musical",))
    print(f"musical (BPM + key): {time.time() - t:.1f} s per track on one core")

    long_path = work / "long.flac"
    with sf.SoundFile(long_path, "w", 96000, 2, subtype="PCM_24") as fh:
        for _ in range(a.long_minutes):
            fh.write(noise(60, 96000))
    size_mb = long_path.stat().st_size / 2**20
    with ProcessPoolExecutor(1) as pool:
        rss = pool.submit(peak_rss_of, str(long_path), ("loudness", "spectral")).result()
    whole = a.long_minutes * 60 * 96000 * 2 * 4 / 2**20
    print(f"memory: {a.long_minutes}-minute 24/96 file ({size_mb:.0f} MB) analysed with {rss:.0f} MB peak "
          f"(loading it whole as float32 alone would need {whole:.0f} MB)")
    store.close()


if __name__ == "__main__":
    main()
