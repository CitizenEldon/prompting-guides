"""The answers stored in the pack: `classifications/<lab>/<page>.json` holds a page's labels, keyed
by block hash, and its effort facts. They are ids, numbers and hashes, never page text.

A label belongs to a block's text and scope, not to its position: it is stored under a hash of
both, and the same hash anywhere in the lab gets the same label."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from . import core, pages, parse

DROPPED = (["lookup"], ["task"])  # the uses that keep a block out of the reading files
FIELDS = ("use", "models", "environments", "modality")


def path_for(pack: Path, row: dict) -> Path:
    return pack / "classifications" / row["lab"] / f"{row['slug']}.json"


def _read(path: Path) -> dict:
    """A classification file's content; {} when it is missing, unreadable or not in today's form."""
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if "labels" in data else {}


def stored(pack: Path, row: dict) -> dict:
    """A page's stored answers; {} when it has none in today's form."""
    return _read(path_for(pack, row))


def save(pack: Path, row: dict, data: dict) -> None:
    core.write_if_changed(path_for(pack, row), json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def _strength(by: str, manifest: core.Manifest) -> int:
    """Which of two labels for the same text stands: a reading-pass correction, then the frontier
    model's, then the fast model's."""
    frontier = manifest.classification.get("frontier") or "\0"
    return 3 if by.startswith("reading pass") else 2 if frontier in by else 1


def lab_labels(folder: Path, manifest: core.Manifest, only_policy: str = "") -> dict[str, dict]:
    """Every label stored for a lab, by block hash, from the classification files in `folder`.
    `only_policy` leaves out files written under other instructions."""
    best: dict[str, tuple[tuple, dict]] = {}
    for path in sorted(folder.glob("*.json")):
        data = _read(path)
        if not data or (only_policy and data.get("policy") != only_policy):
            continue
        for h, label in data["labels"].items():
            rank = (_strength(label.get("by", ""), manifest), "rw" in label, data.get("at", ""))
            if h not in best or rank > best[h][0]:
                best[h] = (rank, label)
    return {h: label for h, (_, label) in best.items()}


def scope_names(manifest: core.Manifest, lab: str) -> list[str]:
    """Lowercase names that make a heading part of a block's scope: the lab's models and every
    environment."""
    names = [n for n in parse.model_names(manifest, lab) if len(n) > 2]
    for env, info in manifest.environments.items():
        names += [env, info["name"]]
    return sorted({n.lower() for n in names})


def block_hashes(row: dict, parsed: parse.Parsed, manifest: core.Manifest) -> list[str]:
    """One hash per block, of its text and its scope context: where the page is published, the
    scope its catalogue entry and frontmatter state, the block's client and label, and the headings
    above it (and the page's title) that name a model, a version or an environment."""
    names = scope_names(manifest, row["lab"])

    def named(text: str) -> bool:
        low = text.lower()
        return any(c.isdigit() for c in low) or any(n in low for n in names)

    page = [
        urlsplit(row["url"]).netloc.lower(),
        sorted(row.get("models", [])),
        sorted(row.get("surfaces", [])),
        sorted((k, v if isinstance(v, str) else list(v)) for k, v in parsed.meta.items()),
        parsed.title if named(parsed.title) else "",
    ]
    out = []
    for b in parsed.blocks:
        scope = [*page, list(b.client), b.label, [h for h in b.path if named(h)]]
        text = "\n".join(line.rstrip() for line in b.text(parsed.lines).split("\n"))
        payload = json.dumps([pages.stable_text(text), scope], ensure_ascii=False)
        out.append(hashlib.sha256(payload.encode()).hexdigest()[:16])
    return out


def override_keys(manifest: core.Manifest, name: str, block_hash: str, path: tuple[str, ...]) -> list[str]:
    """The keys of the owner's rulings, in `[classification.override]` in the manifest, that name a
    block: "lab/slug#<the heading it stands under>", which holds while the lab rewords the section, or
    "lab/slug@<the first characters of its hash>" (`blocks` lists them), which holds for that text."""
    heading = pages.plain_heading(path[-1]) if path else ""
    out = []
    for key in manifest.classification.get("override", {}):
        if key == f"{name}#{heading}":
            out.append(key)
        elif key.startswith(f"{name}@"):
            prefix = key.partition("@")[2]
            if len(prefix) >= 6 and block_hash.startswith(prefix):
                out.append(key)
    return out


def override_for(manifest: core.Manifest, name: str, block_hash: str, path: tuple[str, ...]) -> dict:
    """The owner's ruling for a block. It can set use, models, environments and modality; an empty
    list clears a scope."""
    for key in override_keys(manifest, name, block_hash, path):
        return {k: v for k, v in manifest.classification["override"][key].items() if k in FIELDS}
    return {}


def kept(label: dict | None) -> bool:
    return bool(label) and label["use"] not in DROPPED


def rewrite_modality(label: dict) -> str:
    """ "text" for a kept block that words a request, "image" for one about image prompts, else ''."""
    if not kept(label):
        return ""
    if label["modality"] == "text" and "media" not in label["use"]:
        return "text" if "message" in label["use"] else ""
    return "image" if label["modality"] == "image" else ""


def known_models(pack: Path, lab: str) -> set[str]:
    """Model ids the lab's stored answers already use, so that later pages reuse them."""
    ids = set()
    for path in (pack / "classifications" / lab).glob("*.json"):
        data = _read(path)
        ids |= {m for label in data.get("labels", {}).values() for m in label["models"]}
        ids |= {f["model"] for f in data.get("effort", []) if f["model"]}
    return ids
