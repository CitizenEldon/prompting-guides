"""Keeping the pack current: one refresh of the labs' pages (`refresh`), and the watcher pass around
it (`watch`): poll the signals, refresh, label, render, commit, notify."""

import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

from . import catalogue, classify, client, core, discovery, labels, pages, parse, releases, render, rewrite
from .net import Fetcher, validators

log = logging.getLogger("prompting_guides")

FULL_REFRESH_EVERY = timedelta(hours=24)
STALE_NOTICE_AFTER = timedelta(hours=24)


def fetcher_for(state: dict, manifest: core.Manifest) -> Fetcher:
    """The run's fetcher; bodies of indexes and signals are cached beside the state file."""
    return Fetcher(state["http"], core.STATE.parent / f"{core.STATE.stem}-cache")


# --- refresh ------------------------------------------------------------------------------------------


@dataclass
class _Run:
    """What the labs of one refresh share."""

    pack: Path
    manifest: core.Manifest
    fetcher: Fetcher
    old_rows: dict[tuple[str, str], dict]  # the index rows before this run, by (lab, slug)
    old_failing: dict[tuple[str, str], dict]  # what was failing before it, by (lab, what)
    ledger: dict
    decide: Callable | None
    progress: Callable | None
    lock: threading.Lock = field(default_factory=threading.Lock)  # guards the ledger

    def failure(self, lab: str, what: str, error: str) -> dict:
        since = self.old_failing.get((lab, what), {}).get("since") or core.now_iso()
        return {"lab": lab, "what": what, "since": since, "error": error[:200]}


@dataclass
class _LabResult:
    found: dict[tuple[str, str], dict] = field(default_factory=dict)  # the lab's index rows
    report: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)  # what has no copy to fall back on


def refresh(
    labs: list[str] | dict[str, str] | None = None,
    pack: Path = core.PACK,
    manifest: core.Manifest | None = None,
    progress=None,
    workers: int = 4,
    fetcher: Fetcher | None = None,
    decide=None,
) -> list[dict]:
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
    manifest = manifest or core.load_manifest()
    fetcher = fetcher or Fetcher()
    if labs is None:
        labs = [lab.id for lab in manifest.labs]
    modes = labs if isinstance(labs, dict) else dict.fromkeys(labs, "all")
    old = core.read_index(pack)
    run = _Run(
        pack,
        manifest,
        fetcher,
        {(p["lab"], p["slug"]): p for p in old.get("pages", [])},
        {(f["lab"], f["what"]): f for f in old.get("failing", [])},
        discovery.read_ledger(pack),
        decide,
        progress,
    )
    listed = {lab.id for lab in manifest.labs}
    report = []
    for (lab, slug), row in run.old_rows.items():
        if lab not in listed:
            _drop(pack, row)
            report.append({"lab": lab, "slug": slug, "status": "removed", "error": "its lab is no longer listed"})
    # Labs this run doesn't touch keep their rows.
    entries = {k: v for k, v in run.old_rows.items() if k[0] in listed and k[0] not in modes}
    failing = [f for f in run.old_failing.values() if f["lab"] in listed and f["lab"] not in modes]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for out in pool.map(
            lambda lab: _refresh_lab(run, lab, modes[lab.id]), [lab for lab in manifest.labs if lab.id in modes]
        ):
            entries.update(out.found)
            report += out.report
            failing += out.failures
    discovery.write_ledger(pack, run.ledger)
    for alias in write_index(pack, manifest, list(entries.values()), fetcher, failing):
        report.append({"lab": "alias", "slug": alias, "status": "alias"})
    return report


def _refresh_lab(run: _Run, lab: core.Lab, mode: str) -> _LabResult:
    out = _LabResult()
    lab_pages = _discover(run, lab, out)
    if run.progress:
        run.progress(lab.id, 0, len(lab_pages), 0)
    for n, page in enumerate(lab_pages, 1):
        _fetch(run, page, mode, out)
        if run.progress:
            run.progress(lab.id, n, len(lab_pages), sum(r["status"] == "failed" for r in out.report))
    _keep_one_copy(run, out)
    # Pages that left the manifest, or that the ledger no longer includes, are dropped (Git
    # history keeps them).
    current = {(p.lab, p.slug) for p in lab_pages}
    for key, row in run.old_rows.items():
        if key[0] == lab.id and key not in current:
            _drop(run.pack, row)
            out.report.append({"lab": key[0], "slug": key[1], "status": "removed", "error": "no longer listed"})
    return out


