"""Rendering: from the raw pages, their stored labels and the manifest to the reading files under
`views/`, `SKILL.md` and each lab's `INDEX.md`. Local inputs only: no network, no model.

    views/skill/<lab>/general.md                 guidance on wording a prompt for any model of the lab
    views/skill/<lab>/models/<model>.md          the same, specific to one model
    views/skill/<lab>/environments/<env>.md      the same, specific to a product the lab runs
    views/skill/<lab>/system-prompts.md, instruction-files.md, tool-descriptions.md, delegation.md,
        effort.md, media/<modality>.md           what applies only to that kind of prompt
    views/rewrite/<lab>/general.md, models/…, environments/…, media/image.md
                                                 the passages fit for rewriting one dictated message
    views/effort.md                              effort levels per model and environment
    views/index.json                             what was written, for programs that read the views

Every passage is made of exact lines of a lab's page. `views/skill/` is for agents that load the
pack before writing any kind of prompt. `views/rewrite/` holds only the units a judge found to
license an edit to a dictated message (`rewrite.judge`); it never falls back to a whole
page. A block without a label is left out of both, except that a page the manifest lists, none of
whose text has a label yet, is used whole in `views/skill/` under the scope its entry gives."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import catalogue, core, discovery, labels, parse

MAX_CHARS = 70_000  # a reading file larger than this is split, so each part fits in one read
MAX_LINES = 1_800
MERGE_CHARS = 6_000
BASE = "message"  # the use that makes a passage part of the general, model and environment files
OVERLAYS = {  # use -> (file, what the reader is writing)
    "system": ("system-prompts.md", "a system or developer prompt"),
    "instructions": ("instruction-files.md", "an instruction file or skill"),
    "tools": ("tool-descriptions.md", "tool names, descriptions and schemas"),
    "delegation": ("delegation.md", "a brief for a subagent or another agent"),
    "effort": ("effort.md", "nothing yet: choosing a reasoning effort level"),
}
KIND_USE = {
    "general": "message",
    "model": "message",
    "agent-env": "message",
    "chat-app": "message",
    "effort": "effort",
    "image": "media",
    "video": "media",
    "audio": "media",
}
LAB_DATE = re.compile(r"^\**(?:Last updated|Updated)\**:?\s+(?:on\s+)?(\d{4}-\d{2}-\d{2}|[A-Z][a-z]+ \d{1,2}, \d{4})")


@dataclass
class Passage:
    lab: str
    slug: str
    page: str  # the page's title
    source: str  # the publisher's address, with the section's anchor
    start: int  # first line in the raw page
    text: str
    uses: list[str]
    models: list[str] = field(default_factory=list)
    environments: list[str] = field(default_factory=list)
    modality: str = "text"
    client: list[str] = field(default_factory=list)
    date: str = ""  # the lab's own date for the page, where it gives one
    state: str = ""  # "" | "whole page"
    heading: str = ""  # the section it starts in, for a contents list


def _slug(heading: str) -> str:
    return re.sub(r"[\s_]+", "-", re.sub(r"[^\w\s-]", "", heading.lower()).strip())


def anchor(row: dict, path: tuple[str, ...]) -> str:
    url = discovery.canonical(row["url"])
    return f"{url}#{_slug(path[-1])}" if path else url


def squeeze(text: str) -> str:
    """The text without leading, trailing or repeated blank lines (outside code fences)."""
    out, fence, blank = [], "", False
    for line in text.split("\n"):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
        if not stripped and not fence:
            blank = True
            continue
        if blank and out:
            out.append("")
        blank = False
        out.append(line)
    return "\n".join(out)


class Catalogue:
    """The manifest's models and environments, for scoping passages."""

    def __init__(self, manifest: core.Manifest):
        self.manifest = manifest
        self.primary = core.primary_guides(manifest)
        self.environments = manifest.environments
        self.names = {m.id: m.name for m in manifest.models}
        self.model_lab = {m.id: m.lab for m in manifest.models}
        self.alias = core.model_aliases(manifest)

    def model(self, lab: str, model_id: str) -> str:
        """The catalogue's id for a model the classification names."""
        return self.alias.get((lab, core.model_key(model_id)), model_id)


