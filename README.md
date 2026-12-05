# prompting-guides

Keeps verbatim offline copies of AI labs' official prompting guides and installs them as an agent skill, so any model writing a prompt for another model can read the target lab's own words without researching from scratch.

Adding a lab or page means one line in `manifest.toml`; pull requests are welcome.

**What it covers (2026-12-05):** Anthropic, OpenAI, Google, xAI, Meta, Alibaba Qwen, Moonshot (Kimi), Z.ai (GLM), DeepSeek, MiniMax, Black Forest Labs (FLUX) and ElevenLabs. That's about 150 pages listed in the manifest, and with classification about 380 more that the labs' indexes and pages link to: general guides, model pages, reasoning-effort guidance, agent environments (Claude Code, Codex, Antigravity, Gemini CLI, Grok Build, Muse Code), chat apps, and image, video and audio prompting. Where a lab has no prompting guide, the index says so and lists its closest official pages.

**Not included:**
- Runway and Midjourney: their help centres block scripted downloads.
- Mistral, Cohere, Microsoft, NVIDIA and AI21: their guides are outdated, repeat OpenAI's, or cover niche models.
- Candidates to add later: Amazon Nova 2, Perplexity's Agent API guide, Recraft, Ideogram, Kling.

## How it works

- `manifest.toml` lists each lab's pages, its current models, the environments prompts run in (Claude Code, Codex, Antigravity and others), and its **signals**: small pages such as model lists, `llms.txt` indexes and release notes. It also names product aliases such as ChatGPT's "Latest" and the Gemini app's "Auto", which are read live from the labs' help pages. An alias marked `routed` picks the model for each request, so no model's file applies to it.
- **Discovery:** every address in a lab's indexes (`llms.txt` files and sitemaps), and every link from a page in the pack to an official address, is a candidate. The pack's `ledger.json` holds one record per candidate: where it was found, whether it is included or ignored, the reason, and who decided (the manifest's page list, a manifest rule, or the classification model). A decision is reviewed when the candidate's title or description changes, when another page starts linking to it, or when the lab's model list changes. Candidates without a decision are not downloaded.
- **Classification** is the one step that calls a model, the one named under `[classification]` in the manifest. It decides the candidates the rules leave open. It also labels each block of each page (a section, or a lab's per-model paragraph or tab) with the kind of prompt writing it helps with and the models and environments it is specific to. The kinds are: wording a request, a system prompt, an instruction file, a tool description, a brief for another model, a media prompt, a choice of reasoning effort, guidance for one task or feature only, or reference. For a page that has a block about effort, or that states a default or starting level, a second request records the levels, the default and the starting level it states. The answers are stored in the pack as line ranges of the page, and a page is asked about again only when its text or the instructions change. Changing the model, its effort or the instructions asks about every page again on the next run: about $1.65 for 530 pages with Claude Haiku 5.5. To correct an answer without that, add the page or section to `[classification.override]` in the manifest.
- **Reading files** are rendered from the pages and the stored answers, without a model. Each is a list of passages copied word for word, each under its page's title and address:
  - `views/skill/<lab>/general.md`, `models/<model>.md` and `environments/<environment>.md`: what to read before writing any prompt for that lab, model and environment. An environment's file belongs to the lab that runs it, whatever model is used there.
  - `views/skill/<lab>/system-prompts.md`, `instruction-files.md`, `tool-descriptions.md`, `delegation.md`, `effort.md` and `media/<modality>.md`: what applies only to that kind of prompt.
  - `views/effort.md`: each model's effort levels, default and starting level, per environment, with links to the passages that state them.
  - `views/index.json`: the list of files, for programs.

  Guidance for one task or feature, such as a use-case guide, stays out of the reading files: the lab's `INDEX.md` marks its page. A page that has not been classified appears whole, under the scope the manifest gives it. `prompting-guides target --model claude-opus-5-5 --env antigravity` lists the files for a target.
- The **pack** is the installed skill at `~/.agents/skills/prompting-guides`:
  - `SKILL.md`: instructions, and tables of the models, environments, reading files and aliases.
  - `views/`: the reading files.
  - `<lab>/INDEX.md`: that lab's page list.
  - `<lab>/<page>.md`: the pages themselves, unedited.
  - `index.json`: source URLs and fetch dates.
  - `ledger.json` and `classifications/`: the discovery decisions and the block labels. They hold addresses, titles and line numbers, no page text.

  The pack is its own local Git repository, so every change a lab makes is a commit. It is never pushed.
- The **watcher**, LaunchAgent `local.prompting-guides.watch`, runs hourly:
  - It polls each lab's signals and indexes. A changed signal re-checks every page of that lab; a changed index only adds the pages it newly lists.
  - Once a day it checks every page.
  - Requests are conditional wherever the server supports it, so an unchanged page isn't downloaded again; 429 and 5xx responses are retried.
  - A page that fails to download keeps its last copy and is tried again every hour. So does a page whose response is not the page: an HTML shell where Markdown is published, a sign-in or error page, or a body that has lost most of its headings. To accept such a change, delete the pack's copy. A page is removed only when its URL returns 404 or 410, or when an index that was read successfully no longer lists it.
  - New and changed pages are classified, and the reading files are rendered again. Until a changed page is classified, its earlier passages stay, marked as an older copy.
  - Changes are committed in the pack. A macOS notification reports new pages and models, alias changes and changed effort levels, and anything that has been failing, undecided or unclassified for over a day.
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
.venv/bin/prompting-guides classify [openai | openai/subagents]
.venv/bin/prompting-guides render
.venv/bin/prompting-guides target --model gpt-6.2-astra --env codex [--kind system]
.venv/bin/prompting-guides status
.venv/bin/prompting-guides uninstall    # stop the watcher, remove links; the pack stays
uv run pytest -q
```

`PROMPTING_GUIDES_PACK` overrides the pack location. Logs are in `~/Library/Logs/prompting-guides/`. Watcher state is in `~/Library/Application Support/prompting-guides/state.json`, with the last copy of each index and signal in `state-cache/` beside it.

Classification is optional and needs an Anthropic API key. Run `uv sync --extra classify`, then name a command that prints the key in `settings.toml` beside the watcher state:

```toml
[classification]
key_command = ["your-secret-tool", "read", "anthropic-api-key"]
```

The key is read into memory for each run and stored nowhere. Each request's token use is appended to `classification-usage.jsonl` in the same folder. Without a key, undecided candidates stay out of the pack and pages appear whole in the reading files.

## Licence and copyright

The code is under the MIT licence. The guides belong to their labs: this repository holds only the page list and the downloader, never the pages. Each user's own install downloads the pages into a pack that stays on their machine.

## Used by

[Bitfluent](https://github.com/CitizenEldon/bitfluent), a Mac app that rewrites prompts for the model they go to, embeds this package to install and update its own copy of the pack, or uses the shared one at `~/.agents/skills/prompting-guides` when it exists. An embedding app can ship its builder's `ledger.json` and `classifications/` in `seed/` beside the manifest. A machine without a key then uses those answers for every page whose text matches.
