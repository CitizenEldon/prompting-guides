"""The one step that calls a model. It decides which discovered pages belong in the pack, labels
each block of a page (what kind of prompt writing it helps with, which models and environments it
applies to), records what a page states about effort levels, and says which passages are fit for a
program that rewrites one dictated message.

Its answers are stored in the pack (`ledger.json`, `classifications/<lab>/<page>.json`) as ids,
numbers and hashes, never page text. Everything after it is rendered from local files.

A label belongs to a block's text and scope, not to its position: it is stored under a hash of
both, and the same hash anywhere in the lab gets the same label. Only blocks whose hash has no
label are put to a model.

Who decides a label (the models are named in the manifest's [classification] table):
- a page: the fast model labels it twice; where the two runs differ, the frontier model decides;
- a primary guide (`core.primary_guides`): the frontier model labels it twice, and a block is left
  out of the reading files only if both runs leave it out.

The key is read into this process's memory by the command in `settings.toml` beside the watcher
state, which also says where the rewriting program keeps its rules:

    [classification]
    key_command = ["op", "read", "op://<vault>/<item>/credential"]

    [rewrite]
    core = "/path/to/rewrite_core.md"         # rules for rewriting a text message
    image_core = "/path/to/rewrite_image.md"  # rules for rewriting an image prompt
    rules_version = 1                         # change it to judge every passage again

Editing the rules files leaves stored judgements in place: only new and changed passages are
judged, under the rules as they then stand.

Without a key the step is skipped: candidates stay pending and new text stays unlabelled."""

import hashlib
import json
import logging
import re
import subprocess
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import core, discovery, parse

log = logging.getLogger("prompting_guides")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000
USES = ["message", "system", "instructions", "tools", "delegation", "media", "effort", "task", "lookup"]
MODALITIES = ["text", "image", "video", "audio"]
DROPPED = (["lookup"], ["task"])  # the uses that keep a block out of the reading files
FIELDS = ("use", "models", "environments", "modality")
OUTLINE_CHARS = 2500  # how much of an ambiguous page the deciding model is shown, after its headings
READ_BATCH = 25
MAX_CONDITION = 80
BATCH_ABOVE = 40  # more pages than this are labelled through the Batches API, at half the price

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

For every block, decide five things.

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
the model and not about wording: its harness or tool loop, what its client displays, where a \
system message or other text goes in the request or the conversation, how several instructions \
combine, or caching.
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
apps is message (with system where it addresses system prompts): it tells every reader how the \
model behaves in that work and what to say. A snippet or template that a guide tells you to add to \
your own prompt or adapt to your case is guidance too, not task. Judge the advice, not the page: a \
block inside a use-case guide keeps message only when its advice doesn't depend on the use case.
- lookup: everything else. API parameters and request mechanics, code that shows how to call the \
API rather than how to word a prompt, advice on building or running an application that changes \
no prompt text (which model to choose, cost, caching, batching, token budgets and output caps, \
context management and compaction, retrieval, fine-tuning, evaluation, latency, deployment), \
pricing, limits, availability, setup and installation, how \
to operate a product (its commands, menus, buttons, settings and the keys of its configuration \
files), a notice, definition or description of a model or feature that gives no advice on wording \
a prompt, a prompt the lab publishes for the record (such as the system prompt of its own app), \
navigation, lists of links, and release history.

Use lookup on its own, never with another value, and task likewise. Give message beside system, \
instructions, tools or delegation only when the block would also change how a single typed request \
is worded: it is not a value to add to every piece of advice. Advice on how to produce, test or revise a system prompt, an instruction file, a skill or a tool description, including by asking a model to draft it, takes that kind's value alone. A block that holds advice on what to \
write in a prompt, or prompt text to copy, takes the use of that advice; when the rest of the block \
is something else, also set part (below). A block of reference material that touches on prompting \
only in passing, or only points to prompting advice elsewhere, is lookup. An example whose point is \
the prompt text inside it is guidance even when it sits in a code block. A heading, an introductory sentence or a link line takes the use of the passage \
it introduces. An overview of the page takes the use of the page's main subject, not every use it \
touches on.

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

REWRITE_PROMPT = """\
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
REWRITE_WHAT = {"text": ("a message to an AI model in a chat or agent session", "message"),
                "image": ("a prompt for an image model", "image prompt")}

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

DECIDE_PROMPT = """\
You are deciding which of an AI lab's documentation pages belong in an offline library of the \
lab's official guidance on writing prompts.

