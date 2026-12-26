"""Read a raw page into numbered blocks: exact line ranges, with the scope the lab's markup states.

Nothing here rewrites text. A block is the text under one heading, or a part of it that the lab set
apart: a tab, a per-model paragraph, a region shown for one client. `skip` lists the lines a
reading file leaves out: frontmatter, confirmed boilerplate, and a code example repeated in other
programming languages. The only thing removed inside a line is an empty anchor tag (`ANCHOR`).

A block's units are its paragraphs and list items, each with the code block or callout attached to
it, numbered from 1; its own heading is unit 0."""

import re
from dataclasses import dataclass, field
from itertools import pairwise

from markdown_it import MarkdownIt

# The pages are MDX or Markdoc exports: text indented inside a component is not code, a tag line
# is not an HTML block, and a `---` row separator in a Markdoc table is not a heading underline.
# Heading positions and raw heading text come from block parsing. We never read inline children.
_MD = MarkdownIt("commonmark").disable(["code", "html_block", "lheading", "inline", "text_join"])

QUOTE = re.compile(r"^(?:\s{0,3}>\s?)+")
FENCE_OPEN = re.compile(r"^(?:\s*|.*:)(`{3,}|~{3,})\s*([^`]*)$")
ATTR = re.compile(r"""([A-Za-z]+)=(?:"([^"]*)"|'([^']*)'|\{([^}]*)\})""")
JSX_OPEN = re.compile(r"^\s*<(Tabs|Tab|CodeGroup|ContentModeSwitch)\b([^>]*)>\s*$")
JSX_CLOSE = re.compile(r"^\s*</(Tabs|Tab|CodeGroup|ContentModeSwitch)>\s*$")
MARKDOC = re.compile(r"^\s*\{%\s*(/?)(tabs|tab)\b([^%]*)%\}\s*$")
QUOTE_TAB = re.compile(r"^>\s*\[tab\]\s*(.+?)\s*$")
BOLD_LABEL = re.compile(r"^\*\*`?([^*`]+)`?\*\*:?\s*$")
BOLD_LED = re.compile(r"^(?:(?P<list>[*-]|\d+\.)\s+)?\*\*(?P<label>[^*]+?)\*\*")
LINK_TEXT = re.compile(r"\[([^\]]*)\]\([^)]*\)")

# Lines that are the same on every page of a site and say nothing about prompting. Each entry is
# (first line, how far it runs): "quote" = the rest of that blockquote, "line" = that line only,
# "rest" = to the end of the page.
BOILERPLATE = [
    (re.compile(r"^> ## Documentation Index\s*$"), "quote"),
    (re.compile(r"^> For the complete documentation index, see \[llms\.txt\]"), "quote"),
    (re.compile(r"^> ## AI Agent Context\s*$"), "quote"),
    (re.compile(r"^> This is a page from the ElevenLabs documentation\."), "quote"),
    (re.compile(r"^This documentation is built and hosted on \[Mintlify\]"), "line"),
    (re.compile(r"""^<a id=["'][^"']*["'](?: className=["'][^"']*["'])?\s*(?:/>|>\s*</a>)\s*$"""), "line"),
    (re.compile(r"^#{1,3} Was this helpful\?\s*$"), "rest"),
    (re.compile(r".*\bdata:[a-z]+/[\w.+-]+;base64,[A-Za-z0-9+/=]{200}"), "line"),  # an embedded media file
    (re.compile(r"^\[Section titled “[^”]*”\]\(#[^)]*\)\s*$"), "line"),  # a heading's link to itself
    (re.compile(r"""^\s*(?:<span id=["'][^"']*["']\s*/>\s*)+$"""), "line"),
]
ANCHOR = re.compile(r"""\s*<span id=["'][^"']*["']\s*/>""")  # an empty anchor inside a heading or paragraph
UNITS = 1  # the version of `units`: stored unit numbers are only valid for the version that made them
HEADING = re.compile(r"^#{1,6}\s+\S")
LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+\S")
FENCE = re.compile(r"^\s*(?:>\s?)*(`{3,}|~{3,})")
CALLOUT_OPEN = re.compile(r"^<(Note|Tip|Warning|Info|Callout|Aside|Check|Danger|Caution)\b[^>]*>")
TAG_CLOSE = re.compile(r"^\s*</[A-Za-z][\w.]*>\s*$")
TAG_OPEN = re.compile(r"^\s*<[A-Z][\w.]*(?:\s[^>]*)?(?<!/)>\s*$")