def page_passages(pack: Path, row: dict, cat: Catalogue, known: dict[str, dict]) -> dict:
    """One page's passages for both views, from the lab's labels (hash -> label):
    {"skill", "rewrite": passages, "state", "overrides": the manifest rulings that matched,
    "task": whether it holds guidance for one job}.
    The state is "sorted", "partly" (some of its text has no label yet and is left out), "whole
    page" (a page the manifest lists, not yet labelled) or "left out" (a discovered page, not yet
    labelled)."""
    name = f"{row['lab']}/{row['slug']}"
    environments = [s for s in row.get("surfaces", []) if s in cat.environments]
    models = sorted({cat.model(row["lab"], m) for m in row.get("models", [])})
    parsed = parse.parse((pack / row["file"]).read_text(), parse.model_names(cat.manifest, row["lab"]))
    hashes = labels.block_hashes(row, parsed, cat.manifest)
    date = next((m.group(1) for line in parsed.lines[:60] if (m := LAB_DATE.match(line))), "")
    found = sum(h in known for h in hashes)
    state = "sorted" if found == len(hashes) else "partly" if found else "left out"
    whole = None
    listed = not row.get("discovered") or (row["lab"], row["slug"]) in cat.primary
    if not found and hashes and listed and (use := KIND_USE.get(row["kind"])):
        whole = {"use": [use], "models": [], "environments": [], "modality": row["kind"] if use == "media" else "text"}
    if not found and hashes and listed:
        state = "whole page"
    out = {"skill": [], "rewrite": [], "state": state, "overrides": set(), "task": False}
    last = {"skill": None, "rewrite": None}

    def add(view: str, b: parse.Block, entry: dict, body: str) -> None:
        """Neighbouring blocks with the same answers become one passage, up to MERGE_CHARS, so
        that a long page can be split between reading files."""
        p = Passage(
            lab=row["lab"],
            slug=row["slug"],
            page=row["title"],
            source=anchor(row, b.path),
            start=b.start,
            text=body,
            uses=entry["use"],
            modality=entry["modality"],
            client=list(b.client),
            date=date,
            models=entry["models"],
            environments=entry["environments"],
            state="whole page" if whole else "",
            heading=b.path[-1] if b.path else "",
        )
        prev = out[view][-1] if out[view] else None
        if (
            prev
            and last[view] == b.n - 1
            and len(prev.text) + len(p.text) <= MERGE_CHARS
            and all(getattr(prev, k) == getattr(p, k) for k in ("uses", "models", "environments", "modality", "client"))
        ):
            prev.text += "\n\n" + p.text
        else:
            out[view].append(p)
        last[view] = b.n

    for b, h in zip(parsed.blocks, hashes, strict=True):
        label = known.get(h) or whole
        if (
            not label
            and row["slug"] == "claude-code-model-config"
            and b.path[-1:]
            in (("Adjust effort level",), ("Choose an effort level",), ("Use ultrathink for one-off deep reasoning",))
        ):
            label = {"use": ["effort"], "models": [], "environments": environments, "modality": "text"}
        if not label:
            continue
        # The page's own scope fills in what the label leaves open; the owner's ruling is applied
        # last, so that it can also clear a scope.
        entry = label | {
            "models": sorted({cat.model(row["lab"], m) for m in label["models"]}) or models,
            "environments": [e for e in label["environments"] if e in cat.environments] or environments,
        }
        if ruling := labels.override_for(cat.manifest, name, h, b.path):
            out["overrides"] |= set(labels.override_keys(cat.manifest, name, h, b.path))
            entry |= ruling
            entry["models"] = sorted({cat.model(row["lab"], m) for m in entry["models"]})
        out["task"] = out["task"] or entry["use"] == ["task"]
        if not labels.kept(entry):
            continue
        units = b.units(parsed.lines)
        body = _chosen(units, label["units"]) if label.get("units") else squeeze(b.text(parsed.lines))
        if body:
            add("skill", b, entry, body)
        if labels.rewrite_modality(entry) and label.get("rw", {}).get("keep"):
            add("rewrite", b, entry, _chosen(units, label["rw"]["keep"]))
    return out


