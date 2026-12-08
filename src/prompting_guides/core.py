"""What the other modules share: where things live, the manifest, the watcher's state and
settings files, and the pack's index."""

import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# DATA holds manifest.toml and skill/; it is the repository unless an embedding app ships them elsewhere.
REPO = Path(__file__).resolve().parents[2]
DATA = Path(
    os.environ.get("PROMPTING_GUIDES_DATA")
    or (REPO if (REPO / "manifest.toml").exists() else Path(sys.prefix) / "share" / "prompting-guides")
)
MANIFEST = DATA / "manifest.toml"
SKILL_HEAD = DATA / "skill" / "SKILL.head.md"
# An app that embeds this package can ship the ledger and classifications of its builder's pack in
# `<data>/seed/`. A machine without a key uses them in place of the model: a decision for a record
# that has none, and a label for a block whose hash the seed holds.
SEED = DATA / "seed"
PACK = Path(os.environ.get("PROMPTING_GUIDES_PACK", Path.home() / ".agents" / "skills" / "prompting-guides"))
STATE = Path(
    os.environ.get(
        "PROMPTING_GUIDES_STATE", Path.home() / "Library" / "Application Support" / "prompting-guides" / "state.json"
    )
)
LOGS = Path.home() / "Library" / "Logs" / "prompting-guides"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --- the manifest ---------------------------------------------------------------------------------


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

    for entry in data.get("lab", []):
        raw = dict(entry)
        lab_pages, lab_models = raw.pop("pages", []), raw.pop("models", [])
        labs.append(Lab(**known(Lab, raw)))
        pages += [Page(**known(Page, p | {"lab": raw["id"]})) for p in lab_pages]
        models += [Model(**known(Model, m | {"lab": raw["id"]})) for m in lab_models]
    return Manifest(
        labs=labs,
        pages=pages,
        models=models,
        aliases=data.get("alias", {}),
        discovery=data.get("discovery", {}),
        environments=data.get("environment", {}),
        classification=data.get("classification", {}),
    )


def primary_guides(manifest: Manifest) -> set[tuple[str, str]]:
    """(lab, slug) of each lab's primary guides: the pages the manifest lists as its general or
    model guides, and for a lab with neither, the image, video and audio guides it lists. They are
    labelled by the stronger model and their sections stay whole. The owner adjusts the list with
    `primary_add` and `primary_remove` ("lab/slug" names) in the manifest's [classification] table."""
    out = set()
    for lab in manifest.labs:
        pages = [p for p in manifest.pages if p.lab == lab.id]
        mine = [p for p in pages if p.kind in ("general", "model")] or [
            p for p in pages if p.kind in ("image", "video", "audio")
        ]
        out |= {(p.lab, p.slug) for p in mine}
    cfg = manifest.classification
    out |= {tuple(name.split("/", 1)) for name in cfg.get("primary_add", [])}
    return out - {tuple(name.split("/", 1)) for name in cfg.get("primary_remove", [])}


def model_key(name: str) -> str:
    """A model's id or name without case, spaces or punctuation, for matching one against another."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def model_aliases(manifest: Manifest) -> dict[tuple[str, str], str]:
    """(lab, `model_key` of each id and other name the manifest gives a model) -> the model's id."""
    return {(m.lab, model_key(name)): m.id for m in manifest.models for name in (m.id, *m.aliases)}


# --- files ----------------------------------------------------------------------------------------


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
    write_if_changed(STATE, json.dumps(state, indent=2) + "\n")


def local_settings() -> dict:
    """`settings.toml` beside the watcher state, which the owner of a machine that classifies
    writes (see the README): the command that prints the API key and the rewriting program's rules.
    {} when there is none."""
    try:
        return tomllib.loads((STATE.parent / "settings.toml").read_text())
    except FileNotFoundError:
        return {}


def read_index(pack: Path = PACK) -> dict:
    """The pack's index.json: a row per page, and what is failing."""
    try:
        return json.loads((pack / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"pages": []}


def failing_since(index: dict) -> dict[str, str]:
    """Everything that isn't updating, with when it began: pages kept at their last copy, new
    pages never fetched, and indexes that can't be read."""
    out = {f"{p['lab']}/{p['slug']}": p.get("stale_since", "") for p in index.get("pages", []) if p.get("stale")}
    return out | {f"{f['lab']}/{f['what']}": f["since"] for f in index.get("failing", [])}