What the library is for. People and AI agents read it when they are about to write a prompt for \
one of the lab's current models or products: a typed request, a system prompt, an instruction file \
or skill, a tool description, a brief for a subagent, or a prompt for an image, video or audio \
model. They also use it to choose a reasoning effort level. Each included page is later split into \
passages and sorted, and reference passages are filtered out then, so a page that is partly about \
prompting is worth including. When you can't tell, include: a page that turns out to hold nothing \
for a prompt writer costs little, and a page left out is never read.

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


# --- the models -----------------------------------------------------------------------------------

def _settings() -> dict:
    try:
        return tomllib.loads((core.STATE.parent / "settings.toml").read_text())
    except FileNotFoundError:
        return {}


def settings() -> dict:
    """The local classification settings beside the watcher state; {} when there are none."""
    return _settings().get("classification", {})


def read_key() -> str:
    """The API key, read into memory by the configured command; '' when none is configured."""
    command = settings().get("key_command")
    if not command:
        return ""
    out = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"key command failed: {out.stderr.strip()[:200]}")
    return out.stdout.strip()


@dataclass
class Ask:
    """One question to a model, answered as JSON that fits `schema`."""
    id: str
    system: str
    user: str
    schema: dict
    what: str  # for the usage log
    frontier: bool = False


