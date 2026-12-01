"""Manifest, discovery, verbatim fetching, the installed pack, its index and change watching."""

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
USER_AGENT = "prompting-guides/0.1 (+personal offline docs mirror)"
FULL_REFRESH_EVERY = timedelta(hours=24)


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
    efforts: list[str] = field(default_factory=list)
    default_effort: str = ""
    effort_pages: list[str] = field(default_factory=list)  # slugs that state when to use which level
    notes: str = ""


@dataclass
class Manifest:
    labs: list[Lab]
    pages: list[Page]
    models: list[Model]
    aliases: dict[str, dict]


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """Each [[lab]] holds its own `pages` and `models` arrays (one inline table per line)."""
    data = tomllib.loads(path.read_text())
    labs, pages, models = [], [], []
    for raw in data.get("lab", []):
        raw = dict(raw)
        lab_pages, lab_models = raw.pop("pages", []), raw.pop("models", [])
        labs.append(Lab(**raw))
        pages += [Page(lab=raw["id"], **p) for p in lab_pages]
        models += [Model(lab=raw["id"], **m) for m in lab_models]
    return Manifest(labs=labs, pages=pages, models=models, aliases=data.get("alias", {}))


# --- HTTP -------------------------------------------------------------------------------------

def get(url: str, *, etag: str = "", modified: str = "", timeout: float = 30) -> tuple[int, bytes, dict]:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/markdown, text/plain;q=0.9, text/html;q=0.8, */*;q=0.5"}
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b"", dict(exc.headers or {})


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


def fetch_page(page: Page) -> tuple[str, str]:
    """Return (markdown, content type) for one page, verbatim."""
    status, raw, headers = get(page.url)
    if status in (404, 410):
        raise Gone(f"{page.url}: HTTP {status}")
    if status != 200:
        raise RuntimeError(f"{page.url}: HTTP {status}")
    ctype = headers.get("Content-Type", "")
    text = raw.decode("utf-8", errors="replace")
    if "html" in ctype or page.select:
        text = html_to_md(text, page.select)
    if len(text.strip()) < 300:
        raise RuntimeError(f"{page.url}: only {len(text)} chars; JavaScript-only page or wrong URL")
    return text, ctype


# --- discovery --------------------------------------------------------------------------------

# Lines that change on every fetch without the guidance changing (relative timestamps). They stay
# in the saved file; they are only left out when deciding whether a page changed.
VOLATILE = re.compile(r"^\s*(Updated|Last updated):?\s.*\bago\b.*$", re.I | re.M)
GENERIC_SLUGS = {"migration-guide", "prompting", "overview", "index", "best-practices", "readme"}


def content_hash(text: str) -> str:
    return hashlib.sha256(VOLATILE.sub("", text).encode()).hexdigest()


LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def slug_from_url(url: str) -> str:
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    parts = [p.removesuffix(".md").removesuffix(".html") for p in path.split("/")]
    last = parts[-1]
    if last.lower() in GENERIC_SLUGS and len(parts) > 1:
        last = f"{last}-{parts[-2]}"
    return re.sub(r"[^a-z0-9.-]+", "-", last.lower()).strip("-")


def discover(lab: Lab, known: list[Page]) -> list[Page]:
    """Pages listed in the lab's index that match its discovery patterns and aren't in the manifest."""
    if not (lab.indexes and lab.discover):
        return []
    links = []
    for index in lab.indexes:
        status, raw, _ = get(index)
        if status != 200:
            log.warning("index %s: HTTP %s", index, status)
            continue
        links += LINK.findall(raw.decode("utf-8", errors="replace"))
    known_urls = {p.url for p in known}
    known_slugs = {p.slug for p in known if p.lab == lab.id}
    found: dict[str, Page] = {}
    for title, url in links:
        if url in known_urls or not any(re.search(rx, url) for rx in lab.discover):
            continue
        if any(re.search(rx, url) for rx in lab.ignore):
            continue
        slug = slug_from_url(url)
        if slug in known_slugs or slug in found:
            continue
        models = []
        for rx in lab.model_from:
            if m := re.search(rx, url):
                models = [lab.model_prefix + m.group(1)]
                break
        found[slug] = Page(lab=lab.id, slug=slug, title=title.strip(), url=url, kind=lab.discover_kind,
                           models=models, discovered=True)
    return list(found.values())


# --- state ------------------------------------------------------------------------------------

def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"signals": {}, "last_full": ""}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2) + "\n")


# --- pack -------------------------------------------------------------------------------------

def read_index(pack: Path = PACK) -> dict:
    try:
        return json.loads((pack / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"pages": []}


def refresh(labs: list[str] | None = None, pack: Path = PACK, manifest: Manifest | None = None,
            progress=None, workers: int = 4) -> list[dict]:
    """Discover and fetch pages for the given labs (default all) into the pack; rebuild its index.

    Labs are fetched in parallel (`workers`). `progress(lab, done, total, failed)` is called as each
    lab starts and after each page. Returns one report row per page: new / changed / unchanged /
    removed / failed.
    """
    manifest = manifest or load_manifest()
    wanted = {lab.id for lab in manifest.labs} if not labs else set(labs)
    old_index = {(p["lab"], p["slug"]): p for p in read_index(pack).get("pages", [])}
    entries = {k: v for k, v in old_index.items() if k[0] not in wanted}  # untouched labs keep their rows

    def one_lab(lab: Lab) -> tuple[dict, list[dict]]:
        found, report = {}, []
        pages = [p for p in manifest.pages if p.lab == lab.id]
        try:
            pages += discover(lab, manifest.pages)
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            log.warning("discovery failed for %s: %s", lab.id, exc)
        failed = 0
        if progress:
            progress(lab.id, 0, len(pages), 0)
        for n, page in enumerate(pages, 1):
            key = (page.lab, page.slug)
            prev = old_index.get(key)
            path = pack / page.file
            try:
                text, ctype = fetch_page(page)
            except Gone as exc:
                report.append({"lab": page.lab, "slug": page.slug, "status": "removed", "error": str(exc)})
                path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001 - keep the last good copy
                failed += 1
                report.append({"lab": page.lab, "slug": page.slug, "status": "failed", "error": str(exc)})
                if prev and path.exists():
                    found[key] = prev | {"stale": True}
            else:
                sha = content_hash(text)
                status = "new" if not prev else ("changed" if prev.get("sha256") != sha else "unchanged")
                path.parent.mkdir(parents=True, exist_ok=True)
                if status != "unchanged" or not path.exists():
                    path.write_text(text)
                fetched = datetime.now(UTC).isoformat(timespec="seconds")
                found[key] = asdict(page) | {
                    "file": page.file, "sha256": sha, "chars": len(text), "content_type": ctype,
                    "fetched_at": fetched if status != "unchanged" else prev.get("fetched_at", fetched),
                }
                report.append({"lab": page.lab, "slug": page.slug, "status": status, "chars": len(text)})
            if progress:
                progress(lab.id, n, len(pages), failed)
        # Pages that left the manifest and the index are dropped (Git history keeps them).
        current = {(p.lab, p.slug) for p in pages}
        for key in [k for k in old_index if k[0] == lab.id and k not in current]:
            (pack / old_index[key]["file"]).unlink(missing_ok=True)
            report.append({"lab": key[0], "slug": key[1], "status": "removed", "error": "no longer listed"})
        return found, report

    report = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for found, rows in pool.map(one_lab, [lab for lab in manifest.labs if lab.id in wanted]):
            entries.update(found)
            report += rows
    for alias in write_index(pack, manifest, list(entries.values())):
        report.append({"lab": "alias", "slug": alias, "status": "alias"})
    return report


def resolve_aliases(manifest: Manifest) -> dict:
    """Aliases such as ChatGPT's "Latest": read the current mapping from its official page."""
    out = {}
    for name, spec in manifest.aliases.items():
        value, source = spec.get("value", ""), "manifest"
        if spec.get("url") and spec.get("pattern"):
            try:
                status, raw, headers = get(spec["url"])
                text = raw.decode("utf-8", errors="replace")
                if "html" in headers.get("Content-Type", ""):
                    text = html_to_md(text)
                if status == 200 and (m := re.search(spec["pattern"], text)):
                    found = m.group(1).strip()
                    value = spec.get("map", {}).get(found, found)
                    source = spec["url"]
            except Exception as exc:  # noqa: BLE001
                log.warning("alias %s: %s", name, exc)
        out[name] = {"value": value, "source": source, "description": spec.get("description", "")}
    return out


def write_index(pack: Path, manifest: Manifest, entries: list[dict]) -> list[str]:
    """Write index.json, SKILL.md and per-lab INDEX.md when anything but timestamps changed.

    Returns the aliases whose value changed (e.g. ChatGPT "Latest" moving to a new model)."""
    entries.sort(key=lambda e: (e["lab"], e["kind"] != "general", e["slug"]))
    old = read_index(pack)
    index = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "labs": [asdict(lab) for lab in manifest.labs],
        "models": [asdict(m) for m in manifest.models],
        "aliases": resolve_aliases(manifest),
        "pages": entries,
    }
    moved = [f"{k}: {old.get('aliases', {}).get(k, {}).get('value')} -> {v['value']}"
             for k, v in index["aliases"].items()
             if old.get("aliases") and old["aliases"].get(k, {}).get("value") != v["value"]]
    if {k: v for k, v in old.items() if k != "generated_at"} == {k: v for k, v in index.items() if k != "generated_at"}:
        return []
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    (pack / "SKILL.md").write_text(render_skill(index))
    by_lab: dict[str, list[dict]] = {}
    for page in entries:
        by_lab.setdefault(page["lab"], []).append(page)
    for lab in index["labs"]:
        (pack / lab["id"]).mkdir(exist_ok=True)
        (pack / lab["id"] / "INDEX.md").write_text(render_lab_index(lab, by_lab.get(lab["id"], [])))
    return moved


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_lab_index(lab: dict, pages: list[dict]) -> str:
    parts = [f"# {lab['name']}: page index\n\n",
             "Files are the lab's pages, unedited. `models` all = applies to every model of this lab; "
             "surfaces any = applies wherever the model runs.\n"]
    if lab.get("notes"):
        parts.append(f"\n{lab['notes']}\n")
    parts.append("\n| File | Title | Kind | Models | Surfaces | Fetched |\n|---|---|---|---|---|---|\n")
    for p in pages:
        stale = " (stale)" if p.get("stale") else ""
        parts.append(f"| `{p['slug']}.md` | {_cell(p['title'])} | {p['kind']} | {', '.join(p['models']) or 'all'} "
                     f"| {', '.join(p['surfaces']) or 'any'} | {p['fetched_at'][:10]}{stale} |\n")
    return "".join(parts)


def render_skill(index: dict) -> str:
    head = SKILL_HEAD.read_text().rstrip() + "\n"
    by_lab: dict[str, list[dict]] = {}
    for page in index["pages"]:
        by_lab.setdefault(page["lab"], []).append(page)
    parts = [head, "\n## Labs\n\n",
             f"Pack generated {index['generated_at'][:10]}. Each lab's `INDEX.md` lists its pages with the models "
             "and surfaces they apply to.\n\n| Lab | Index | Pages | Kinds | Note |\n|---|---|---|---|---|\n"]
    for lab in index["labs"]:
        pages = by_lab.get(lab["id"], [])
        kinds = sorted({p["kind"] for p in pages})
        parts.append(f"| {_cell(lab['name'])} | `{lab['id']}/INDEX.md` | {len(pages)} | {', '.join(kinds)} "
                     f"| {_cell(lab.get('notes', '')) or '-'} |\n")
    models = [m for m in index["models"] if m.get("efforts") or m.get("notes")]
    if models:
        parts.append("\n## Models and reasoning effort\n\n"
                     "Levels as the lab names them. The listed files are where the lab says when to use each "
                     "level; read those passages before choosing.\n\n"
                     "| Model | Id | Effort levels | Default | Guidance in | Notes |\n|---|---|---|---|---|---|\n")
        for m in models:
            files = ", ".join(f"`{m['lab']}/{s}.md`" for s in m.get("effort_pages", []))
            parts.append(f"| {_cell(m['name'])} | `{m['id']}` | {', '.join(m['efforts']) or '-'} "
                         f"| {m.get('default_effort') or '-'} | {files or '-'} | {_cell(m.get('notes', '')) or '-'} |\n")
    if index.get("aliases"):
        parts.append("\n## Product aliases\n\n| Alias | Currently | Source |\n|---|---|---|\n")
        for name, a in index["aliases"].items():
            parts.append(f"| {_cell(a.get('description') or name)} | `{a['value']}` | {a['source']} |\n")
    return "".join(parts)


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


# --- watching ---------------------------------------------------------------------------------

def check_signals(manifest: Manifest, state: dict) -> list[str]:
    """Labs whose signal pages changed since the last check (conditional GET, then content hash)."""
    changed = []
    for lab in manifest.labs:
        for url in [*lab.signals, *lab.indexes]:
            prev = state["signals"].get(url, {})
            try:
                status, raw, headers = get(url, etag=prev.get("etag", ""), modified=prev.get("modified", ""))
            except Exception as exc:  # noqa: BLE001
                log.warning("signal %s: %s", url, exc)
                continue
            if status == 304 or status != 200:
                continue
            text = raw.decode("utf-8", errors="replace")
            if "html" in headers.get("Content-Type", ""):
                try:
                    text = html_to_md(text)
                except ValueError:
                    pass
            sha = content_hash(text)
            state["signals"][url] = {"sha256": sha, "etag": headers.get("ETag", ""),
                                     "modified": headers.get("Last-Modified", "")}
            if prev and prev.get("sha256") != sha and lab.id not in changed:
                changed.append(lab.id)
    return changed


def watch(pack: Path = PACK, force_full: bool = False, manifest: Manifest | None = None,
          use_git: bool = True, notify_changes: bool = True, progress=None) -> dict:
    """One watcher pass: poll signals; refresh labs that changed, or everything once a day.

    An embedding app passes its own manifest and turns off Git and notifications."""
    manifest = manifest or load_manifest()
    state = load_state()
    first_run = not state["signals"] or not (pack / "index.json").exists()
    changed = check_signals(manifest, state)
    last_full = datetime.fromisoformat(state["last_full"]) if state.get("last_full") else None
    full = force_full or first_run or not last_full or datetime.now(UTC) - last_full > FULL_REFRESH_EVERY
    labs = None if full else changed
    report, summary = [], ""
    if full or changed:
        report = refresh(labs, pack, manifest, progress=progress)
        summary = commit(pack, report) if use_git else summarize(report)
        if full:
            state["last_full"] = datetime.now(UTC).isoformat(timespec="seconds")
    save_state(state)
    if summary and notify_changes:
        notify("Prompting guides updated", summary)
    failed = [r for r in report if r["status"] == "failed"]
    return {"full": full, "signal_changes": changed, "summary": summary, "failed": failed}
