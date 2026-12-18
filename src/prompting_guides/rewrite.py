"""Fitness for rewriting: which labelled passages a program that rewrites one dictated message, or
one image prompt, is given. The frontier model judges each unit twice against that program's
rules, which `settings.toml` names (`core.local_settings`):

    [rewrite]
    core = "/path/to/rewrite_core.md"         # rules for rewriting a text message
    image_core = "/path/to/rewrite_image.md"  # rules for rewriting an image prompt
    rules_version = 1                         # change it to judge every passage again

Editing the rules files leaves stored judgements in place: only new and changed passages are
judged, under the rules as they then stand. Without the table nothing is judged."""

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from . import core, labels, parse
from .classify import block_attrs
from .client import BATCH_ABOVE, Ask, Client, checked

log = logging.getLogger("prompting_guides")

PROMPT = """\
You are choosing which passages of an AI lab's prompting guidance a rewriting assistant is given.

The assistant. A person dictates {what}. Before it is sent, the assistant rewrites the dictated \
draft for the model it is going to, following the rules below and the lab's guidance for that \
model. It sees only the draft, and sometimes a little context about the session. It cannot ask \
the person anything and cannot change any setting.

<rewriter_rules>
{core}
</rewriter_rules>

How your answer is used. Each numbered unit below is a passage of the lab's guidance: a paragraph \
or list item, with its example. A program gives the assistant, word for word, exactly the units \
for which you name an edit, and nothing else from the lab. A unit that licenses no edit costs the \
assistant attention on every draft and invites it to add what the person never said. A unit you \
leave out when it does license an edit means the rewrite misses what the lab says works.

For each unit: name one edit this passage licenses on a dictated {noun}, using only information \
in the draft. If it licenses none, or the edit would add a requirement, a step, an API setting or \
system-prompt text, answer none.

Write the edit as one short sentence saying what the assistant would change in a draft. Answer \
with the single word none otherwise. Answer for every unit, by its block number and unit number."""
WHAT = {
    "text": ("a message to an AI model in a chat or agent session", "message"),
    "image": ("a prompt for an image model", "image prompt"),
}

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["units"],
    "properties": {
        "units": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["n", "u", "edit"],
                "properties": {"n": {"type": "integer"}, "u": {"type": "integer"}, "edit": {"type": "string"}},
            },
        }
    },
}


def cores() -> dict[str, str]:
    """The rewriting program's rules by modality, from the files `settings.toml` names; {} when it
    names none, and then nothing is judged for rewriting."""
    cfg, out = core.local_settings().get("rewrite", {}), {}
    for modality, key in (("text", "core"), ("image", "image_core")):
        if cfg.get(key):
            out[modality] = Path(cfg[key]).read_text().strip()
    return out


def policy() -> str:
    """The version of the rewriting judgements: the question, and `rules_version` in `settings.toml`,
    which the owner changes after a rule change that alters what a rewrite may do. An edit to the
    rules files alone leaves stored judgements standing."""
    version = core.local_settings().get("rewrite", {}).get("rules_version", 1)
    return hashlib.sha256(json.dumps([PROMPT, version, parse.UNITS]).encode()).hexdigest()[:12]


@dataclass
class Job:
    """The units of one page, of one modality, that have no rewriting judgement yet."""

    name: str
    modality: str
    row: dict
    system: str
    user: str
    units: dict[tuple[int, int], str]  # (block number, unit number) -> the block's hash
    labels: dict[str, dict]  # hash -> the block's label
    policy: str

    @property
    def id(self) -> str:
        return f"{self.name} {self.modality}"