class Model:
    """The two pinned models: the fast one and the frontier one. One instance per run; it counts
    the tokens each uses."""

    def __init__(self, manifest: core.Manifest, key: str):
        import anthropic  # optional dependency: only the owner's watcher classifies

        cfg = manifest.classification
        self.fast, self.fast_effort = cfg["model"], cfg.get("effort", "high")
        self.frontier, self.frontier_effort = cfg.get("frontier") or self.fast, cfg.get("frontier_effort", "high")
        self.fallback = bool(cfg.get("refusal_fallback"))
        self.client = anthropic.Anthropic(api_key=key, max_retries=4, timeout=1800)
        self.usage: dict[str, dict[str, int]] = {}

    @property
    def id(self) -> str:
        return self.fast

    def _params(self, ask: Ask) -> dict:
        model, effort = (self.frontier, self.frontier_effort) if ask.frontier else (self.fast, self.fast_effort)
        return {"model": model, "max_tokens": MAX_TOKENS, "system": ask.system,
                "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": ask.schema}},
                "messages": [{"role": "user", "content": ask.user}]}

    def _read(self, msg, ask: Ask, batch: bool = False) -> tuple[dict, str]:
        used = {"input": msg.usage.input_tokens + (msg.usage.cache_read_input_tokens or 0)
                + (msg.usage.cache_creation_input_tokens or 0), "output": msg.usage.output_tokens}
        mine = self.usage.setdefault(msg.model, {"calls": 0, "input": 0, "output": 0})
        mine["calls"] += 1
        mine["input"] += used["input"]
        mine["output"] += used["output"]
        with (core.STATE.parent / "classification-usage.jsonl").open("a") as f:
            f.write(json.dumps({"at": core.now_iso(), "what": ask.what, "model": msg.model} | used
                               | ({"batch": True} if batch else {})) + "\n")
        if msg.stop_reason != "end_turn":
            raise RuntimeError(f"{ask.what}: the model stopped with {msg.stop_reason}")
        return json.loads("".join(b.text for b in msg.content if b.type == "text")), msg.model

    def ask(self, ask: Ask) -> tuple[dict, str]:
        """One structured answer: (data, the model that wrote it)."""
        # Where the model has one, a request its safety classifiers decline is answered by the
        # fallback model in the same call; the usage log names the model that wrote the answer.
        fallback = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if self.fallback or (
            ask.frontier and self.frontier != self.fast) else {}
        with self.client.beta.messages.stream(**self._params(ask), **fallback) as stream:
            return self._read(stream.get_final_message(), ask)

    def ask_many(self, asks: list[Ask], batch: bool = False) -> dict[str, object]:
        """Every answer by the question's id: (data, model), or the exception that ended it.
        `batch` sends them through the Batches API, which costs half and answers within a day; a
        batch that was sent by a run that died is picked up again."""
        out: dict[str, object] = {}
        if batch and asks:
            out = self._batch(asks)
        todo = [a for a in asks if not isinstance(out.get(a.id), tuple)]  # also what a batch failed on

        def one(ask: Ask):
            try:
                return self.ask(ask)
            except Exception as exc:  # noqa: BLE001 - the caller decides what a failed answer means
                return exc

        with ThreadPoolExecutor(max_workers=6) as pool:
            out |= dict(zip([a.id for a in todo], pool.map(one, todo), strict=True))
        return out

    def _batch(self, asks: list[Ask]) -> dict[str, object]:
        by_id = {f"q{i}": ask for i, ask in enumerate(asks)}
        params = {cid: self._params(ask) for cid, ask in by_id.items()}
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        note = core.STATE.parent / "classification-batch.json"
        try:
            sent = json.loads(note.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            sent = {}
        if sent.get("digest") != digest:
            made = self.client.messages.batches.create(
                requests=[{"custom_id": cid, "params": p} for cid, p in params.items()])
            sent = {"digest": digest, "batch": made.id}
            core.write_if_changed(note, json.dumps(sent) + "\n")
            log.info("batch %s: %s requests sent", made.id, len(params))
        while (state := self.client.messages.batches.retrieve(sent["batch"])).processing_status != "ended":
            log.info("batch %s: %s", sent["batch"], state.request_counts)
            time.sleep(60)
        out: dict[str, object] = {}
        for result in self.client.messages.batches.results(sent["batch"]):
            ask = by_id[result.custom_id]
            if result.result.type != "succeeded":
                out[ask.id] = RuntimeError(f"{ask.what}: batch result {result.result.type}")
                continue
            try:
                out[ask.id] = self._read(result.result.message, ask, batch=True)
            except Exception as exc:  # noqa: BLE001 - asked again outside the batch
                out[ask.id] = exc
        note.unlink(missing_ok=True)
        return out


def model_for(manifest: core.Manifest) -> Model | None:
    """The models, or None when this machine has no key or the manifest names no model."""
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


def rewrite_cores() -> dict[str, str]:
    """The rewriting program's rules by modality, from the files `settings.toml` names; {} when it
    names none, and then nothing is judged for rewriting."""
    cfg, out = _settings().get("rewrite", {}), {}
    for modality, key in (("text", "core"), ("image", "image_core")):
        if cfg.get(key):
            out[modality] = Path(cfg[key]).read_text().strip()
    return out


def rewrite_policy() -> str:
    """The version of the rewriting judgements: the question, and `rules_version` in `settings.toml`,
    which the owner changes after a rule change that alters what a rewrite may do. An edit to the
    rules files alone leaves stored judgements standing."""
    version = _settings().get("rewrite", {}).get("rules_version", 1)
    return hashlib.sha256(json.dumps([REWRITE_PROMPT, version, parse.UNITS]).encode()).hexdigest()[:12]


# --- stored answers -------------------------------------------------------------------------------

def path_for(pack: Path, row: dict) -> Path:
    return pack / "classifications" / row["lab"] / f"{row['slug']}.json"


def stored(pack: Path, row: dict) -> dict:
    """A page's stored answers; {} when it has none in today's form."""
    try:
        data = json.loads(path_for(pack, row).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if "labels" in data else {}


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
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if "labels" not in data or (only_policy and data.get("policy") != only_policy):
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

    page = [urlsplit(row["url"]).netloc.lower(), sorted(row.get("models", [])), sorted(row.get("surfaces", [])),
            sorted((k, v if isinstance(v, str) else list(v)) for k, v in parsed.meta.items()),
            parsed.title if named(parsed.title) else ""]
    out = []
    for b in parsed.blocks:
        scope = [*page, list(b.client), b.label, [h for h in b.path if named(h)]]
        text = "\n".join(line.rstrip() for line in b.text(parsed.lines).split("\n"))
        out.append(hashlib.sha256(json.dumps([text, scope], ensure_ascii=False).encode()).hexdigest()[:16])
    return out


def override_for(manifest: core.Manifest, name: str, block_hash: str) -> dict:
    """The owner's ruling for a block, from `[classification.override]` in the manifest: an entry
    "lab/slug@<the first characters of the block's hash>" (`blocks` lists them). It can set use,
    models, environments and modality; an empty list clears a scope."""
    for key, value in manifest.classification.get("override", {}).items():
        page, _, prefix = key.partition("@")
        if page == name and len(prefix) >= 6 and block_hash.startswith(prefix):
            return {k: v for k, v in value.items() if k in FIELDS}
    return {}


def kept(label: dict | None) -> bool:
    return bool(label) and label["use"] not in DROPPED


# --- answers that came with the install -----------------------------------------------------------
# An app that embeds this package can ship the ledger and classifications of its builder's pack in
# `<data>/seed/`. A machine without a key uses them in place of the model: a decision for a record
# that has none, and a label for a block whose hash the seed holds.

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


# --- requests -------------------------------------------------------------------------------------

def page_schema(manifest: core.Manifest) -> dict:
    environments = sorted(manifest.environments)
    strings = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object", "additionalProperties": False, "required": ["blocks"],
        "properties": {
            "blocks": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["n", "use", "models", "environments", "modality", "part"],
                "properties": {
                    "n": {"type": "integer"},
                    "use": {"type": "array", "items": {"type": "string", "enum": USES}},
                    "models": strings,
                    "environments": {"type": "array", "items": {"type": "string", "enum": environments}},
                    "modality": {"type": "string", "enum": MODALITIES},
                    "part": {"type": "boolean"},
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


UNIT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["blocks"], "properties": {
    "blocks": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["n", "keep"],
        "properties": {"n": {"type": "integer"}, "keep": {"type": "array", "items": {"type": "integer"}}}}}}}

REWRITE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["units"], "properties": {
    "units": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["n", "u", "edit"],
        "properties": {"n": {"type": "integer"}, "u": {"type": "integer"}, "edit": {"type": "string"}}}}}}


