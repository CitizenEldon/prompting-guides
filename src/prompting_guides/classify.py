"""The one step that calls a model: it decides which discovered pages belong in the pack, and says
for each block of a page what kind of prompt writing it helps with and which models and
environments it applies to.

Its answers are stored in the pack (`ledger.json`, `classifications/<lab>/<page>.json`) as numbers,
ids and line ranges, never page text. Everything after it is rendered from local files.

The model and effort come from the manifest's [classification] table. The key is read into this
process's memory by the command in `settings.toml` beside the watcher state:

    [classification]
    key_command = ["op", "read", "op://<vault>/<item>/credential"]

Without that file the step is skipped: candidates stay pending and pages stay unclassified."""

import hashlib
import json
import logging
import re
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import core, discovery, parse

log = logging.getLogger("prompting_guides")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000
USES = ["message", "system", "instructions", "tools", "delegation", "media", "effort", "task", "lookup"]
MODALITIES = ["text", "image", "video", "audio"]
OUTLINE_CHARS = 2500  # how much of an ambiguous page the deciding model is shown, after its headings
READ_BATCH = 25
MAX_CONDITION = 80

PAGE_PROMPT = """\
You are sorting one page of an AI lab's documentation so that people and agents who write prompts \
get the passages that apply to them, in the lab's own words.

How your answer is used. The page has been split into numbered blocks. A program copies blocks, \
word for word, into reading files: one file of general guidance per lab, one per model, one per \
environment (a product where prompts are typed or run, such as Claude Code or Codex), and separate \
files for system prompts, instruction files, tool descriptions, effort levels and media prompts. \
Someone about to write a prompt for a given model in a given environment reads the matching files \
in full, whatever the prompt is for. A block you scope too narrowly never reaches a reader who \
needs it. A block you scope too broadly, or mark as guidance when it is reference material or \
concerns one particular task, costs every reader time and crowds out what matters. Nothing you write is shown to readers; only the lab's words are.

For every block, decide four things.

1. use: the kinds of prompt writing the block helps with. Give every value that applies.
- message: wording a request to the model, as a person types or dictates it in a chat or agent \
session: what to say, how to phrase it, what context, examples or constraints to give, how the \
model reads instructions, and how the model behaves in ways the wording of a prompt can steer. \
This is the usual value for prompting advice and for descriptions of model behaviour that hold \
whatever the prompt is for, whoever the lab addresses. Most guides speak to developers, and what \
they say about wording holds for a typed request as well. The test for message: someone typing a \
single request would word it differently after reading the block.
- system: writing a standing system or developer prompt for an application or agent. Advice the \
lab addresses to system-prompt authors gets system together with message. It gets system without \
message only when a typed request couldn't follow it, because it is about the application around \
the model and not about wording: its harness or tool loop, what its client displays, where text \
goes in the request, or caching.
- instructions: writing instruction files and skills that an agent loads, such as CLAUDE.md, \
AGENTS.md, GEMINI.md, rules files or SKILL.md. Advice that is only about what belongs in such a \
file gets instructions without message.
- tools: writing tool or function names, descriptions and schemas. Advice that is only about them \
gets tools without message.
- delegation: one model briefing another: what to put in a subagent's prompt, orchestration, \
hand-offs, and prompts for long unattended agent runs. Advice that is only about that gets \
delegation without message.
- media: writing a prompt for image, video, speech, music or sound generation or editing.
- effort: choosing a reasoning effort or thinking level: which levels exist, the default, and when \
to use which. A block whose subject is the effort setting gets effort alone, unless it also says \
how to word a prompt. A block that only mentions effort while making another point doesn't get it.
- task: guidance that helps with one particular application, task or product feature only, so that \
someone writing any other prompt has no use for it: a use-case guide (content moderation, a \
support agent, legal summaries), a cookbook walk-through, advice on prompting through one feature \
(voice, citations, deep research, a site builder, code review), or a long ready-made prompt, template or \
schema the lab publishes for one job (a meta-prompt, a starter system prompt). A short snippet that \
a guide tells you to add to your own prompt is guidance, not this. Such a block stays out of the reading files, and the lab's page list \
points people to its page. Judge the advice, not the page: a block inside a use-case guide keeps \
message only when its advice doesn't depend on the use case.
- lookup: everything else. API parameters and request mechanics, code that shows how to call the \
API rather than how to word a prompt, advice on building or running an application that changes \
no prompt text (which model to choose, cost, caching, batching, token budgets and output caps, \
context management and compaction, retrieval, fine-tuning, evaluation, latency, deployment), \
pricing, limits, availability, setup and installation, how \
to operate a product (its commands, menus, buttons, settings and the keys of its configuration \
files), feature descriptions with no bearing on how a prompt should be written, a prompt the lab \
publishes for the record (such as the system prompt of its own app), navigation, lists of links, \
and release history.

Use lookup on its own, never with another value, and task likewise. A block is guidance, not lookup, when it holds at \
least one piece of advice on what to write in a prompt, or prompt text to copy, even if most of it \
is API detail. An example whose point is the prompt text inside it is guidance even when it sits \
in a code block. A heading, an introductory sentence or a link line takes the use of the passage \
it introduces. An overview of the page takes the use of the page's main subject, not every use it \
touches on.

2. models: the models the block is specific to, as ids. Leave the list empty when the block \
applies to the lab's models in general. Use the ids listed under "Models". For a model of this lab \
that isn't listed, write an id in the same style: the API id the page gives, or else the model's \
name in lowercase with hyphens. A block about a model family or a range of versions gets every \
listed id it covers. On a page about one model, every block is specific to that model unless the \
block says otherwise; the page's title and address show this when its "Listed as" line doesn't. A block that only mentions a model as an example isn't specific to it. Give \
earlier and retired models their ids too, so their passages stay out of the general file.

3. environments: the environments the block is specific to, from the ids listed under \
"Environments". Leave the list empty when the block applies wherever the model runs, including the \
API. On a page about one environment, every block is specific to it unless the block says otherwise. \
A page in a product's own documentation (its address shows this, for example code.claude.com for \
Claude Code) is about that environment.

4. modality: what the prompt being written produces. text covers answers, code and agent work and \
is the usual value; image, video and audio are for prompts to media models.

The page's "Listed as" line gives the scope its catalogue entry states. Blocks inherit it unless \
the block itself says otherwise.

Answer for every block, by its number, once. Judge each block on its own text: neighbouring blocks \
often differ, for example when a page gives each model its own paragraph."""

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

