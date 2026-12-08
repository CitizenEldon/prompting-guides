"""Manifest, discovery, verbatim fetching, the installed pack, its index and change watching."""

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .net import USER_AGENT, Fetcher, Response, validators  # noqa: F401 - USER_AGENT is used by embedding apps

log = logging.getLogger("prompting_guides")

# DATA holds manifest.toml and skill/; it is the repository unless an embedding app ships them elsewhere.
REPO = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("PROMPTING_GUIDES_DATA") or (
    REPO if (REPO / "manifest.toml").exists() else Path(sys.prefix) / "share" / "prompting-guides"))
MANIFEST = DATA / "manifest.toml"
SKILL_HEAD = DATA / "skill" / "SKILL.head.md"
PACK = Path(os.environ.get("PROMPTING_GUIDES_PACK", Path.home() / ".agents" / "skills" / "prompting-guides"))
STATE = Path(os.environ.get("PROMPTING_GUIDES_STATE",
                            Path.home() / "Library" / "Application Support" / "prompting-guides" / "state.json"))
LOGS = Path.home() / "Library" / "Logs" / "prompting-guides"
FULL_REFRESH_EVERY = timedelta(hours=24)
STALE_NOTICE_AFTER = timedelta(hours=24)
INDEX_DEPTH = 3  # an index may list section indexes (ElevenLabs nests them)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Page:
    lab: str
    slug: str
    title: str
    url: str
    kind: str = "general"  # general | model | effort | agent-env | chat-app | image | video | audio | models
    models: list[str] = field(default_factory=list)  # model ids this page is specific to; [] = whole lab
    surfaces: list[str] = field(default_factory=list)  # e.g. chatgpt, codex, claude-code; [] = any
    select: str = ""  # CSS selector for the main content of an HTML page
    discovered: bool = False

    @property
    def file(self) -> str:
        return f"{self.lab}/{self.slug}.md"


@dataclass
class Lab:
    id: str
    name: str
    signals: list[str] = field(default_factory=list)  # small pages to poll for changes
    indexes: list[str] = field(default_factory=list)  # llms.txt-style Markdown indexes used for discovery
    discover: list[str] = field(default_factory=list)  # URL regexes in the indexes that are prompting pages
    ignore: list[str] = field(default_factory=list)  # URL regexes never to add (e.g. retired models' pages)
    discover_kind: str = "model"
    model_from: list[str] = field(default_factory=list)  # regexes; group 1 + model_prefix = model id
    model_prefix: str = ""
    notes: str = ""  # e.g. "No official prompting guide; closest material: ..."


@dataclass
class Model:
    id: str
    lab: str
    name: str
    aliases: list[str] = field(default_factory=list)
    modality: str = "text"  # text | image | video | audio


@dataclass
class Manifest:
    labs: list[Lab]
    pages: list[Page]
    models: list[Model]
    aliases: dict[str, dict]
    discovery: dict = field(default_factory=dict)  # ignore rules for every lab; extra official places
    environments: dict[str, dict] = field(default_factory=dict)  # where prompts run: id -> lab, name
    classification: dict = field(default_factory=dict)  # the model that classifies pages


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """Each [[lab]] holds its own `pages` and `models` arrays (one inline table per line)."""
    data = tomllib.loads(path.read_text())
    labs, pages, models = [], [], []

    def known(cls, raw: dict) -> dict:  # a newer manifest may carry keys this version doesn't read
        return {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}

    for raw in data.get("lab", []):
        raw = dict(raw)
        lab_pages, lab_models = raw.pop("pages", []), raw.pop("models", [])
        labs.append(Lab(**known(Lab, raw)))
        pages += [Page(**known(Page, p | {"lab": raw["id"]})) for p in lab_pages]
        models += [Model(**known(Model, m | {"lab": raw["id"]})) for m in lab_models]
    return Manifest(labs=labs, pages=pages, models=models, aliases=data.get("alias", {}),
                    discovery=data.get("discovery", {}), environments=data.get("environment", {}),
                    classification=data.get("classification", {}))