def known_models(pack: Path, lab: str) -> set[str]:
    """Model ids the lab's stored answers already use, so that later pages reuse them."""
    ids = set()
    for path in (pack / "classifications" / lab).glob("*.json"):
        data = json.loads(path.read_text())
        ids |= {m for label in data.get("labels", {}).values() for m in label["models"]}
        ids |= {f["model"] for f in data.get("effort", []) if f["model"]}
    return ids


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


def _attrs(b: parse.Block) -> str:
    attrs = f'n="{b.n}"'
    if b.path:
        attrs += f' section="{" > ".join(b.path)}"'
    if b.label:
        attrs += f' label="{b.label}"'
    if b.client:
        attrs += f' client="{",".join(b.client)}"'
    return attrs


def page_request(row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str],
                 asked: set[int] | None = None) -> str:
    """The page for the model. `asked`: the blocks to answer for; the rest is shown as context."""
    out = page_header(row, parsed, manifest, also) + ["\nBlocks:"]
    for b in parsed.blocks:
        if asked is None or b.n in asked:
            out.append(f"<block {_attrs(b)}>\n{b.text(parsed.lines)}\n</block>")
        else:
            out.append(f"<context>\n{b.text(parsed.lines)}\n</context>")
    return "\n".join(out)


def _shown(answer: dict) -> str:
    return (f"use {', '.join(answer['use'])}; models {', '.join(answer['models']) or 'none'}; environments "
            f"{', '.join(answer['environments']) or 'none'}; modality {answer['modality']}; part "
            f"{'true' if answer.get('part') else 'false'}")


def arbiter_request(row: dict, parsed: parse.Parsed, manifest: core.Manifest, also: set[str],
                    disputed: dict[int, tuple[dict, dict]]) -> str:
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
            out.append(f"<block {_attrs(b)}>\n{b.text(parsed.lines)}\n</block>\nAnswer A: {_shown(a)}\nAnswer B: {_shown(c)}")
    return "\n".join(out)


def unit_request(row: dict, parsed: parse.Parsed, flagged: dict[int, dict]) -> str:
    out = [f"Page: {row['title']}", f"Address: {row['url']}", ""]
    for b in parsed.blocks:
        if b.n in flagged:
            units = b.units(parsed.lines)
            out.append(f'<block {_attrs(b)} use="{", ".join(flagged[b.n]["use"])}">')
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
        out[n] = {"use": uses, "models": sorted(set(r["models"])), "environments": sorted(set(r["environments"])),
                  "modality": r["modality"], "part": bool(r.get("part")) and uses not in DROPPED}
    if missing := sorted(asked - set(out)):
        raise ValueError(f"blocks {missing[:10]} were not classified")
    return out


def _key(model_id: str) -> str:
    return re.sub(r"[^a-z0-9]", "", model_id.lower())


def same(a: dict, b: dict) -> bool:
    return (a["use"] == b["use"] and a["modality"] == b["modality"] and a["environments"] == b["environments"]
            and sorted(map(_key, a["models"])) == sorted(map(_key, b["models"])))


# A page can state a default or a starting level in passing ("Start with `medium` for a new
# integration"), without a passage about choosing one. So the effort question is put to every page
# that names an effort or thinking setting beside a default or a starting point.
EFFORT_MENTION = re.compile(
    r"(?:\beffort\b|thinking[ _]level)[^\n]{0,160}\b(?:default|start)|\b(?:default|start)[^\n]{0,160}(?:\beffort\b|thinking[ _]level)",
    re.I)


def wants_effort(j: "Job") -> bool:
    """Also a page that stated a level before: it is asked again when its text changes."""
    return (any("effort" in label["use"] for label in j.labels.values()) or bool(EFFORT_MENTION.search(j.text))
            or bool(j.old.get("effort")))


