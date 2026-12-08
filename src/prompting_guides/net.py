"""HTTP for one run: conditional requests, retries, and each URL downloaded at most once."""

import gzip
import hashlib
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("prompting_guides")

USER_AGENT = "prompting-guides/0.1 (+personal offline docs mirror)"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_WAITS = (2, 8)  # seconds before the second and third attempt
MAX_RETRY_AFTER = 30


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)  # names in lower case
    changed: bool = True  # False when the body is the copy an earlier call saved

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")


def _decode(body: bytes, encoding: str) -> bytes:
    """Some hosts compress even when not asked to (QwenCloud's llms.txt arrives as gzip)."""
    encoding = encoding.strip().lower()
    if encoding == "gzip" or body[:2] == b"\x1f\x8b":
        return gzip.decompress(body)
    if encoding == "deflate":
        return zlib.decompress(body)
    return body


def get(url: str, *, etag: str = "", modified: str = "", timeout: float = 30, sleep=time.sleep) -> Response:
    """One GET. 429 and 5xx are retried after a pause (the server's Retry-After when it gives one)."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip",
        "Accept": "text/markdown, text/plain;q=0.9, text/html;q=0.8, */*;q=0.5",
    }
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                found = {k.lower(): v for k, v in resp.headers.items()}
                return Response(resp.status, _decode(resp.read(), found.get("content-encoding", "")), found)
        except urllib.error.HTTPError as exc:
            found = {k.lower(): v for k, v in (exc.headers or {}).items()}
            if exc.code not in RETRY_STATUS or attempt == len(RETRY_WAITS):
                return Response(exc.code, exc.read() or b"", found)
            wait = RETRY_WAITS[attempt]
            if found.get("retry-after", "").isdigit():
                wait = min(int(found["retry-after"]), MAX_RETRY_AFTER)
            log.info("%s: HTTP %s, retrying in %s s", url, exc.code, wait)
            sleep(wait)
    raise AssertionError("unreachable")


def validators(resp: Response) -> dict:
    return {
        k: v
        for k, v in (("etag", resp.headers.get("etag", "")), ("modified", resp.headers.get("last-modified", "")))
        if v
    }


class Fetcher:
    """One run's requests.

    `state` holds what earlier runs saved about indexes, signals and alias sources, {"resources":
    {url: ...}}, and is updated in place. A URL already downloaded in this run is answered from
    memory, so an index polled as a change signal is not downloaded again for discovery or alias
    resolution.

    Pages keep their copy in the pack, and the pack's index keeps each copy's validators: `page()`
    sends the ones the caller passes and may return 304 with no body. Indexes, signals and alias
    sources have no other copy, so `resource()` keeps their bodies in `cache_dir` and always returns
    one.
    """

    def __init__(self, state: dict | None = None, cache_dir: Path | None = None, json_pages: dict | None = None):
        state = state if state is not None else {}
        self.resources: dict = state.setdefault("resources", {})
        self.cache_dir = cache_dir
        self.json_pages: dict = json_pages or {}  # the manifest's [discovery.json_pages], for `pages.get_page`
        self._seen: dict[str, tuple[Response, str]] = {}
        self._lock = threading.Lock()

    def _get(self, url: str, kind: str, saved: dict) -> Response:
        with self._lock:
            seen = self._seen.get(url)
        if seen and (seen[0].status != 304 or seen[1] == kind):  # a 304 only speaks for its own copy
            return seen[0]
        resp = get(url, etag=saved.get("etag", ""), modified=saved.get("modified", ""))
        with self._lock:
            self._seen[url] = (resp, kind)
        return resp

    def page(self, url: str, saved: dict | None = None) -> Response:
        """A page for the pack. `saved` holds the validators of the caller's copy, if it has a good
        one; 304 means that copy is current."""
        return self._get(url, "page", saved or {})

    def _cache_file(self, url: str) -> Path | None:
        return self.cache_dir / hashlib.sha256(url.encode()).hexdigest()[:32] if self.cache_dir else None

    def resource(self, url: str) -> Response:
        """An index, signal or alias source; status 200 always comes with a body.

        `changed` is False when the body is the one an earlier call saved (a 304, or the same bytes
        again); a first download counts as changed."""
        cache = self._cache_file(url)
        cached = cache.read_bytes() if cache and cache.exists() else None
        resp = self._get(url, "resource", self.resources.get(url, {}) if cached is not None else {})
        if resp.status == 304 and cached is not None:
            # A 304 carries no content type; the cached body keeps the one it arrived with.
            headers = resp.headers | {"content-type": self.resources.get(url, {}).get("content_type", "")}
            return Response(200, cached, headers, changed=False)
        if resp.status != 200:
            return resp
        if cached == resp.body:
            return Response(200, resp.body, resp.headers, changed=False)
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_name(f".{cache.name}.tmp")
            tmp.write_bytes(resp.body)
            os.replace(tmp, cache)
            self.resources[url] = (
                self.resources.get(url, {})
                | {"etag": "", "modified": "", "content_type": resp.content_type}
                | validators(resp)
            )
        return resp