def _chosen(units: list[str], numbers: list[int]) -> str:
    """A block's heading with the units of those numbers."""
    return squeeze("\n\n".join([units[0]] + [units[u] for u in numbers if 0 < u < len(units)]))


def placements(p: Passage, cat: Catalogue, view: str = "skill") -> list[str]:
    """The reading files, relative to the view's folder, that a passage belongs in. A passage for
    particular models goes into their files, whether it is about text or media prompts."""
    uses, files = set(p.uses), []
    media = "media" in uses or p.modality != "text"
    base = not media and BASE in uses
    if base:
        if p.environments:
            files += [f"{cat.environments[e]['lab']}/environments/{e}.md" for e in p.environments]
        elif p.models:
            files += [f"{p.lab}/models/{m}.md" for m in p.models]
        else:
            files.append(f"{p.lab}/general.md")
    if media and p.models:
        files += [f"{p.lab}/models/{m}.md" for m in p.models]
    elif media:
        files.append(f"{p.lab}/media/{p.modality if p.modality != 'text' else 'other'}.md")
    if view == "skill":
        files += [
            f"{p.lab}/{name}"
            for use, (name, _) in OVERLAYS.items()
            if use in uses and (use == "effort" or not base) and not media
        ]
    return files


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _attr(text: str) -> str:
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("\n", " ")


def passage_block(p: Passage, file_models: set[str], file_env: str) -> str:
    attrs = f'page="{_attr(p.page)}" source="{_attr(p.source)}"'
    if p.models and set(p.models) != file_models:
        attrs += f' models="{",".join(p.models)}"'
    if p.environments and p.environments != [file_env]:
        attrs += f' environments="{",".join(p.environments)}"'
    if p.client:
        attrs += f' client="{",".join(p.client)}"'
    if p.date:
        attrs += f' lab-date="{_attr(p.date)}"'
    if p.state:
        attrs += f' state="{p.state}"'
    return f"<passage {attrs}>\n{p.text}\n</passage>"


def describe(rel: str, cat: Catalogue, lab_names: dict[str, str]) -> tuple[str, str]:
    """(title, what the file holds) for a reading file."""
    lab, _, rest = rel.partition("/")
    name = lab_names.get(lab, lab)
    what = "writing a prompt"
    if rest == "general.md":
        return f"{name}: general guidance", f"What {name} publishes about {what}, for any of its models."
    if rest.startswith("models/"):
        model = rest[7:-3]
        about = (
            f"What {name} publishes about {what} for {cat.names.get(model, model)} (`{model}`) in particular. "
            f"Read `{lab}/general.md` with it."
        )
        return f"{name}: {cat.names.get(model, model)}", about
    if rest.startswith("environments/"):
        env = rest[13:-3]
        about = (
            f"What the labs publish about {what} in {cat.environments[env]['name']}. A passage marked "
            "`models=` applies only to those models."
        )
        return f"{name}: {cat.environments[env]['name']}", about
    if rest.startswith("media/"):
        kind = rest[6:-3]
        about = (
            f"What {name} publishes about prompts for {kind} generation. A passage marked `models=` "
            "applies only to those models."
        )
        return f"{name}: {kind} prompts", about
    if rest == "effort.md":
        about = (
            f"What {name} publishes about choosing a reasoning effort or thinking level. The levels themselves "
            "are in `views/effort.md`. A passage marked `models=` or `environments=` applies only there."
        )
        return f"{name}: reasoning effort", about
    title, writing = next((n, w) for n, w in OVERLAYS.values() if n == rest)
    about = (
        f"What {name} publishes that applies when you are writing {writing}, beyond its general, model and "
        "environment files. A passage marked `models=` or `environments=` applies only there."
    )
    return f"{name}: {title[:-3].replace('-', ' ')}", about