DECIDE_PROMPT = """\
You are deciding which of an AI lab's documentation pages belong in an offline library of the \
lab's official guidance on writing prompts.

What the library is for. People and AI agents read it when they are about to write a prompt for \
one of the lab's current models or products: a typed request, a system prompt, an instruction file \
or skill, a tool description, a brief for a subagent, or a prompt for an image, video or audio \
model. They also use it to choose a reasoning effort level. Each included page is later split into \
passages and sorted, and reference passages are filtered out then, so a page that is partly about \
prompting is worth including.

Include a page that is likely to hold the lab's advice on how to write or structure prompts and \
instructions for its current models or products, or facts a prompt writer needs: how a model or \
product reads instructions, model-specific behaviour and migration notes that change how prompts \
should be written, effort or thinking levels and when to use them, instruction files, skills, \
subagents and how to brief them, prompt examples and prompt libraries, and prompting for image, \
video or audio models.

Ignore a page about anything else: API reference and SDK usage; feature guides about request \
mechanics rather than wording (how to call tools, streaming, batches, files, embeddings, \
fine-tuning); setup and installation; pricing, billing, limits and administration; security and \
compliance; release notes; marketing and product tours; pages for models the lab has retired or \
calls legacy; and translations or copies of a page that is already listed.

The list shows every page the lab's indexes and included pages point to. Entries marked "included" \
are already in the library and show what belongs. Entries marked "ignored" were ruled out. Decide \
each entry marked "?". An entry marked "? earlier: include" or "? earlier: ignore" was decided \
before and is listed again because its title changed or another page now links to it: keep the \
earlier decision unless what you see now shows it was wrong. When its title, address and description don't settle it, answer "read": the \
page is then fetched and you decide from its outline."""

