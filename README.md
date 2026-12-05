# prompting-guides

Keeps verbatim offline copies of AI labs' official prompting guides and installs them as an agent skill, so any model writing a prompt for another model can read the target lab's own words without researching from scratch.

Adding a lab or page means one line in `manifest.toml`; pull requests are welcome.

**What it covers (2026-11-30):** Anthropic, OpenAI, Google, xAI, Meta, Alibaba Qwen, Moonshot (Kimi), Z.ai (GLM), DeepSeek, MiniMax, Black Forest Labs (FLUX) and ElevenLabs. That's about 167 pages: general guides, model pages, reasoning-effort guidance, agent environments (Claude Code, Codex, Antigravity, Gemini CLI, Grok Build, Muse Code), chat apps, and image, video and audio prompting. Where a lab has no prompting guide, the index says so and lists its closest official pages.

**Not included:**
- Runway and Midjourney: their help centres block scripted downloads.
- Mistral, Cohere, Microsoft, NVIDIA and AI21: their guides are outdated, repeat OpenAI's, or cover niche models.
- Candidates to add later: Amazon Nova 2, Perplexity's Agent API guide, Recraft, Ideogram, Kling.

## How it works

- `manifest.toml` lists each lab's pages and its **signals**: small pages such as model lists, `llms.txt` indexes and release notes. The manifest also records each model's effort levels and default, and product aliases such as ChatGPT's "Latest" and the Gemini app's "Auto", which are read live from the labs' help pages.
- **Discovery:** every address in a lab's indexes (`llms.txt` files and sitemaps), and every link from a page in the pack to an official address, is a candidate. The pack's `ledger.json` holds one record per candidate: where it was found, whether it is included or ignored, the reason, and who decided (the manifest's page list, a manifest rule, or the classification model). A decision is reviewed when the candidate's title or description changes, when another page starts linking to it, or when the lab's model list changes. Candidates without a decision are not downloaded.
- The **pack** is the installed skill at `~/.agents/skills/prompting-guides`:
  - `SKILL.md`: instructions, the lab list, the effort table and the aliases.
  - `<lab>/INDEX.md`: that lab's page list.
  - `<lab>/<page>.md`: the pages themselves, unedited.
  - `index.json`: source URLs and fetch dates.
  - `ledger.json`: the discovery decisions. It holds addresses and titles, no page text.

  The pack is its own local Git repository, so every change a lab makes is a commit. It is never pushed.
- The **watcher**, LaunchAgent `local.prompting-guides.watch`, runs hourly:
  - It polls each lab's signals and indexes. A changed signal re-checks every page of that lab; a changed index only adds the pages it newly lists.
  - Once a day it checks every page.
  - Requests are conditional wherever the server supports it, so an unchanged page isn't downloaded again; 429 and 5xx responses are retried.
  - A page that fails to download keeps its last copy and is tried again every hour. So does a page whose response is not the page: an HTML shell where Markdown is published, a sign-in or error page, or a body that has lost most of its headings. To accept such a change, delete the pack's copy. A page is removed only when its URL returns 404 or 410, or when an index that was read successfully no longer lists it.
  - Changes are committed in the pack, and a macOS notification lists them, along with pages that have been failing for over a day.
  - Lines such as "Updated: 5 minutes ago" and image addresses are ignored when deciding whether a page changed.

Codex, Muse and Antigravity read `~/.agents/skills` directly. `install` links the pack into `~/.claude/skills`, `~/.grok/skills` and `~/.gemini/config/skills`.

## Install (macOS)

Requires [uv](https://docs.astral.sh/uv/) and Git. The watcher is a macOS LaunchAgent; `fetch` and the pack itself work anywhere.

```bash
git clone https://github.com/CitizenEldon/prompting-guides.git
cd prompting-guides
uv sync
.venv/bin/prompting-guides install      # fetch everything, link the skill, start the hourly watcher
.venv/bin/prompting-guides fetch [--lab openai]
.venv/bin/prompting-guides watch [--full]
.venv/bin/prompting-guides status
.venv/bin/prompting-guides uninstall    # stop the watcher, remove links; the pack stays
uv run pytest -q
```

`PROMPTING_GUIDES_PACK` overrides the pack location. Logs are in `~/Library/Logs/prompting-guides/`. Watcher state is in `~/Library/Application Support/prompting-guides/state.json`, with the last copy of each index and signal in `state-cache/` beside it.

## Licence and copyright

The code is under the MIT licence. The guides belong to their labs: this repository holds only the page list and the downloader, never the pages. Each user's own install downloads the pages into a pack that stays on their machine.

## Used by

[Bitfluent](https://github.com/CitizenEldon/bitfluent), a Mac app that rewrites prompts for the model they go to, embeds this package to install and update its own copy of the pack, or uses the shared one at `~/.agents/skills/prompting-guides` when it exists.