def primary_guides(manifest: Manifest) -> set[tuple[str, str]]:
    """(lab, slug) of each lab's primary guides: the pages the manifest lists as its general or
    model guides, and for a lab with neither, the image, video and audio guides it lists. They are
    labelled by the stronger model and their sections stay whole. The owner adjusts the list with
    `primary_add` and `primary_remove` ("lab/slug" names) in the manifest's [classification] table."""
    out = set()
    for lab in manifest.labs:
        pages = [p for p in manifest.pages if p.lab == lab.id]
        mine = [p for p in pages if p.kind in ("general", "model")] or [
            p for p in pages if p.kind in ("image", "video", "audio")]
        out |= {(p.lab, p.slug) for p in mine}
    cfg = manifest.classification
    out |= {tuple(name.split("/", 1)) for name in cfg.get("primary_add", [])}
    return out - {tuple(name.split("/", 1)) for name in cfg.get("primary_remove", [])}


# --- pages ------------------------------------------------------------------------------------

def html_to_md(html: str, select: str = "") -> str:
    """Convert a page's main content to Markdown without rewording it."""
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer"]):
        tag.decompose()
    node = soup.select_one(select) if select else (soup.find("article") or soup.find("main") or soup.body)
    if node is None:
        raise ValueError(f"no content matched {select!r}")
    md = markdownify(str(node), heading_style="ATX")
    out, blank = [], 0
    for line in (ln.rstrip() for ln in md.splitlines()):
        blank = blank + 1 if not line else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip() + "\n"


class Gone(Exception):
    """The page no longer exists (404/410)."""


# A section a lab serves only through JavaScript can still be read where the lab publishes its
# text as JSON: one listing of the pages, and one file of content blocks per page. The manifest
# names the three addresses per lab under [discovery.json_pages] (Google AI Studio's Learn pages).
JSON_HEADINGS = ("sectionLabel", "headline", "sectionTitle", "header", "title", "heading", "stepLabel", "question")
JSON_CODE = ("code", "codeSnippet", "promptText", "quote")
JSON_SKIP = re.compile(r"^_|(Url|Src|Color|Icon|Style|Size|Layout|Theme|Variant|Position|Initials|CtaText)$|^(type|variant|"
                       r"layout|icon|src|url|id|width|key|slotKey|mediaType|mimeType|objectFit|language|calloutType|"
                       r"headingLevel|zone|html|xHandle|initials|bundledSlug|placeholder|playText|remixText|ctaText|"
                       r"viewAllText|linkText|name|role|author|authorName|authorRole|publishDate|lastUpdated|readTime|"
                       r"buildTime|difficulty|videoId)$")


def json_to_md(doc: dict) -> str:
    """The text of a page published as JSON content blocks, in order and unreworded: headings,
    paragraphs (their HTML as Markdown), tables, and code and example prompts in fences."""
    from markdownify import markdownify

    def prose(value: str) -> str:
        return markdownify(value, heading_style="ATX").strip() if "<" in value else value.strip()

    def table(columns: list, rows: list) -> str:
        ids = [c.get("id", c.get("label")) if isinstance(c, dict) else c for c in columns]
        labels = [c.get("label", "") if isinstance(c, dict) else c for c in columns]
        cells = [[r.get("cells", r).get(i, "") for i in ids] if isinstance(r, dict) else r for r in rows]
        line = lambda row: "| " + " | ".join(prose(str(c)).replace("\n", " ").replace("|", "\\|") for c in row) + " |"
        return "\n".join([line(labels), "|" + " --- |" * len(ids)] + [line(row) for row in cells])

    def rank(node: dict, key: str) -> int:  # a block's headings come first, its nested blocks last
        return 0 if key in JSON_HEADINGS else 2 if isinstance(node[key], (list, dict)) else 1

    def walk(node, out: list[str]) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, out)
        elif isinstance(node, dict):
            tabular = isinstance(node.get("columns"), list) and isinstance(node.get("rows"), list)
            keys = [k for k in node if not JSON_SKIP.search(k) and not (tabular and k == "columns")]
            for k in sorted(keys, key=lambda k: rank(node, k)):
                value = node[k]
                if tabular and k == "rows":
                    out.append(table(node["columns"], value))
                elif not isinstance(value, str):
                    walk(value, out)
                elif not value.strip():
                    continue
                elif k in JSON_HEADINGS:
                    deeper = node.get("headingLevel") == "h3" or node.get("headingStyle") == "subhead"
                    marks = "#" if k == "headline" else "###" if deeper else "##"
                    out.append(f"{marks} " + prose(value).replace("\n", " "))
                elif k in JSON_CODE:
                    fence = "````" if "```" in value else "```"
                    language = node.get("language", "text") if k == "code" else "text"
                    out.append(f"{fence}{language}\n{value.strip()}\n{fence}")
                else:
                    out.append(prose(value))

    out: list[str] = []
    walk(doc.get("modules", []), out)
    return "\n\n".join(out).strip() + "\n"


