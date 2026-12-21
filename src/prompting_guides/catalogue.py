"""Extend the manifest in memory from official, model-specific guide pages."""

import re
from dataclasses import replace
from pathlib import Path

from . import core


def _release(row: dict, text: str) -> core.Model | None:
    """Read the API id from the guide, checking it against the lab's discovery rule."""
    lab, mid = row["lab"], row["models"][0]
    if lab == "anthropic" and row["slug"].startswith("prompting-claude-"):
        if match := re.search(r"^title: Prompting (Claude ([A-Za-z]+) [0-9.]+)\b", text, re.MULTILINE):
            name, family = match.groups()
            if core.model_key(name) == core.model_key(mid):
                return core.Model(mid, lab, name, [family.lower(), name.removeprefix("Claude ")])
    elif lab == "openai":
        match = re.search(r"^  model: (gpt-([\d.]+)-([a-z]+))$", text, re.MULTILINE)
        if match and match[1] == mid:
            _, version, family = match.groups()
            name = family.title()
            return core.Model(mid, lab, f"GPT-{version} {name}", [family, f"{version} {name}", f"{name} {version}"])
    elif lab == "google":
        match = re.search(r"^\| (Gemini [^|]+) \| `(gemini-[a-z0-9.-]+)` \|", text, re.MULTILINE)
        if match and match[2] == mid:
            return core.Model(mid, lab, match[1], [mid.rsplit("-", 1)[-1]])
    elif lab in ("xai", "moonshot", "zai"):
        match = re.search(r"^# ((?:Grok |Kimi K|GLM-)[0-9.]+(?: Pro)?)$", text, re.MULTILINE)
        if match and core.model_key(match[1]) == core.model_key(mid):
            name = match[1]
            return core.Model(name.lower().replace(" ", "-"), lab, name, ["grok"] if lab == "xai" else [])
    return None


def _version(mid: str) -> tuple[int, ...]:
    return tuple(map(int, re.findall(r"\d+", mid)))


def expand(manifest: core.Manifest, pack: Path, rows: list[dict]) -> core.Manifest:
    """A new version gets its family's short alias. Explicit earlier versions keep their own guides."""
    models = list(manifest.models)
    pages = list(manifest.pages)
    known = {m.id for m in models}
    for row in sorted(rows, key=lambda r: _version(r["slug"])):
        if not row.get("discovered") or row["kind"] != "model" or len(row.get("models", [])) != 1:
            continue
        path = pack / row["file"]
        if row["models"][0] in known or not path.exists():
            continue
        model = _release(row, path.read_text())
        if not model or model.id in known:
            continue
        if model.lab == "moonshot" and any(
            m.lab == model.lab and _version(m.id) >= _version(model.id) for m in manifest.models
        ):
            continue
        # Only short names move. A versioned alias or product name stays pinned.
        for i, old in enumerate(models):
            if old.lab != model.lab:
                continue
            shared = {a for a in model.aliases if a.isalpha() and a in old.aliases}
            if shared and _version(old.id) >= _version(model.id):
                model.aliases = [a for a in model.aliases if a not in shared]
            elif shared:
                models[i] = replace(old, aliases=[a for a in old.aliases if a not in shared])
        known.add(model.id)
        models.append(model)
        pages.append(core.Page(model.lab, row["slug"], row["title"], row["url"], "model", [model.id]))
    return replace(manifest, models=models, pages=pages)


def _includes(name: str, scope: str) -> bool:
    for family, v, later in re.findall(r"(\w+) (\d+(?:\.\d+)?)( and later)?", scope):
        if name == f"{family} {v}" or (later and name.startswith(family + " ") and _version(name) >= _version(v)):
            return True
    return name.split()[0] + " models" in scope


def claude_effort(parsed, slug: str, models: list[core.Model]):
    """The individual guides give starting points. The full level lists live on two shared pages."""
    if slug == "effort":
        table = next((b for b in parsed.blocks if b.path[-1:] == ("Effort levels",)), None)
        if not table:
            return
        levels = re.findall(r"^\| `(\w+)` \|", table.text(parsed.lines), re.MULTILINE)
        if len(levels) != 5:
            return
        for b in parsed.blocks:
            if b.path != ("Recommended effort levels",) or not b.label:
                continue
            text = b.text(parsed.lines)
            if "supports all five effort levels" not in text:
                continue
            start = re.search(r"Start with `(\w+)`", text)
            default = re.search(r"(?:default is `(\w+)`|`(\w+)` is the default|`(\w+)`, the default)", text)
            for m in models:
                if m.lab == "anthropic" and m.name.split(" / ")[0] == b.label.split(" & ")[0]:
                    yield (
                        b,
                        m.id,
                        levels[::-1],
                        next(filter(None, default.groups()), "") if default else "",
                        start[1] if start else "",
                    )
    elif slug == "claude-code-model-config":
        for b in parsed.blocks:
            if b.path[-1:] != ("Adjust effort level",):
                continue
            text = b.text(parsed.lines)
            ranges = re.findall(r"^\| ([^|]+) \| ([^|]+) \|$", text, re.MULTILINE)
            defaults = re.findall(r"^   \* `(\w+)`: (.*)$", text, re.MULTILINE)
            for m in models:
                name = m.name.split(" / ")[0].removeprefix("Claude ")
                if m.lab != "anthropic":
                    continue

                levels = next((re.findall(r"`(\w+)`", vals) for group, vals in ranges if _includes(name, group)), [])
                default = next((level for level, group in defaults if _includes(name, group)), "")
                if levels and default in levels:
                    yield b, m.id, levels, default, ""