def effort_facts(parsed: parse.Parsed, hashes: list[str], facts: list[dict]) -> list[dict]:
    """The model's effort facts, each tied to the hash of the block that states it."""
    by_n = {b.n: h for b, h in zip(parsed.blocks, hashes, strict=True)}
    # A long condition is a summary of the lab's advice, which the views never show: drop it.
    return [{"model": f["model"], "environment": f["environment"], "levels": f["levels"],
             "default": f["default"], "recommended": f["recommended"],
             "condition": f["condition"] if len(f["condition"]) <= MAX_CONDITION else "",
             "block": by_n[f["block"]]}
            for f in facts if f["block"] in by_n and (f["levels"] or f["default"] or f["recommended"])]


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


def _checked(model: Model, asks: list[Ask], check, batch: bool) -> dict[str, object]:
    """Each question's checked answer, or the exception that ended it. An answer that fails
    `check` with a ValueError (it doesn't cover what was asked) is asked for once more."""
    out: dict[str, object] = {}
    again: list[Ask] = []
    got = model.ask_many(asks, batch)
    for round_, todo in ((1, asks), (2, again)):
        if round_ == 2:
            got = model.ask_many(again) if again else {}
        for ask in todo:
            try:
                if isinstance(got[ask.id], Exception):
                    raise got[ask.id]
                out[ask.id] = check(ask, got[ask.id][0])
            except ValueError as exc:
                out[ask.id] = exc
                if round_ == 1:
                    again.append(ask)
            except Exception as exc:  # noqa: BLE001 - the page is tried again on a later run
                out[ask.id] = exc
    return out


def jobs_for(pack: Path, manifest: core.Manifest, rows: list[dict], seed: bool = False) -> list[Job]:
    """Every page with the labels it already has: its own, and those stored anywhere in the lab
    (or shipped with the install) for a block with the same hash. A hash that no page has a label
    for is asked about on one page only: a primary guide if one holds it, else the first listed."""
    pol, primary = policy(manifest), core.primary_guides(manifest)
    order = {(p.lab, p.slug): i for i, p in enumerate(manifest.pages)}
    jobs: list[Job] = []
    for lab in {r["lab"] for r in rows}:
        known = lab_labels(pack / "classifications" / lab, manifest, pol)
        if seed:
            # No model to ask: any label the pack or the install holds for the same text stands,
            # and the install's wins, because a newer install brings newer answers.
            known = (lab_labels(pack / "classifications" / lab, manifest) | known
                     | lab_labels(SEED / "classifications" / lab, manifest))
        claimed: set[str] = set()
        mine = [r for r in rows if r["lab"] == lab]
        mine.sort(key=lambda r: ((r["lab"], r["slug"]) not in primary, order.get((r["lab"], r["slug"]), len(order)), r["slug"]))
        for row in mine:
            text = (pack / row["file"]).read_text()
            parsed = parse.parse(text, parse.model_names(manifest, lab))
            hashes = block_hashes(row, parsed, manifest)
            old = stored(pack, row)
            if old.get("policy") != pol and not seed:
                old = {}
            job = Job(row, parsed, hashes, text, (row["lab"], row["slug"]) in primary, old,
                      {h: known[h] for h in hashes if h in known})
            for b, h in zip(parsed.blocks, hashes, strict=True):
                if h not in job.labels and h not in claimed:
                    claimed.add(h)
                    job.asked.add(b.n)
            jobs.append(job)
    return jobs


def _decide(job: Job, a: dict[int, dict], b: dict[int, dict], model: Model) -> tuple[dict[int, dict], dict[int, tuple]]:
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


