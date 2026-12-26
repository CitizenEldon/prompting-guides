"""Labelling, one of the three steps that call a model (with `rewrite` and discovery's decisions).
Each block of a page gets a label: what kind of prompt writing it helps with, and which models and
environments it applies to. A page that states effort levels has them recorded.

Only blocks whose hash has no stored label (`labels`) are put to a model.

Who decides a label (the models are named in the manifest's [classification] table):
- a page: the fast model labels it twice; where the two runs differ, the frontier model decides;
- a primary guide (`core.primary_guides`): the frontier model labels it twice, and a block is left
  out of the reading files only if both runs leave it out."""

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import core, labels, parse
from .client import BATCH_ABOVE, Ask, Client, checked
from .labels import DROPPED, FIELDS, kept

log = logging.getLogger("prompting_guides")

USES = ["message", "system", "instructions", "tools", "delegation", "media", "effort", "task", "lookup"]
MODALITIES = ["text", "image", "video", "audio"]
MAX_CONDITION = 80

PAGE_PROMPT = """\
You are sorting one page of an AI lab's documentation so that people and agents who write prompts \
get the passages that apply to them, in the lab's own words.

A program copies each selected passage word for word. Every reader gets the general, model and \
environment files for their target. Readers writing system prompts, instruction files, tool \
descriptions, agent briefs or media prompts also get the relevant specialist file. A passage \
marked message goes in the shared reading files. The effort file is separate and gets every \
passage marked effort, even if it also goes in a shared file. A missing use can hide advice from \
the reader who needs it. An extra use can make everyone read irrelevant material.

For every block, decide five things.

1. use: the kinds of prompt writing the block helps with. Give every value that applies.
- message: wording a request to the model, as a person types or dictates it in a chat or agent \
session: what to say, how to phrase it, what context, examples or constraints to give, how the \
model reads instructions, and how the model behaves in ways the wording of a prompt can steer. \
This is the usual value for prompting advice and for descriptions of model behaviour that hold \
whatever the prompt is for, whoever the lab addresses. Most guides speak to developers, and what \
they say about wording holds for a typed request as well. The test for message: someone typing a \
single request would word it differently after reading the block.
Also give message to a model prompting guide's conditions of use. Readers need them before \
following any of its advice. These include when to keep existing prompts, what to try before \
changing them and where the guide as a whole applies. Keep these conditions even in an opening \
block dominated by a command, migration notes or links.
- system: writing a standing system or developer prompt for an application or agent. Include \
message too when a person could use that wording in a single request. Give system without message \
for how an application assembles its requests, where it puts instructions for caching, how \
several instructions combine, or how it constructs messages from internal state or tool results. \
The API role user alone does not establish who wrote the message.
- instructions: writing instruction files and skills that an agent loads, such as CLAUDE.md, \
AGENTS.md, GEMINI.md, rules files or SKILL.md. Advice that is only about what belongs in such a \
file gets instructions without message.
- tools: writing tool or function names, descriptions and schemas. Advice that is only about them \
gets tools without message.
- delegation: briefing another agent, orchestrating agents, handing work between them or giving \
instructions for work explicitly intended to run without supervision. A long task, a long prompt \
or saving state so the same agent can resume does not by itself imply delegation.
- media: writing a prompt for image, video, speech, music or sound generation or editing.
- effort: which reasoning effort or thinking levels exist, which is the default, which to use and \
when. Check this independently in every block of general or model guidance, whatever its heading. \
Include effort alongside all other applicable uses whenever the lab recommends a level or \
explains how raising or lowering it can improve an outcome, even as an alternative to a prompt \
change. A level mentioned only as a test condition or as the context for a problem does not \
qualify.
- task: guidance that only helps someone building one particular application or using one \
particular feature of the lab's platform, so that a person writing any other prompt has no use for \
it: a use-case guide (content moderation, a support agent, legal summaries), a cookbook \
walk-through or tutorial that builds one example, advice on prompting through one feature or tool \
(a voice or realtime API, citations, deep research, an advisor or other built-in tool, managed-agent \
workflows, a site builder, code review), or a long ready-made prompt, template or schema the lab \
publishes for one job (a meta-prompt, a grading rubric). Such a block stays out of the reading \
files, and the lab's page list points people to its page. task is not for the broad kinds of work \
that most prompts are for. In a lab's general or model prompting guide, a section about coding, \
frontend design, writing, research, tool use, agentic or long-running work, or work across several \
apps gets message (with system where it addresses system prompts) when it tells readers how the \
model behaves in that work and what to say. If all the advice depends on one particular platform \
feature or use case, task alone takes precedence, even for copyable prompt text or effort tips. \
If the advice is reusable across tools or applications, classify it by what it teaches.
- lookup: everything else. API parameters and request mechanics, code that shows how to call the \
API rather than how to word a prompt, advice on building or running an application that changes \
no prompt text (which model to choose, cost, caching, batching, token budgets and output caps, \
context management and compaction, retrieval, fine-tuning, evaluation, latency, deployment), \
pricing, limits, availability, setup and installation, how \
to operate a product (its commands, menus, buttons, settings and the keys of its configuration \
files), a notice, definition or description of a model or feature that gives no advice on wording \
a prompt, a prompt the lab publishes for the record (such as the system prompt of its own app), \
navigation, lists of links, and release history.

Use lookup only when no other use applies. Use task or lookup only by itself. A mixed block \
can contain actionable guidance amid reference material. Assign the uses of the guidance and mark \
part as described below. An example whose point is its prompt text counts as guidance even inside \
a code block. A heading or introduction takes the use of the passage it introduces. An overview \
takes the use of the page's main subject. Use lookup for a bare list of links.

Give message alongside specialist uses if the advice also changes a single typed request or \
states the conditions for using a model prompting guide. Advice solely on producing, testing or \
revising a system prompt, instruction file, skill or tool description takes that specialist use. \
Check for effort recommendations in either case.

<examples>
<example>After installation instructions, a guide says to leave working prompts alone until a \
repeated problem appears. Include message. Readers need that condition before applying the \
guide.</example>
<example>“In your system prompt, ask for a summary first. If long reports omit findings, try a \
higher effort level.” Give message, system and effort. Both the wording and the effort choice are \
actionable.</example>
<example>“At high effort our trials still produced long answers. Ask for three sentences.” Give \
message. The level describes the trial.</example>
<example>“In the agent's system prompt, require a checkpoint after each file transfer so it can \
resume after a disconnect.” Give system. The same agent continues its work.</example>
</examples>

2. models: the models the block is specific to, as ids. Leave the list empty when the block \
applies to the lab's models in general. Use the ids listed under "Models". For a model of this lab \
that isn't listed, write an id in the same style: the API id the page gives, or else the model's \
name in lowercase with hyphens. A block about a model family or a range of versions gets every \
listed id it covers. On a page about one model, every block is specific to that model unless the \
block says otherwise; the page's title and address show this when its "Listed as" line doesn't. \
A block that says it holds only for some models or versions is specific to the ones it holds \
for, on a general page too: "for GPT-5.6, prefer ..." is specific to GPT-5.6, and a technique \
marked "not supported on version 4.6 and later" is specific to the versions before 4.6, which get \
ids in the same style even when none of them is listed. On a page about a feature \
that only some models offer, such as a live or realtime voice API, blocks are specific to those \
models. A block that only mentions a model as an example isn't specific to it. Give \
earlier and retired models their ids too, so their passages stay out of the general file.

3. environments: the environments the block is specific to, from the ids listed under \
"Environments". Leave the list empty when the block applies wherever the model runs, including the \
API. On a page about one environment, every block is specific to it unless the block says otherwise. \
A page in a product's own documentation (its address shows this, for example code.claude.com for \
Claude Code) is about that environment.

4. modality: what the prompt being written produces. text covers answers, code and agent work and \
is the usual value; image, video and audio are for prompts to media models.

5. part: true when only part of the block is worth a prompt writer's time: it holds advice that \
earns it a use above, and at least a paragraph, a list item or a code example of it is something \
else (API parameters, request code, setup, pricing, how to operate a product). A later step then \
keeps the paragraphs that hold the advice and leaves the rest out. false when the whole block \
should be read, and for every lookup or task block.

The page's "Listed as" line gives the scope its catalogue entry states. Blocks inherit it unless \
the block itself says otherwise.

Answer for every numbered block, by its number, once. Judge each block on its own text: neighbouring blocks \
often differ, for example when a page gives each model its own paragraph. A part of the page shown \
as <context> has been sorted already and is there so that you can read the page in order: give no \
answer for it."""

