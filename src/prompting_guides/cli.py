"""`prompting-guides fetch | watch | status | install | uninstall`."""

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from . import core

LABEL = "local.prompting-guides.watch"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
# Agent skill folders that should see the pack (each gets a symlink to it).
SKILL_DIRS = [Path.home() / d for d in (".claude/skills", ".grok/skills", ".gemini/config/skills")]


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_fetch(args) -> None:
    state = core.load_state()
    report = core.refresh(args.lab or None, core.PACK, fetcher=core.fetcher_for(state))
    core.save_state(state)
    summary = core.commit(core.PACK, report)
    for row in report:
        if args.verbose or row["status"] != "unchanged":
            print(f"{row['status']:10} {row['lab']}/{row['slug']}  {row.get('error', '')}")
    print(summary or "no changes")
    if any(r["status"] == "failed" for r in report):
        sys.exit(1)


def cmd_watch(args) -> None:
    _print(core.watch(core.PACK, force_full=args.full))


def cmd_status(_args) -> None:
    index = core.read_index(core.PACK)
    pages = index.get("pages", [])
    by_lab: dict[str, int] = {}
    for p in pages:
        by_lab[p["lab"]] = by_lab.get(p["lab"], 0) + 1
    state = core.load_state()
    _print({
        "pack": str(core.PACK),
        "generated_at": index.get("generated_at"),
        "pages": by_lab,
        "stale": {f"{p['lab']}/{p['slug']}": p.get("stale_since", "") for p in pages if p.get("stale")},
        "aliases": {k: v["value"] for k, v in index.get("aliases", {}).items()},
        "last_full_refresh": state.get("last_full"),
        "signals_tracked": len(state["http"].get("resources", {})),
        "watcher": subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                                  capture_output=True).returncode == 0,
    })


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
        cmd_fetch(argparse.Namespace(lab=None, verbose=False))
    for path in link_skill():
        print(f"linked {path}")
    if not args.no_agent:
        program = core.REPO / ".venv" / "bin" / "prompting-guides"
        core.LOGS.mkdir(parents=True, exist_ok=True)
        plist = (core.REPO / "launchd" / "watch.plist.template").read_text().format(
            label=LABEL, program=program, repo=core.REPO, logs=core.LOGS, interval=args.interval)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        PLIST.write_text(plist)
        subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
        print(f"watcher {LABEL} runs every {args.interval} s")


def cmd_uninstall(_args) -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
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
    f = sub.add_parser("fetch", help="download pages (all labs, or --lab) into the pack and commit")
    f.add_argument("--lab", action="append", help="lab id; repeatable")
    f.add_argument("-v", "--verbose", action="store_true")
    f.set_defaults(func=cmd_fetch)
    w = sub.add_parser("watch", help="one watcher pass: poll change signals, refresh what changed")
    w.add_argument("--full", action="store_true", help="refresh every lab now")
    w.set_defaults(func=cmd_watch)
    sub.add_parser("status", help="what the pack holds").set_defaults(func=cmd_status)
    i = sub.add_parser("install", help="create the pack, link it into agent skill folders, start the watcher")
    i.add_argument("--no-fetch", action="store_true")
    i.add_argument("--no-agent", action="store_true")
    i.add_argument("--interval", type=int, default=3600, help="watcher interval in seconds")
    i.set_defaults(func=cmd_install)
    sub.add_parser("uninstall", help="stop the watcher and remove skill links").set_defaults(func=cmd_uninstall)
    args = p.parse_args()
    args.func(args)