def _discover(run: _Run, lab: core.Lab, out: _LabResult) -> list[core.Page]:
    """Bring the ledger in line with what the lab lists and links to, have the open candidates
    decided, and return the pages the pack should hold: the manifest's and the ledger's."""
    rows = [r for (lab_id, _), r in run.old_rows.items() if lab_id == lab.id]
    try:
        cands, read, unread = discovery.candidates(lab, run.manifest, run.pack, rows, run.fetcher)
    except Exception as exc:  # noqa: BLE001 - discovery is best effort; the ledger keeps its decisions
        log.warning("discovery failed for %s: %s", lab.id, exc)
        out.failures.append(run.failure(lab.id, "discovery", str(exc)))
    else:
        out.failures += [run.failure(lab.id, f"index {index}", "could not be read") for index in unread]
        with run.lock:
            models = [m.id for m in run.manifest.models if m.lab == lab.id]
            pending = discovery.update(run.ledger, lab, run.manifest, cands, read, models)
        if pending and run.decide:
            # Outside the lock, so that other labs don't wait for the model: `decide` changes only
            # this lab's records.
            try:
                run.decide(lab, cands, pending, run.ledger)
            except Exception as exc:  # noqa: BLE001 - they stay pending and are asked about again
                log.warning("deciding candidates for %s: %s", lab.id, exc)
    with run.lock:
        discovery.release_copies(run.ledger, lab, {r["slug"]: r.get("sha256") for r in rows})
        return [p for p in run.manifest.pages if p.lab == lab.id] + discovery.included_pages(
            run.ledger, lab, run.manifest
        )


def _fetch(run: _Run, page: core.Page, mode: str, out: _LabResult) -> None:
    """Check one page, and record its index row (while the pack holds a copy) and its report row."""
    key, path = (page.lab, page.slug), run.pack / page.file
    prev = run.old_rows.get(key)
    held = bool(prev) and path.exists()  # the pack has a copy of it
    good = held and not prev.get("stale")
    kept = (
        asdict(page)
        | {"file": page.file}
        | {
            k: prev[k]
            for k in ("sha256", "chars", "content_type", "fetched_at", "etag", "modified")
            if prev and k in prev
        }
    )
    if good and mode == "new":
        out.found[key] = kept
        return
    # The validators belong to the copy in this pack; a changed selector needs the page again.
    saved = kept if good and prev.get("select", "") == page.select else None
    row = {"lab": page.lab, "slug": page.slug}
    try:
        got = pages.fetch_page(page, run.fetcher, saved, path.read_text() if held else None)
    except pages.Gone as exc:
        if held and run.ledger["records"].get(discovery.canonical(page.url), {}).get("found", {}).get("indexes"):
            # The lab's index still lists it, so the fault may be the address or the way it is read.
            out.report.append(row | {"status": "failed", "error": f"{exc}, though the lab's index lists it"})
            out.found[key] = kept | {"stale": True, "stale_since": prev.get("stale_since") or core.now_iso()}
            return
        out.report.append(row | {"status": "removed", "error": str(exc)})
        _drop(run.pack, kept)
        with run.lock:
            discovery.mark_gone(run.ledger, page.url)
    except Exception as exc:  # noqa: BLE001 - keep the last good copy
        out.report.append(row | {"status": "failed", "error": str(exc)})
        if held:
            out.found[key] = kept | {"stale": True, "stale_since": prev.get("stale_since") or core.now_iso()}
        else:  # a new page that has never been fetched
            out.failures.append(run.failure(page.lab, page.slug, str(exc)))
    else:
        if got is None:  # 304: the saved copy is current
            out.found[key] = kept
            out.report.append(row | {"status": "unchanged", "chars": prev["chars"]})
            return
        text, resp = got
        sha = pages.content_hash(text)
        status = "new" if not prev else "changed" if prev.get("sha256") != sha else "unchanged"
        if status != "unchanged" or not path.exists():
            core.write_if_changed(path, text)
        fetched = core.now_iso()
        out.found[key] = (  # in the order of `kept`, so that a row reads the same after either kind of pass
            asdict(page)
            | {
                "file": page.file,
                "sha256": sha,
                "chars": len(text),
                "content_type": resp.content_type,
                "fetched_at": fetched if status != "unchanged" else prev.get("fetched_at", fetched),
            }
            | validators(resp)
        )
        out.report.append(row | {"status": status, "chars": len(text)})


