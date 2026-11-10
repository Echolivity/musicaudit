"""Web data sources with per-host rate limiting, retries with back-off, and a local response cache.

  MusicBrainz            authoritative release/recording metadata (JSON web service)
  AcoustID + fpcalc      identify recordings by audio fingerprint
  Cover Art Archive      front covers for MusicBrainz releases (thumbnails only)
  LRCLIB                 synced / plain lyrics
"""
from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__


class ProviderError(Exception):
    pass


class Http:
    def __init__(self, store, cfg, opener=None, sleep=time.sleep, clock=time.monotonic):
        p = cfg["providers"]
        contact = p.get("contact") or "https://github.com/"
        self.user_agent = f"musicaudit/{__version__} ( {contact} )"
        self.store = store
        self.rates = p["rate_limits"]
        self.timeout = p["timeout"]
        self.retries = p["max_retries"]
        self.ttl = p["cache_days"] * 86400
        self.negative_ttl = p["negative_cache_days"] * 86400
        self.opener = opener or urllib.request.urlopen
        self.sleep, self.clock = sleep, clock
        self._last: dict[str, float] = {}
        self.stats = {"requests": 0, "cache_hits": 0, "retries": 0}

    def _throttle(self, host):
        rate = next((r for h, r in self.rates.items() if host == h or host.endswith("." + h)), 2.0)
        wait = self._last.get(host, -1e9) + 1.0 / rate - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last[host] = self.clock()

    def get(self, url, params=None, *, cache="all", cache_key_exclude=()):
        """Return (status, body). cache: 'all' | 'negative' (only cache 'not found') | 'none'."""
        query = urllib.parse.urlencode(params or {}, safe="+", quote_via=urllib.parse.quote)
        full = f"{url}?{query}" if query else url
        key_params = {k: v for k, v in (params or {}).items() if k not in cache_key_exclude}
        key = url + "?" + urllib.parse.urlencode(sorted(key_params.items()))
        if cache != "none":
            hit = self.store.cache_get(key)
            if hit:
                self.stats["cache_hits"] += 1
                return hit
        host = urllib.parse.urlsplit(url).hostname or ""
        last_error = None
        for attempt in range(self.retries + 1):
            self._throttle(host)
            self.stats["requests"] += 1
            request = urllib.request.Request(full, headers={"User-Agent": self.user_agent,
                                                            "Accept": "application/json"})
            try:
                with self.opener(request, timeout=self.timeout) as resp:
                    body = resp.read()
                if cache == "all":
                    self.store.cache_put(key, 200, body, self.ttl)
                return 200, body
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    if cache != "none":
                        self.store.cache_put(key, 404, b"", self.negative_ttl)
                    return 404, b""
                if exc.code in (429, 500, 502, 503, 504):
                    last_error = exc
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else \
                        min(60.0, 2 ** attempt + random.random())
                else:
                    raise ProviderError(f"{host}: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = exc
                delay = min(60.0, 2 ** attempt + random.random())
            if attempt < self.retries:
                self.stats["retries"] += 1
                self.sleep(delay)
        raise ProviderError(f"{host}: giving up after {self.retries + 1} attempts ({last_error})")

    def json(self, url, params=None, **kw):
        status, body = self.get(url, params, **kw)
        return json.loads(body) if status == 200 and body else None


def _lucene(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def _terms(text: str) -> str:
    """Words for a non-phrase query, with every Lucene operator character escaped."""
    return _LUCENE_SPECIAL.sub(r"\\\1", text)


class MusicBrainz:
    BASE = "https://musicbrainz.org/ws/2"

    def __init__(self, http: Http):
        self.http = http

    def search_releases(self, artist, album, limit=10, loose=False) -> list[dict]:
        if loose:     # words in any order, extra or missing words allowed; results are checked track by track
            query = f"release:({_terms(album)}) AND artist:({_terms(artist)})"
        else:
            query = f'release:"{_lucene(album)}" AND artist:"{_lucene(artist)}"'
        data = self.http.json(f"{self.BASE}/release/", {"query": query, "fmt": "json", "limit": limit})
        return (data or {}).get("releases", [])

    def release(self, mbid) -> dict | None:
        return self.http.json(f"{self.BASE}/release/{mbid}",
                              {"inc": "recordings+artist-credits+release-groups+media+labels", "fmt": "json"})

    def release_group_genres(self, rgid) -> list[dict]:
        data = self.http.json(f"{self.BASE}/release-group/{rgid}", {"inc": "genres", "fmt": "json"})
        return (data or {}).get("genres", [])


class AcoustID:
    URL = "https://api.acoustid.org/v2/lookup"

    def __init__(self, http: Http, cfg):
        self.http = http
        self.key = cfg["providers"]["acoustid_key"]
        self.fpcalc = shutil.which(cfg["providers"]["fpcalc"]) or shutil.which("fpcalc")

    @property
    def available(self):
        return bool(self.key and self.fpcalc)

    def fingerprint(self, path) -> tuple[float, str]:
        out = subprocess.run([self.fpcalc, "-json", "-length", "120", str(path)],
                             capture_output=True, text=True, timeout=180)
        if out.returncode != 0:
            raise ProviderError(f"fpcalc failed: {out.stderr.strip()[:200]}")
        data = json.loads(out.stdout)
        return float(data["duration"]), data["fingerprint"]

    def lookup(self, duration, fingerprint) -> list[dict]:
        data = self.http.json(self.URL, {"client": self.key, "duration": int(duration),
                                         "fingerprint": fingerprint, "meta": "recordings+releaseids",
                                         "format": "json"}, cache_key_exclude=("client",))
        if not data or data.get("status") != "ok":
            raise ProviderError(f"AcoustID: {(data or {}).get('error', {}).get('message', 'no response')}")
        return data.get("results", [])


class CoverArt:
    BASE = "https://coverartarchive.org"

    def __init__(self, http: Http, cfg):
        self.http = http
        self.sizes = cfg["artwork"]["sizes"]
        self.max_bytes = cfg["artwork"]["max_bytes"]

    def front(self, release_id, release_group_id=None):
        """(bytes, url) of the first available thumbnail, or (None, reason)."""
        for kind, mbid in (("release", release_id), ("release-group", release_group_id)):
            if not mbid:
                continue
            for size in self.sizes:
                url = f"{self.BASE}/{kind}/{mbid}/front-{size}"
                status, body = self.http.get(url, cache="negative")
                if status == 200 and body:
                    if len(body) > self.max_bytes:
                        return None, f"cover larger than {self.max_bytes} bytes"
                    return body, url
        return None, "no cover on Cover Art Archive"


class Lrclib:
    BASE = "https://lrclib.net/api"

    def __init__(self, http: Http):
        self.http = http

    def find(self, artist, title, album, duration) -> tuple[dict | None, str]:
        params = {"artist_name": artist, "track_name": title, "duration": round(duration)}
        if album:
            params["album_name"] = album
        hit = self.http.json(f"{self.BASE}/get", params)
        if hit:
            return hit, "exact match on artist, title, album and duration"
        results = self.http.json(f"{self.BASE}/search", {"artist_name": artist, "track_name": title}) or []
        close = [r for r in results if r.get("duration") and abs(r["duration"] - duration) <= 2]
        if not close:
            return None, "not found"
        best = next((r for r in close if r.get("syncedLyrics")), close[0])
        return best, "search match on artist and title, duration within 2 s"