READ_PROMPT = DECIDE_PROMPT.rsplit("\n\n", 1)[0] + """

Each entry below is a page whose title didn't settle the question. You are shown its headings and \
its opening text. Decide each one: include or ignore."""

WHY = ["prompting guidance", "model or product behaviour a prompt writer needs", "effort levels",
       "instruction files, skills or subagents", "media prompting", "retired or legacy model",
       "API reference or request mechanics", "setup or tooling", "pricing, billing or administration",
       "duplicate or translation", "not about prompting"]


# --- the model ------------------------------------------------------------------------------------

def settings() -> dict:
    """The local settings beside the watcher state; {} when there are none."""
    try:
        return tomllib.loads((core.STATE.parent / "settings.toml").read_text()).get("classification", {})
    except FileNotFoundError:
        return {}


def read_key() -> str:
    """The API key, read into memory by the configured command; '' when none is configured."""
    command = settings().get("key_command")
    if not command:
        return ""
    out = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"key command failed: {out.stderr.strip()[:200]}")
    return out.stdout.strip()


class Model:
    """The pinned classification model. One instance per run; it counts the tokens it uses."""

    def __init__(self, manifest: core.Manifest, key: str):
        import anthropic  # optional dependency: only the owner's watcher classifies

        cfg = manifest.classification
        self.id, self.effort = cfg["model"], cfg.get("effort", "high")
        self.fallback = bool(cfg.get("refusal_fallback"))
        self.client = anthropic.Anthropic(api_key=key, max_retries=4, timeout=1800)
        self.usage = {"calls": 0, "input": 0, "output": 0}

    def ask(self, system: str, user: str, schema: dict, what: str) -> tuple[dict, str]:
        """One structured answer: (data, the model that wrote it)."""
        # Where the model has one, a request its safety classifiers decline is answered by the
        # fallback model in the same call; the stored answer names the model that wrote it.
        fallback = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if self.fallback else {}
        with self.client.beta.messages.stream(
            model=self.id, max_tokens=MAX_TOKENS, **fallback,
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            system=system, messages=[{"role": "user", "content": user}],
        ) as stream:
            msg = stream.get_final_message()
        used = {"input": msg.usage.input_tokens + (msg.usage.cache_read_input_tokens or 0)
                + (msg.usage.cache_creation_input_tokens or 0), "output": msg.usage.output_tokens}
        self.usage["calls"] += 1
        self.usage["input"] += used["input"]
        self.usage["output"] += used["output"]
        with (core.STATE.parent / "classification-usage.jsonl").open("a") as f:
            f.write(json.dumps({"at": core.now_iso(), "what": what, "model": msg.model} | used) + "\n")
        if msg.stop_reason != "end_turn":
            raise RuntimeError(f"{what}: the model stopped with {msg.stop_reason}")
        return json.loads("".join(b.text for b in msg.content if b.type == "text")), msg.model


def model_for(manifest: core.Manifest) -> Model | None:
    """The model, or None when this machine has no key or the manifest names no model."""
    if not manifest.classification.get("model"):
        return None
    try:
        key = read_key()
        return Model(manifest, key) if key else None
    except Exception as exc:  # noqa: BLE001 - a failing key command or a missing SDK: classification waits
        log.warning("classification: %s", exc)
        return None


def configured(manifest: core.Manifest) -> bool:
    """Whether this machine is set up to classify, even if the key can't be read right now."""
    return bool(manifest.classification.get("model") and settings().get("key_command"))