def write_file(root: Path, rel: str, title: str, about: str, passages: list[Passage], contents: bool = False) -> dict:
    """Write one reading file, in parts when it is too long for one read. Returns its index entry.
    `contents`: a file in parts opens with a list of what each part holds, so that a reader can
    choose the parts that bear on the prompt being written."""
    stem, rest = rel[:-3], rel.partition("/")[2]
    file_models = {rest[7:-3]} if rest.startswith("models/") else set()
    file_env = rest[13:-3] if rest.startswith("environments/") else ""
    parts: list[list[Passage]] = [[]]
    size = lines = 0
    for p in passages:
        block = passage_block(p, file_models, file_env)
        n = block.count("\n") + 2
        if parts[-1] and (size + len(block) > MAX_CHARS or lines + n > MAX_LINES):
            parts.append([])
            size = lines = 0
        parts[-1].append(p)
        size += len(block)
        lines += n
    names = [f"{stem}.md" if i == 0 else f"{stem}.{i + 1}.md" for i in range(len(parts))]
    pages = len({(p.lab, p.slug) for p in passages})
    chars = 0
    for i, (name, part) in enumerate(zip(names, parts, strict=True)):
        head = f"# {title}" + (f" (part {i + 1} of {len(parts)})" if len(parts) > 1 else "")
        intro = about + " Each passage is the lab's own text, unedited, with the page and address it comes from."
        if len(parts) > 1 and contents:
            intro += (
                f" This file is in {len(parts)} parts. Read this part in full, then the parts whose contents, "
                "listed here, bear on what you are writing."
                if i == 0
                else f" This is one part of a file in {len(parts)} parts; `{Path(names[0]).name}` lists what each holds."
            )
        elif len(parts) > 1:
            intro += " This file is in parts: read all of them (" + ", ".join(f"`{Path(n).name}`" for n in names) + ")."
        listing = []
        if len(parts) > 1 and contents and i == 0:
            listing = [
                "Contents:\n"
                + "\n".join(f"- `{Path(n).name}`: {_contents(ps)}" for n, ps in zip(names, parts, strict=True))
            ]
        end = (
            f"<!-- end of {Path(name).name}: {len(passages)} passages from {pages} pages -->"
            if len(parts) == 1
            else f"<!-- end of {Path(name).name}, part {i + 1} of {len(parts)}"
            + (f": continue with {Path(names[i + 1]).name} -->" if i + 1 < len(parts) else ": the last part -->")
        )
        text = (
            "\n\n".join([head, intro, *listing, *(passage_block(p, file_models, file_env) for p in part), end]) + "\n"
        )
        core.write_if_changed(root / name, text)
        chars += len(text)
    return {"parts": names, "passages": len(passages), "pages": pages, "chars": chars}


def _contents(passages: list[Passage]) -> str:
    """The pages a part quotes, each with the sections its passages start in."""
    by_page: dict[str, list[str]] = {}
    for p in passages:
        heads = by_page.setdefault(p.page, [])
        if p.heading and p.heading not in heads:
            heads.append(p.heading)
    return "; ".join(f"{page} ({', '.join(heads)})" if heads else page for page, heads in by_page.items())


# --- effort ---------------------------------------------------------------------------------------