def label_pages(jobs: list[Job], pack: Path, manifest: core.Manifest, model: Model, batch: bool) -> None:
    """Put every asked block to the models and fill in `job.labels`; a page that fails gets
    `job.error` and keeps what it had."""
    schema = page_schema(manifest)
    also = {lab: known_models(pack, lab) for lab in {j.row["lab"] for j in jobs}}
    asking = [j for j in jobs if j.asked]

    def check(ask: Ask, data: dict):
        return block_answers(by_name[ask.id.rsplit(" ", 1)[0]].asked, data)

    by_name = {j.name: j for j in asking}
    first = _checked(model, [
        Ask(f"{j.name} {run}", PAGE_PROMPT, page_request(j.row, j.parsed, manifest, also[j.row["lab"]], j.asked),
            schema, f"{j.name} labels {run}", frontier=j.primary)
        for j in asking for run in ("a", "b")], check, batch)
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

    rulings = _checked(model, [
        Ask(j.name, arbiter, arbiter_request(j.row, j.parsed, manifest, also[j.row["lab"]], disputes[j.name]),
            schema, f"{j.name} arbiter", frontier=True)
        for j in asking if disputes.get(j.name)], check_ruling, batch)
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
    flagged = {j.name: {n: label for n, label in settled[j.name].items() if kept(label) and label["part"]
                        and len(j.parsed.blocks[n - 1].units(j.parsed.lines)) > 2}
               for j in asking if not j.error and not j.primary}

    def check_units(ask: Ask, data: dict):
        got = {r["n"]: r["keep"] for r in data["blocks"]}
        if missing := sorted(set(flagged[ask.id]) - set(got)):
            raise ValueError(f"blocks {missing[:10]} got no unit answer")
        return got

    trims = _checked(model, [Ask(j.name, UNIT_PROMPT, unit_request(j.row, j.parsed, flagged[j.name]), UNIT_SCHEMA,
                                 f"{j.name} units", frontier=True)
                             for j in asking if flagged.get(j.name)], check_units, batch)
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


def effort_pages(jobs: list[Job], pack: Path, manifest: core.Manifest, model: Model, batch: bool) -> dict[str, list]:
    """What each page that names an effort setting states about it: asked of the fast model twice,
    whenever the page's text or the question has changed. Where the two readings differ about a
    model the catalogue lists, the frontier model rules. Returns the facts by page name."""
    schema, pol = effort_schema(manifest), effort_policy(manifest)
    listed = {m.id for m in manifest.models} | {""}
    alias = {(m.lab, _key(name)): m.id for m in manifest.models for name in (m.id, *m.aliases)}
    also = {lab: known_models(pack, lab) for lab in {j.row["lab"] for j in jobs}}
    asking = [j for j in jobs if not j.error and not j.missing and wants_effort(j)
              and (j.old.get("effort_policy") != pol or j.old.get("effort_sha") != j.row["sha256"])]
    by_name = {j.name: j for j in asking}

    def request(j: Job) -> str:
        return page_request(j.row, j.parsed, manifest, also[j.row["lab"]])

    def check(ask: Ask, data: dict):
        j = by_name[ask.id.rsplit(" ", 1)[0]]
        return effort_facts(j.parsed, j.hashes, data["facts"])

    first = _checked(model, [Ask(f"{j.name} {run}", EFFORT_PROMPT, request(j), schema, f"{j.name} effort {run}")
                             for j in asking for run in ("a", "b")], check, batch)
    out: dict[str, list] = {}
    rule: list[Ask] = []
    for j in asking:
        a, b = first[f"{j.name} a"], first[f"{j.name} b"]
        if isinstance(a, Exception) or isinstance(b, Exception):
            j.error = str(a if isinstance(a, Exception) else b)[:200]
            continue

        def norm(facts):
            return sorted(json.dumps(f, sort_keys=True).lower() for f in facts)

        current = any(alias.get((j.row["lab"], _key(f["model"])), f["model"]) in listed for f in a + b)
        if norm(a) == norm(b) or not current:
            out[j.name] = a
            continue
        n_of = {h: blk.n for blk, h in zip(j.parsed.blocks, j.hashes, strict=True)}

        def shown(facts):
            return json.dumps([{k: v for k, v in f.items() if k != "block"} | {"block": n_of[f["block"]]} for f in facts],
                              ensure_ascii=False)

        rule.append(Ask(f"{j.name} r", EFFORT_PROMPT + EFFORT_RULING_NOTE,
                        f"{request(j)}\n\nReading A: {shown(a)}\nReading B: {shown(b)}", schema,
                        f"{j.name} effort ruling", frontier=True))
    for name, ruling in _checked(model, rule, check, batch).items():
        j = by_name[name.rsplit(" ", 1)[0]]
        if isinstance(ruling, Exception):
            j.error = str(ruling)[:200]
        else:
            out[j.name] = ruling
    return out


