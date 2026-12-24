"""The Anthropic models that classification asks, and the two routes that reach them: the API, with
a key, or the Claude Code command line, on the claude.ai subscription it is signed in to. `route` in
the `[classification]` table of `settings.toml` (`core.local_settings`) chooses.

The key is read into this process's memory by the command `settings.toml` names and is stored
nowhere. Without a key or a sign-in nothing is asked: candidates stay pending and new text stays
unlabelled."""

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import core

log = logging.getLogger("prompting_guides")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 64000
BATCH_ABOVE = 40  # more pages than this go through the Batches API, at half the price


def _settings() -> dict:
    return core.local_settings().get("classification", {})


def _route() -> str:
    return _settings().get("route", "api")


def _key_command() -> list[str]:
    return _settings().get("key_command") or []


def read_key(command: list[str] | None = None) -> str:
    """The API key, read into memory by the configured command; '' when none is configured."""
    command = command or _key_command()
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


class Client:
    """The two pinned models: the fast one and the frontier one. One instance per run; it counts
    the tokens each uses."""

    workers = 6  # requests at a time

    def __init__(self, manifest: core.Manifest, key: str):
        import anthropic  # optional dependency: only the owner's watcher classifies

        self._configure(manifest)
        self.api = anthropic.Anthropic(api_key=key, max_retries=4, timeout=1800)

    def _configure(self, manifest: core.Manifest) -> None:
        cfg = manifest.classification
        self.fast, self.fast_effort = cfg["model"], cfg.get("effort", "high")
        self.frontier, self.frontier_effort = cfg.get("frontier") or self.fast, cfg.get("frontier_effort", "high")
        self.fallback = bool(cfg.get("refusal_fallback"))
        self.usage: dict[str, dict[str, int]] = {}
        self._lock = threading.Lock()  # answers arrive on several threads

    def _params(self, ask: Ask) -> dict:
        model, effort = (self.frontier, self.frontier_effort) if ask.frontier else (self.fast, self.fast_effort)
        return {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "system": ask.system,
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": ask.schema}},
            "messages": [{"role": "user", "content": ask.user}],
        }

    def _read(self, msg, ask: Ask, batch: bool = False) -> tuple[dict, str]:
        used = {
            "input": msg.usage.input_tokens
            + (msg.usage.cache_read_input_tokens or 0)
            + (msg.usage.cache_creation_input_tokens or 0),
            "output": msg.usage.output_tokens,
        }
        self._count(ask, msg.model, used | ({"batch": True} if batch else {}))
        if msg.stop_reason != "end_turn":
            raise RuntimeError(f"{ask.what}: the model stopped with {msg.stop_reason}")
        return json.loads("".join(b.text for b in msg.content if b.type == "text")), msg.model

    def _count(self, ask: Ask, model: str, used: dict) -> None:
        entry = {"at": core.now_iso(), "what": ask.what, "model": model} | used
        with self._lock:
            mine = self.usage.setdefault(model, {"calls": 0, "input": 0, "output": 0})
            mine["calls"] += 1
            mine["input"] += used["input"]
            mine["output"] += used["output"]
            with (core.STATE.parent / "classification-usage.jsonl").open("a") as f:
                f.write(json.dumps(entry) + "\n")

    def ask(self, ask: Ask) -> tuple[dict, str]:
        """One structured answer: (data, the model that wrote it)."""
        # Where the model has one, a request its safety classifiers decline is answered by the
        # fallback model in the same call; the usage log names the model that wrote the answer.
        fallback = (
            {"betas": [FALLBACK_BETA], "fallbacks": "default"}
            if self.fallback or (ask.frontier and self.frontier != self.fast)
            else {}
        )
        with self.api.beta.messages.stream(**self._params(ask), **fallback) as stream:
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

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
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
            made = self.api.messages.batches.create(
                requests=[{"custom_id": cid, "params": p} for cid, p in params.items()]
            )
            sent = {"digest": digest, "batch": made.id}
            core.write_if_changed(note, json.dumps(sent) + "\n")
            log.info("batch %s: %s requests sent", made.id, len(params))
        while (state := self.api.messages.batches.retrieve(sent["batch"])).processing_status != "ended":
            log.info("batch %s: %s", sent["batch"], state.request_counts)
            time.sleep(60)
        out: dict[str, object] = {}
        for result in self.api.messages.batches.results(sent["batch"]):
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


class ClaudeCode(Client):
    """The same models and questions through `claude -p`, on the subscription Claude Code is signed
    in to. It has no batches."""

    def __init__(self, manifest: core.Manifest, workers: int = 2):
        self._configure(manifest)
        self.workers = workers
        # A key in the environment would send the requests to the paid API. The page text goes to the
        # model as it is: without the last two settings, Claude Code attaches a local file that a page
        # names as `@path`, and a page that says "ultrathink" raises the effort.
        self.env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")} | {
            "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
            "CLAUDE_CODE_DISABLE_ULTRATHINK": "1",
        }
        out = subprocess.run(
            ["claude", "auth", "status"], env=self.env, capture_output=True, text=True, timeout=60, check=False
        )
        if json.loads(out.stdout).get("authMethod") != "claude.ai":
            raise RuntimeError("Claude Code isn't signed in to a claude.ai subscription")

    def ask(self, ask: Ask) -> tuple[dict, str]:
        params = self._params(ask)
        command = ["claude", "-p", "--model", params["model"], "--effort", params["output_config"]["effort"]]
        command += ["--system-prompt", ask.system, "--json-schema", json.dumps(ask.schema), "--output-format", "json"]
        command += ["--tools", "", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"]
        with tempfile.TemporaryDirectory() as empty:  # no project files to load
            out = subprocess.run(
                command,
                input=ask.user,
                cwd=empty,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
        try:
            got = json.loads(out.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(f"{ask.what}: {(out.stderr or out.stdout).strip()[:200]}") from None
        model = params["model"]
        for name, u in got.get("modelUsage", {}).items():
            model = u.get("canonicalModel", name)
            read = u["inputTokens"] + u["cacheReadInputTokens"] + u["cacheCreationInputTokens"]
            self._count(ask, model, {"input": read, "output": u["outputTokens"], "route": "claude-code"})
        if got.get("is_error") or "structured_output" not in got:
            raise RuntimeError(f"{ask.what}: {got.get('result') or got.get('subtype')}"[:300])
        return got["structured_output"], model

    def ask_many(self, asks: list[Ask], batch: bool = False) -> dict[str, object]:
        return super().ask_many(asks)


def connect(manifest: core.Manifest) -> Client | None:
    """The models, or None when the manifest names none or this machine has no key or sign-in."""
    if not manifest.classification.get("model"):
        return None
    try:
        if _route() == "claude-code":
            return ClaudeCode(manifest, _settings().get("workers", 2))
        key = read_key()
        return Client(manifest, key) if key else None
    except Exception as exc:  # noqa: BLE001 - a failing key command or sign-in, or a missing SDK: classification waits
        log.warning("classification: %s", exc)
        return None


def configured(manifest: core.Manifest) -> bool:
    """Whether this machine is set up to classify, even if the key or the sign-in fails right now."""
    return bool(manifest.classification.get("model") and (_route() == "claude-code" or _key_command()))


def checked(model: Client, asks: list[Ask], check: Callable[[Ask, dict], object], batch: bool) -> dict[str, object]:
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