def policy(manifest: core.Manifest) -> str:
    """The version of the block answers: the instructions, the answer's shape and the model."""
    cfg = manifest.classification
    text = json.dumps([PAGE_PROMPT, page_schema(manifest), cfg.get("model"), cfg.get("effort", "high")])
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def effort_policy(manifest: core.Manifest) -> str:
    """The version of the effort facts, which are asked for separately."""
    cfg = manifest.classification
    text = json.dumps([EFFORT_PROMPT, effort_schema(manifest), cfg.get("model"), cfg.get("effort", "high")])
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# --- answers that came with the install -----------------------------------------------------------
# An app that embeds this package can ship the ledger and classifications of its builder's pack in
# `<data>/seed/`. A machine without a key uses them in place of the model: a decision for a record
# that has none, and a classification for a page whose text is the text that was classified.

SEED = core.DATA / "seed"


def seed_decisions(pack: Path) -> None:
    try:
        seed = json.loads((SEED / "ledger.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    ledger = discovery.read_ledger(pack)
    for lab, lab_state in seed.get("labs", {}).items():
        ledger["labs"].setdefault(lab, lab_state)
    for key, rec in seed["records"].items():
        mine = ledger["records"].get(key)
        if rec.get("by", "").startswith("model") and (mine is None or not mine.get("by")):
            ledger["records"][key] = {k: v for k, v in rec.items() if k not in ("review", "review_since", "asked")}
    discovery.write_ledger(pack, ledger)


def seed_classifications(pack: Path, rows: list[dict]) -> None:
    for row in rows:
        try:
            text = (SEED / "classifications" / row["lab"] / f"{row['slug']}.json").read_text()
            if json.loads(text).get("sha256") == row.get("sha256"):
                core.write_if_changed(path_for(pack, row), text)
        except (FileNotFoundError, json.JSONDecodeError):
            continue


# --- pages ----------------------------------------------------------------------------------------

def page_schema(manifest: core.Manifest) -> dict:
    environments = sorted(manifest.environments)
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object", "additionalProperties": False, "required": ["blocks"],
        "properties": {
            "blocks": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["n", "use", "models", "environments", "modality"],
                "properties": {
                    "n": {"type": "integer"},
                    "use": {"type": "array", "items": {"type": "string", "enum": USES}},
                    "models": strings,
                    "environments": {"type": "array", "items": {"type": "string", "enum": environments}},
                    "modality": {"type": "string", "enum": MODALITIES},
                }}},
        },
    }


def effort_schema(manifest: core.Manifest) -> dict:
    strings = {"type": "array", "items": {"type": "string"}}
    return {"type": "object", "additionalProperties": False, "required": ["facts"], "properties": {
        "facts": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["model", "environment", "levels", "default", "recommended", "condition", "block"],
            "properties": {
                "model": {"type": "string"},
                "environment": {"type": "string", "enum": ["", *sorted(manifest.environments)]},
                "levels": strings, "default": {"type": "string"}, "recommended": {"type": "string"},
                "condition": {"type": "string"}, "block": {"type": "integer"},
            }}}}}


def known_models(pack: Path, lab: str) -> set[str]:
    """Model ids the lab's stored classifications already use, so that later pages reuse them."""
    ids = set()
    for path in (pack / "classifications" / lab).glob("*.json"):
        data = json.loads(path.read_text())
        ids |= {m for b in data["blocks"] for m in b["models"]} | {f["model"] for f in data["effort"] if f["model"]}
    return ids


def page_request(row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str]) -> str:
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
    out.append("\nBlocks:")
    for b in parsed.blocks:
        attrs = f'n="{b.n}"'
        if b.path:
            attrs += f' section="{" > ".join(b.path)}"'
        if b.label:
            attrs += f' label="{b.label}"'
        if b.client:
            attrs += f' client="{",".join(b.client)}"'
        out.append(f"<block {attrs}>\n{b.text(parsed.lines)}\n</block>")
    return "\n".join(out)