def classify_changed(pack: Path, manifest: core.Manifest, model: Model | None, only: list[str] | None = None,
                     progress=None, batch: bool | None = None, wait: set[str] | None = None,
                     rewrite: bool = True) -> list[dict]:
    """Label every block that has no label under today's instructions, record effort facts for the
    pages whose text has changed, judge new guidance for rewriting, and drop the answers of pages
    that have left the pack. `only`: "lab" or "lab/slug" filters. `wait`: "lab/slug" names not to
    try this time (they failed recently). `batch`: use the Batches API (default: when many pages
    need labels).

    Without a model, labels that came with the install are used where the hashes match, also in
    place of the labels an earlier install brought.
    Returns a report row per page that needed something: classified or unclassified."""
    index = core.read_index(pack)
    rows = [r for r in index.get("pages", []) if not r.get("stale") and r.get("sha256")]
    keep = {(r["lab"], r["slug"]) for r in index.get("pages", [])}
    for path in (pack / "classifications").glob("*/*.json"):
        if (path.parent.name, path.stem) not in keep:
            path.unlink()
    pol, effort_pol = policy(manifest), effort_policy(manifest)
    jobs = jobs_for(pack, manifest, rows, seed=not model)

    def due(j: Job) -> bool:
        if j.missing or set(j.old.get("labels", {})) != set(j.hashes):
            return True
        return wants_effort(j) and (
            j.old.get("effort_policy") != effort_pol or j.old.get("effort_sha") != j.row["sha256"])

    chosen = [j for j in jobs if (not only or j.row["lab"] in only or j.name in only)]
    todo = [j for j in chosen if due(j)]
    report: list[dict] = []
    if not model:
        for j in chosen:
            src = stored(SEED, j.row) or j.old
            facts = [f for f in src.get("effort", []) if f["block"] in j.hashes]
            if j.labels != j.old.get("labels") or facts != j.old.get("effort"):
                save(pack, j.row, {"page": j.name, "policy": src.get("policy", ""), "at": core.now_iso(),
                                   "labels": j.labels, "effort_policy": src.get("effort_policy", ""),
                                   "effort_sha": src.get("effort_sha", ""), "effort": facts})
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
                effort = {"effort_policy": j.old.get("effort_policy", ""), "effort_sha": j.old.get("effort_sha", ""),
                          "effort": [f for f in j.old.get("effort", []) if f["block"] in j.hashes]}
            save(pack, j.row, {"page": j.name, "policy": pol, "at": core.now_iso(), "labels": j.labels} | effort)
        report.append(status)
        if progress:
            progress(n, len(todo), status)
    if rewrite:
        rewrite_changed(pack, manifest, model, only, batch)
    return report


# --- fitness for rewriting ------------------------------------------------------------------------

@dataclass
class RewriteJob:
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


def rewrite_jobs(pack: Path, manifest: core.Manifest, only: list[str] | None = None) -> list[RewriteJob]:
    """What still has to be judged: the units of blocks that word a request (use message, text) or
    an image prompt, and that hold no judgement of today's version. Text that several pages of a
    lab share is judged on the first of them."""
    cores, pol = rewrite_cores(), rewrite_policy()
    jobs = []
    known: dict[str, dict[str, dict]] = {}
    seen: set[tuple[str, str]] = set()
    for row in core.read_index(pack).get("pages", []) if cores else []:
        lab, name = row["lab"], f"{row['lab']}/{row['slug']}"
        if (only and lab not in only and name not in only) or not (pack / row["file"]).exists():
            continue
        if lab not in known:
            known[lab] = lab_labels(pack / "classifications" / lab, manifest)
        parsed = parse.parse((pack / row["file"]).read_text(), parse.model_names(manifest, lab))
        hashes = block_hashes(row, parsed, manifest)
        for modality, core_text in cores.items():
            units: dict[tuple[int, int], str] = {}
            labels: dict[str, dict] = {}
            out = [f"Lab: {next(x.name for x in manifest.labs if x.id == lab)}", f"Page: {row['title']}", ""]
            for b, h in zip(parsed.blocks, hashes, strict=True):
                label = known[lab].get(h)
                if not label or (lab, h) in seen:
                    continue
                if rewrite_modality(label | override_for(manifest, name, h)) != modality or label.get("rw", {}).get("p") == pol:
                    continue
                texts = b.units(parsed.lines)
                shown = [u for u in (label.get("units") or range(1, len(texts))) if 0 < u < len(texts)]
                if not shown:
                    continue
                seen.add((lab, h))
                labels[h] = label
                out.append(f"<block {_attrs(b)}>")
                if texts[0]:
                    out.append(texts[0])
                for u in shown:
                    units[(b.n, u)] = h
                    out.append(f'<unit u="{u}">\n{texts[u]}\n</unit>')
                out.append("</block>")
            if units:
                what, noun = REWRITE_WHAT[modality]
                jobs.append(RewriteJob(name, modality, row, REWRITE_PROMPT.format(what=what, noun=noun, core=core_text),
                                       "\n".join(out), units, labels, pol))
    return jobs


def rewrite_modality(label: dict) -> str:
    """"text" for a kept block that words a request, "image" for one about image prompts, else ''."""
    if not kept(label):
        return ""
    if label["modality"] == "text" and "media" not in label["use"]:
        return "text" if "message" in label["use"] else ""
    return "image" if label["modality"] == "image" else ""