def _keep_one_copy(run: _Run, out: _LabResult) -> None:
    """Where a lab publishes the same text at several addresses, keep the copy the manifest lists
    (else the first by name); the ledger remembers the others."""
    first: dict[str, tuple[str, str]] = {}
    for key, entry in sorted(out.found.items(), key=lambda kv: (kv[1]["discovered"], kv[0])):
        kept_key = first.setdefault(entry.get("sha256") or key[1], key)
        if kept_key == key or not entry["discovered"]:
            continue
        del out.found[key]
        _drop(run.pack, entry)
        out.report[:] = [r for r in out.report if (r["lab"], r["slug"]) != key or r["status"] == "failed"]
        out.report.append(
            {"lab": key[0], "slug": key[1], "status": "removed", "error": f"the same text as {kept_key[1]}"}
        )
        with run.lock:
            discovery.mark_copy(run.ledger, entry["url"], kept_key[1], entry["sha256"])


def _drop(pack: Path, row: dict) -> None:
    """Remove a page's copy and its stored answers from the pack."""
    (pack / row["file"]).unlink(missing_ok=True)
    labels.path_for(pack, row).unlink(missing_ok=True)


def resolve_aliases(manifest: core.Manifest, fetcher: Fetcher) -> dict:
    """Aliases such as ChatGPT's "Latest": read the current mapping from its official page."""
    out = {}
    for name, spec in manifest.aliases.items():
        value, source = spec.get("value", ""), "manifest"
        if spec.get("url") and spec.get("pattern"):
            try:
                resp = fetcher.resource(spec["url"])
                text = resp.text
                if "html" in resp.content_type:
                    text = pages.html_to_md(text)
                if resp.status == 200 and (m := re.search(spec["pattern"], text)):
                    found = m.group(1).strip()
                    value = spec.get("map", {}).get(found, found)
                    source = spec["url"]
            except Exception as exc:  # noqa: BLE001 - the manifest's value stands
                log.warning("alias %s: %s", name, exc)
        out[name] = {"value": value, "source": source, "description": spec.get("description", "")}
        if spec.get("routed"):  # the product picks the model per request: the value is only its usual pick
            out[name]["routed"] = True
    return out


def write_index(
    pack: Path, manifest: core.Manifest, entries: list[dict], fetcher: Fetcher, failing: list[dict] | None = None
) -> list[str]:
    """Write index.json (`render.render` writes SKILL.md, the labs' INDEX.md and the reading files).

    `failing` lists what has no copy to fall back on: new pages never fetched, and unreadable indexes.

    Returns the aliases whose value changed (e.g. ChatGPT "Latest" moving to a new model)."""
    entries.sort(key=lambda e: (e["lab"], e["kind"] != "general", e["slug"]))
    old = core.read_index(pack)
    for row in entries:
        if row["lab"] == "anthropic" and row["slug"] == "effort-per-message":
            scope = parse.parse((pack / row["file"]).read_text()).meta.get("models")
            if scope:
                row["models"] = scope
    manifest = catalogue.expand(manifest, pack, entries)
    index = {
        "generated_at": core.now_iso(),
        "labs": [asdict(lab) for lab in manifest.labs],
        "models": [asdict(m) for m in manifest.models],
        "aliases": resolve_aliases(manifest, fetcher),
        "pages": entries,
        "failing": sorted(failing or [], key=lambda f: (f["lab"], f["what"])),
    }
    moved = [
        f"{k}: {old.get('aliases', {}).get(k, {}).get('value')} -> {v['value']}"
        for k, v in index["aliases"].items()
        if old.get("aliases") and old["aliases"].get(k, {}).get("value") != v["value"]
    ]
    if {k: v for k, v in old.items() if k != "generated_at"} == {k: v for k, v in index.items() if k != "generated_at"}:
        index["generated_at"] = old["generated_at"]  # nothing but the clock moved
    core.write_if_changed(pack / "index.json", json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    return moved


# --- git and notifications ----------------------------------------------------------------------------


def git(pack: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(pack), *args], capture_output=True, text=True, check=False)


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
    git(
        pack,
        "-c",
        "user.name=prompting-guides",
        "-c",
        "user.email=prompting-guides@localhost",
        "commit",
        "-q",
        "-m",
        f"Update guides: {summary}",
    )
    return summary


