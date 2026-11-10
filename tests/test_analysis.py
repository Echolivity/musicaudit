"""Measurement accuracy against independent whole-file references."""
import math

import numpy as np
import pyloudnorm as pyln
import pytest
import soundfile as sf

from conftest import make_audio
from musicaudit import analysis as A


def reference_dr(data, sr):
    block, out = 3 * sr, []
    for ch in range(data.shape[1]):
        x = data[:, ch].astype(float)
        rms, pk = [], []
        for s in range(0, len(x), block):
            seg = x[s:s + block]
            rms.append(math.sqrt(2 * np.mean(seg * seg)))
            pk.append(np.abs(seg).max())
        pk.sort()
        rms.sort()
        top = rms[-max(1, round(len(rms) * 0.2)):]
        out.append(20 * math.log10(pk[-2] / math.sqrt(sum(r * r for r in top) / len(top))))
    return sum(out) / len(out)


@pytest.mark.parametrize("chunk", [1, 7])
def test_loudness_and_dr_match_references(tmp_path, chunk):
    p = make_audio(tmp_path / "a.flac", seconds=20, level_db=-8, seed=1)
    r = A.analyse_file(str(p), ("loudness",), chunk)["loudness"]
    data, sr = sf.read(p, dtype="float32")
    assert r["integrated_lufs"] == pytest.approx(pyln.Meter(sr).integrated_loudness(data), abs=0.01)
    assert r["dr"] == pytest.approx(reference_dr(data, sr), abs=0.01)
    assert r["sample_peak"] == pytest.approx(np.abs(data).max(), abs=1e-6)


def test_album_loudness_equals_gating_over_all_blocks(tmp_path):
    hists, blocks = [], []
    for i, level in enumerate((-6, -20, -10)):
        p = make_audio(tmp_path / f"{i}.flac", seconds=8 + 4 * i, level_db=level, seed=i)
        hists.append(A.analyse_file(str(p), ("loudness",))["loudness"]["hist"])
        info = sf.info(p)
        m = A.LoudnessMeter(info.samplerate, info.channels)
        for block in sf.blocks(p, blocksize=44100, dtype="float32", always_2d=True):
            m.feed(block)
        e = np.array(m.energy)
        c = np.concatenate([[0.0], np.cumsum(e)])
        blocks.append((c[4:] - c[:-4]) / 4)
    exact = A.gated_loudness(np.concatenate(blocks))
    assert A.album_loudness(hists) == pytest.approx(exact, abs=0.01)


def test_true_peak_is_exact_across_chunk_edges(tmp_path):
    sr = 44100
    n = sr * 6
    fade = np.ones(n)
    r = sr // 5
    w = np.hanning(2 * r)
    fade[:r], fade[-r:] = w[:r], w[r:]
    for f0, phase in ((sr / 4, math.pi / 4), (14332, 0.3)):
        x = (0.9 * fade * np.sin(2 * math.pi * f0 * np.arange(n) / sr + phase)).astype("float32")
        p = tmp_path / "tone.wav"
        sf.write(p, np.stack([x, x], 1), sr, subtype="FLOAT")
        res = A.analyse_file(str(p), ("loudness",), chunk_seconds=1)["loudness"]
        assert res["true_peak_db"] == pytest.approx(20 * math.log10(0.9), abs=0.02)
        assert 20 * math.log10(res["sample_peak"]) < res["true_peak_db"] - 0.5 or f0 != sr / 4


def test_loudness_range_known_steps(tmp_path):
    sr = 48000
    seg = np.sin(2 * np.pi * 1000 * np.arange(sr * 20) / sr)
    x = np.concatenate([seg * 10 ** (-10 / 20), seg * 10 ** (-30 / 20)] * 3).astype("float32")
    p = tmp_path / "steps.wav"
    sf.write(p, np.stack([x, x], 1), sr, subtype="FLOAT")
    assert A.analyse_file(str(p), ("loudness",))["loudness"]["lra"] == pytest.approx(20, abs=0.3)


def test_silence_and_tiny_files_do_not_crash(tmp_path):
    p = tmp_path / "silence.flac"
    sf.write(p, np.zeros((44100, 2), dtype="float32"), 44100)
    r = A.analyse_file(str(p), ("loudness", "spectral"))
    assert "error" not in r and r["loudness"]["integrated_lufs"] is None
    tiny = tmp_path / "tiny.flac"
    sf.write(tiny, np.zeros((100, 2), dtype="float32"), 44100)
    assert "error" not in A.analyse_file(str(tiny), ("loudness",))


def test_corrupt_file_reports_error(tmp_path):
    p = tmp_path / "broken.flac"
    p.write_bytes(b"fLaC" + b"\x00" * 200)
    assert "error" in A.analyse_file(str(p), ("loudness",))


def test_spectral_observation_is_hedged():
    seen = A.interpret_cutoff({"cutoff_hz": 16000, "drop_db": 60, "sample_rate": 44100})
    assert seen and "consistent with" in seen[0] and seen[1] < 1
    assert A.interpret_cutoff({"cutoff_hz": 21800, "drop_db": 60, "sample_rate": 44100}) is None
    assert A.interpret_cutoff({"cutoff_hz": 16000, "drop_db": 5, "sample_rate": 44100}) is None


def test_key_and_tempo_estimates_with_confidence(tmp_path):
    sr = 22050
    t = np.arange(sr * 40) / sr
    y = np.zeros_like(t)
    beat = 60 / 120
    for k, deg in enumerate([0, 5, 7, 0] * 10):          # i - iv - v - i in A minor
        s, e = int(k * 4 * beat * sr), int((k + 1) * 4 * beat * sr)
        if s >= len(t):
            break
        for iv in (0, 3 if deg != 7 else 4, 7):
            y[s:e] += 0.1 * np.sin(2 * np.pi * 220 * 2 ** ((deg + iv) / 12) * t[s:e])
    for b in np.arange(0, 40, beat):
        s = int(b * sr)
        n = min(int(0.1 * sr), len(y) - s)
        y[s:s + n] += 0.6 * np.sin(2 * np.pi * 60 * np.arange(n) / sr) * np.exp(-np.arange(n) / sr * 30)
    p = tmp_path / "song.wav"
    sf.write(p, np.stack([y, y], 1).astype("float32"), sr)
    r = A.analyse_file(str(p), ("musical",))["musical"]
    assert r["key"]["key"] == "Am" and r["key"]["camelot"] == "8A"
    assert 0 <= r["key"]["confidence"] <= 1 and 0 <= r["tempo"]["confidence"] <= 1
    assert any(abs(r["tempo"]["bpm"] * m - 120) < 6 for m in (0.5, 1, 2))