ARBITER_NOTE = """

This request is a second opinion. Two careful readers sorted this page under the instructions \
above and gave different answers for the blocks below. You are shown the page's outline, each of \
those blocks in full, and the two answers, A and B, in no particular order. Decide each block \
yourself under the instructions above: you may agree with either answer or with neither. Answer \
for every block shown."""

UNIT_PROMPT = """\
You are trimming passages of an AI lab's documentation for people and agents who are about to \
write a prompt.

How your answer is used. Each block below was sorted as guidance for a kind of prompt writing, \
named in its `use`, with a note that only part of it is guidance. The block has been split into \
numbered units: a paragraph, a table or a list item, each with the code block or callout attached \
to it. A program copies the units you keep, word for word and in order, into a reading file that \
is read in full before a prompt is written. The units you leave out stay on the lab's page, where \
a reader can still find them.

For each block, return the numbers of the units to keep.
- Keep a unit when someone writing that kind of prompt would write it differently after reading \
the unit: advice on what to write, how the model reads or responds to wording, prompt text to \
copy, or an example whose point is the prompt inside it.
- Keep with it the neighbouring unit that limits it: one that says when the advice doesn't apply, \
warns against overdoing it, or states the condition it depends on. A directive without its caveat \
misleads.
- Keep a sentence that a kept unit needs in order to make sense, such as the line that introduces \
a list.
- Leave out units about something else: API parameters and request code, setup, pricing and \
limits, how to operate a product, links and navigation.

Length is no reason to leave a unit out. When every unit should stay, return them all. When none \
holds guidance for that kind of prompt, return an empty list."""