def get_page(fetcher: Fetcher, url: str, saved: dict | None = None) -> Response:
    """`fetcher.page`, except that a page of a JSON-published section is read from the lab's JSON
    file and returned as Markdown under the address a reader would open."""
    for spec in fetcher.json_pages.values():
        prefix = spec["address"].split("{slug}")[0]
        address = re.split(r"[?#]", url)[0].rstrip("/").removesuffix(".md") + "/"
        if not address.startswith(prefix):
            continue
        slug = address[len(prefix):].strip("/") or "index"  # the section's own front page
        listing = fetcher.resource(spec["index"])
        entry = json.loads(listing.text).get("pages", {}).get(slug) if listing.status == 200 else None
        if listing.status != 200:
            return Response(listing.status)
        if not entry:
            return Response(404)
        resp = fetcher.page(spec["content"].format(id=entry["contentId"]), saved)
        if resp.status != 200:
            return resp
        return Response(200, json_to_md(json.loads(resp.text)).encode(), resp.headers | {"content-type": "text/markdown"})
    return fetcher.page(url, saved)


NOT_THE_PAGE = re.compile(r"^\s*(?:#+\s*)?(sign in|log in|access denied|just a moment|attention required|page not found|"
                          r"too many requests|service unavailable|(error|404|403)\s*$)", re.I)
HEADING_LINE = re.compile(r"^#{1,6}\s+\S")


def headings(text: str) -> int:
    """Headings outside code fences."""
    count, fence = 0, ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]).strip():
                fence = ""
        elif m := re.match(r"(`{3,}|~{3,})", stripped):
            fence = m.group(1)
        elif HEADING_LINE.match(line):
            count += 1
    return count


def broken(raw: str, text: str, is_html: bool, previous: str | None) -> str:
    """Why a 200 response is not the page: an HTML shell where Markdown is published, a sign-in or
    error page, or a body that has lost most of its headings. '' when it looks like the page."""
    if is_html:
        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
        title = m.group(1) if m else ""
    else:
        if raw.lstrip()[:100].lower().startswith(("<!doctype html", "<html")):
            return "an HTML page where Markdown was expected"
        title = next((ln for ln in text.splitlines() if ln.strip() and not ln.startswith("---")), "")
    if NOT_THE_PAGE.search(title):
        return f"looks like a sign-in or error page ({title.strip()[:60]!r})"
    if previous:
        before, now = headings(previous), headings(text)
        if before >= 4 and now < before / 2:
            return f"lost its headings ({before} before, {now} now)"
    return ""


def fetch_page(page: Page, fetcher: Fetcher, saved: dict | None = None, previous: str | None = None):
    """Return (markdown, content type, response) for one page, verbatim; None when the saved copy,
    whose validators are in `saved`, is current (HTTP 304). `previous` is the last good copy: a
    response that looks broken beside it is an error, so the caller keeps that copy."""
    resp = get_page(fetcher, page.url, saved)
    if resp.status == 304:
        return None
    if resp.status in (404, 410):
        raise Gone(f"{page.url}: HTTP {resp.status}")
    if resp.status != 200:
        raise RuntimeError(f"{page.url}: HTTP {resp.status}")
    text = resp.text
    is_html = "html" in resp.content_type or bool(page.select)
    if is_html:
        text = html_to_md(text, page.select)
    if len(text.strip()) < 300:
        raise RuntimeError(f"{page.url}: only {len(text)} chars; JavaScript-only page or wrong URL")
    if why := broken(resp.text, text, is_html, previous):
        raise RuntimeError(f"{page.url}: {why}")
    if previous and len(text) < len(previous) / 2:  # a size change alone is accepted
        log.warning("%s shrank from %s to %s chars", page.url, len(previous), len(text))
    return text, resp.content_type, resp


# --- discovery --------------------------------------------------------------------------------

# Text that changes between fetches without the guidance changing: relative timestamps, image
# addresses (help.openai.com serves a different image variant on each request) and tab anchors.
# It stays in the saved file; it is only left out when deciding whether a page changed.
VOLATILE = re.compile(r"^\s*(Updated|Last updated):?\s.*\b(ago|yesterday|today|just now|last (week|month|year))\b.*$",
                      re.I | re.M)