def block_ranges(parsed: parse.Parsed, answer: dict) -> list[dict]:
    """The model's block answers as line ranges of the page, neighbours with the same answers
    joined. Raises when the answer doesn't cover every block exactly once."""
    by_n = {b.n: b for b in parsed.blocks}
    assigned: dict[int, dict] = {}
    for r in answer["blocks"]:
        n = r["n"]
        if n not in by_n or n in assigned:
            raise ValueError(f"block {n} is unknown or classified twice")
        uses = [u for u in USES if u in r["use"]] or ["lookup"]
        if "task" in uses:
            uses = ["task"]  # the instructions ask for it alone
        elif "lookup" in uses and len(uses) > 1:
            uses.remove("lookup")
        assigned[n] = {"use": uses, "models": sorted(set(r["models"])),
                       "environments": sorted(set(r["environments"])), "modality": r["modality"]}
    if missing := sorted(set(by_n) - set(assigned)):
        raise ValueError(f"blocks {missing[:10]} were not classified")
    blocks: list[dict] = []
    for n in sorted(by_n):
        b, answers = by_n[n], assigned[n]
        last = blocks[-1] if blocks else None
        if last and {k: last[k] for k in answers} == answers:
            last["lines"][1] = b.end
        else:
            blocks.append({"lines": [b.start, b.end]} | answers)
    return blocks


def effort_facts(parsed: parse.Parsed, facts: list[dict]) -> list[dict]:
    """The model's effort facts, each tied to the first line of the block that states it."""
    by_n = {b.n: b for b in parsed.blocks}
    # A long condition is a summary of the lab's advice, which the views never show: drop it.
    return [{"model": f["model"], "environment": f["environment"], "levels": f["levels"],
             "default": f["default"], "recommended": f["recommended"],
             "condition": f["condition"] if len(f["condition"]) <= MAX_CONDITION else "",
             "line": by_n[f["block"]].start}
            for f in facts if f["block"] in by_n and (f["levels"] or f["default"] or f["recommended"])]


def has_effort(blocks: list[dict]) -> bool:
    return any("effort" in b["use"] for b in blocks)


# A page can state a default or a starting level in passing ("Start with `medium` for a new
# integration"), without a passage about choosing one. So the effort question is put to every page
# that names an effort or thinking setting beside a default or a starting point.
EFFORT_MENTION = re.compile(
    r"(?:\beffort\b|thinking[ _]level)[^\n]{0,160}\b(?:default|start)|\b(?:default|start)[^\n]{0,160}(?:\beffort\b|thinking[ _]level)",
    re.I)


def wants_effort(blocks: list[dict], text: str) -> bool:
    return has_effort(blocks) or bool(EFFORT_MENTION.search(text))


def path_for(pack: Path, row: dict) -> Path:
    return pack / "classifications" / row["lab"] / f"{row['slug']}.json"


