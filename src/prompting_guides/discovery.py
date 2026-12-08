"""Discovery: every page a lab lists or links to is a candidate, and the ledger records the decision
about each one.

The ledger (`ledger.json` in the pack) holds addresses, titles and decisions, never page text."""

import hashlib
import html
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import core, parse
from .net import Fetcher

log = logging.getLogger("prompting_guides")

INDEX_DEPTH = 3  # an index may list section indexes (ElevenLabs nests them)
ENTRY = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)(?::[ \t]*(.*))?")
SITEMAP_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
FEED_ITEM = re.compile(r"<item\b.*?</item>", re.S)
HREF = re.compile(r"""\]\(\s*<?([^)\s>]+)|\bhref=["']([^"']+)["']""")
MAX_REFERRERS = 20


@dataclass
class Candidate:
    url: str  # the address to fetch
    title: str = ""
    description: str = ""  # from the index; shown to the deciding model, not stored
    indexes: list[str] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)  # "lab/slug:line" of each link to it


def canonical(url: str) -> str:
    """One key per page: no fragment, tracking parameters, trailing slash or .md/.html suffix.
    Other query strings stay, because some sites use them to choose the page."""
    parts = urlsplit(url)
    query = "&".join(q for q in parts.query.split("&") if q and not q.lower().startswith("utm_"))
    path = re.sub(r"\.(md|html?)$", "", parts.path.rstrip("/"))
    return urlunsplit(("https", parts.netloc.lower(), path, query, ""))


def _is_index(url: str) -> bool:
    return urlsplit(url).path.endswith(("/llms.txt", ".xml"))


def feed_entries(xml: str) -> list[tuple[str, str, str]]:
    """(title, link, description) of each item of an RSS feed."""
    def part(item: str, tag: str) -> str:
        m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", item, re.S)
        return html.unescape(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)).strip() if m else ""
    return [(part(i, "title"), part(i, "link"), part(i, "description")) for i in FEED_ITEM.findall(xml) if part(i, "link")]


def index_entries(lab: core.Lab, fetcher: Fetcher) -> tuple[list[tuple[str, str, str, str]], set[str], list[str]]:
    """(title, absolute URL, description, index) for every entry of the lab's indexes (llms.txt
    files, sitemaps and feeds) and of the section indexes they list.

    Also returns the indexes that were read and the ones that weren't. An index that fails, or
    comes back without a single entry, says nothing about its pages: they are unknown, not delisted."""
    entries, read, unread, seen = [], set(), [], set()
    queue = [(url, 1) for url in lab.indexes]
    while queue:
        index, depth = queue.pop(0)
        if index in seen:
            continue
        seen.add(index)
        try:
            resp = fetcher.resource(index)
            status = resp.status
        except Exception as exc:  # noqa: BLE001 - a network error leaves the listing unknown
            log.warning("index %s: %s", index, exc)
            unread.append(index)
            continue
        found = []
        if status == 200 and index.endswith(".xml"):
            found = [("", loc, "") for loc in SITEMAP_LOC.findall(resp.text)] or feed_entries(resp.text)
        elif status == 200:
            found = ENTRY.findall(resp.text)
        if not found:
            log.warning("index %s: HTTP %s, no entries", index, status)
            unread.append(index)
            continue
        read.add(index)
        for title, href, description in found:
            url = urljoin(index, href)
            if not url.startswith(("http://", "https://")):
                continue
            nested = _is_index(url) and urlsplit(url).netloc == urlsplit(index).netloc
            if nested:
                if depth < INDEX_DEPTH and not ignored(lab, url):
                    queue.append((url, depth + 1))
                continue
            entries.append((title.strip(), url, description.strip(), index))
    return entries, read, unread


def ignored(lab: core.Lab, url: str) -> str:
    """The reason a lab rule ignores this address, or ''."""
    return "matches the lab's ignore rule" if any(re.search(rx, url) for rx in lab.ignore) else ""


