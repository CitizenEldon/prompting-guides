"""One page, read verbatim: a lab's Markdown as it is served, or its HTML or JSON turned into
Markdown without rewording, and the checks that tell a page from a sign-in screen or an empty shell."""

import hashlib
import logging
import re

from bs4 import BeautifulSoup
from markdownify import markdownify

from . import core
from .net import Fetcher, Response

log = logging.getLogger("prompting_guides")


def html_to_md(html: str, select: str = "") -> str:
    """Convert a page's main content to Markdown without rewording it."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer"]):
        tag.decompose()
    node = soup.select_one(select) if select else (soup.find("article") or soup.find("main") or soup.body)
    if node is None:
        raise ValueError(f"no content matched {select!r}")
    md = markdownify(str(node), heading_style="ATX")
    out, blank = [], 0
    for line in (ln.rstrip() for ln in md.splitlines()):
        blank = blank + 1 if not line else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip() + "\n"


class Gone(Exception):
    """The page no longer exists (404/410)."""


def plain_heading(text: str) -> str:
    """A heading without the Markdown anchor some labs append, such as {#input}."""
    return re.sub(r"\s*\{#[^{}]+\}$", "", text)


NOT_THE_PAGE = re.compile(
    r"^\s*(?:#+\s*)?(sign in|log in|access denied|just a moment|attention required|page not found|"
    r"too many requests|service unavailable|(error|404|403)\s*$)",
    re.IGNORECASE,
)
HEADING_LINE = re.compile(r"^#{1,6}\s+\S")


def heading_lines(text: str) -> list[str]:
    """The headings of a page: its heading lines outside code fences."""
    found, fence = [], ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]).strip():
                fence = ""
        elif m := re.match(r"(`{3,}|~{3,})", stripped):
            fence = m.group(1)
        elif HEADING_LINE.match(line):
            found.append(line.strip())
    return found


def broken(raw: str, text: str, is_html: bool, previous: str | None) -> str:
    """Why a 200 response is not the page: an HTML shell where Markdown is published, a sign-in or
    error page, or a body that has lost most of its headings. '' when it looks like the page."""
    if is_html:
        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.DOTALL | re.IGNORECASE)
        title = m.group(1) if m else ""
    else:
        if raw.lstrip()[:100].lower().startswith(("<!doctype html", "<html")):
            return "an HTML page where Markdown was expected"
        title = next((ln for ln in text.splitlines() if ln.strip() and not ln.startswith("---")), "")
    if NOT_THE_PAGE.search(title):
        return f"looks like a sign-in or error page ({title.strip()[:60]!r})"
    if previous:
        before, now = len(heading_lines(previous)), len(heading_lines(text))
        if before >= 4 and now < before / 2:
            return f"lost its headings ({before} before, {now} now)"
    return ""


def fetch_page(
    page: core.Page, fetcher: Fetcher, saved: dict | None = None, previous: str | None = None
) -> tuple[str, Response] | None:
    """(Markdown, response) for one page, verbatim; None when the saved copy, whose validators are
    in `saved`, is current (HTTP 304). `previous` is the last good copy: a response that looks
    broken beside it is an error, so the caller keeps that copy."""
    resp = fetcher.page(page.url, saved)
    if resp.status == 304:
        return None
    if resp.status in (404, 410):
        raise Gone(f"{page.url}: HTTP {resp.status}")
    if resp.status != 200:
        raise RuntimeError(f"{page.url}: HTTP {resp.status}")
    text = resp.text
    is_html = "html" in resp.content_type or bool(page.select)
    if is_html:
        text = html_to_md(text, page.select)
    if len(text.strip()) < 300:
        raise RuntimeError(f"{page.url}: only {len(text)} chars; JavaScript-only page or wrong URL")
    if why := broken(resp.text, text, is_html, previous):
        raise RuntimeError(f"{page.url}: {why}")
    if previous and len(text) < len(previous) / 2:  # a size change alone is accepted
        log.warning("%s shrank from %s to %s chars", page.url, len(previous), len(text))
    return text, resp


# Text that changes between fetches without the guidance changing: relative timestamps, image
# addresses (help.openai.com serves a different image variant on each request) and tab anchors.
# It stays in the saved file; it is only left out when deciding whether a page changed.
VOLATILE = re.compile(
    r"^\s*(Updated|Last updated):?\s.*\b(ago|yesterday|today|just now|last (week|month|year))\b.*$",
    re.IGNORECASE | re.MULTILINE,
)
IMAGE_URL = re.compile(r"(!\[[^\]]*\]\()[^)\s]+(\))")
TAB_ANCHOR = re.compile(r"\(#tab-panel-\d+\)")  # renumbered whenever antigravity.google is rebuilt


def stable_text(text: str) -> str:
    """Ignore the same incidental changes when comparing pages and matching block labels."""
    return VOLATILE.sub("", TAB_ANCHOR.sub("()", IMAGE_URL.sub(r"\1\2", text)))


def content_hash(text: str) -> str:
    return hashlib.sha256(stable_text(text).encode()).hexdigest()