def stored(pack: Path, row: dict) -> dict:
    try:
        return json.loads(path_for(pack, row).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def current(pack: Path, row: dict, manifest: core.Manifest) -> bool:
    """Whether the page's stored classification matches its text, both policies and the blocks the
    parser makes of it today."""
    data = stored(pack, row)
    if data.get("sha256") != row.get("sha256") or data.get("policy") != policy(manifest):
        return False
    text = (pack / row["file"]).read_text()
    if wants_effort(data["blocks"], text) and data.get("effort_policy") != effort_policy(manifest):
        return False
    parsed = parse.parse(text, parse.model_names(manifest, row["lab"]))
    return data.get("starts") == [b.start for b in parsed.blocks]


def classify_page(row: dict, pack: Path, manifest: core.Manifest, model: Model) -> dict:
    """Ask the model about a page and store its answers. The blocks are one request. What the page
    states about effort levels is a second one, made only for a page with a block about effort, so
    that it gets the model's whole attention. Each is asked again only when the page's text or its
    own policy has changed."""
    text = (pack / row["file"]).read_text()
    if core.content_hash(text) != row["sha256"]:
        raise RuntimeError("the pack's copy doesn't match the index")
    parsed = parse.parse(text, parse.model_names(manifest, row["lab"]))
    starts = [b.start for b in parsed.blocks]
    old = stored(pack, row)
    if old.get("sha256") != row["sha256"] or old.get("starts") != starts:
        old = {}
    what = f"{row['lab']}/{row['slug']}"
    request = page_request(row, parsed, manifest, known_models(pack, row["lab"])) if parsed.blocks else ""
    if old.get("policy") == policy(manifest):
        blocks, wrote = old["blocks"], old["model"]
    elif parsed.blocks:
        answer, wrote = model.ask(PAGE_PROMPT, request, page_schema(manifest), what)
        blocks = block_ranges(parsed, answer)
    else:
        blocks, wrote = [], model.id
    asked = effort_policy(manifest)  # "" in the stored answers: the page was not asked about effort
    if not wants_effort(blocks, text):
        effort, asked = [], ""
    elif old.get("effort_policy") == asked:
        effort = old["effort"]
    else:
        answer, _ = model.ask(EFFORT_PROMPT, request, effort_schema(manifest), f"{what} effort")
        effort = effort_facts(parsed, answer["facts"])
    data = {"page": what, "sha256": row["sha256"], "policy": policy(manifest),
            "effort_policy": asked, "model": wrote, "at": core.now_iso(),
            "starts": starts, "blocks": blocks, "effort": effort}
    core.write_if_changed(path_for(pack, row), json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    return data


def classify_changed(pack: Path, manifest: core.Manifest, model: Model | None, only: list[str] | None = None,
                     progress=None, workers: int = 4, wait: set[str] | None = None) -> list[dict]:
    """Classify every page whose text or policy has changed since it was last classified, and drop
    classifications of pages that have left the pack. `only`: "lab" or "lab/slug" filters.
    `wait`: "lab/slug" names not to try this time (they failed recently).

    Labs run side by side; a lab's pages run one after another, so that a model id given on one
    page is offered to the next. Returns a report row per page: classified, failed or waiting."""
    index = core.read_index(pack)
    rows = [r for r in index.get("pages", []) if not r.get("stale") and r.get("sha256")]
    keep = {(r["lab"], r["slug"]) for r in index.get("pages", [])}
    for path in (pack / "classifications").glob("*/*.json"):
        if (path.parent.name, path.stem) not in keep:
            path.unlink()
    todo = [r for r in rows if (not only or r["lab"] in only or f"{r['lab']}/{r['slug']}" in only)
            and not current(pack, r, manifest)]
    if not model:
        seed_classifications(pack, todo)
        return [{"lab": r["lab"], "slug": r["slug"], "status": "unclassified"} for r in todo
                if not current(pack, r, manifest)]
    done = 0

    def one_lab(lab_rows: list[dict]) -> list[dict]:
        nonlocal done
        report = []
        for row in lab_rows:
            status = {"lab": row["lab"], "slug": row["slug"]}
            if wait and f"{row['lab']}/{row['slug']}" in wait:
                report.append(status | {"status": "unclassified", "error": "waiting to be tried again"})
                continue
            for _attempt in (1, 2):  # an answer that doesn't cover the page is asked for once more
                try:
                    classify_page(row, pack, manifest, model)
                    status["status"] = "classified"
                    break
                except ValueError as exc:
                    status |= {"status": "unclassified", "error": str(exc)}
                except Exception as exc:  # noqa: BLE001 - the page is tried again on the next run
                    status |= {"status": "unclassified", "error": str(exc)[:200]}
                    break
            if status["status"] != "classified":
                log.warning("classifying %s/%s: %s", row["lab"], row["slug"], status.get("error"))
            report.append(status)
            done += 1
            if progress:
                progress(done, len(todo), status)
        return report

    by_lab: dict[str, list[dict]] = {}
    for row in todo:
        by_lab.setdefault(row["lab"], []).append(row)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return [row for rows in pool.map(one_lab, by_lab.values()) for row in rows]


# --- discovery decisions --------------------------------------------------------------------------

def _decision_schema(choices: list[str]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["decisions"], "properties": {
        "decisions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["n", "decision", "why"],
            "properties": {"n": {"type": "integer"}, "decision": {"type": "string", "enum": choices},
                           "why": {"type": "string", "enum": WHY}}}}}}