EFFORT_PROMPT = """\
You are reading one page of an AI lab's documentation to record what it states about reasoning \
effort, which labs also call thinking level, reasoning level or intelligence level: the levels a \
model accepts, its default, and the level the lab says to start from.

How your answer is used. A program builds a table from your facts: one row per model and product, \
with the levels, the default and the starting level, each linked to the block of the page that \
states it. People and agents use the table to pick a level before they run or delegate a task, and \
follow the link to read the lab's own words. A wrong cell sends them to the wrong setting. An empty \
cell only sends them to the page. So record what the page states, and nothing it leaves unsaid.

One fact is what the page states about one model in one place:
- model: the model's id from "Models", or an id in the same style for a model of this lab that \
isn't listed. "" when the statement is about the lab's models in general. When the page gives \
several named models the same values, write one fact for each.
- environment: the product the statement is about, from the ids under "Environments". "" for the \
API, and when the page names no product.
- levels: every level the page says this model accepts in this place, in the page's own words and \
order. Leave it empty unless the page gives the complete list.
- default: the level used when none is chosen: one level name, as the page writes it. Empty when \
the page doesn't say.
- recommended: the level the lab says to start from or to use for most work: one level name. Empty \
when the page only says which level suits which kind of task.
- condition: the plan, client, API or mode the statement is limited to, in a few of the page's own \
words, such as "Pro plan", "CLI" or "Responses API". Empty when there is none. Don't explain or \
summarise there.
- block: the number of the block that states it.

When a product shows other names for the levels than the API does, write a fact for that \
environment with the product's names. When the values differ by plan, client or API, write one \
fact for each, with its condition. When the page states a default for all models and exceptions \
for some, write the general fact with model "" and one fact for each exception. Leave out what a \
level costs and how the model behaves at it: the linked block says that. A page that states none \
of this gets an empty list."""

EFFORT_RULING_NOTE = """

Two earlier readings of this page recorded different facts. They follow the page as Reading A and \
Reading B, in no particular order. Decide from the page itself what it states: your list replaces \
both."""


# --- versions and answer shapes -----------------------------------------------------------------------


def _version(manifest: core.Manifest, *parts) -> str:
    cfg = manifest.classification
    who = [cfg.get("model"), cfg.get("effort", "high"), cfg.get("frontier"), cfg.get("frontier_effort", "high")]
    return hashlib.sha256(json.dumps([*parts, who, parse.UNITS]).encode()).hexdigest()[:12]


def policy(manifest: core.Manifest) -> str:
    """The version of the labels: the instructions, the answer's shape and the models."""
    return _version(manifest, PAGE_PROMPT, ARBITER_NOTE, UNIT_PROMPT, page_schema(manifest))


def effort_policy(manifest: core.Manifest) -> str:
    """The version of the effort facts, which are asked for separately."""
    return _version(manifest, EFFORT_PROMPT, EFFORT_RULING_NOTE, effort_schema(manifest))


def page_schema(manifest: core.Manifest) -> dict:
    environments = sorted(manifest.environments)
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["blocks"],
        "properties": {
            "blocks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["n", "use", "models", "environments", "modality", "part"],
                    "properties": {
                        "n": {"type": "integer"},
                        "use": {"type": "array", "items": {"type": "string", "enum": USES}},
                        "models": strings,
                        "environments": {"type": "array", "items": {"type": "string", "enum": environments}},
                        "modality": {"type": "string", "enum": MODALITIES},
                        "part": {"type": "boolean"},
                    },
                },
            },
        },
    }