def official_hosts(lab: core.Lab, manifest: core.Manifest) -> set[str]:
    """Where the lab publishes: the hosts of its indexes and of the pages the manifest lists."""
    urls = lab.indexes + [p.url for p in manifest.pages if p.lab == lab.id]
    return {urlsplit(u).netloc.lower() for u in urls}


def candidates(lab: core.Lab, manifest: core.Manifest, pack: Path, pages: list[dict],
               fetcher: Fetcher) -> tuple[dict[str, Candidate], set[str], list[str]]:
    """Every address the lab's indexes list, plus every link to an official address from the pages
    already in the pack (`pages`: their index.json rows). Keyed by canonical address. A section the
    lab publishes as JSON (`[discovery.json_pages]`, see core.get_page) is listed from its own file.

    Also returns the indexes that were read and the ones that weren't."""
    entries, read, unread = index_entries(lab, fetcher)
    if spec := manifest.discovery.get("json_pages", {}).get(lab.id):
        try:
            listed = json.loads(fetcher.resource(spec["index"]).text)["pages"]
        except Exception as exc:  # noqa: BLE001 - unread: its pages are unknown, not delisted
            log.warning("index %s: %s", spec["index"], exc)
            unread.append(spec["index"])
        else:
            read.add(spec["index"])
            entries += [(page.get("title", ""), spec["address"].format(slug=slug), page.get("description", ""),
                         spec["index"]) for slug, page in listed.items()]
    hosts = official_hosts(lab, manifest)
    also = manifest.discovery.get("official", {}).get(lab.id, [])  # e.g. the lab's skills repository

    def is_official(url: str) -> bool:
        return urlsplit(url).netloc.lower() in hosts or any(re.search(rx, url) for rx in also)

    # Sites that publish Markdown copies list them with a .md suffix; links in pages leave it off.
    md_hosts = {urlsplit(u).netloc.lower() for _, u, _, _ in entries if urlsplit(u).path.endswith(".md")}
    md_hosts |= {urlsplit(p.url).netloc.lower() for p in manifest.pages if p.lab == lab.id and p.url.endswith(".md")}
    out: dict[str, Candidate] = {}
    for title, url, description, index in entries:
        if not is_official(url):
            continue
        cand = out.setdefault(canonical(url), Candidate(url=url, title=title, description=description))
        if index not in cand.indexes:
            cand.indexes.append(index)
    for row in pages:
        try:
            lines = (pack / row["file"]).read_text().splitlines()
        except FileNotFoundError:
            continue
        code = {i for f in parse._fences(lines, 0) for i in range(f.start, f.end)}  # an example's links aren't the lab's
        for n, line in enumerate(lines, 1):
            if n - 1 in code:
                continue
            for match in HREF.finditer(line):
                href = match.group(1) or match.group(2)
                if href.startswith(("#", "mailto:", "tel:", "data:", "javascript:")):
                    continue
                url = urljoin(row["url"], href)
                if not url.startswith(("http://", "https://")) or not is_official(url):
                    continue
                key = canonical(url)
                if key == canonical(row["url"]):
                    continue
                if key not in out:
                    parts = urlsplit(key)
                    fetch = key
                    if parts.netloc in md_hosts and not parts.query and parts.path and "." not in parts.path.rsplit("/", 1)[-1]:
                        fetch = key + ".md"
                    text = re.search(r"\[([^\]]*)\]\(\s*<?" + re.escape(href), line)
                    out[key] = Candidate(url=fetch, title=text.group(1).strip() if text else "")
                ref = f"{row['lab']}/{row['slug']}:{n}"
                if len(out[key].pages) < MAX_REFERRERS and not any(
                        r.rsplit(":", 1)[0] == f"{row['lab']}/{row['slug']}" for r in out[key].pages):
                    out[key].pages.append(ref)
    return out, read, unread


# --- the ledger ---------------------------------------------------------------------------------