def effort_rows(pack: Path, rows: list[dict], cat: Catalogue) -> list[dict]:
    """One row per (model, environment) and distinct statement, from the effort facts of the
    classified pages, each with the addresses of the passages that state it."""
    facts = []
    for row in rows:
        cls = labels.stored(pack, row)
        shared = row["lab"] == "anthropic" and row["slug"] in ("effort", "claude-code-model-config")
        if not (cls.get("effort") or shared) or not (pack / row["file"]).exists():
            continue
        parsed = parse.parse((pack / row["file"]).read_text(), parse.model_names(cat.manifest, row["lab"]))
        blocks = dict(zip(labels.block_hashes(row, parsed, cat.manifest), parsed.blocks, strict=True))
        if shared:
            for block, model, levels, default, start in catalogue.claude_effort(
                parsed, row["slug"], cat.manifest.models
            ):
                facts.append(
                    {
                        "lab": row["lab"],
                        "model": model,
                        "levels": levels,
                        "default": default,
                        "recommended": start,
                        "environment": "claude-code" if row["slug"] == "claude-code-model-config" else "",
                        "condition": "",
                        "sources": [anchor(row, block.path)],
                    }
                )
        for f in cls.get("effort", []):
            block = blocks.get(f["block"])
            model = cat.model(row["lab"], f["model"]) if f["model"] else ""
            if (
                not block
                or (model and model not in cat.names)
                or (f["environment"] and f["environment"] not in cat.environments)
            ):
                continue  # text that has left the page, or a model or environment the catalogue doesn't list
            facts.append(
                {
                    "lab": row["lab"],
                    "model": model,
                    "environment": f["environment"],
                    "levels": f["levels"],
                    "default": f["default"],
                    "recommended": f["recommended"],
                    "condition": f["condition"],
                    "sources": [anchor(row, block.path)],
                }
            )

    values = ("levels", "default", "recommended")

    def joins(a, b) -> bool:
        """Whether two statements can share a row: they say the same thing, or they hold under the
        same condition and don't contradict each other. A statement made under one condition never
        fills the gaps of a statement made under another."""
        if all(_levels(a[k]) == _levels(b[k]) for k in values):
            return True
        return a["condition"].lower() == b["condition"].lower() and all(
            not a[k] or not b[k] or _levels(a[k]) == _levels(b[k]) for k in values
        )

    merged: list[dict] = []
    for f in sorted(facts, key=lambda f: -sum(bool(f[k]) for k in values)):
        into = next(
            (
                m
                for m in merged
                if (m["lab"], m["model"], m["environment"]) == (f["lab"], f["model"], f["environment"]) and joins(m, f)
            ),
            None,
        )
        if into:
            for k in values:
                into[k] = into[k] or f[k]
            if f["condition"] and f["condition"].lower() not in into["condition"].lower():
                into["condition"] = "; ".join(filter(None, [into["condition"], f["condition"]]))
            into["sources"] += [s for s in f["sources"] if s not in into["sources"]]
        else:
            merged.append(f)
    return merged


def _levels(value) -> object:
    return sorted(v.lower() for v in value) if isinstance(value, list) else value.lower().strip(" .`")


def render_effort(rows: list[dict], cat: Catalogue, lab_names: dict[str, str], guidance: set[str]) -> str:
    intro = (
        "The levels each lab documents for its models, with the default and the level the lab says to start "
        "from, where it says. Every cell is taken from the page linked under Source; an empty cell means the "
        "lab's pages don't say. \"Anywhere\" is the API or no particular product. Before choosing a level, "
        "read what the lab says about when to use each one: the file named under each lab.\n"
    )
    parts = ["# Reasoning effort levels\n", intro]
    order = {m.id: i for i, m in enumerate(cat.manifest.models)}
    for lab in cat.manifest.labs:
        mine = sorted(
            (r for r in rows if r["lab"] == lab.id), key=lambda r: (order.get(r["model"], -1), r["environment"])
        )
        if not mine:
            continue
        parts.append(f"\n## {lab.name}\n")
        if f"{lab.id}/effort.md" in guidance:
            parts.append(f"When to use each level: `skill/{lab.id}/effort.md`.\n")
        parts.append(
            "| Model | Where | Levels | Default | Start from | Condition | Source |\n|---|---|---|---|---|---|---|"
        )
        for r in mine:
            where = cat.environments[r["environment"]]["name"] if r["environment"] else "Anywhere"
            model = cat.names.get(r["model"], "All models") if r["model"] else "All models"
            sources = ", ".join(f"[{n}]({s})" for n, s in enumerate(r["sources"][:4], 1))
            parts.append(
                f"| {_cell(model)} | {_cell(where)} | {_cell(', '.join(r['levels'])) or ''} "
                f"| {_cell(r['default'])} | {_cell(r['recommended'])} | {_cell(r['condition'])} "
                f"| {sources} |"
            )
        parts.append("")
    return "\n".join(parts) + "\n<!-- end of effort.md -->\n"


# --- everything -----------------------------------------------------------------------------------