@dataclass
class Block:
    n: int  # number within the page, from 1
    start: int  # first line, from 0
    end: int  # one past the last line
    path: tuple[str, ...]  # the headings above it, outermost first
    label: str = ""  # the tab title or bold label that sets this block apart
    client: tuple[str, ...] = ()  # client variants named by the lab's markup, e.g. ("cli",)
    skip: list[tuple[int, int]] = field(default_factory=list)

    def lines(self, page: list[str]) -> list[tuple[int, str]]:
        """The block's lines without the skipped ones; (line number, text) pairs."""
        return [
            (i, ANCHOR.sub("", page[i]))
            for i in range(self.start, self.end)
            if not any(a <= i < b for a, b in self.skip)
        ]

    def text(self, page: list[str]) -> str:
        return "\n".join(t for _, t in self.lines(page)).strip("\n")

    def units(self, page: list[str]) -> list[str]:
        """The block's text by unit: [0] is its heading ('' when it has none), the rest are its
        paragraphs and list items in order, each with what is attached to it."""
        return ["\n".join(unit).strip("\n") for unit in _units([t for _, t in self.lines(page)])]


@dataclass
class Parsed:
    lines: list[str]
    title: str
    meta: dict  # scope stated in frontmatter: "models" (supportedModels), "latest_model"
    blocks: list[Block]
    skip: list[tuple[int, int]]  # every skipped range on the page


@dataclass
class _Fence:
    start: int
    end: int
    info: str


@dataclass
class _Variant:
    label: str
    lang: str  # "python", "curl", another language, or "" when the label isn't a programming language
    start: int
    end: int
    bare: bool = False  # a fence outside any tab container, set apart only by its bold label


def _units(lines: list[str]) -> list[list[str]]:
    """Group a block's lines into units. A unit starts at a paragraph, a table or a top-level list
    item. What follows it and belongs to it stays with it: indented text, a code block, a quote or
    a callout. Only whole lines move between units, so every unit is the lab's text."""
    chunks: list[list[str]] = []  # runs of lines between blank lines outside code fences
    fence, gap = "", True
    for line in lines:
        if fence:
            chunks[-1].append(line)
            if (m := FENCE.match(line)) and m.group(1).startswith(fence) and not line.strip().strip(">` ~"):
                fence = ""
            continue
        if not line.strip():
            gap = True
            continue
        if m := FENCE.match(line):
            fence = m.group(1)
        if gap or HEADING.match(line) or (chunks and HEADING.match(chunks[-1][-1]) and len(chunks[-1]) == 1):
            chunks.append([line])
        else:
            chunks[-1].append(line)
        gap = False
    units: list[list[str]] = [[]]
    opener: list[str] = []  # a wrapper tag on its own line goes with the unit after it
    inside = ""  # a callout that spans blank lines stays with the unit before it

    def attach(chunk: list[str]) -> None:
        if len(units) > 1:
            units[-1] += ["", *opener, *chunk]
        else:
            units.append(opener + chunk)
        opener.clear()

    for chunk in chunks:
        first = chunk[0]
        if inside:
            attach(chunk)
            if any(re.match(rf"^\s*</{inside}>", ln) for ln in chunk):
                inside = ""
        elif HEADING.match(first) and len(units) == 1 and not opener:
            units[0] += chunk  # the block's own heading, with the heading it travels under
        elif m := CALLOUT_OPEN.match(first.strip()):
            attach(chunk)
            if not any(
                re.match(rf"^\s*</{m.group(1)}>", ln) or ln.rstrip().endswith(f"</{m.group(1)}>") for ln in chunk
            ):
                inside = m.group(1)
        elif FENCE.match(first) or first.startswith((">", " ", "\t")) or all(TAG_CLOSE.match(ln) for ln in chunk):
            attach(chunk)
        elif len(chunk) == 1 and TAG_OPEN.match(first):
            opener.append(first)
        else:
            item: list[str] = []
            for line in chunk:  # a tight list: each top-level item is a unit
                if LIST_ITEM.match(line) and item:
                    units.append(opener + item)
                    opener.clear()
                    item = []
                item.append(line)
            units.append(opener + item)
            opener.clear()
    if opener:
        tail = opener[:]
        opener.clear()
        attach(tail)
    return units


