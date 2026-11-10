"""Shared fixtures: generated test audio (never your real library) and a fake web."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import urllib.error
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from musicaudit.config import load_config  # noqa: E402
from musicaudit.store import Store  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    c = load_config(None)
    c["database"] = str(tmp_path / "test.db")
    c["analysis"]["jobs"] = 2
    c["providers"]["contact"] = "https://example.invalid/test"
    c["providers"]["acoustid_key"] = ""
    return c


@pytest.fixture
def store(cfg):
    s = Store(cfg["database"])
    yield s
    s.close()


def make_audio(path: Path, seconds=3.0, fmt=None, level_db=-12.0, seed=0, sr=None) -> Path:
    """Broadband noise with a slow envelope: behaves like music for loudness/DR purposes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = fmt or path.suffix.lstrip(".")
    sr = sr or (48000 if fmt == "opus" else 44100)
    rng = np.random.default_rng(seed)
    n = int(sr * seconds)
    env = 10 ** ((level_db + 4 * np.sin(2 * np.pi * np.arange(n) / sr / 3)) / 20)
    x = (rng.standard_normal((n, 2)) * 0.25 * env[:, None]).clip(-1, 1).astype("float32")
    kwargs = {"flac": {}, "mp3": {"format": "MP3", "subtype": "MPEG_LAYER_III"},
              "opus": {"format": "OGG", "subtype": "OPUS"}, "wav": {}}[fmt]
    sf.write(path, x, sr, **kwargs)
    return path


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_hashes(root) -> dict:
    return {str(p.relative_to(root)): sha(p) for p in sorted(Path(root).rglob("*")) if p.is_file()}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeWeb:
    """Callable stand-in for urllib.request.urlopen. Routes match on URL prefix."""

    def __init__(self):
        self.routes = []          # (prefix, handler(url) -> (status, body, headers))
        self.calls = []

    def route(self, prefix, handler):
        self.routes.insert(0, (prefix, handler))

    def json(self, prefix, obj):
        self.route(prefix, lambda url: (200, json.dumps(obj).encode(), {}))

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        for prefix, handler in self.routes:
            if url.startswith(prefix):
                status, body, headers = handler(url)
                if status != 200:
                    raise urllib.error.HTTPError(url, status, "error", headers, None)
                return FakeResponse(body)
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)


class FakeTime:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


@pytest.fixture
def web():
    return FakeWeb()


@pytest.fixture
def faketime():
    return FakeTime()