def render(pack: Path, manifest: core.Manifest) -> dict:
    """Write every reading file, views/index.json, SKILL.md and the labs' INDEX.md files from what the
    pack holds now. Returns views/index.json's content."""
    index = core.read_index(pack)
    manifest = catalogue.expand(manifest, pack, index["pages"])
    cat = Catalogue(manifest)
    lab_names = {lab.id: lab.name for lab in manifest.labs}
    order = {(p.lab, p.slug): i for i, p in enumerate(manifest.pages)}
    rows = sorted(index.get("pages", []), key=lambda r: (order.get((r["lab"], r["slug"]), len(order)), r["slug"]))
    rank = {(r["lab"], r["slug"]): i for i, r in enumerate(rows)}
    states: dict[str, dict[str, int]] = {}
    files: dict[str, dict[str, list[Passage]]] = {"skill": {}, "rewrite": {}}
    used: dict[str, str] = {}  # what each page is used for, for the labs' indexes
    matched: set[str] = set()
    known: dict[str, dict[str, dict]] = {}  # each lab's labels, by block hash
    for row in rows:
        if not (pack / row["file"]).exists():
            continue
        if row["lab"] not in known:
            known[row["lab"]] = labels.lab_labels(pack / "classifications" / row["lab"], manifest)
        page = page_passages(pack, row, cat, known[row["lab"]])
        states.setdefault(row["lab"], {}).setdefault(page["state"], 0)
        states[row["lab"]][page["state"]] += 1
        matched |= page["overrides"]
        placed = 0
        for view, view_files in files.items():
            for p in page[view]:
                for rel in placements(p, cat, view):
                    view_files.setdefault(rel, []).append(p)
                    placed += view == "skill"
        used[f"{row['lab']}/{row['slug']}"] = (
            "; ".join(["reading files"] * bool(placed) + ["one task or feature"] * page["task"]) or "reference"
        )
    root = pack / "views"
    own: dict[str, set] = {}  # a model's own guides: they open its file
    for p in manifest.pages:
        if p.kind == "model":
            for m in p.models:
                own.setdefault(cat.model(p.lab, m), set()).add((p.lab, p.slug))
    written: dict[str, dict] = {}
    for view, view_files in files.items():
        for rel, passages in sorted(view_files.items()):
            lab = rel.split("/")[0]
            first = own.get(rel.rsplit("/", 1)[1][:-3], set()) if "/models/" in rel else set()
            passages.sort(key=lambda p: (p.lab != lab, (p.lab, p.slug) not in first, rank[(p.lab, p.slug)], p.start))
            title, about = describe(rel, cat, lab_names)
            entry = write_file(root / view, rel, title, about, _once(passages), view == "skill")
            if "/models/" in rel:  # whether it is a text model: the catalogue lists only those
                entry["text"] = any(p.modality == "text" for p in passages)
            written[f"{view}/{rel}"] = entry
    effort = effort_rows(pack, rows, cat)
    core.write_if_changed(
        root / "effort.md",
        render_effort(effort, cat, lab_names, {rel for rel in files["skill"] if rel.endswith("/effort.md")}),
    )
    _prune(
        root,
        {root / key.split("/")[0] / name for key, entry in written.items() for name in entry["parts"]}
        | {root / "effort.md", root / "index.json"},
    )
    view_index = {
        "files": written,
        "labs": _lab_summaries(pack, manifest, index, written, states),
        "models": {m.id: {"lab": m.lab, "name": m.name, "modality": m.modality} for m in manifest.models},
        "aliases": {key: model for (_, key), model in cat.alias.items()},
        "environments": {e: dict(info) for e, info in manifest.environments.items()},
        "effort": effort,
        "pages": used,
        "unmatched_overrides": sorted(set(manifest.classification.get("override", {})) - matched),
    }
    core.write_if_changed(root / "index.json", json.dumps(view_index, indent=1, ensure_ascii=False) + "\n")
    core.write_if_changed(pack / "SKILL.md", render_skill(index, view_index))
    by_lab: dict[str, list[dict]] = {}
    for row in index.get("pages", []):
        by_lab.setdefault(row["lab"], []).append(row)
    for lab in index.get("labs", []):
        core.write_if_changed(
            pack / lab["id"] / "INDEX.md", render_lab_index(lab, by_lab.get(lab["id"], []), view_index)
        )
    return view_index


