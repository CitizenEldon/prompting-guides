"""`prompting-guides fetch | watch | sort | classify | render | blocks | target | status | install | uninstall`."""

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from . import (
    catalogue,
    classify,
    client,
    core,
    discovery,
    labels,
    parse,
    render,
    rewrite,
    targets,
    watcher,
)

LABEL = "local.prompting-guides.watch"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
# Agent skill folders that should see the pack (each gets a symlink to it).
SKILL_DIRS = [Path.home() / d for d in (".claude/skills", ".grok/skills", ".gemini/config/skills")]


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_fetch(args) -> None:
    """Download and render. New text gets its labels from `classify` or the next `watch`."""
    state, manifest = core.load_state(), core.load_manifest()
    fetcher = watcher.fetcher_for(state, manifest)
    model = None if args.no_model else client.connect(manifest)
    decide = discovery.decider(manifest, model, fetcher) if model else None
    report = watcher.refresh(args.lab or None, core.PACK, manifest, fetcher=fetcher, decide=decide)
    core.save_state(state)
    render.render(core.PACK, manifest)
    summary = watcher.commit(core.PACK, report)
    for row in report:
        if args.verbose or row["status"] != "unchanged":
            print(f"{row['status']:10} {row['lab']}/{row['slug']}  {row.get('error', '')}")
    print(summary or "no changes")
    if any(r["status"] == "failed" for r in report):
        sys.exit(1)


def cmd_classify(args) -> None:
    manifest = catalogue.expand(core.load_manifest(), core.PACK, core.read_index()["pages"])
    model = client.connect(manifest)
    if not model:
        sys.exit("no classification key or Claude Code sign-in: see Install in README.md")
    only, batch = args.what or None, True if args.batch else None

    def progress(n: int, total: int, row: dict) -> None:
        print(f"{n}/{total} {row['status']:12} {row['lab']}/{row['slug']}  {row.get('error', '')}", flush=True)

    report = classify.classify_changed(core.PACK, manifest, model, only, progress=progress, batch=batch)
    if not args.no_rewrite:
        rewrite.judge(core.PACK, manifest, model, only, batch)
    print(json.dumps(model.usage))
    if any(r["status"] != "classified" for r in report):
        sys.exit(1)


def cmd_render(_args) -> None:
    view = render.render(core.PACK, core.load_manifest())
    for lab_id, lab in view["labs"].items():
        print(f"{lab_id:<11} {len(lab['files']):>3} files  {lab['coverage']}")
    for key in view["unmatched_overrides"]:
        print(f"the ruling {key!r} in [classification.override] matches no block")


def cmd_blocks(args) -> None:
    """A page's blocks as the labels see them. `[classification.override]` names one by its heading or
    its hash: "lab/slug#<heading>" = { use = [...], models = [...], environments = [...], modality = "..." }."""
    manifest = catalogue.expand(core.load_manifest(), core.PACK, core.read_index()["pages"])
    lab, _, slug = args.page.partition("/")
    row = next((r for r in core.read_index(core.PACK)["pages"] if (r["lab"], r["slug"]) == (lab, slug)), None)
    if not row:
        sys.exit(f"no page {args.page} in the pack")
    parsed = parse.parse((core.PACK / row["file"]).read_text(), parse.model_names(manifest, lab))
    known = labels.lab_labels(core.PACK / "classifications" / lab, manifest)
    for b, h in zip(parsed.blocks, labels.block_hashes(row, parsed, manifest), strict=True):
        label = known.get(h)
        ruling = labels.override_for(manifest, args.page, h, b.path)
        shown = (
            "no label"
            if not label
            else (
                f"{','.join((label | ruling)['use'])}  models={','.join((label | ruling)['models']) or '-'}  "
                f"environments={','.join((label | ruling)['environments']) or '-'}  {(label | ruling)['modality']}"
                + (f"  units={label['units']}" if label.get("units") else "")
                + (f"  rewrite={label['rw']['keep']}" if "rw" in label else "")
                + (f"  [{label['by']}]" if label.get("by") else "")
                + ("  [owner's ruling]" if ruling else "")
            )
        )
        print(
            f"{h[:12]}  {b.n:>3}  {(' > '.join(b.path) or '(top)')[:70]}{' | ' + b.label if b.label else ''}\n{'':17}{shown}"
        )


def cmd_target(args) -> None:
    found = targets.resolve(
        targets.read_views(core.PACK), args.model or "", args.lab or "", args.env or "", args.kind or ""
    )
    for f in found["files"]:
        print(f"{f['passages']:>4} passages  ~{max(1, round(f['chars'] / 4000)):>3}k tokens  {'  '.join(f['paths'])}")
    for rel in found["missing"]:
        print(f"   - nothing published for {rel}")
    print(f"{found['lab']}: {found['coverage']}" + (f". {found['note']}" if found["note"] else ""))


def cmd_watch(args) -> None:
    _print(
        watcher.watch(
            core.PACK, force_full=args.full, use_model=not args.no_model, review_new_models=args.review_new_models
        )
    )


