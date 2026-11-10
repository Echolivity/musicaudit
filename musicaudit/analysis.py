"""Audio analysis with bounded memory: audio is streamed in chunks, never loaded whole.

kinds (cached separately, each with a version so algorithm changes trigger re-analysis):
  loudness  BS.1770 integrated loudness + block histogram (for exact album gain), sample
            and true peak, EBU R128 loudness range, DR (Pleasurize Music Foundation)
  spectral  frequency-cutoff heuristic (lossless files only) - an observation, not a verdict
  musical   BPM and key with heuristic confidence (optional, slow)
"""
from __future__ import annotations

import math

import numpy as np

VERSIONS = {"loudness": 1, "spectral": 1, "musical": 1}
HIST_STEP = 0.25        # LU per histogram bin used for album gating

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MAJOR_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
CAMELOT = {
    "C": "8B", "C#": "3B", "D": "10B", "D#": "5B", "E": "12B", "F": "7B", "F#": "2B", "G": "9B",
    "G#": "4B", "A": "11B", "A#": "6B", "B": "1B",
    "Cm": "5A", "C#m": "12A", "Dm": "7A", "D#m": "2A", "Em": "9A", "Fm": "4A", "F#m": "11A",
    "Gm": "6A", "G#m": "1A", "Am": "8A", "A#m": "3A", "Bm": "10A",
}


def channel_weights(channels: int) -> np.ndarray:
    if channels == 6:                       # L R C LFE Ls Rs - LFE excluded (BS.1770)
        return np.array([1, 1, 1, 0, 1.41, 1.41])
    if channels == 5:
        return np.array([1, 1, 1, 1.41, 1.41])
    return np.ones(channels)


def k_weighting(sr: int):
    import pyloudnorm as pyln
    return [(st.b, st.a, st.passband_gain) for st in pyln.Meter(sr)._filters.values()]


class LoudnessMeter:
    """Streaming meter. feed() float32 chunks of shape (n, channels), then finish()."""

    def __init__(self, sr: int, channels: int):
        from scipy.signal import lfilter
        self._lfilter = lfilter
        self.sr, self.ch = sr, channels
        self.filters = k_weighting(sr)
        self.zi = [[np.zeros(max(len(a), len(b)) - 1) for _ in range(channels)] for b, a, _ in self.filters]
        self.weights = channel_weights(channels)
        self.sub = int(round(0.1 * sr))
        self.kbuf = np.zeros((0, channels))
        self.energy = []                  # channel-weighted mean square per 100 ms
        self.samples = 0
        self.sample_peak = 0.0
        # DR: 3-second blocks per channel
        self.dr_len = 3 * sr
        self.dr_ss = np.zeros(channels)
        self.dr_pk = np.zeros(channels)
        self.dr_n = 0
        self.dr_rms, self.dr_peaks = [], []
        # true peak: 4x oversampling with overlap so chunk edges are exact
        self.tp_pad = 64
        self.tp_buf = np.zeros((self.tp_pad, channels))
        self.true_peak = 0.0

    def feed(self, x: np.ndarray):
        if not len(x):
            return
        self.samples += len(x)
        self.sample_peak = max(self.sample_peak, float(np.max(np.abs(x))))
        y = x.astype(np.float64)
        for i, (b, a, gain) in enumerate(self.filters):
            for c in range(self.ch):
                y[:, c], self.zi[i][c] = self._lfilter(b, a, y[:, c], zi=self.zi[i][c])
            y *= gain
        y = np.concatenate([self.kbuf, y])
        full = len(y) // self.sub
        if full:
            blocks = y[:full * self.sub].reshape(full, self.sub, self.ch)
            self.energy.extend(((blocks ** 2).mean(axis=1) @ self.weights).tolist())
        self.kbuf = y[full * self.sub:]
        self._dr(x)
        self._tp(x)

    def _dr(self, x):
        pos = 0
        while pos < len(x):
            take = min(self.dr_len - self.dr_n, len(x) - pos)
            seg = x[pos:pos + take].astype(np.float64)
            self.dr_ss += (seg ** 2).sum(axis=0)
            self.dr_pk = np.maximum(self.dr_pk, np.abs(seg).max(axis=0))
            self.dr_n += take
            pos += take
            if self.dr_n == self.dr_len:
                self._dr_close()

    def _dr_close(self):
        if self.dr_n:
            self.dr_rms.append(np.sqrt(2.0 * self.dr_ss / self.dr_n))
            self.dr_peaks.append(self.dr_pk.copy())
        self.dr_ss[:] = 0
        self.dr_pk[:] = 0
        self.dr_n = 0

    def _tp(self, x, final=False):
        from scipy.signal import resample_poly
        data = np.concatenate([self.tp_buf, x.astype(np.float64)])
        if final:
            data = np.concatenate([data, np.zeros((self.tp_pad, self.ch))])
        if len(data) > 2 * self.tp_pad:
            up = resample_poly(data, 4, 1, axis=0, window=("kaiser", 10.0))
            valid = up[4 * self.tp_pad: 4 * (len(data) - self.tp_pad)]
            if len(valid):
                self.true_peak = max(self.true_peak, float(np.max(np.abs(valid))))
        self.tp_buf = data[-2 * self.tp_pad:] if not final else self.tp_buf

    def finish(self) -> dict:
        self._dr_close()
        self._tp(np.zeros((0, self.ch)), final=True)
        e = np.array(self.energy)
        result = {"duration": self.samples / self.sr, "sample_rate": self.sr, "channels": self.ch,
                  "sample_peak": self.sample_peak,
                  "true_peak_db": 20 * math.log10(max(self.true_peak, self.sample_peak))
                  if max(self.true_peak, self.sample_peak) > 0 else None}
        # 400 ms gating blocks with 75 % overlap = 4 consecutive 100 ms sub-blocks
        if len(e) >= 4:
            c = np.concatenate([[0.0], np.cumsum(e)])
            blocks = (c[4:] - c[:-4]) / 4
            result["integrated_lufs"] = gated_loudness(blocks)
            result["hist"] = block_histogram(blocks)
        else:
            result["integrated_lufs"] = None
            result["hist"] = None
        result["lra"] = loudness_range(e)
        result["dr"] = dynamic_range(self.dr_rms, self.dr_peaks)
        return result