def code_fences(lines: list[str], first: int) -> list[_Fence]:
    """Code fences at any indentation or blockquote depth; an unclosed one runs to the end."""
    out, i = [], first
    while i < len(lines):
        m = FENCE_OPEN.match(QUOTE.sub("", lines[i]))
        if not m:
            i += 1
            continue
        marker = m.group(1)
        close = re.compile(rf"^\s*{re.escape(marker[0])}{{{len(marker)},}}\s*$")
        j = i + 1
        while j < len(lines) and not close.match(QUOTE.sub("", lines[j])):
            j += 1
        out.append(_Fence(i, min(j + 1, len(lines)), m.group(2).strip()))
        i = min(j + 1, len(lines))
    return out


def _frontmatter(lines: list[str]) -> tuple[int, dict, str]:
    """(first line after the frontmatter, the scope it states, its title)."""
    if not lines or lines[0].strip() != "---":
        return 0, {}, ""
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return 0, {}, ""
    meta, title, i = {}, "", 1
    while i < end:
        line = lines[i]
        if m := re.match(r"^title:\s*(.+)$", line):
            title = m.group(1).strip().strip("\"'")
        elif m := re.match(r"^(\s*)supportedModels:\s*$", line):
            items = []
            while i + 1 < end and (item := re.match(r"^\s*-\s+(\S+)\s*$", lines[i + 1])):
                items.append(item.group(1))
                i += 1
            meta["models"] = items
        elif re.match(r"^latestModelInfo:\s*$", line):
            while i + 1 < end and lines[i + 1].startswith((" ", "\t")):
                if m := re.match(r"^\s+model:\s*(\S+)", lines[i + 1]):
                    meta["latest_model"] = m.group(1)
                i += 1
        i += 1
    return end + 1, meta, title