def _outline(cand: discovery.Candidate, fetcher) -> str:
    """Headings and opening text of a page, for a decision its title couldn't settle."""
    resp = fetcher.page(cand.url)
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status}")
    text = core.html_to_md(resp.text) if "html" in resp.content_type else resp.text
    heads, fence = [], ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
        elif core.HEADING_LINE.match(line):
            heads.append(line.strip())
    return f"Headings:\n{chr(10).join(heads[:80])}\n\nOpening text:\n{text[:OUTLINE_CHARS]}"


def decider(manifest: core.Manifest, model: Model, fetcher):
    """The `decide` callback for core.refresh: asks the model about a lab's undecided candidates,
    with the lab's whole listing in view, and reads the pages whose titles don't settle it."""
    who = f"model {model.id} {hashlib.sha256(DECIDE_PROMPT.encode()).hexdigest()[:8]}"

    def decide(lab: core.Lab, cands: dict[str, discovery.Candidate], pending: list[str], ledger: dict) -> None:
        # A candidate the model was asked about and couldn't settle (its page didn't load, or the
        # answer left it out) is asked about again a day later, not on every pass.
        day_ago = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="seconds")
        pending = [k for k in pending if ledger["records"][k].get("asked", "") <= day_ago]
        if not pending:
            return
        for key in pending:
            ledger["records"][key]["asked"] = core.now_iso()
        keys = sorted(cands)
        number = {key: n for n, key in enumerate(keys, 1)}
        lines = [f"Lab: {lab.name}", "Its current models: " + ", ".join(
            m.name for m in manifest.models if m.lab == lab.id), "", "Pages:"]
        asked = set(pending)
        for key in keys:
            cand, rec = cands[key], ledger["records"][key]
            if key in asked:
                mark = "?" if rec["decision"] == "pending" else f"? earlier: {rec['decision']}"
            elif rec["decision"] == "include":
                mark = "included"
            else:
                mark = f"ignored ({rec['reason']})"
            line = f"{number[key]}. [{mark}] {cand.title or '(no title)'} | {key}"
            if key in asked and cand.description:
                line += f" | {cand.description[:300]}"
            if key in asked and cand.pages and not cand.indexes:
                line += f" | linked from {', '.join(p.rsplit(':', 1)[0] for p in cand.pages[:3])}"
            lines.append(line)
        answer, _ = model.ask(DECIDE_PROMPT, "\n".join(lines), _decision_schema(["include", "ignore", "read"]),
                              f"{lab.id} candidates")
        by_number = {n: key for key, n in number.items()}
        to_read = []
        for d in answer["decisions"]:
            key = by_number.get(d["n"])
            if key not in asked:
                continue
            if d["decision"] == "read":
                to_read.append(key)
            else:
                discovery.decide(ledger, key, d["decision"], d["why"], who)
        for at in range(0, len(to_read), READ_BATCH):
            batch, parts = to_read[at:at + READ_BATCH], []
            for key in batch:
                try:
                    parts.append(f'<page n="{number[key]}" title="{cands[key].title}" address="{key}">\n'
                                 f"{_outline(cands[key], fetcher)}\n</page>")
                except Exception as exc:  # noqa: BLE001 - it stays pending and is asked about again
                    log.warning("reading %s: %s", key, exc)
            if not parts:
                continue
            answer, _ = model.ask(READ_PROMPT, f"Lab: {lab.name}\n\n" + "\n\n".join(parts),
                                  _decision_schema(["include", "ignore"]), f"{lab.id} candidates read")
            for d in answer["decisions"]:
                if (key := by_number.get(d["n"])) in batch:
                    discovery.decide(ledger, key, d["decision"], d["why"], who)

    return decide