def effort_schema(manifest: core.Manifest) -> dict:
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["facts"],
        "properties": {
            "facts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["model", "environment", "levels", "default", "recommended", "condition", "block"],
                    "properties": {
                        "model": {"type": "string"},
                        "environment": {"type": "string", "enum": ["", *sorted(manifest.environments)]},
                        "levels": strings,
                        "default": {"type": "string"},
                        "recommended": {"type": "string"},
                        "condition": {"type": "string"},
                        "block": {"type": "integer"},
                    },
                },
            }
        },
    }


UNIT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["blocks"],
    "properties": {
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["n", "keep"],
                "properties": {"n": {"type": "integer"}, "keep": {"type": "array", "items": {"type": "integer"}}},
            },
        }
    },
}


# --- requests -------------------------------------------------------------------------------------


def page_header(row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str]) -> list[str]:
    lab = next(lab for lab in manifest.labs if lab.id == row["lab"])
    out = [f"Lab: {lab.name}", f"Page: {row['title']}", f"Address: {row['url']}"]
    listed = [f"kind {row['kind']}"]
    if row.get("models"):
        listed.append("specific to models " + ", ".join(row["models"]))
    if row.get("surfaces"):
        listed.append("specific to environments " + ", ".join(row["surfaces"]))
    out.append("Listed as: " + "; ".join(listed))
    for key, value in parsed.meta.items():
        out.append(f"Page metadata, {key}: {value if isinstance(value, str) else ', '.join(value)}")
    out.append("\nModels (id: name; other names):")
    models = [m for m in manifest.models if m.lab == lab.id]
    for m in models:
        out.append(f"- {m.id}: {m.name}" + (f"; {', '.join(m.aliases)}" if m.aliases else ""))
    if extra := sorted(also - {m.id for m in models}):
        out.append("Ids already given to this lab's other models: " + ", ".join(extra))
    out.append("\nEnvironments (id: name, run by):")
    names = {lab.id: lab.name for lab in manifest.labs}
    for env, info in manifest.environments.items():
        out.append(f"- {env}: {info['name']}, {names.get(info['lab'], info['lab'])}")
    return out


def block_attrs(b: parse.Block) -> str:
    attrs = f'n="{b.n}"'
    if b.path:
        attrs += f' section="{" > ".join(b.path)}"'
    if b.label:
        attrs += f' label="{b.label}"'
    if b.client:
        attrs += f' client="{",".join(b.client)}"'
    return attrs


def page_request(
    row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str], asked: set[int] | None = None
) -> str:
    """The page for the model. `asked`: the blocks to answer for; the rest is shown as context."""
    out = page_header(row, parsed, manifest, also) + ["\nBlocks:"]
    for b in parsed.blocks:
        if asked is None or b.n in asked:
            out.append(f"<block {block_attrs(b)}>\n{b.text(parsed.lines)}\n</block>")
        else:
            out.append(f"<context>\n{b.text(parsed.lines)}\n</context>")
    return "\n".join(out)


def _shown(answer: dict) -> str:
    return (
        f"use {', '.join(answer['use'])}; models {', '.join(answer['models']) or 'none'}; environments "
        f"{', '.join(answer['environments']) or 'none'}; modality {answer['modality']}; part "
        f"{'true' if answer.get('part') else 'false'}"
    )


def arbiter_request(
    row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str], disputed: dict[int, tuple[dict, dict]]
) -> str:
    out = page_header(row, parsed, manifest, also) + ["\nOutline of the page:"]
    seen = set()
    for b in parsed.blocks:
        if b.path and b.path not in seen:
            seen.add(b.path)
            out.append("  " * (len(b.path) - 1) + b.path[-1])
    out.append("\nBlocks:")
    for b in parsed.blocks:
        if b.n in disputed:
            a, c = disputed[b.n]
            out.append(
                f"<block {block_attrs(b)}>\n{b.text(parsed.lines)}\n</block>\nAnswer A: {_shown(a)}\nAnswer B: {_shown(c)}"
            )
    return "\n".join(out)


def unit_request(row: dict, parsed: parse.Parsed, flagged: dict[int, dict]) -> str:
    out = [f"Page: {row['title']}", f"Address: {row['url']}", ""]
    for b in parsed.blocks:
        if b.n in flagged:
            units = b.units(parsed.lines)
            out.append(f'<block {block_attrs(b)} use="{", ".join(flagged[b.n]["use"])}">')
            if units[0]:
                out.append(units[0])
            out += [f'<unit u="{u}">\n{text}\n</unit>' for u, text in enumerate(units) if u]
            out.append("</block>")
    return "\n".join(out)