def read_ledger(pack: Path) -> dict:
    try:
        return json.loads((pack / "ledger.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"labs": {}, "records": {}}


def write_ledger(pack: Path, ledger: dict) -> None:
    ledger["records"] = dict(sorted(ledger["records"].items()))
    core.write_if_changed(pack / "ledger.json", json.dumps(ledger, indent=1, ensure_ascii=False) + "\n")


def rule_decision(lab: core.Lab, manifest: core.Manifest, key: str, cand: Candidate) -> tuple[str, str, str] | None:
    """(decision, reason, who decided) where the manifest settles it; None leaves it to the model."""
    if any(canonical(p.url) == key for p in manifest.pages if p.lab == lab.id):
        return "include", "listed in the manifest", "owner"
    if reason := ignored(lab, cand.url) or ignored(lab, key):
        return "ignore", reason, "rule"
    for rx, reason in manifest.discovery.get("ignore", {}).items():
        if re.search(rx, cand.url) or re.search(rx, key):  # the address as linked, and as fetched (with .md)
            return "ignore", reason, "rule"
    if any(re.search(rx, cand.url) for rx in lab.discover):
        return "include", "matches a discovery rule", "rule"
    return None


def _basis(cand: Candidate) -> str:
    return hashlib.sha256(f"{cand.title}\n{cand.description}".encode()).hexdigest()[:16]


def update(ledger: dict, lab: core.Lab, manifest: core.Manifest, found: dict[str, Candidate],
           read: set[str], models: list[str]) -> list[str]:
    """Bring the lab's records in line with what was found (`read`: the indexes read this time).
    Manifest rules are applied afresh on every run. A model's decision stands until the page's
    title or description changes, a page that didn't link to it before does, or the lab's model
    list changes; then it is pending again.

    Returns the keys awaiting a decision."""
    records = ledger["records"]
    lab_state = ledger["labs"].setdefault(lab.id, {})
    models_changed = "models" in lab_state and lab_state["models"] != sorted(models)
    lab_state["models"] = sorted(models)
    now = core.now_iso()
    # A record that nothing lists or links to any more is dropped, and its page leaves the pack,
    # unless an index that listed it couldn't be read this time.
    for key in [k for k, r in records.items() if r["lab"] == lab.id and k not in found
                and set(r["found"]["indexes"]) <= read]:
        del records[key]
    pending = []
    for key, cand in found.items():
        rec = records.get(key)
        fresh = rec is None
        if fresh:
            rec = records[key] = {"lab": lab.id, "decision": "pending", "reason": "", "by": "", "at": now,
                                  "review": "new", "review_since": now}
        elif rec["lab"] != lab.id:
            continue  # another lab's record for the same address
        before = {r.rsplit(":", 1)[0] for r in rec.get("found", {}).get("pages", [])}
        newly_linked = not fresh and bool({r.rsplit(":", 1)[0] for r in cand.pages} - before)
        basis = _basis(cand)
        changed = not fresh and rec.get("basis") != basis
        rec.update(url=cand.url, title=cand.title or rec.get("title", ""), basis=basis,
                   found={"indexes": cand.indexes, "pages": cand.pages})
        ruled = rule_decision(lab, manifest, key, cand)
        if rec["by"] == "copy" and not (ruled and ruled[2] == "owner"):
            pass  # the same text as another page of the pack: `release_copies` says when to look again
        elif rec["by"] == "gone" and not (changed or newly_linked) and not (ruled and ruled[2] == "owner"):
            # Its address stopped answering and nothing about its listing has changed: it is decided.
            for stale in ("review", "review_since", "asked"):
                rec.pop(stale, None)
        elif ruled:
            if (rec["decision"], rec["reason"], rec["by"]) != ruled:
                rec.update(decision=ruled[0], reason=ruled[1], by=ruled[2], at=now)
            for stale in ("review", "review_since", "asked", "was", "same_as", "sha256"):
                rec.pop(stale, None)
        elif rec["by"] in ("owner", "rule", "gone"):
            # The rule that decided it is gone from the manifest, or the address is listed again.
            rec.update(decision="pending", reason="", by="", at=now, review="new", review_since=now)
        elif rec["by"] and (changed or newly_linked or models_changed):
            # The earlier decision stays in force until the page is decided again.
            rec["review"] = ("title or description changed" if changed else
                             "newly linked from a page in the pack" if newly_linked else
                             "the lab's model list changed")
            rec.setdefault("review_since", now)
        if rec.get("review"):
            pending.append(key)
    return pending


def decide(ledger: dict, key: str, decision: str, reason: str, who: str) -> None:
    rec = ledger["records"][key]
    rec.update(decision=decision, reason=reason, by=who, at=core.now_iso())
    for key in ("review", "review_since", "asked"):
        rec.pop(key, None)


def mark_gone(ledger: dict, url: str) -> None:
    """An included address answered 404 or 410: leave it out until its listing changes."""
    rec = ledger["records"].get(canonical(url))
    if rec:
        rec.update(decision="ignore", reason="the address returned 404 or 410", by="gone", at=core.now_iso())
        for key in ("review", "review_since", "asked"):
            rec.pop(key, None)


def mark_copy(ledger: dict, url: str, kept: str, sha256: str) -> None:
    """An included address holds the same text as the page `kept`: leave it out, and remember what
    it matched, so that it is fetched again only when that page changes."""
    rec = ledger["records"].get(canonical(url))
    if rec:
        rec.update(was=[rec["decision"], rec["reason"], rec["by"]], decision="ignore",
                   reason=f"the same text as {kept}", by="copy", at=core.now_iso(), same_as=kept, sha256=sha256)


def release_copies(ledger: dict, lab: core.Lab, pages: dict[str, str]) -> None:
    """Bring back the copies whose kept page has changed or left the pack (`pages`: slug -> hash of
    the lab's pages), so that the next fetch compares them again."""
    for rec in ledger["records"].values():
        if rec["lab"] == lab.id and rec["by"] == "copy" and pages.get(rec["same_as"]) != rec["sha256"]:
            decision, reason, by = rec.pop("was")
            rec.update(decision=decision, reason=reason, by=by, at=core.now_iso())
            del rec["same_as"], rec["sha256"]


def included_pages(ledger: dict, lab: core.Lab, manifest: core.Manifest) -> list[core.Page]:
    """Pages the ledger includes beyond the manifest's own. A page keeps the file name it was first
    given; two addresses that would share a name get different ones."""
    known = [p for p in manifest.pages if p.lab == lab.id]
    listed = {canonical(p.url) for p in known}
    taken = {p.slug for p in known} | {
        r["slug"] for r in ledger["records"].values() if r["lab"] == lab.id and r.get("slug")}
    pages = []
    for key, rec in ledger["records"].items():
        if rec["lab"] != lab.id or rec.get("decision") != "include" or key in listed:
            continue
        if not rec.get("slug"):
            rec["slug"] = unique_slug(key, taken)
            taken.add(rec["slug"])
        models = []
        for rx in lab.model_from:
            if m := re.search(rx, rec["url"]):
                models = [lab.model_prefix + m.group(1)]
                break
        kind = lab.discover_kind if any(re.search(rx, rec["url"]) for rx in lab.discover) else "general"
        pages.append(core.Page(lab=lab.id, slug=rec["slug"], title=rec.get("title") or rec["slug"],
                               url=rec["url"], kind=kind, models=models, discovered=True))
    return pages


def unique_slug(key: str, taken: set[str]) -> str:
    parts = [p for p in urlsplit(key).path.split("/") if p]
    slug = core.slug_from_url(key)
    depth = 2
    while slug in taken and depth <= len(parts):
        slug = re.sub(r"[^a-z0-9.-]+", "-", "-".join(parts[-depth:]).lower()).strip("-")
        depth += 1
    if query := urlsplit(key).query:
        slug = re.sub(r"[^a-z0-9.-]+", "-", f"{slug}-{query}".lower()).strip("-")
    while slug in taken:
        slug += "-" + hashlib.sha256(key.encode()).hexdigest()[:6]
    return slug