def rewrite_answers(job: RewriteJob, data: dict) -> dict[tuple[int, int], str]:
    """A judge's answer by (block, unit): the edit it names, '' for none. Raises when a unit is
    missing."""
    out = {}
    for r in data["units"]:
        edit = r["edit"].strip()
        out[(r["n"], r["u"])] = "" if edit.lower().strip(" .\"'`") == "none" else edit
    if missing := sorted(set(job.units) - set(out)):
        raise ValueError(f"units {missing[:10]} were not judged")
    return {k: out[k] for k in job.units}


def rewrite_store(pack: Path, jobs: list[RewriteJob], answers: list[dict[str, dict]], by: str) -> None:
    """Store the judgements of several judges (`answers`: one dict per judge, job id ->
    `rewrite_answers`). A unit is kept when any judge names an edit for it. The edits
    themselves are a judge's words, so they go to a log beside the watcher state, not into the pack."""
    with (core.STATE.parent / "rewrite-edits.jsonl").open("a") as log_file:
        for job in jobs:
            if any(job.id not in judge for judge in answers):
                continue
            keep: dict[str, set[int]] = {h: set() for h in job.units.values()}
            for (n, u), h in job.units.items():
                edits = [judge[job.id][(n, u)] for judge in answers]
                if any(edits):
                    keep[h].add(u)
                log_file.write(json.dumps({"at": core.now_iso(), "page": job.name, "modality": job.modality, "hash": h,
                                           "block": n, "unit": u, "by": by, "edits": edits}, ensure_ascii=False) + "\n")
            data = stored(pack, job.row)
            if not data:
                continue
            for h, units in keep.items():
                data["labels"][h] = job.labels[h] | {"rw": {"p": job.policy, "keep": sorted(units), "by": by}}
            save(pack, job.row, data)


def rewrite_changed(pack: Path, manifest: core.Manifest, model: Model, only: list[str] | None = None,
                    batch: bool = False) -> int:
    """Judge every unit that has no judgement under today's rules: the frontier model answers
    twice, and a unit is kept when either answer names an edit. Returns the number of pages judged."""
    jobs = rewrite_jobs(pack, manifest, only)
    by_id = {f"{j.id} {run}": j for j in jobs for run in ("a", "b")}
    got = _checked(model, [Ask(key, j.system, j.user, REWRITE_SCHEMA, f"{j.id} rewrite {key[-1]}", frontier=True)
                           for key, j in by_id.items()], lambda ask, data: rewrite_answers(by_id[ask.id], data), batch)
    runs: list[dict[str, dict]] = [{}, {}]
    for j in jobs:
        a, b = got[f"{j.id} a"], got[f"{j.id} b"]
        if isinstance(a, Exception) or isinstance(b, Exception):
            log.warning("judging %s for rewriting: %s", j.id, a if isinstance(a, Exception) else b)
            continue
        runs[0][j.id], runs[1][j.id] = a, b
    rewrite_store(pack, jobs, runs, f"{model.frontier} x2")
    return len(runs[0])


# --- discovery decisions --------------------------------------------------------------------------

def _decision_schema(choices: list[str]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["decisions"], "properties": {
        "decisions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["n", "decision", "why"],
            "properties": {"n": {"type": "integer"}, "decision": {"type": "string", "enum": choices},
                           "why": {"type": "string", "enum": WHY}}}}}}


def _outline(cand: discovery.Candidate, fetcher) -> str:
    """Headings and opening text of a page, for a decision its title couldn't settle."""
    resp = core.get_page(fetcher, cand.url)
    if resp.status in (404, 410):
        raise core.Gone(f"HTTP {resp.status}")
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
        answer, _ = model.ask(Ask("", DECIDE_PROMPT, "\n".join(lines), _decision_schema(["include", "ignore", "read"]),
                                  f"{lab.id} candidates"))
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
                except core.Gone:  # nothing is published there: it isn't asked about again
                    discovery.mark_gone(ledger, key)
                except Exception as exc:  # noqa: BLE001 - it stays pending and is asked about again
                    log.warning("reading %s: %s", key, exc)
            if not parts:
                continue
            answer, _ = model.ask(Ask("", READ_PROMPT, f"Lab: {lab.name}\n\n" + "\n\n".join(parts),
                                      _decision_schema(["include", "ignore"]), f"{lab.id} candidates read"))
            for d in answer["decisions"]:
                if (key := by_number.get(d["n"])) in batch:
                    discovery.decide(ledger, key, d["decision"], d["why"], who)

    return decide