IMAGE_URL = re.compile(r"(!\[[^\]]*\]\()[^)\s]+(\))")
TAB_ANCHOR = re.compile(r"\(#tab-panel-\d+\)")  # renumbered whenever antigravity.google is rebuilt
GENERIC_SLUGS = {"migration-guide", "prompting", "overview", "index", "best-practices", "readme"}


def content_hash(text: str) -> str:
    return hashlib.sha256(VOLATILE.sub("", TAB_ANCHOR.sub("()", IMAGE_URL.sub(r"\1\2", text))).encode()).hexdigest()


def slug_from_url(url: str) -> str:
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    parts = [p.removesuffix(".md").removesuffix(".html") for p in path.split("/")]
    last = parts[-1]
    if last.lower() in GENERIC_SLUGS and len(parts) > 1:
        last = f"{last}-{parts[-2]}"
    return re.sub(r"[^a-z0-9.-]+", "-", last.lower()).strip("-")


# --- state ------------------------------------------------------------------------------------

def load_state() -> dict:
    """Watcher state: HTTP validators, the last full refresh, and what has been notified."""
    try:
        state = json.loads(STATE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("http", {})
    state.setdefault("last_full", "")
    state.setdefault("notified", {})
    return state


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    write_if_changed(STATE, json.dumps(state, indent=2) + "\n")


def fetcher_for(state: dict) -> Fetcher:
    """The run's fetcher; bodies of indexes and signals are cached beside the state file."""
    return Fetcher(state["http"], STATE.parent / f"{STATE.stem}-cache")


def write_if_changed(path: Path, text: str) -> bool:
    """Write atomically (temporary file, then rename), and only when the content differs."""
    try:
        if path.read_text() == text:
            return False
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return True


# --- pack -------------------------------------------------------------------------------------

def read_index(pack: Path = PACK) -> dict:
    try:
        return json.loads((pack / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"pages": []}


def refresh(labs: list[str] | dict[str, str] | None = None, pack: Path = PACK, manifest: Manifest | None = None,
            progress=None, workers: int = 4, fetcher: Fetcher | None = None, decide=None) -> list[dict]:
    """Discover and fetch pages for the given labs (default all) into the pack; rebuild its index.

    `labs` is a list of lab ids, or {lab id: mode}: "all" checks every page (a conditional request
    where the server supports one), "new" runs discovery and fetches only pages without a good copy
    (new ones, and ones whose last fetch failed).

    Discovery keeps the pack's ledger: every candidate address with the decision about it. Manifest
    rules decide what they can; `decide(lab, candidates, keys, ledger)` is asked about the rest (the
    classification model), and without it they stay pending and are not fetched.

    Labs are fetched in parallel (`workers`). `progress(lab, done, total, failed)` is called as each
    lab starts and after each page. Returns one report row per page: new / changed / unchanged /
    removed / failed.
    """
    from . import discovery

    manifest = manifest or load_manifest()
    fetcher = fetcher or Fetcher()
    fetcher.json_pages = manifest.discovery.get("json_pages", {})
    if labs is None:
        labs = [lab.id for lab in manifest.labs]
    modes = labs if isinstance(labs, dict) else dict.fromkeys(labs, "all")
    old = read_index(pack)
    old_index = {(p["lab"], p["slug"]): p for p in old.get("pages", [])}
    entries = {k: v for k, v in old_index.items() if k[0] not in modes}  # untouched labs keep their rows
    old_failing = {(f["lab"], f["what"]): f for f in old.get("failing", [])}
    ledger, ledger_lock = discovery.read_ledger(pack), threading.Lock()
    failing = [f for f in old_failing.values() if f["lab"] not in modes]

    def one_lab(lab: Lab) -> tuple[dict, list[dict], list[dict]]:
        found, report, failures = {}, [], []

        def failure(what: str, error: str) -> None:
            since = old_failing.get((lab.id, what), {}).get("since") or now_iso()
            failures.append({"lab": lab.id, "what": what, "since": since, "error": error[:200]})

        pages = [p for p in manifest.pages if p.lab == lab.id]
        rows = [r for (lab_id, _), r in old_index.items() if lab_id == lab.id]
        try:
            cands, read, unread = discovery.candidates(lab, manifest, pack, rows, fetcher)
        except Exception as exc:  # noqa: BLE001 - discovery is best effort; the ledger keeps its decisions
            log.warning("discovery failed for %s: %s", lab.id, exc)
            failure("discovery", str(exc))
        else:
            for index in unread:
                failure(f"index {index}", "could not be read")
            with ledger_lock:
                models = [m.id for m in manifest.models if m.lab == lab.id]
                pending = discovery.update(ledger, lab, manifest, cands, read, models)
            if pending and decide:
                try:
                    decide(lab, cands, pending, ledger)
                except Exception as exc:  # noqa: BLE001 - they stay pending and are asked about again
                    log.warning("deciding candidates for %s: %s", lab.id, exc)
        with ledger_lock:
            discovery.release_copies(ledger, lab, {r["slug"]: r.get("sha256") for r in rows})
            pages += discovery.included_pages(ledger, lab, manifest)
        failed = 0
        if progress:
            progress(lab.id, 0, len(pages), 0)
        for n, page in enumerate(pages, 1):
            key = (page.lab, page.slug)
            prev = old_index.get(key)
            path = pack / page.file
            good = bool(prev) and path.exists() and not prev.get("stale")
            kept = asdict(page) | {"file": page.file} | {
                k: prev[k] for k in ("sha256", "chars", "content_type", "fetched_at", "etag", "modified")
                if prev and k in prev}
            if good and modes[lab.id] == "new":
                found[key] = kept
                continue
            # The validators belong to the copy in this pack; a changed selector needs the page again.
            saved = kept if good and prev.get("select", "") == page.select else None
            try:
                got = fetch_page(page, fetcher, saved, path.read_text() if good else None)
            except Gone as exc:
                report.append({"lab": page.lab, "slug": page.slug, "status": "removed", "error": str(exc)})
                path.unlink(missing_ok=True)
                with ledger_lock:
                    discovery.mark_gone(ledger, page.url)
            except Exception as exc:  # noqa: BLE001 - keep the last good copy
                failed += 1
                report.append({"lab": page.lab, "slug": page.slug, "status": "failed", "error": str(exc)})
                if prev and path.exists():
                    found[key] = kept | {"stale": True, "stale_since": prev.get("stale_since") or now_iso()}
                else:
                    failure(page.slug, str(exc))  # a new page that has never been fetched
            else:
                if got is None:  # 304: the saved copy is current
                    found[key] = kept
                    report.append({"lab": page.lab, "slug": page.slug, "status": "unchanged", "chars": prev["chars"]})
                else:
                    text, ctype, resp = got
                    sha = content_hash(text)
                    status = "new" if not prev else ("changed" if prev.get("sha256") != sha else "unchanged")
                    if status != "unchanged" or not path.exists():
                        write_if_changed(path, text)
                    fetched = now_iso()
                    found[key] = asdict(page) | validators(resp) | {
                        "file": page.file, "sha256": sha, "chars": len(text), "content_type": ctype,
                        "fetched_at": fetched if status != "unchanged" else prev.get("fetched_at", fetched),
                    }
                    report.append({"lab": page.lab, "slug": page.slug, "status": status, "chars": len(text)})
            if progress:
                progress(lab.id, n, len(pages), failed)
        # One copy per page: where a lab publishes the same text at several addresses, the copy the
        # manifest lists is kept (else the first by name), and the ledger remembers the others.
        first: dict[str, tuple[str, str]] = {}
        for key, entry in sorted(found.items(), key=lambda kv: (kv[1]["discovered"], kv[0])):
            kept_key = first.setdefault(entry.get("sha256") or key[1], key)
            if kept_key != key and entry["discovered"]:
                del found[key]
                (pack / entry["file"]).unlink(missing_ok=True)
                report[:] = [r for r in report if (r["lab"], r["slug"]) != key or r["status"] == "failed"]
                report.append({"lab": key[0], "slug": key[1], "status": "removed",
                               "error": f"the same text as {kept_key[1]}"})
                with ledger_lock:
                    discovery.mark_copy(ledger, entry["url"], kept_key[1], entry["sha256"])
        # Pages that left the manifest, or that the ledger no longer includes, are dropped (Git
        # history keeps them).
        current = {(p.lab, p.slug) for p in pages}
        for key in [k for k in old_index if k[0] == lab.id and k not in current]:
            (pack / old_index[key]["file"]).unlink(missing_ok=True)
            report.append({"lab": key[0], "slug": key[1], "status": "removed", "error": "no longer listed"})
        return found, report, failures

    report = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for found, rows, failures in pool.map(one_lab, [lab for lab in manifest.labs if lab.id in modes]):
            entries.update(found)
            report += rows
            failing += failures
    discovery.write_ledger(pack, ledger)
    for alias in write_index(pack, manifest, list(entries.values()), fetcher, failing):
        report.append({"lab": "alias", "slug": alias, "status": "alias"})
    return report


def resolve_aliases(manifest: Manifest, fetcher: Fetcher) -> dict:
    """Aliases such as ChatGPT's "Latest": read the current mapping from its official page."""
    out = {}
    for name, spec in manifest.aliases.items():
        value, source = spec.get("value", ""), "manifest"
        if spec.get("url") and spec.get("pattern"):
            try:
                resp = fetcher.resource(spec["url"])
                text = resp.text
                if "html" in resp.content_type:
                    text = html_to_md(text)
                if resp.status == 200 and (m := re.search(spec["pattern"], text)):
                    found = m.group(1).strip()
                    value = spec.get("map", {}).get(found, found)
                    source = spec["url"]
            except Exception as exc:  # noqa: BLE001
                log.warning("alias %s: %s", name, exc)
        out[name] = {"value": value, "source": source, "description": spec.get("description", "")}
        if spec.get("routed"):  # the product picks the model per request: the value is only its usual pick
            out[name]["routed"] = True
    return out


def write_index(pack: Path, manifest: Manifest, entries: list[dict], fetcher: Fetcher,
                failing: list[dict] | None = None) -> list[str]:
    """Write index.json (render.render writes SKILL.md, the labs' INDEX.md and the reading files).

    `failing` lists what has no copy to fall back on: new pages never fetched, and unreadable indexes.

    Returns the aliases whose value changed (e.g. ChatGPT "Latest" moving to a new model)."""
    entries.sort(key=lambda e: (e["lab"], e["kind"] != "general", e["slug"]))
    old = read_index(pack)
    index = {
        "generated_at": now_iso(),
        "labs": [asdict(lab) for lab in manifest.labs],
        "models": [asdict(m) for m in manifest.models],
        "aliases": resolve_aliases(manifest, fetcher),
        "pages": entries,
        "failing": sorted(failing or [], key=lambda f: (f["lab"], f["what"])),
    }
    moved = [f"{k}: {old.get('aliases', {}).get(k, {}).get('value')} -> {v['value']}"
             for k, v in index["aliases"].items()
             if old.get("aliases") and old["aliases"].get(k, {}).get("value") != v["value"]]
    if {k: v for k, v in old.items() if k != "generated_at"} == {k: v for k, v in index.items() if k != "generated_at"}:
        index["generated_at"] = old["generated_at"]  # nothing but the clock moved
    write_if_changed(pack / "index.json", json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    return moved


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


# --- git and notifications ----------------------------------------------------------------------

def git(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(pack), *args], capture_output=True, text=True)


def summarize(report: list[dict]) -> str:
    counts = {s: [r["slug"] for r in report if r["status"] == s] for s in ("new", "changed", "removed", "alias")}
    return "; ".join(f"{k} {len(v)}: {', '.join(v[:6])}{'…' if len(v) > 6 else ''}" for k, v in counts.items() if v)


def commit(pack: Path, report: list[dict]) -> str:
    """Commit pack changes; return a one-line summary ('' when nothing changed)."""
    if not (pack / ".git").exists():
        git(pack, "init", "-q", "-b", "main")
    git(pack, "add", "-A")
    if git(pack, "diff", "--cached", "--quiet").returncode == 0:
        return ""
    summary = summarize(report) or "index updated"
    git(pack, "-c", "user.name=prompting-guides", "-c", "user.email=prompting-guides@localhost",
        "commit", "-q", "-m", f"Update guides: {summary}")
    return summary


def notify(title: str, message: str) -> None:
    script = f"display notification {json.dumps(message[:220])} with title {json.dumps(title)}"
    subprocess.run(["osascript", "-e", script], capture_output=True)


def stale_pages(index: dict) -> list[dict]:
    return [p for p in index.get("pages", []) if p.get("stale")]


def failing_since(index: dict) -> dict[str, str]:
    """Everything that isn't updating, with when it began: pages kept at their last copy, new
    pages never fetched, and indexes that can't be read."""
    out = {f"{p['lab']}/{p['slug']}": p.get("stale_since", "") for p in stale_pages(index)}
    return out | {f"{f['lab']}/{f['what']}": f["since"] for f in index.get("failing", [])}


def stale_notice(index: dict, state: dict, also: dict[str, str] | None = None) -> str:
    """One line naming what has failed to update for over a day, each reported once per failure;
    '' when there is nothing new to report. `also`: other things that are waiting, with since when."""
    told = state["notified"].setdefault("stale", [])
    limit = (datetime.now(UTC) - STALE_NOTICE_AFTER).isoformat(timespec="seconds")
    stale = failing_since(index) | (also or {})
    told[:] = [k for k in told if k in stale]  # a recovered page can be reported again next time
    due = [k for k, since in stale.items() if since and since <= limit and k not in told]
    told += due
    if not due:
        return ""
    return f"not updating for over a day ({len(due)}): {', '.join(due[:6])}{'…' if len(due) > 6 else ''}"


# --- watching ---------------------------------------------------------------------------------

def check_signals(manifest: Manifest, fetcher: Fetcher) -> dict[str, str]:
    """Labs whose signal pages or indexes changed since the last check.

    A changed signal page (a model list, release notes) gives "all": every page of the lab is
    checked again. A changed index alone gives "new": discovery runs and only new pages are fetched."""
    changed: dict[str, str] = {}
    for lab in manifest.labs:
        for url, mode in [*((u, "all") for u in lab.signals), *((u, "new") for u in lab.indexes)]:
            seen_before = url in fetcher.resources  # an earlier run, or a fetch, saved its body
            try:
                resp = fetcher.resource(url)
            except Exception as exc:  # noqa: BLE001
                log.warning("signal %s: %s", url, exc)
                continue
            saved = fetcher.resources.setdefault(url, {})
            if resp.status != 200 or (not resp.changed and saved.get("sha256")):
                continue
            text = resp.text
            if "html" in resp.content_type:
                try:
                    text = html_to_md(text)
                except ValueError:
                    pass
            before, saved["sha256"] = saved.get("sha256"), content_hash(text)
            # Without an earlier hash, a body that differs from the saved one still counts.
            moved = before != saved["sha256"] if before else (seen_before and resp.changed)
            if moved and changed.get(lab.id) != "all":
                changed[lab.id] = mode
    return changed


def waiting(pack: Path, state: dict, unsorted: list[str]) -> dict[str, str]:
    """What the model step still owes, with when each began waiting: a lab's discovered pages
    without a decision, and pages whose text hasn't been sorted (`unsorted`: "lab/slug" names)."""
    from . import discovery

    out: dict[str, str] = {}
    for rec in discovery.read_ledger(pack)["records"].values():
        if rec.get("review"):
            key = f"{rec['lab']}/undecided pages"
            since = rec.get("review_since") or rec["at"]
            out[key] = min(out.get(key, since), since)
    seen = state.setdefault("unsorted", {})
    for name in list(seen):
        if name not in unsorted:
            del seen[name]
    for name in unsorted:
        out[f"{name} (unsorted)"] = seen.setdefault(name, now_iso())
    return out


def retired(model_id: str, listed: list[str]) -> bool:
    """Whether a model id the catalogue doesn't list is an earlier version of one it does:
    `claude-opus-4-7` beside `claude-opus-5-5`. A newer version, or a family the catalogue lacks, is
    a model the owner hasn't listed yet."""
    def split(mid: str) -> tuple[str, tuple[int, ...]]:
        parts = re.split(r"[-_. ]", mid.lower())
        return "-".join(p for p in parts if not p.isdigit()), tuple(int(p) for p in parts if p.isdigit())

    family, version = split(model_id)
    return any(f == family and v >= version for f, v in map(split, listed))


def notices(report: list[dict], before: dict, after: dict) -> dict[str, str]:
    """What the owner is told after a run, by notification title. The summary names new pages and
    alias changes. Three things get a message of their own: a section of a primary guide that left
    the reading files, an effort entry that changed, and a model the catalogue doesn't list yet.
    Everything else is in the pack's Git history."""
    out, parts = {}, []
    for status, label in (("new", "new pages"), ("alias", "alias changed")):
        if names := [r["slug"] for r in report if r["status"] == status]:
            parts.append(f"{label}: {', '.join(names[:6])}{'…' if len(names) > 6 else ''}")
    if parts:
        out["Prompting guides updated"] = "; ".join(parts)
    if not before:
        return out

    def model_files(view):
        return {k.rsplit("/", 1)[1][:-3] for k in view.get("files", {}) if k.startswith("skill/") and "/models/" in k}

    def facts(view):
        return {json.dumps({k: v for k, v in f.items() if k != "sources"}, sort_keys=True): f for f in view.get("effort", [])}

    listed = list(after.get("models", {}))
    if models := sorted(m for m in model_files(after) - model_files(before) if m not in listed and not retired(m, listed)):
        out["Prompting guides: a model the catalogue doesn't list"] = ", ".join(models[:6])
    old, new = facts(before), facts(after)
    if changed := sorted({f["model"] or f["lab"] for k, f in new.items() if k not in old}
                         | {f["model"] or f["lab"] for k, f in old.items() if k not in new}):
        out["Prompting guides: effort levels changed"] = ", ".join(changed[:6])
    for page, headings in before.get("primary", {}).items():
        if page in after.get("primary", {}) and (gone := [h for h in headings if h not in after["primary"][page]]):
            out[f"Prompting guides: {page} lost a section"] = "; ".join(gone)[:200]
    return out


def watch(pack: Path = PACK, force_full: bool = False, manifest: Manifest | None = None,
          use_git: bool = True, notify_changes: bool = True, progress=None, use_model: bool = True) -> dict:
    """One watcher pass: poll signals; refresh labs that changed, or everything once a day; classify
    the pages whose text changed; render the reading files; commit the pack; notify. Pages whose
    last fetch failed are tried again on every pass.

    Only a machine with a classification key runs the model step; elsewhere new candidates stay
    undecided and changed pages keep their earlier passages. An embedding app passes its own
    manifest and turns off Git and notifications."""
    from . import classify, render

    manifest = manifest or load_manifest()
    state = load_state()
    fetcher = fetcher_for(state)
    model = classify.model_for(manifest) if use_model else None
    first_run = not (pack / "index.json").exists()
    changed = check_signals(manifest, fetcher)
    last_full = datetime.fromisoformat(state["last_full"]) if state.get("last_full") else None
    full = force_full or first_run or not last_full or datetime.now(UTC) - last_full > FULL_REFRESH_EVERY
    if full:
        modes = {lab.id: "all" for lab in manifest.labs}
    else:
        modes = {name.split("/")[0]: "new" for name in failing_since(read_index(pack))} | changed
    report = []
    if modes:
        if not model:
            classify.seed_decisions(pack)
        decide = classify.decider(manifest, model, fetcher) if model else None
        report = refresh(modes, pack, manifest, progress=progress, fetcher=fetcher, decide=decide)
        # Without a model, a decision that came with the tool takes effect only once a page in the
        # pack links to its address: follow the links of the pages just fetched until none is new.
        latest = report
        for _ in range(10):
            grew = {r["lab"]: "new" for r in latest if r["status"] == "new"}
            if model or not grew:
                break
            classify.seed_decisions(pack)
            latest = refresh(grew, pack, manifest, progress=progress, fetcher=fetcher)
            report += latest
        if full:
            state["last_full"] = now_iso()
    # A page the model couldn't sort is tried again a day later, not on every pass.
    tried = state.setdefault("sort_failed", {})
    day_ago = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="seconds")
    sorting = classify.classify_changed(pack, manifest, model, wait={n for n, when in tried.items() if when > day_ago})
    for row in sorting:
        name = f"{row['lab']}/{row['slug']}"
        if row["status"] == "classified" or not model:
            tried.pop(name, None)
        elif row.get("error") != "waiting to be tried again":
            tried[name] = now_iso()
    try:
        before = json.loads((pack / "views" / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        before = {}
    after = render.render(pack, manifest)
    summary = commit(pack, report) if use_git else summarize(report)
    index = read_index(pack)
    unsorted = [f"{r['lab']}/{r['slug']}" for r in sorting if r["status"] != "classified"]
    # A machine set up to classify reports what waits for the model, also while its key can't be read.
    owed = waiting(pack, state, unsorted) if model or classify.configured(manifest) else {}
    stale = stale_notice(index, state, owed)
    news = notices(report, before, after)
    # An owner's ruling that names no block (its text has changed) is reported once.
    told = state["notified"].setdefault("override", [])
    unmatched = after.get("unmatched_overrides", [])
    if new := [k for k in unmatched if k not in told]:
        news["Prompting guides: a ruling matches no block"] = ", ".join(new[:6])
    told[:] = unmatched
    save_state(state)
    if stale:
        news["Prompting guides: not updating"] = stale
    if notify_changes:
        for title, message in news.items():
            notify(title, message)
    failed = [r for r in report if r["status"] == "failed"]
    return {"full": full, "signal_changes": sorted(changed), "summary": summary, "notified": news, "failed": failed,
            "classified": sum(r["status"] == "classified" for r in sorting), "unsorted": unsorted,
            "model_use": model.usage if model else None, "stale": sorted(failing_since(index))}