def _once(passages: list[Passage]) -> list[Passage]:
    """A lab that publishes a page at two addresses is quoted once. Copies that are marked for
    different models, environments or clients both stay, so that none loses its scope."""
    seen: set[tuple] = set()
    out = []
    for p in passages:
        key = (p.text, *p.models, "@", *p.environments, "@", *p.client)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _prune(root: Path, keep: set[Path]) -> None:
    """Remove the files under `root` that this render didn't write, and the folders left empty."""
    for path in root.rglob("*"):
        if path.is_file() and path not in keep:
            path.unlink()
    for folder in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def _lab_summaries(pack: Path, manifest: core.Manifest, index: dict, written: dict, states: dict) -> dict[str, dict]:
    """Per lab: its reading files, how many of its pages are sorted, and what is failing or undecided."""
    pending: dict[str, int] = {}
    for rec in discovery.read_ledger(pack)["records"].values():
        if rec.get("review"):
            pending[rec["lab"]] = pending.get(rec["lab"], 0) + 1
    failing = core.failing_since(index)
    labs = {}
    for lab in manifest.labs:
        has = sorted(k.split("/", 2)[2] for k in written if k.startswith(f"skill/{lab.id}/"))
        state = states.get(lab.id, {})
        labs[lab.id] = {
            "name": lab.name,
            "files": has,
            "note": lab.notes,
            "pages": sum(state.values()),
            "unclassified": state.get("whole page", 0) + state.get("left out", 0),
            "partly": state.get("partly", 0),
            "failing": sorted(what for what in failing if what.startswith(f"{lab.id}/")),
            "pending": pending.get(lab.id, 0),
            "coverage": coverage(lab, has, state, pending.get(lab.id, 0), failing),
        }
    return labs


def coverage(lab: core.Lab, files: list[str], state: dict, pending: int, failing: dict) -> str:
    """One line on what a reader can expect from this lab's reading files."""
    notes = []
    if not files:
        notes.append("the lab publishes no prompting guidance" if not state.get("whole page") else "not yet sorted")
    else:
        notes.append("covered")
    if any(what.startswith(f"{lab.id}/") for what in failing):
        notes.append("some pages are failing to download")
    if state.get("whole page") and files:
        notes.append(f"{state['whole page']} pages not yet sorted (used whole)")
    if state.get("left out"):
        notes.append(f"{state['left out']} new pages not yet sorted (left out)")
    if state.get("partly"):
        notes.append(f"{state['partly']} pages hold new text not yet sorted (left out)")
    if pending:
        notes.append(f"{pending} discovered pages await a decision")
    return "; ".join(notes)


def _tokens(chars: int) -> str:
    return f"{max(1, round(chars / 4000))}k"


def _link(view_index: dict, key: str) -> str:
    entry = view_index["files"].get(key)
    if not entry:
        return "-"
    parts = f"{len(entry['parts'])} parts, " if len(entry["parts"]) > 1 else ""
    return f"`views/{key}` ({parts}~{_tokens(entry['chars'])} tokens)"