def notify(title: str, message: str, link: str) -> None:
    """A macOS notification; clicking it opens `link`. Where terminal-notifier is missing or not
    allowed to notify, a plain notification is sent, which can't be clicked."""
    if tool := shutil.which("terminal-notifier"):
        command = [tool, "-title", title, "-message", message, "-open", link]
        if subprocess.run(command, capture_output=True, check=False).returncode == 0:
            return
    script = f"display notification {json.dumps(message, ensure_ascii=False)} with title {json.dumps(title)}"
    subprocess.run(["osascript", "-e", script], capture_output=True, check=False)


def fix_link(news: dict[str, str]) -> str:
    """A link that opens a new Claude Code session in this repository with the request to fix `news`
    typed in, ready to send."""
    found = "\n".join(f"- {title}: {details}" for title, details in news.items())
    prompt = (
        "The prompting-guides watcher found something it can't repair by itself:\n\n"
        f"{found}\n\n"
        "Read README.md, find the cause and fix it. A new model goes in the `models` and `pages` lists in "
        "manifest.toml. Then run `.venv/bin/prompting-guides watch`, check the result in the pack, and tell me "
        "what you changed."
    )
    return "claude://code/new?" + urlencode({"q": prompt, "folder": str(core.REPO)}, quote_via=quote)


def stale_notice(index: dict, state: dict, reviews: dict, unsorted: list[str], day_ago: str) -> str:
    """Report each persistent problem once. A review can be pending while downloads are current."""
    seen = state.setdefault("unsorted", {})
    state["unsorted"] = {name: seen.get(name) or core.now_iso() for name in unsorted}
    problems = {
        name: f"Download failed for {name}"
        for name, since in core.failing_since(index).items()
        if since and since <= day_ago
    }
    for name, since in state["unsorted"].items():
        if since <= day_ago:
            problems[f"{name} (unsorted)"] = f"Missing labels for {name}"
    for url, rec in reviews.items():
        if rec.get("review") and (rec.get("review_since") or rec["at"]) <= day_ago:
            name = rec.get("title") or url
            problems[url] = f"Link awaiting review — {rec['lab']} / {name}"

    told = state["notified"].get("stale", [])
    due = [message for key, message in problems.items() if key not in told]
    state["notified"]["stale"] = list(problems)
    return "\n".join(due)


# --- the watcher pass -----------------------------------------------------------------------------


def check_signals(manifest: core.Manifest, fetcher: Fetcher) -> dict[str, str]:
    """Labs whose signal pages or indexes changed since the last check.

    A changed signal page (a model list, release notes) gives "all": every page of the lab is
    checked again. A changed index alone gives "new": discovery runs and only new pages are fetched."""
    changed: dict[str, str] = {}
    for lab in manifest.labs:
        for url, mode in [*((u, "all") for u in lab.signals), *((u, "new") for u in lab.indexes)]:
            seen_before = url in fetcher.resources  # an earlier run, or a fetch, saved its body
            try:
                resp = fetcher.resource(url)
            except Exception as exc:  # noqa: BLE001 - it is polled again on the next pass
                log.warning("signal %s: %s", url, exc)
                continue
            if resp.status != 200:
                continue
            text = resp.text
            if "html" in resp.content_type:
                try:
                    text = pages.html_to_md(text)
                except ValueError:
                    pass
            saved = fetcher.resources.setdefault(url, {})
            before, saved["sha256"] = saved.get("sha256"), pages.content_hash(text)
            # Without an earlier hash, a body that differs from the saved one still counts.
            moved = before != saved["sha256"] if before else (seen_before and resp.changed)
            if moved and changed.get(lab.id) != "all":
                changed[lab.id] = mode
    return changed


def retired(model_id: str, listed: list[str]) -> bool:
    """Whether a model id the catalogue doesn't list is an earlier version of one it does:
    `claude-opus-4-7` beside `claude-opus-5-5`. A newer version, or a family the catalogue lacks, is
    a model the owner hasn't listed yet."""

    def split(mid: str) -> tuple[str, tuple[int, ...]]:
        parts = re.split(r"[-_. ]", mid.lower())
        return "-".join(p for p in parts if not p.isdigit()), tuple(int(p) for p in parts if p.isdigit())

    family, version = split(model_id)
    return any(f == family and v >= version for f, v in map(split, listed))