def block_answers(asked: set[int], answer: dict) -> dict[int, dict]:
    """The model's answers by block number, tidied. Raises when a block that was asked about is
    missing or answered twice."""
    out: dict[int, dict] = {}
    for r in answer["blocks"]:
        n = r["n"]
        if n not in asked:
            continue
        if n in out:
            raise ValueError(f"block {n} is classified twice")
        uses = [u for u in USES if u in r["use"]] or ["lookup"]
        if "task" in uses:
            uses = ["task"]  # the instructions ask for it alone
        elif "lookup" in uses and len(uses) > 1:
            uses.remove("lookup")
        out[n] = {
            "use": uses,
            "models": sorted(set(r["models"])),
            "environments": sorted(set(r["environments"])),
            "modality": r["modality"],
            "part": bool(r.get("part")) and uses not in DROPPED,
        }
    if missing := sorted(asked - set(out)):
        raise ValueError(f"blocks {missing[:10]} were not classified")
    return out


def same(a: dict, b: dict) -> bool:
    return (
        a["use"] == b["use"]
        and a["modality"] == b["modality"]
        and a["environments"] == b["environments"]
        and sorted(map(core.model_key, a["models"])) == sorted(map(core.model_key, b["models"]))
    )


# A page can state a default or a starting level in passing ("Start with `medium` for a new
# integration"), without a passage about choosing one. So the effort question is put to every page
# that names an effort or thinking setting beside a default or a starting point.
EFFORT_MENTION = re.compile(
    r"(?:\beffort\b|thinking[ _]level)[^\n]{0,160}\b(?:default|start)|\b(?:default|start)[^\n]{0,160}(?:\beffort\b|thinking[ _]level)",
    re.IGNORECASE,
)


def wants_effort(j: "Job") -> bool:
    """Also a page that stated a level before: it is asked again when its text changes."""
    return (
        any("effort" in label["use"] for label in j.labels.values())
        or bool(EFFORT_MENTION.search(j.text))
        or bool(j.old.get("effort"))
    )


def effort_facts(parsed: parse.Parsed, hashes: list[str], facts: list[dict]) -> list[dict]:
    """The model's effort facts, each tied to the hash of the block that states it."""
    by_n = {b.n: h for b, h in zip(parsed.blocks, hashes, strict=True)}
    # A long condition is a summary of the lab's advice, which the views never show: drop it.
    return [
        {
            "model": f["model"],
            "environment": f["environment"],
            "levels": f["levels"],
            "default": f["default"],
            "recommended": f["recommended"],
            "condition": f["condition"] if len(f["condition"]) <= MAX_CONDITION else "",
            "block": by_n[f["block"]],
        }
        for f in facts
        if f["block"] in by_n and (f["levels"] or f["default"] or f["recommended"])
    ]


# --- labelling ------------------------------------------------------------------------------------


@dataclass
class Job:
    """One page in a labelling run."""

    row: dict
    parsed: parse.Parsed
    hashes: list[str]
    text: str
    primary: bool
    old: dict  # its stored answers, when they were made under today's instructions
    labels: dict[str, dict]  # hash -> label, for the blocks the page holds now
    asked: set[int] = field(default_factory=set)  # the blocks this page puts to a model
    error: str = ""

    @property
    def name(self) -> str:
        return f"{self.row['lab']}/{self.row['slug']}"

    @property
    def missing(self) -> list[str]:
        return [h for h in self.hashes if h not in self.labels]


def jobs_for(
    pack: Path, manifest: core.Manifest, rows: list[dict], seed: bool = False, labs: set[str] | None = None
) -> list[Job]:
    """Every page with the labels it already has: its own, and those stored anywhere in the lab
    (or shipped with the install) for a block with the same hash. A hash that no page has a label
    for is asked about on one page only: a primary guide if one holds it, else the first listed."""
    pol, primary = policy(manifest), core.primary_guides(manifest)
    order = {(p.lab, p.slug): i for i, p in enumerate(manifest.pages)}
    jobs: list[Job] = []
    for lab in {r["lab"] for r in rows}:
        if labs is not None and lab not in labs:
            continue
        known = labels.lab_labels(pack / "classifications" / lab, manifest, pol)
        if seed:
            # No model to ask: any label the pack or the install holds for the same text stands,
            # and the install's wins, because a newer install brings newer answers.
            known = (
                labels.lab_labels(pack / "classifications" / lab, manifest)
                | known
                | labels.lab_labels(core.SEED / "classifications" / lab, manifest)
            )
        claimed: set[str] = set()
        mine = [r for r in rows if r["lab"] == lab]
        mine.sort(
            key=lambda r: (
                (r["lab"], r["slug"]) not in primary,
                order.get((r["lab"], r["slug"]), len(order)),
                r["slug"],
            )
        )
        for row in mine:
            text = (pack / row["file"]).read_text()
            parsed = parse.parse(text, parse.model_names(manifest, lab))
            hashes = labels.block_hashes(row, parsed, manifest)
            old = labels.stored(pack, row)
            if old.get("policy") != pol and not seed:
                old = {}
            job = Job(
                row,
                parsed,
                hashes,
                text,
                (row["lab"], row["slug"]) in primary,
                old,
                {h: known[h] for h in hashes if h in known},
            )
            for b, h in zip(parsed.blocks, hashes, strict=True):
                if h not in job.labels and h not in claimed:
                    claimed.add(h)
                    job.asked.add(b.n)
            jobs.append(job)
    return jobs