def _lufs(energy):
    return -0.691 + 10 * math.log10(energy) if energy > 0 else -math.inf


def gated_loudness(blocks: np.ndarray):
    with np.errstate(divide="ignore"):
        loud = -0.691 + 10 * np.log10(blocks)
    gated = blocks[loud > -70]
    if not len(gated):
        return None
    relative = _lufs(gated.mean()) - 10
    with np.errstate(divide="ignore"):
        final = gated[(-0.691 + 10 * np.log10(gated)) > relative]
    return _lufs(final.mean()) if len(final) else None


def block_histogram(blocks: np.ndarray) -> dict | None:
    with np.errstate(divide="ignore"):
        loud = -0.691 + 10 * np.log10(blocks)
    keep = loud > -70
    if not keep.any():
        return None
    bins = np.floor((loud[keep] + 70) / HIST_STEP).astype(int)
    uniq, inverse = np.unique(bins, return_inverse=True)
    counts = np.bincount(inverse)
    sums = np.bincount(inverse, weights=blocks[keep])
    return {"b": uniq.tolist(), "n": counts.tolist(), "e": sums.tolist()}


def album_loudness(histograms: list[dict]):
    """Integrated loudness of a whole album from per-track block histograms (BS.1770 gating)."""
    totals: dict[int, list[float]] = {}
    for h in histograms:
        if not h:
            continue
        for b, n, e in zip(h["b"], h["n"], h["e"]):
            slot = totals.setdefault(b, [0, 0.0])
            slot[0] += n
            slot[1] += e
    if not totals:
        return None
    count = sum(v[0] for v in totals.values())
    energy = sum(v[1] for v in totals.values())
    relative = _lufs(energy / count) - 10
    inc_n = inc_e = 0.0
    for b, (n, e) in totals.items():
        centre = b * HIST_STEP - 70 + HIST_STEP / 2
        if centre > relative:
            inc_n += n
            inc_e += e
    return _lufs(inc_e / inc_n) if inc_n else None


