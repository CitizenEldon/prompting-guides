"""Optional, bounded two-pass review of new model guides. Ordinary discovery remains free."""

import json
import logging
from pathlib import Path

from . import classify, client, core, rewrite

log = logging.getLogger("prompting_guides")

# Standard Messages API prices in tenths of a microdollar per token. Use the higher
# long-input rate for Haiku reservations. Unknown reviewer prices disable paid calls.
RATES = {"claude-opus-5-6": (40, 200), "claude-haiku-5-5": (5, 25)}
UNITS = 10_000_000


class Reviewer(client.Client):
    """Reserve each call before sending it. A lost response leaves the reservation spent."""

    def __init__(self, manifest, key, record, save, limit):
        super().__init__(manifest, key)
        self.api = self.api.with_options(max_retries=0)
        self.record, self.save, self.limit = record, save, limit

    def ask(self, ask):
        params = self._params(ask)
        name = params["model"]
        if name not in RATES:
            raise ValueError(f"no review price for {name}")
        inp, out = RATES[name]
        # Plain text and JSON only. Reserve one token per UTF-8 byte, plus room for
        # message wrappers and the structured-output grammar. No retries or fallbacks.
        size = len(json.dumps(params, ensure_ascii=False).encode()) + 2048
        with self._lock:
            available = self.limit - self.record["spent"]
            tokens = min(16_384, (available - size * inp) // out)
            if tokens < 1024:
                raise RuntimeError("new model review budget exhausted")
            params["max_tokens"] = tokens
            reserve = size * inp + tokens * out
            self.record["spent"] += reserve
            self.save()
        with self.api.messages.stream(**params) as stream:
            msg = stream.get_final_message()
        usage = msg.usage
        inputs = usage.input_tokens + (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0)
        if name == "claude-haiku-5-5" and inputs <= 100_000:
            inp, out = 1, 5
        with self._lock:
            self.record["spent"] += inputs * inp + usage.output_tokens * out - reserve
            self.save()
        return self._read(msg, ask)


def review(pack: Path, manifest: core.Manifest, previous: list[dict]) -> dict:
    """Only new catalogue entries, one lifetime allowance per model, including later attempts."""
    import fcntl

    settings = core.local_settings().get("release_review", {})
    limit = int(settings.get("usd_per_model", 0) * UNITS)
    if limit <= 0 or not settings.get("key_command"):
        raise ValueError("set release_review.usd_per_model and key_command in settings.toml")
    root = core.STATE.parent
    path = root / "release-reviews.json"
    with (root / "release-reviews.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            records = json.loads(path.read_text())
        else:
            baseline = [m["id"] for m in previous] or [m.id for m in manifest.models]
            records = {mid: {"status": "existing"} for mid in baseline}

        def save():
            core.write_if_changed(path, json.dumps(records, indent=2, sort_keys=True) + "\n")

        key, report = "", {}
        pages = core.read_index(pack)["pages"]
        for m in manifest.models:
            if m.modality != "text" or records.get(m.id, {}).get("status") == "existing":
                continue
            hashes = {
                f"{r['lab']}/{r['slug']}": r["sha256"]
                for r in pages
                if r["lab"] == m.lab
                and r["kind"] == "model"
                and len(r.get("models", [])) == 1
                and core.model_key(r["models"][0]) == core.model_key(m.id)
                and not r.get("stale")
                and "migration-guide" not in r["slug"]
            }
            if not hashes:
                continue
            guides = list(hashes)
            record = records.setdefault(m.id, {"spent": 0})
            if record.get("status") == "done" and record.get("guides") == hashes:
                continue
            if record.get("spent", 0) >= limit:
                report[m.id] = {"status": "budget exhausted", "usd": record["spent"] / UNITS}
                continue
            record.update(status="pending", guides=hashes)
            save()
            try:
                key = key or client.read_key(settings["key_command"])
                if not key:
                    raise RuntimeError("review key unavailable")
                model = Reviewer(manifest, key, record, save, limit)
                result = classify.classify_changed(pack, manifest, model, only=guides, batch=False)
                if any(r["status"] != "classified" for r in result):
                    raise RuntimeError("guide classification incomplete")
                rewrite.judge(pack, manifest, model, only=guides, batch=False)
                if rewrite.jobs(pack, manifest, only=guides):
                    raise RuntimeError("rewrite judgements incomplete")
                record["status"] = "done"
                save()
            except Exception as exc:  # noqa: BLE001 - keep the guide available and retry with the remaining funds
                log.warning("review of %s: %s", m.id, exc)
            report[m.id] = {"status": record["status"], "usd": record["spent"] / UNITS}
        save()
        return report