def cmd_sort(_args) -> None:
    try:
        print(watcher.sort())
    except Exception as exc:  # noqa: BLE001 - whatever ended the run, the pack is as it was
        sys.exit(f"the pack is unchanged: {exc}")


def cmd_status(_args) -> None:
    index = core.read_index(core.PACK)
    pages = index.get("pages", [])
    by_lab: dict[str, int] = {}
    for p in pages:
        by_lab[p["lab"]] = by_lab.get(p["lab"], 0) + 1
    state = core.load_state()
    _print(
        {
            "pack": str(core.PACK),
            "generated_at": index.get("generated_at"),
            "pages": by_lab,
            "stale": {f"{p['lab']}/{p['slug']}": p.get("stale_since", "") for p in pages if p.get("stale")},
            "aliases": {k: v["value"] for k, v in index.get("aliases", {}).items()},
            "last_full_refresh": state.get("last_full"),
            "signals_tracked": len(state["http"].get("resources", {})),
            "watcher": subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False
            ).returncode
            == 0,
        }
    )


def link_skill() -> list[str]:
    done = []
    for d in SKILL_DIRS:
        if not d.exists():
            continue
        link = d / core.PACK.name
        if link.is_symlink() or not link.exists():
            link.unlink(missing_ok=True)
            link.symlink_to(core.PACK)
            done.append(str(link))
    return done


def cmd_install(args) -> None:
    core.PACK.mkdir(parents=True, exist_ok=True)
    if not args.no_fetch:
        cmd_fetch(argparse.Namespace(lab=None, verbose=False, no_model=False))
    for path in link_skill():
        print(f"linked {path}")
    if not args.no_agent:
        program = core.REPO / ".venv" / "bin" / "prompting-guides"
        core.LOGS.mkdir(parents=True, exist_ok=True)
        plist = (
            (core.REPO / "launchd" / "watch.plist.template")
            .read_text()
            .format(label=LABEL, program=program, repo=core.REPO, logs=core.LOGS, interval=args.interval)
        )
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        PLIST.write_text(plist)
        subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
        print(f"watcher {LABEL} runs every {args.interval} s")


def cmd_uninstall(_args) -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, check=False)
    PLIST.unlink(missing_ok=True)
    for d in SKILL_DIRS:
        link = d / core.PACK.name
        if link.is_symlink():
            link.unlink()
    print(f"removed the watcher and skill links; the pack stays at {core.PACK}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="prompting-guides", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download pages (all labs, or --lab) into the pack, render and commit")
    f.add_argument("--lab", action="append", help="lab id; repeatable")
    f.add_argument("-v", "--verbose", action="store_true")
    f.add_argument("--no-model", action="store_true", help="leave undecided candidates pending")
    f.set_defaults(func=cmd_fetch)
    w = sub.add_parser("watch", help="one watcher pass: poll change signals, refresh what changed")
    w.add_argument("--full", action="store_true", help="refresh every lab now")
    mode = w.add_mutually_exclusive_group()
    mode.add_argument(
        "--review-new-models", action="store_true", help="review only new model guides within the configured budget"
    )
    mode.add_argument("--no-model", action="store_true", help="skip the classification step")
    w.set_defaults(func=cmd_watch)
    sub.add_parser(
        "sort", help="decide the links and label the pages that wait for a model, on a copy of the pack"
    ).set_defaults(func=cmd_sort)
    c = sub.add_parser("classify", help="classify pages whose text or policy changed (needs the key or Claude Code)")
    c.add_argument("what", nargs="*", help="lab or lab/page; default: every page")
    c.add_argument("--batch", action="store_true", help="use the Batches API (half the price, slower)")
    c.add_argument("--no-rewrite", action="store_true", help="skip judging passages for rewriting")
    c.set_defaults(func=cmd_classify)
    b = sub.add_parser("blocks", help="a page's blocks with their hashes and labels, for owner rulings")
    b.add_argument("page", help="lab/slug")
    b.set_defaults(func=cmd_blocks)
    sub.add_parser("render", help="write the reading files, SKILL.md and the indexes from the pack").set_defaults(
        func=cmd_render
    )
    t = sub.add_parser("target", help="the reading files for a model, an environment and a kind of prompt")
    t.add_argument("--model", help="model id or name, e.g. opus")
    t.add_argument("--lab", help="lab id, when the model is unknown or chosen by the product")
    t.add_argument("--env", help="environment id, e.g. codex")
    t.add_argument(
        "--kind", choices=["system", "instructions", "tools", "delegation", "effort", "image", "video", "audio"]
    )
    t.set_defaults(func=cmd_target)
    sub.add_parser("status", help="what the pack holds").set_defaults(func=cmd_status)
    i = sub.add_parser("install", help="create the pack, link it into agent skill folders, start the watcher")
    i.add_argument("--no-fetch", action="store_true")
    i.add_argument("--no-agent", action="store_true")
    i.add_argument("--interval", type=int, default=3600, help="watcher interval in seconds")
    i.set_defaults(func=cmd_install)
    sub.add_parser("uninstall", help="stop the watcher and remove skill links").set_defaults(func=cmd_uninstall)
    args = p.parse_args()
    args.func(args)