def missing_models(before: dict, after: dict, old_aliases: dict, aliases: dict) -> list[str]:
    """Text models that a new guide or a changed product alias names and the catalogue doesn't list."""
    if not before:
        return []

    def text_models(view):
        return {
            k.rsplit("/", 1)[1][:-3]
            for k, entry in view.get("files", {}).items()
            if k.startswith("skill/") and "/models/" in k and entry.get("text", True)
        }

    listed = list(after.get("models", {}))
    missing = {m for m in text_models(after) - text_models(before) if m not in listed and not retired(m, listed)}
    for key, entry in aliases.items():
        target = entry["value"]
        if target and target not in listed and target != old_aliases.get(key, {}).get("value"):
            missing.add(target)
    return sorted(missing)


def watch(
    pack: Path = core.PACK,
    force_full: bool = False,
    manifest: core.Manifest | None = None,
    use_git: bool = True,
    notify_changes: bool = True,
    progress=None,
    use_model: bool = True,
    review_new_models: bool = False,
) -> dict:
    """One watcher pass: poll signals; refresh labs that changed, or everything once a day; classify
    the pages whose text changed; render the reading files; commit the pack; notify. Pages whose
    last fetch failed are tried again on every pass.

    Only a machine with a classification key runs the model step; elsewhere new candidates stay
    undecided and changed pages keep their earlier passages. An embedding app passes its own
    manifest and turns off Git and notifications."""
    manifest = manifest or core.load_manifest()
    state = core.load_state()
    fetcher = fetcher_for(state, manifest)
    model = client.connect(manifest) if use_model and not review_new_models else None
    first_run = not (pack / "index.json").exists()
    changed = check_signals(manifest, fetcher)
    day_ago = (datetime.now(UTC) - STALE_NOTICE_AFTER).isoformat(timespec="seconds")
    last_full = datetime.fromisoformat(state["last_full"]) if state.get("last_full") else None
    full = force_full or first_run or not last_full or datetime.now(UTC) - last_full > FULL_REFRESH_EVERY
    index = core.read_index(pack)
    old_aliases = index.get("aliases", {})
    if full:
        modes = {lab.id: "all" for lab in manifest.labs}
    else:
        modes = {name.split("/")[0]: "new" for name in core.failing_since(index)} | changed
        if model:
            for rec in discovery.read_ledger(pack)["records"].values():
                if discovery.review_due(rec, day_ago):
                    modes.setdefault(rec["lab"], "new")
        # A new catalogue can arrive after the lab's release signal has already been seen.
        current = catalogue.expand(manifest, pack, index.get("pages", []))
        for lab in manifest.labs:
            previous = [m for m in index.get("models", []) if m["lab"] == lab.id]
            if previous != [asdict(m) for m in current.models if m.lab == lab.id]:
                modes[lab.id] = "all"
    report = []
    if not model:
        discovery.seed_decisions(pack)
    if modes:
        decide = discovery.decider(manifest, model, fetcher) if model else None
        report = refresh(modes, pack, manifest, progress=progress, fetcher=fetcher, decide=decide)
        # Discovery reads the pages before they are fetched, so the links of a new or changed page
        # count from the next round: repeat it for those labs until no page is new, so that the
        # ledger holds every link the pack's pages contain. (Without a model, a decision that came
        # with the tool also takes effect only once a page in the pack links to its address.)
        latest = report
        for _ in range(10):
            grew = {r["lab"]: "new" for r in latest if r["status"] in ("new", "changed")}
            if not grew:
                break
            if not model:
                discovery.seed_decisions(pack)
            latest = refresh(grew, pack, manifest, progress=progress, fetcher=fetcher, decide=decide)
            report += latest
        if not model:
            discovery.seed_decisions(pack)  # with every page in: what still differs stays flagged
        if full:
            state["last_full"] = core.now_iso()
    manifest = catalogue.expand(manifest, pack, core.read_index(pack)["pages"])
    reviews_done = releases.review(pack, manifest, index.get("models", [])) if review_new_models else {}
    # A page the model couldn't sort is tried again a day later, not on every pass.
    tried = state.setdefault("sort_failed", {})
    sorting = classify.classify_changed(pack, manifest, model, wait={n for n, when in tried.items() if when > day_ago})
    for row in sorting:
        name = f"{row['lab']}/{row['slug']}"
        if row["status"] == "classified" or not model:
            tried.pop(name, None)
        elif row.get("error") != "waiting to be tried again":
            tried[name] = core.now_iso()
    if model:
        rewrite.judge(pack, manifest, model)
    try:
        before = json.loads((pack / "views" / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        before = {}
    after = render.render(pack, manifest)
    summary = commit(pack, report) if use_git else summarize(report)
    index = core.read_index(pack)
    unsorted = [f"{r['lab']}/{r['slug']}" for r in sorting if r["status"] != "classified"]
    # A machine set up to classify reports what waits for the model, also while its key can't be read.
    configured = model or client.configured(manifest)
    reviews = discovery.read_ledger(pack)["records"] if configured else {}
    stale = stale_notice(index, state, reviews, unsorted if configured else [], day_ago)
    news = {}
    if missing := missing_models(before, after, old_aliases, index.get("aliases", {})):
        news["Models to add to the catalog"] = ", ".join(missing)
    # An owner's ruling that names no block (its text has changed) is reported once.
    told = state["notified"].setdefault("override", [])
    unmatched = after.get("unmatched_overrides", [])
    if new := [k for k in unmatched if k not in told]:
        news["Rulings to repair: their section is gone"] = ", ".join(new)
    told[:] = unmatched
    core.save_state(state)
    if stale:
        news["Still failing after 24 hours"] = stale
    if notify_changes and news:
        message = "\n".join(f"{title} — {details}" for title, details in news.items())
        if len(message) > 220:
            message = message[:190] + "… See watch.out.log"
        notify("Prompting guides: click to have Claude fix this", message, fix_link(news))
    failed = [r for r in report if r["status"] == "failed"]
    return {
        "full": full,
        "signal_changes": sorted(changed),
        "summary": summary,
        "notified": news,
        "failed": failed,
        "classified": sum(r["status"] == "classified" for r in sorting),
        "unsorted": unsorted,
        "model_use": model.usage if model else None,
        "release_reviews": reviews_done,
        "stale": sorted(core.failing_since(index)),
    }


# --- what waits for a model ---------------------------------------------------------------------------


def waiting(pack: Path, manifest: core.Manifest) -> set[str]:
    """The links without a current decision and the pages without current labels."""
    manifest = catalogue.expand(manifest, pack, core.read_index(pack)["pages"])
    links = {key for key, rec in discovery.read_ledger(pack)["records"].items() if rec.get("review")}
    return links | classify.due_pages(pack, manifest)


def sort(pack: Path = core.PACK) -> str:
    """Settle what passes without a model left waiting, and return a line that says what was done.

    The pass runs on a copy of the pack, and the pack takes the result by a Git fast-forward. A run
    that fails, settles nothing or is overtaken by another pass therefore changes nothing in it."""
    manifest = core.load_manifest()
    before = waiting(pack, manifest)
    if not before:
        return "nothing waits for a model; the pack is unchanged"
    if not client.connect(manifest):
        raise RuntimeError("no model to ask")
    with tempfile.TemporaryDirectory(dir=core.STATE.parent) as tmp:
        copy = Path(tmp) / "pack"
        subprocess.run(["git", "clone", "-q", str(pack), str(copy)], check=True)
        # `watch` leaves a day between two attempts; a daily run would fall just short of it.
        ledger = discovery.read_ledger(copy)
        for rec in ledger["records"].values():
            rec.pop("asked", None)
        discovery.write_ledger(copy, ledger)
        state = core.load_state()
        state.pop("sort_failed", None)
        core.save_state(state)
        result = watch(copy, notify_changes=False)
        after = waiting(copy, manifest)
        if not before - after:
            raise RuntimeError(f"none of the {len(before)} waiting links and pages was settled")
        pulled = git(pack, "pull", "-q", "--ff-only", str(copy), "HEAD")
        if pulled.returncode != 0:
            raise RuntimeError(f"the pack could not take the result: {pulled.stderr.strip().splitlines()[-1]}")
    return (
        f"settled {len(before - after)} of {len(before)} waiting links and pages, {len(after)} wait now; "
        f"{result['summary']}; {json.dumps(result['model_use'])}"
    )