def render_skill(index: dict, view_index: dict) -> str:
    c = _cell
    parts = [core.SKILL_HEAD.read_text().rstrip() + "\n"]
    parts.append(
        "\n## Models\n\nRead the lab's general file and the model's file. A model that isn't listed, or a "
        "product mode that picks the model for you, gets the lab's general file alone.\n\n"
        "| Model | Id | General file | Model file |\n|---|---|---|---|\n"
    )
    for model_id, m in view_index["models"].items():
        general = (
            f"skill/{m['lab']}/general.md" if m["modality"] == "text" else f"skill/{m['lab']}/media/{m['modality']}.md"
        )
        parts.append(
            f"| {c(m['name'])} | `{model_id}` | {_link(view_index, general)} "
            f"| {_link(view_index, f'skill/{m["lab"]}/models/{model_id}.md')} |\n"
        )
    other = sorted(
        k
        for k in view_index["files"]
        if k.startswith("skill/") and "/models/" in k and k.rsplit("/", 1)[1][:-3] not in view_index["models"]
    )
    if other:
        parts.append(
            "\nOther models with a file of their own (mostly earlier ones): "
            + ", ".join(f"`views/{k}`" for k in other)
            + ".\n"
        )
    parts.append(
        "\n## Environments\n\nThe product determines which environment file to read, whichever lab's "
        "model runs in it. For Claude Opus in Antigravity, read Anthropic's general and model files "
        "and Antigravity's file.\n\n| Environment | Id | File |\n|---|---|---|\n"
    )
    for env, info in view_index["environments"].items():
        parts.append(
            f"| {c(info['name'])} | `{env}` | {_link(view_index, f'skill/{info["lab"]}/environments/{env}.md')} |\n"
        )
    parts.append(
        "\n## By kind of prompt\n\nRead the matching file as well when you are writing one of these. "
        "`-` means the lab publishes nothing for it beyond its general files.\n\n"
        "| Lab | System prompts | Instruction files and skills | Tool descriptions "
        "| Briefs for subagents and other agents | Image, video, audio |\n|---|---|---|---|---|---|\n"
    )
    for lab_id, lab in view_index["labs"].items():
        media = [f for f in lab["files"] if f.startswith("media/")]
        cells = [
            _link(view_index, f"skill/{lab_id}/{name}")
            for name in ("system-prompts.md", "instruction-files.md", "tool-descriptions.md", "delegation.md")
        ]
        cells.append("<br>".join(_link(view_index, f"skill/{lab_id}/{f}") for f in media) or "-")
        parts.append(f"| {c(lab['name'])} | {' | '.join(cells)} |\n")
    parts.append(
        "\n## Reasoning effort\n\n`views/effort.md` lists each model's levels, default and the lab's "
        "starting level, per environment. What each lab says about when to use which level is in:\n\n"
    )
    for lab_id, lab in view_index["labs"].items():
        if "effort.md" in lab["files"]:
            parts.append(f"- {lab['name']}: {_link(view_index, f'skill/{lab_id}/effort.md')}\n")
    if index.get("aliases"):
        parts.append("\n## Product aliases\n\n| Alias | Currently | Source |\n|---|---|---|\n")
        for name, a in index["aliases"].items():
            now = (
                f"picks the model for each request, usually `{a['value']}`: read no model file"
                if a.get("routed")
                else f"`{a['value']}`"
            )
            parts.append(f"| {c(a.get('description') or name)} | {now} | {a['source']} |\n")
    parts.append(
        "\n## Labs\n\nEach lab's index lists its reading files and its pages as downloaded "
        "(`<lab>/<page>.md`), unedited.\n\n| Lab | Index | Coverage | Note |\n|---|---|---|---|\n"
    )
    for lab_id, lab in view_index["labs"].items():
        parts.append(f"| {c(lab['name'])} | `{lab_id}/INDEX.md` | {c(lab['coverage'])} | {c(lab['note']) or '-'} |\n")
    return "".join(parts)


def render_lab_index(lab: dict, pages: list[dict], view_index: dict) -> str:
    c = _cell
    info = view_index["labs"].get(lab["id"], {})
    parts = [f"# {lab['name']}: index\n\n", f"Coverage: {info.get('coverage', '')}.\n"]
    if lab.get("notes"):
        parts.append(f"\n{lab['notes']}\n")
    if info.get("files"):
        parts.append(
            "\n## Reading files\n\nPassages of the pages below, sorted by what they apply to "
            "(see `SKILL.md`).\n\n| File | Passages | From pages | Size |\n|---|---|---|---|\n"
        )
        for name in info["files"]:
            entry = view_index["files"][f"skill/{lab['id']}/{name}"]
            parts.append(
                f"| `../views/skill/{lab['id']}/{name}` | {entry['passages']} | {entry['pages']} "
                f"| ~{_tokens(entry['chars'])} tokens |\n"
            )
    parts.append(
        '\n## Pages\n\nThe lab\'s pages as downloaded, unedited. "One task or feature" marks a page '
        "with guidance for a particular job, such as a use-case guide or one product feature: the "
        "reading files leave it out, so open the page when it matches what you are writing. "
        '"Reference" pages hold no prompting guidance.\n\n'
        "| File | Title | Used for | Kind | Models | Surfaces | Fetched |\n|---|---|---|---|---|---|---|\n"
    )
    for p in pages:
        stale = " (stale)" if p.get("stale") else ""
        used = view_index["pages"].get(f"{p['lab']}/{p['slug']}", "")
        parts.append(
            f"| `{p['slug']}.md` | {c(p['title'])} | {used} | {p['kind']} | {', '.join(p['models']) or 'all'} "
            f"| {', '.join(p['surfaces']) or 'any'} | {p['fetched_at'][:10]}{stale} |\n"
        )
    return "".join(parts)