def clean_heading(text: str) -> str:
    text = re.sub(r"\{%.*?%\}|<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text.replace("**", "").replace("\\", "")).strip(" #")


def language(label: str, code: str = "") -> str:
    """The programming language a tab label or fence info names: "python", "curl", "js" or another
    language's name; "" when it names something else (a CLI, a model, an example)."""
    word = re.sub(r"[^a-z0-9#+.]+", " ", label.lower()).strip()
    first = word.split(" ")[0] if word else ""
    if first.startswith("python") or first == "py":
        return "python"
    if first.startswith(("javascript", "typescript", "node")) or first in ("js", "ts", "jsx", "tsx"):
        return "js"
    if first in ("curl", "rest", "http"):
        return "curl"
    if first in ("go", "golang", "java", "c#", "csharp", "ruby", "php", "kotlin", "swift", "rust", ".net", "dart"):
        return first
    if first in ("bash", "sh", "shell", "zsh", "console"):  # a shell block is cURL or some other tool
        body = next((ln.strip() for ln in code.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
        return "curl" if body.startswith("curl ") else ""
    return ""


def _fence_variant(fence: _Fence, lines: list[str], start: int | None = None, label: str = "") -> _Variant:
    info = ATTR.sub(lambda m: m.group(2) if m.group(1) == "customLanguage" else "", fence.info)
    words = [w for w in re.sub(r"\{[^}]*\}", "", info).split() if w not in ("wrap", "expandable")]
    code = "\n".join(QUOTE.sub("", ln) for ln in lines[fence.start + 1 : fence.end - 1])
    names = [label] if label else words[1:2] + words[:1] + words[2:3]
    lang = next((found for name in names if (found := language(name, code))), "")
    if (
        not label
        and len(words) > 1
        and not language(words[1])
        and words[1].lower() not in ("theme",)
        and words[0].lower() in ("bash", "sh", "shell")
    ):
        lang = ""  # "bash CLI": the display name says it is not cURL
    return _Variant(label or " ".join(words[:2]), lang, fence.start if start is None else start, fence.end)


def _containers(lines: list[str], first: int, fences: list[_Fence]):
    """Tab groups (each a list of variants), and the regions shown for particular clients."""
    in_fence = {i for f in fences for i in range(f.start, f.end)}
    groups: list[list[_Variant]] = []
    clients: list[tuple[int, int, tuple[str, ...]]] = []
    marker_lines: list[int] = []  # client-switch tags: their scope is carried by the blocks
    stack: list[dict] = []
    i = first
    while i < len(lines):
        if i in in_fence:
            i += 1
            continue
        line = lines[i]
        kind = attrs = None
        closing = False
        if m := JSX_OPEN.match(line):
            kind, attrs = m.group(1), m.group(2)
        elif m := JSX_CLOSE.match(line):
            kind, closing = m.group(1), True
        elif m := MARKDOC.match(line):
            kind, attrs, closing = m.group(2).capitalize(), m.group(3), bool(m.group(1))
        if kind and not closing:
            found = {a.group(1): a.group(2) or a.group(3) or a.group(4) or "" for a in ATTR.finditer(attrs)}
            stack.append({"kind": kind, "start": i, "attrs": found, "variants": []})
        elif kind and closing and any(s["kind"] == kind for s in stack):
            while stack[-1]["kind"] != kind:
                stack.pop()
            node = stack.pop()
            if kind == "Tab":
                label = node["attrs"].get("label") or node["attrs"].get("title") or ""
                parent = next((s for s in reversed(stack) if s["kind"] == "Tabs"), None)
                if parent:
                    inner = "\n".join(
                        ln for f in fences if node["start"] < f.start < i for ln in lines[f.start + 1 : f.end - 1]
                    )
                    parent["variants"].append(_Variant(label, language(label, inner), node["start"], i + 1))
            elif kind == "Tabs" and node["variants"]:
                groups.append(node["variants"])
            elif kind == "CodeGroup":
                inner = [_fence_variant(f, lines) for f in fences if node["start"] < f.start < i]
                if inner:
                    groups.append(inner)
            elif kind == "ContentModeSwitch":
                ids = node["attrs"].get("ids") or node["attrs"].get("id") or ""
                clients.append((node["start"], i + 1, tuple(x.strip() for x in ids.split(",") if x.strip())))
                marker_lines += [node["start"], i]
        elif m := QUOTE_TAB.match(line):
            # Mintlify's export: each tab is its own blockquote, with blank lines between siblings.
            variants = []
            while i < len(lines) and (m := QUOTE_TAB.match(lines[i])):
                j = i + 1
                while j < len(lines) and lines[j].startswith(">"):
                    j += 1
                code = "\n".join(QUOTE.sub("", ln) for ln in lines[i + 1 : j])
                variants.append(_Variant(m.group(1), language(m.group(1), code), i, j))
                i = j
                while i < len(lines) and not lines[i].strip():
                    i += 1
            groups.append(variants)
            continue
        i += 1
    grouped = {i for g in groups for v in g for i in range(v.start, v.end)}
    # Runs of fences outside any container, with nothing between them but blank lines and an
    # optional bold label on its own line ("**Python (OpenAI SDK)**"). A run counts as variants of
    # one example only when a fence names a programming language or carries such a label: two
    # plain text fences in a row are one passage.
    run: list[_Variant] = []
    named = False
    prev_end = None

    def variants(run: list[_Variant], named: bool) -> bool:
        return len(run) > 1 and (named or any(v.lang for v in run))

    for f in fences:
        if f.start in grouped:
            continue
        label_line, k = None, f.start - 1
        while k >= first and not lines[k].strip():
            k -= 1
        if k >= first and BOLD_LABEL.match(lines[k].strip()):
            label_line = k
        begin = f.start if label_line is None else label_line
        gap_from = prev_end if prev_end is not None else begin
        joined = prev_end is not None and not any(lines[x].strip() for x in range(gap_from, begin))
        if not joined:
            if variants(run, named):
                groups.append(run)
            run, named = [], False
        named = named or label_line is not None
        label = BOLD_LABEL.match(lines[label_line].strip()).group(1) if label_line is not None else ""
        run.append(_fence_variant(f, lines, begin, label))
        run[-1].bare = True
        prev_end = f.end
    if variants(run, named):
        groups.append(run)
    return groups, clients, marker_lines


def _literals(text: str) -> list[str]:
    """Quoted text of five words or more: the prompts and instructions an example carries."""
    text = text.replace("\\n", " ").replace('\\"', "\u0000")
    found = re.findall(r'"([^"\n]{12,})"', text) + re.findall(r"'([^'\n]{12,})'", text.replace("\u0000", '"'))
    return [_norm(s.replace("\u0000", '"')) for s in found if len(s.split()) >= 5]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\\n", " ").replace('\\"', '"').replace("\\'", "'")).strip()


def _collapse(group: list[_Variant], lines: list[str], fences: list[_Fence]) -> list[tuple[int, int]]:
    """The variants of a multi-language example that add nothing to the kept one (Python, else
    cURL): code only, in another programming language, with no quoted prose the kept one lacks."""
    sdk = [v for v in group if v.lang]
    if len(sdk) < 2:
        return []
    keep = next((v for v in sdk if v.lang == "python"), None) or next((v for v in sdk if v.lang == "curl"), sdk[0])
    kept = _norm("\n".join(QUOTE.sub("", ln) for ln in lines[keep.start : keep.end]))
    drop = []
    for v in sdk:
        if v is keep:
            continue
        inside = [f for f in fences if v.start <= f.start and f.end <= v.end]
        coded = {i for f in inside for i in range(f.start, f.end)}
        prose = [QUOTE.sub("", lines[i]).strip() for i in range(v.start, v.end) if i not in coded]
        wrapper = re.compile(r"^(</?Tab\b[^>]*>|\{%\s*/?tab\b[^%]*%\}|\[tab\].*|\*\*`?[^*`]+`?\*\*:?)?$")
        if not inside or not all(wrapper.match(p) for p in prose):
            continue  # it holds more than code
        body = "\n".join(QUOTE.sub("", ln) for f in inside for ln in lines[f.start + 1 : f.end - 1])
        if all(lit in kept for lit in _literals(body)):
            drop.append((v.start, v.end))
    return drop


def _model_units(lines: list[str], start: int, end: int, taken: set[int], names: list[str]):
    """Runs of bold-led paragraphs or list items in which a label names a model: (line, label,
    end of the run) for each item, so that each model's text can be its own block."""
    found = []
    for i in range(start, end):
        if i in taken or not (m := BOLD_LED.match(lines[i])):
            continue
        if not m.group("list") and i > start and lines[i - 1].strip():
            continue  # bold text in the middle of a paragraph
        label = LINK_TEXT.sub(r"\1", m.group("label")).strip(" :`")  # "[Fable 5.1](..) & [Mythos 5.1](..)"
        found.append((i, "list" if m.group("list") else "para", label))

    def named(label: str) -> bool:
        return any(n.lower() in label.lower() for n in names)

    def name_like(label: str) -> bool:  # "Claude Opus 4.7", "`gpt-6-luna`": short, with a version
        return named(label) or (len(label.split()) <= 8 and any(c.isdigit() for c in label))

    out = []
    for form in ("para", "list"):
        items = [(i, label) for i, f, label in found if f == form and name_like(label)]
        if len(items) < 2 or not any(named(label) for _, label in items):
            continue
        last = end
        if form == "list":  # the run ends where the list does
            i = items[-1][0] + 1
            while i < end and (not lines[i].strip() or lines[i].startswith((" ", "\t")) or BOLD_LED.match(lines[i])):
                i += 1
            last = i
        out += [(i, label, last) for i, label in items]
    return out


def model_names(manifest, lab: str) -> list[str]:
    """The names, ids and aliases of a lab's models, as `parse` wants them."""
    names = []
    for m in manifest.models:
        if m.lab == lab:
            names += [m.id, m.name, *m.aliases, *(part.strip() for part in m.name.split("/"))]
    return names


def parse(text: str, model_names: list[str] | None = None) -> Parsed:
    """`model_names`: the names, ids and aliases of the lab's models, used to recognise per-model
    paragraphs."""
    lines = text.split("\n")
    body, meta, title = _frontmatter(lines)
    skip: list[tuple[int, int]] = [(0, body)] if body else []
    fences = code_fences(lines, body)
    in_fence = {i for f in fences for i in range(f.start, f.end)}

    # Headings at the top level of the page (not inside a quote, a list or a fence).
    tokens = _MD.parse("\n".join(lines[body:]))
    heads = []
    for n, tok in enumerate(tokens):
        if tok.type == "heading_open" and tok.level == 0 and tok.map and (tok.map[0] + body) not in in_fence:
            heads.append((tok.map[0] + body, int(tok.tag[1]), clean_heading(tokens[n + 1].content)))
    if not title:
        title = next((t for _, level, t in heads if level == 1), "")

    for i in range(body, len(lines)):
        if i in in_fence:
            continue
        for rx, extent in BOILERPLATE:
            if rx.match(lines[i]):
                j = i + 1
                if extent == "quote":
                    while j < len(lines) and lines[j].startswith(">"):
                        j += 1
                elif extent == "rest":
                    j = len(lines)
                skip.append((i, j))
                break

    groups, clients, marker_lines = _containers(lines, body, fences)
    skip += [(i, i + 1) for i in marker_lines]
    for group in groups:
        skip += _collapse(group, lines, fences)
    skipped = {i for a, b in skip for i in range(a, b)}

    # Sections: the text under each heading; the text before the first heading is one too.
    bounds = [(body, 0, "")] + heads + [(len(lines), 0, "")]
    sections, stack = [], []
    for (start, level, name), (end, _, _) in pairwise(bounds):
        if level:
            stack = [(lv, t) for lv, t in stack if lv < level] + [(level, name)]
        sections.append([start, end, tuple(t for _, t in stack), level])
    # A heading with nothing under it but deeper headings travels with the first of them; one
    # followed by a heading of the same or a higher rank (a breadcrumb) is left out.
    merged = []
    carry = None
    for start, end, path, level in sections:
        content = any(lines[i].strip() for i in range(start + (1 if level else 0), end) if i not in skipped)
        if carry is not None:
            if level > carry[1]:
                start = carry[0]
            else:
                skip.append((carry[0], carry[2]))
            carry = None
        if level and not content:
            carry = (start, level, end)
            continue
        if content or level:
            merged.append((start, end, path))
    if carry is not None:
        skip.append((carry[0], carry[2]))

    names = [n for n in (model_names or []) if len(n) > 2]
    # Tabs that switch between something other than programming languages (models, clients,
    # examples): each tab is its own block. Bare labelled fences are only when a label names a
    # model; other labelled examples ("Original prompt", "Improved prompt") stay with their text.
    separate = [
        v
        for g in groups
        if not any(v.lang for v in g) and (not g[0].bare or any(n.lower() in v.label.lower() for v in g for n in names))
        for v in g
    ]
    head_lines = {at for at, _, _ in heads}
    grouped = {i for g in groups for v in g for i in range(v.start, v.end)}
    blocks: list[Block] = []
    for start, end, path in merged:
        cuts = {start: "", end: ""}
        for a, b, _ in clients:
            for edge in (a, b):
                if start < edge < end:
                    cuts.setdefault(edge, "")
        for v in separate:
            if start <= v.start < end:
                cuts[v.start] = v.label
                if v.end < end:
                    cuts.setdefault(v.end, "")
        for at, label, last in _model_units(lines, start, end, in_fence | grouped, names):
            cuts[at] = label
            if last < end:
                cuts.setdefault(last, "")
        edges = sorted(cuts)
        held = None  # a piece that is only a heading goes with the piece after it
        for a, b in pairwise(edges):
            shown = [i for i in range(a, b) if lines[i].strip() and i not in skipped]
            if not shown:
                continue
            if all(i in head_lines for i in shown) and b != end:
                held = a if held is None else held
                continue
            first, held = (a if held is None else held), None
            client = next((ids for ca, cb, ids in clients if ca <= a < cb), ())
            blocks.append(
                Block(
                    n=len(blocks) + 1,
                    start=first,
                    end=b,
                    path=path,
                    label=cuts[a],
                    client=client,
                    skip=[(max(x, first), min(y, b)) for x, y in skip if x < b and y > first],
                )
            )
    return Parsed(lines=lines, title=title, meta=meta, blocks=blocks, skip=sorted(set(skip)))