def _decide(
    job: Job, a: dict[int, dict], b: dict[int, dict], model: Client
) -> tuple[dict[int, dict], dict[int, tuple]]:
    """What two runs settle between them, and the blocks they leave to the arbiter."""
    settled: dict[int, dict] = {}
    disputed: dict[int, tuple[dict, dict]] = {}
    who = model.frontier if job.primary else model.fast
    for n in sorted(job.asked):
        x, y = a[n], b[n]
        if same(x, y):
            settled[n] = x | {"part": x["part"] or y["part"], "by": f"{who} x2"}
        elif not kept(x) and not kept(y):
            # lookup against task: no reader gets the block either way, and the page list marks task.
            settled[n] = (x if x["use"] == ["task"] else y) | {"by": f"{who} x2"}
        elif job.primary and kept(x) != kept(y):
            # A block leaves the reading files only if both runs leave it out.
            settled[n] = (x if kept(x) else y) | {"by": f"{who} x2, kept by one"}
        else:
            disputed[n] = (x, y)
    return settled, disputed


def label_pages(jobs: list[Job], pack: Path, manifest: core.Manifest, model: Client, batch: bool) -> None:
    """Put every asked block to the models and fill in `job.labels`; a page that fails gets
    `job.error` and keeps what it had."""
    schema = page_schema(manifest)
    also = {lab: labels.known_models(pack, lab) for lab in {j.row["lab"] for j in jobs}}
    asking = [j for j in jobs if j.asked]

    def check(ask: Ask, data: dict):
        return block_answers(by_name[ask.id.rsplit(" ", 1)[0]].asked, data)

    by_name = {j.name: j for j in asking}
    first = checked(
        model,
        [
            Ask(
                f"{j.name} {run}",
                PAGE_PROMPT,
                page_request(j.row, j.parsed, manifest, also[j.row["lab"]], j.asked),
                schema,
                f"{j.name} labels {run}",
                frontier=j.primary,
            )
            for j in asking
            for run in ("a", "b")
        ],
        check,
        batch,
    )
    settled: dict[str, dict[int, dict]] = {}
    disputes: dict[str, dict[int, tuple]] = {}
    for j in asking:
        a, b = first[f"{j.name} a"], first[f"{j.name} b"]
        if isinstance(a, Exception) or isinstance(b, Exception):
            j.error = str(a if isinstance(a, Exception) else b)[:200]
            continue
        settled[j.name], disputes[j.name] = _decide(j, a, b, model)
    arbiter = PAGE_PROMPT + ARBITER_NOTE

    def check_ruling(ask: Ask, data: dict):
        return block_answers(set(disputes[ask.id]), data)

    rulings = checked(
        model,
        [
            Ask(
                j.name,
                arbiter,
                arbiter_request(j.row, j.parsed, manifest, also[j.row["lab"]], disputes[j.name]),
                schema,
                f"{j.name} arbiter",
                frontier=True,
            )
            for j in asking
            if disputes.get(j.name)
        ],
        check_ruling,
        batch,
    )
    for j in asking:
        if j.error or not disputes[j.name]:
            continue
        ruling = rulings[j.name]
        if isinstance(ruling, Exception):
            j.error = str(ruling)[:200]
            continue
        for n, (x, _) in disputes[j.name].items():
            if j.primary and not kept(ruling[n]):  # both runs kept it, so it stays
                settled[j.name][n] = x | {"by": f"{model.frontier} x2, differing"}
            else:
                settled[j.name][n] = ruling[n] | {"by": f"{model.frontier} arbiter"}
    # The unit pass: a kept block that is only partly guidance, anywhere but in a primary guide.
    flagged = {
        j.name: {
            n: label
            for n, label in settled[j.name].items()
            if kept(label) and label["part"] and len(j.parsed.blocks[n - 1].units(j.parsed.lines)) > 2
        }
        for j in asking
        if not j.error and not j.primary
    }

    def check_units(ask: Ask, data: dict):
        got = {r["n"]: r["keep"] for r in data["blocks"]}
        if missing := sorted(set(flagged[ask.id]) - set(got)):
            raise ValueError(f"blocks {missing[:10]} got no unit answer")
        return got

    trims = checked(
        model,
        [
            Ask(
                j.name,
                UNIT_PROMPT,
                unit_request(j.row, j.parsed, flagged[j.name]),
                UNIT_SCHEMA,
                f"{j.name} units",
                frontier=True,
            )
            for j in asking
            if flagged.get(j.name)
        ],
        check_units,
        batch,
    )
    for j in asking:
        if j.error:
            continue
        trim = trims.get(j.name, {})
        if isinstance(trim, Exception):
            j.error = str(trim)[:200]
            continue
        for n, label in settled[j.name].items():
            label = {k: label[k] for k in (*FIELDS, "by")}
            if n in trim:
                total = len(j.parsed.blocks[n - 1].units(j.parsed.lines)) - 1
                keep = sorted({u for u in trim[n] if 1 <= u <= total})
                if not keep:
                    label |= {"use": ["lookup"], "by": f"{label['by']}; no unit kept by {model.frontier}"}
                elif len(keep) < total:
                    label |= {"units": keep, "by": f"{label['by']}; units by {model.frontier}"}
            j.labels.setdefault(j.hashes[n - 1], label)