def jobs(pack: Path, manifest: core.Manifest, only: list[str] | None = None) -> list[Job]:
    """What still has to be judged: the units of blocks that word a request (use message, text) or
    an image prompt, and that hold no judgement of today's version. Text that several pages of a
    lab share is judged on the first of them."""
    rules, pol = cores(), policy()
    found = []
    known: dict[str, dict[str, dict]] = {}
    seen: set[tuple[str, str]] = set()
    for row in core.read_index(pack).get("pages", []) if rules else []:
        lab, name = row["lab"], f"{row['lab']}/{row['slug']}"
        if (only and lab not in only and name not in only) or not (pack / row["file"]).exists():
            continue
        if lab not in known:
            known[lab] = labels.lab_labels(pack / "classifications" / lab, manifest)
        parsed = parse.parse((pack / row["file"]).read_text(), parse.model_names(manifest, lab))
        hashes = labels.block_hashes(row, parsed, manifest)
        for modality, core_text in rules.items():
            units: dict[tuple[int, int], str] = {}
            judged: dict[str, dict] = {}
            out = [f"Lab: {next(x.name for x in manifest.labs if x.id == lab)}", f"Page: {row['title']}", ""]
            for b, h in zip(parsed.blocks, hashes, strict=True):
                label = known[lab].get(h)
                if not label or (lab, h) in seen:
                    continue
                if (
                    labels.rewrite_modality(label | labels.override_for(manifest, name, h, b.path)) != modality
                    or label.get("rw", {}).get("p") == pol
                ):
                    continue
                texts = b.units(parsed.lines)
                shown = [u for u in (label.get("units") or range(1, len(texts))) if 0 < u < len(texts)]
                if not shown:
                    continue
                seen.add((lab, h))
                judged[h] = label
                out.append(f"<block {block_attrs(b)}>")
                if texts[0]:
                    out.append(texts[0])
                for u in shown:
                    units[(b.n, u)] = h
                    out.append(f'<unit u="{u}">\n{texts[u]}\n</unit>')
                out.append("</block>")
            if units:
                what, noun = WHAT[modality]
                found.append(
                    Job(
                        name,
                        modality,
                        row,
                        PROMPT.format(what=what, noun=noun, core=core_text),
                        "\n".join(out),
                        units,
                        judged,
                        pol,
                    )
                )
    return found


def answers(job: Job, data: dict) -> dict[tuple[int, int], str]:
    """A judge's answer by (block, unit): the edit it names, '' for none. Raises when a unit is
    missing."""
    out = {}
    for r in data["units"]:
        edit = r["edit"].strip()
        out[(r["n"], r["u"])] = "" if edit.lower().strip(" .\"'`") == "none" else edit
    if missing := sorted(set(job.units) - set(out)):
        raise ValueError(f"units {missing[:10]} were not judged")
    return {k: out[k] for k in job.units}


def store(pack: Path, judged: list[Job], runs: list[dict[str, dict]], by: str) -> None:
    """Store the judgements of several judges (`runs`: one dict per judge, job id -> `answers`). A unit is kept when any judge names an edit for it. The edits
    themselves are a judge's words, so they go to a log beside the watcher state, not into the pack."""
    with (core.STATE.parent / "rewrite-edits.jsonl").open("a") as log_file:
        for job in judged:
            if any(job.id not in judge for judge in runs):
                continue
            keep: dict[str, set[int]] = {h: set() for h in job.units.values()}
            for (n, u), h in job.units.items():
                edits = [judge[job.id][(n, u)] for judge in runs]
                if any(edits):
                    keep[h].add(u)
                log_file.write(
                    json.dumps(
                        {
                            "at": core.now_iso(),
                            "page": job.name,
                            "modality": job.modality,
                            "hash": h,
                            "block": n,
                            "unit": u,
                            "by": by,
                            "edits": edits,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            data = labels.stored(pack, job.row)
            if not data:
                continue
            for h, units in keep.items():
                data["labels"][h] = job.labels[h] | {"rw": {"p": job.policy, "keep": sorted(units), "by": by}}
            labels.save(pack, job.row, data)


def judge(
    pack: Path, manifest: core.Manifest, model: Client, only: list[str] | None = None, batch: bool | None = None
) -> int:
    """Judge every unit that has no judgement under today's rules: the frontier model answers
    twice, and a unit is kept when either answer names an edit. `only`: "lab" or "lab/slug"
    filters. `batch`: use the Batches API (default: when many pages need judging). Returns the
    number of pages judged."""
    todo = jobs(pack, manifest, only)
    if batch is None:
        batch = len(todo) > BATCH_ABOVE
    by_id = {f"{j.id} {run}": j for j in todo for run in ("a", "b")}
    got = checked(
        model,
        [Ask(key, j.system, j.user, SCHEMA, f"{j.id} rewrite {key[-1]}", frontier=True) for key, j in by_id.items()],
        lambda ask, data: answers(by_id[ask.id], data),
        batch,
    )
    runs: list[dict[str, dict]] = [{}, {}]
    for j in todo:
        a, b = got[f"{j.id} a"], got[f"{j.id} b"]
        if isinstance(a, Exception) or isinstance(b, Exception):
            log.warning("judging %s for rewriting: %s", j.id, a if isinstance(a, Exception) else b)
            continue
        runs[0][j.id], runs[1][j.id] = a, b
    store(pack, todo, runs, f"{model.frontier} x2")
    return len(runs[0])