def loudness_range(energy: list | np.ndarray):
    e = np.asarray(energy)
    if len(e) < 30:
        return None
    c = np.concatenate([[0.0], np.cumsum(e)])
    short = (c[30:] - c[:-30]) / 30                      # 3 s windows, 100 ms hop
    with np.errstate(divide="ignore"):
        st = -0.691 + 10 * np.log10(short)
    st = st[st > -70]
    if not len(st):
        return None
    relative = 10 * np.log10(np.mean(10 ** (st / 10))) - 20
    st = st[st > relative]
    if len(st) < 2:
        return 0.0
    return float(np.percentile(st, 95) - np.percentile(st, 10))


def dynamic_range(rms_blocks, peak_blocks):
    if not rms_blocks:
        return None
    rms = np.array(rms_blocks)
    peaks = np.array(peak_blocks)
    values = []
    for ch in range(rms.shape[1]):
        p = np.sort(peaks[:, ch])
        second = p[-2] if len(p) > 1 else p[-1]
        r = np.sort(rms[:, ch])
        top = r[-max(1, int(round(len(r) * 0.2))):]
        rms_top = math.sqrt(float(np.mean(top ** 2)))
        if rms_top > 0 and second > 0:
            values.append(20 * math.log10(second / rms_top))
    return float(np.mean(values)) if values else None


# --------------------------------------------------------------------------
# spectral cutoff (heuristic)
# --------------------------------------------------------------------------