def _normal(facts: list[dict]) -> list[str]:
    return sorted(json.dumps(f, sort_keys=True).lower() for f in facts)


def _numbered(facts: list[dict], n_of: dict[str, int]) -> str:
    """Effort facts as the model wrote them: by block number, not by hash."""
    return json.dumps(
        [{k: v for k, v in f.items() if k != "block"} | {"block": n_of[f["block"]]} for f in facts], ensure_ascii=False
    )


def effort_pages(jobs: list[Job], pack: Path, manifest: core.Manifest, model: Client, batch: bool) -> dict[str, list]:
    """What each page that names an effort setting states about it: asked of the fast model twice,
    whenever the page's text or the question has changed. Where the two readings differ about a
    model the catalogue lists, the frontier model rules. Returns the facts by page name."""
    schema, pol = effort_schema(manifest), effort_policy(manifest)
    listed = {m.id for m in manifest.models} | {""}
    alias = core.model_aliases(manifest)
    also = {lab: labels.known_models(pack, lab) for lab in {j.row["lab"] for j in jobs}}
    asking = [
        j
        for j in jobs
        if not j.error
        and not j.missing
        and wants_effort(j)
        and (j.old.get("effort_policy") != pol or j.old.get("effort_sha") != j.row["sha256"])
    ]
    by_name = {j.name: j for j in asking}

    def request(j: Job) -> str:
        return page_request(j.row, j.parsed, manifest, also[j.row["lab"]])

    def check(ask: Ask, data: dict):
        j = by_name[ask.id.rsplit(" ", 1)[0]]
        return effort_facts(j.parsed, j.hashes, data["facts"])

    first = checked(
        model,
        [
            Ask(f"{j.name} {run}", EFFORT_PROMPT, request(j), schema, f"{j.name} effort {run}")
            for j in asking
            for run in ("a", "b")
        ],
        check,
        batch,
    )
    out: dict[str, list] = {}
    rule: list[Ask] = []
    for j in asking:
        a, b = first[f"{j.name} a"], first[f"{j.name} b"]
        if isinstance(a, Exception) or isinstance(b, Exception):
            j.error = str(a if isinstance(a, Exception) else b)[:200]
            continue
        current = any(alias.get((j.row["lab"], core.model_key(f["model"])), f["model"]) in listed for f in a + b)
        if _normal(a) == _normal(b) or not current:
            out[j.name] = a
            continue
        n_of = {h: blk.n for blk, h in zip(j.parsed.blocks, j.hashes, strict=True)}
        rule.append(
            Ask(
                f"{j.name} r",
                EFFORT_PROMPT + EFFORT_RULING_NOTE,
                f"{request(j)}\n\nReading A: {_numbered(a, n_of)}\nReading B: {_numbered(b, n_of)}",
                schema,
                f"{j.name} effort ruling",
                frontier=True,
            )
        )
    for name, ruling in checked(model, rule, check, batch).items():
        j = by_name[name.rsplit(" ", 1)[0]]
        if isinstance(ruling, Exception):
            j.error = str(ruling)[:200]
        else:
            out[j.name] = ruling
    return out


def _rows(pack: Path) -> list[dict]:
    """The pages that can be labelled: the ones with a current copy in the pack."""
    return [
        r
        for r in core.read_index(pack).get("pages", [])
        if not r.get("stale") and r.get("sha256") and (pack / r["file"]).exists()
    ]


def _due(j: Job, effort_pol: str) -> bool:
    if j.missing or set(j.old.get("labels", {})) != set(j.hashes):
        return True
    return wants_effort(j) and (j.old.get("effort_policy") != effort_pol or j.old.get("effort_sha") != j.row["sha256"])


def due_pages(pack: Path, manifest: core.Manifest) -> set[str]:
    """The pages ("lab/slug") that `classify_changed` would label with a model."""
    pol = effort_policy(manifest)
    return {j.name for j in jobs_for(pack, manifest, _rows(pack)) if _due(j, pol)}


def classify_changed(
    pack: Path,
    manifest: core.Manifest,
    model: Client | None,
    only: list[str] | None = None,
    progress=None,
    batch: bool | None = None,
    wait: set[str] | None = None,
) -> list[dict]:
    """Label every block that has no label under today's instructions, and record effort facts for
    the pages whose text has changed. `only`: "lab" or "lab/slug" filters. `wait`: "lab/slug" names
    not to try this time (they failed recently). `batch`: use the Batches API (default: when many
    pages need labels).

    Without a model, labels that came with the install are used where the hashes match, also in
    place of the labels an earlier install brought.
    Returns a report row per page that needed something: classified or unclassified."""
    pol, effort_pol = policy(manifest), effort_policy(manifest)
    # Pages in the same lab share block labels, even when only one page is requested.
    labs = {name.partition("/")[0] for name in only} if only else None
    jobs = jobs_for(pack, manifest, _rows(pack), seed=not model, labs=labs)
    chosen = [j for j in jobs if (not only or j.row["lab"] in only or j.name in only)]
    todo = [j for j in chosen if _due(j, effort_pol)]
    report: list[dict] = []
    if not model:
        for j in chosen:
            src = labels.stored(core.SEED, j.row) or j.old
            facts = [f for f in src.get("effort", []) if f["block"] in j.hashes]
            if j.labels != j.old.get("labels") or facts != j.old.get("effort"):
                labels.save(
                    pack,
                    j.row,
                    {
                        "page": j.name,
                        "policy": src.get("policy", ""),
                        "at": core.now_iso(),
                        "labels": j.labels,
                        "effort_policy": src.get("effort_policy", ""),
                        "effort_sha": src.get("effort_sha", ""),
                        "effort": facts,
                    },
                )
            if j.missing:
                report.append({"lab": j.row["lab"], "slug": j.row["slug"], "status": "unclassified"})
        return report
    for j in todo:
        if wait and j.name in wait:
            j.error, j.asked = "waiting to be tried again", set()
    if batch is None:
        batch = sum(bool(j.asked) for j in todo) > BATCH_ABOVE
    label_pages([j for j in todo if not j.error], pack, manifest, model, batch)
    # A page that waited for another page's answer about the same text takes it now.
    fresh: dict[str, dict[str, dict]] = {}
    for j in todo:
        if not j.error:
            fresh.setdefault(j.row["lab"], {}).update(j.labels)
    for j in todo:
        j.labels |= {h: fresh[j.row["lab"]][h] for h in j.missing if h in fresh.get(j.row["lab"], {})}
    facts = effort_pages(todo, pack, manifest, model, batch)
    for n, j in enumerate(todo, 1):
        status = {"lab": j.row["lab"], "slug": j.row["slug"]}
        if j.error or j.missing:
            status |= {"status": "unclassified", "error": j.error or "its new text is being sorted on another page"}
            if j.error != "waiting to be tried again":
                log.warning("classifying %s: %s", j.name, status["error"])
        else:
            status["status"] = "classified"
        if not j.missing and j.error != "waiting to be tried again":  # else its earlier answers stand
            if j.name in facts:
                effort = {"effort_policy": effort_pol, "effort_sha": j.row["sha256"], "effort": facts[j.name]}
            elif not wants_effort(j):
                effort = {"effort_policy": "", "effort_sha": "", "effort": []}
            else:  # asked before and still current, or the question failed this time
                effort = {
                    "effort_policy": j.old.get("effort_policy", ""),
                    "effort_sha": j.old.get("effort_sha", ""),
                    "effort": [f for f in j.old.get("effort", []) if f["block"] in j.hashes],
                }
            labels.save(pack, j.row, {"page": j.name, "policy": pol, "at": core.now_iso(), "labels": j.labels} | effort)
        report.append(status)
        if progress:
            progress(n, len(todo), status)
    return report