def spectral_cutoff(snd) -> dict:
    sr = snd.samplerate
    want = 60 * sr
    if snd.frames and snd.frames > want:
        snd.seek((snd.frames - want) // 2)
    mono = snd.read(want, dtype="float32", always_2d=True).mean(axis=1)
    n, hop = 4096, 2048
    frames = (len(mono) - n) // hop
    if frames < 10:
        return {"cutoff_hz": None, "drop_db": 0.0}
    window = np.hanning(n).astype(np.float32)
    power = np.zeros(n // 2 + 1)
    for start in range(0, frames, 128):          # small batches keep memory flat
        idx = np.arange(n)[None, :] + hop * np.arange(start, min(frames, start + 128))[:, None]
        power += (np.abs(np.fft.rfft(mono[idx] * window, axis=1)) ** 2).sum(axis=0)
    db = 10 * np.log10(power / frames + 1e-20)
    db = np.convolve(db, np.ones(9) / 9, mode="same")
    freqs = np.fft.rfftfreq(n, 1 / sr)
    reference = float(np.median(db[(freqs >= 2000) & (freqs <= 8000)]))
    loud = np.where((db > reference - 45) & (freqs < sr / 2 - 300))[0]
    if not len(loud):
        return {"cutoff_hz": None, "drop_db": 0.0}
    cutoff = float(freqs[loud[-1]])
    below = db[(freqs > cutoff - 1500) & (freqs < cutoff - 500)]
    above = db[(freqs > cutoff + 500) & (freqs < cutoff + 1500)]
    drop = float(below.mean() - above.mean()) if len(below) and len(above) else 0.0
    return {"cutoff_hz": cutoff, "drop_db": drop, "sample_rate": sr}


def interpret_cutoff(result: dict):
    """(observation, confidence) or None. Never a verdict: some genuine recordings look like this."""
    cutoff, drop, sr = result.get("cutoff_hz"), result.get("drop_db", 0), result.get("sample_rate", 0)
    if cutoff is None or drop < 25:
        return None
    if sr >= 88200 and cutoff <= 26000:
        return f"content stops at {cutoff / 1000:.1f} kHz in a {sr / 1000:g} kHz file: consistent with upsampled CD-quality audio", 0.7
    if sr < 44100:
        return None
    if cutoff <= 17200:
        return f"sharp cutoff at {cutoff / 1000:.1f} kHz: consistent with a ~128 kbps lossy source", 0.7
    if cutoff <= 19700:
        return f"sharp cutoff at {cutoff / 1000:.1f} kHz: consistent with a 160-256 kbps lossy source", 0.5
    if cutoff <= 20600:
        return f"sharp cutoff at {cutoff / 1000:.1f} kHz: possibly a high-bitrate lossy source", 0.3
    return None


# --------------------------------------------------------------------------
# musical analysis (optional)
# --------------------------------------------------------------------------

def _middle_mono(snd, seconds):
    sr = snd.samplerate
    want = seconds * sr
    if snd.frames and snd.frames > want:
        snd.seek((snd.frames - want) // 2)
    return snd.read(want, dtype="float32", always_2d=True).mean(axis=1), sr


def estimate_tempo(y, sr) -> dict:
    import librosa
    hop = 512
    onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    tempo = float(np.atleast_1d(librosa.feature.tempo(onset_envelope=onset, sr=sr, hop_length=hop))[0])
    # stability: tempo of each third of the excerpt
    seg_tempos = []
    for part in np.array_split(onset, 3):
        if len(part) > 200:
            seg_tempos.append(float(np.atleast_1d(
                librosa.feature.tempo(onset_envelope=part, sr=sr, hop_length=hop))[0]))
    agree = [abs(t - tempo) / tempo < 0.03 for t in seg_tempos] if tempo else []
    octave = [any(abs(t - tempo * r) / (tempo * r) < 0.03 for r in (0.5, 2.0)) for t in seg_tempos] if tempo else []
    agreement = sum(agree) / len(agree) if agree else 0.0
    # pulse clarity: tempogram strength at the tempo against the median strength
    tg = librosa.feature.tempogram(onset_envelope=onset, sr=sr, hop_length=hop).mean(axis=1)
    bpms = librosa.tempo_frequencies(len(tg), sr=sr, hop_length=hop)
    ok = np.isfinite(bpms) & (bpms >= 30) & (bpms <= 300)
    strength = tg[ok][np.argmin(np.abs(bpms[ok] - tempo))] if tempo and ok.any() else 0
    median = float(np.median(tg[ok])) if ok.any() else 0
    clarity = float(np.clip((strength / median - 1) / 3, 0, 1)) if median > 0 else 0.0
    confidence = round(0.6 * agreement + 0.4 * clarity, 3)
    if any(octave):
        confidence = round(confidence * 0.7, 3)
    return {"bpm": round(tempo, 1), "confidence": confidence, "segment_bpms": [round(t, 1) for t in seg_tempos],
            "octave_ambiguous": any(octave), "pulse_clarity": round(clarity, 3)}


def estimate_key(y, sr) -> dict:
    import librosa
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
    if not np.any(chroma):
        return {"key": None, "confidence": 0.0}
    scores = []
    for tonic in range(12):
        for profile, suffix in ((MAJOR_PROFILE, ""), (MINOR_PROFILE, "m")):
            r = float(np.corrcoef(chroma, np.roll(profile, tonic))[0, 1])
            scores.append((r if np.isfinite(r) else -1.0, NOTE_NAMES[tonic] + suffix))
    scores.sort(reverse=True)
    (r1, k1), (r2, k2) = scores[0], scores[1]
    confidence = float(np.clip((r1 - r2) / 0.15, 0, 1) * np.clip(r1 / 0.8, 0, 1))
    return {"key": k1, "camelot": CAMELOT.get(k1), "confidence": round(confidence, 3),
            "correlation": round(r1, 3), "runner_up": k2, "runner_up_correlation": round(r2, 3)}


def musical(snd) -> dict:
    import librosa
    y, sr = _middle_mono(snd, 240)
    if sr != 22050:
        y = librosa.resample(y, orig_sr=sr, target_sr=22050)
    return {"tempo": estimate_tempo(y, 22050), "key": estimate_key(y, 22050)}


# --------------------------------------------------------------------------
# worker entry point
# --------------------------------------------------------------------------

def analyse_file(path: str, kinds: tuple, chunk_seconds: int = 10) -> dict:
    import soundfile as sf
    out = {}
    try:
        with sf.SoundFile(path) as snd:
            if "loudness" in kinds:
                meter = LoudnessMeter(snd.samplerate, snd.channels)
                for block in snd.blocks(blocksize=chunk_seconds * snd.samplerate, dtype="float32", always_2d=True):
                    meter.feed(block)
                out["loudness"] = meter.finish()
            if "spectral" in kinds:
                snd.seek(0)
                out["spectral"] = spectral_cutoff(snd)
            if "musical" in kinds:
                snd.seek(0)
                out["musical"] = musical(snd)
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out
