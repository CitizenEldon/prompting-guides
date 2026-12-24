# prompting-guides

Downloads AI labs' official prompting guides word for word, keeps the copies up to date on your machine, and installs them as an agent skill. A model that writes a prompt for another model can then read the guidance of that model's lab, in the lab's own words, without searching the web.

Adding a lab or page means one line in `manifest.toml`; pull requests are welcome.

**Labs covered** — Anthropic, OpenAI, Google, xAI, Meta, Alibaba Qwen, Moonshot (Kimi), Z.ai (GLM), DeepSeek, MiniMax, Black Forest Labs (FLUX) and ElevenLabs. The catalog combines pages listed in the manifest with pages found through the labs' indexes and links. They include general guides, model pages, reasoning-effort guidance, agent environments (Claude Code, Codex, Antigravity, Gemini CLI, Grok Build, Muse Code), chat apps, and image, video and audio prompting. Where a lab has no prompting guide, the index says so and lists its closest official pages.

**Not included:**
- Runway and Midjourney: their help centres block scripted downloads.
- Mistral, Cohere, Microsoft, NVIDIA and AI21: their guides are outdated, repeat OpenAI's, or cover niche models.
- Candidates to add later: Amazon Nova 2, Perplexity's Agent API guide, Recraft, Ideogram, Kling.

## How it works

- `manifest.toml` lists each lab's pages, its initial models, the environments prompts run in (Claude Code, Codex, Antigravity and others), and its **signals**: small pages such as model lists, `llms.txt` indexes and release notes. It also names product aliases such as ChatGPT's "Latest" and the Gemini app's "Auto", which are read live from the labs' help pages. An alias marked `routed` picks the model for each request, so no model's file applies to it.
- **Discovery:** every address in a lab's indexes (`llms.txt` files, sitemaps and feeds), and every link from a page in the pack to an official address, is a candidate. The pack's `ledger.json` holds one record per candidate: where it was found, whether it is included or ignored, the reason, and who decided (the manifest's page list, a manifest rule, or the classification model). A decision is reviewed when the candidate's title or description changes, when another page starts linking to it, or when the lab's model list changes. Candidates without a decision are not downloaded. Discovery reads the pack's copies before the fetch updates them, so a new or changed page's links count only from the next round. The watcher therefore repeats discovery and fetch for each lab that gained or changed a page, until a round brings no new or changed page or 10 rounds have run. Unless the 10-round limit ends the loop, the ledger then holds every link the pack's pages contain.
- **New models.** The watcher adds a model to the local catalog when a guide matches a discovery rule and the name or ID in the guide agrees with its URL. It recognizes specific formats from Anthropic, OpenAI, Google, xAI, Moonshot and Z.ai. Unrecognized guides stay out of the automatic model list. For Claude, a family name such as `opus` follows the newest version in the local catalog. A versioned name such as `Opus 5.6` keeps selecting that version.
- **Classification**, which also makes the rewrite judgements described under reading files, is the one step that calls models: a fast one and a frontier one, named under `[classification]` in the manifest. It decides the candidates the rules leave open, and it labels each block of each page (a section, or a lab's per-model paragraph or tab) with the kind of prompt writing it helps with and the models and environments it is specific to. The kinds are: wording a request, a system prompt, an instruction file, a tool description, a brief for another model, a media prompt, a choice of reasoning effort, guidance for one task or feature only, or reference.
  - **Who decides.** The fast model labels each page that is not a primary guide twice. Where the two runs agree, the label stands. Where they differ on what a reader would get, the frontier model decides. A lab's primary guides are its general and model prompting guides, or its media guides when it has neither; `primary_add` and `primary_remove` correct the list. The frontier model alone labels them, twice, and a section leaves the reading files only if both runs drop it.
  - **Parts of a block.** Where only part of a block is prompt advice, the frontier model names the paragraphs, list items and tables to keep. A section of a primary guide stays whole.
  - **Effort facts.** For a page that has a block about effort, that states a default or starting level, or that stated a level before, a further request records the levels, the default and the starting level it states.
  - **Stored labels.** The pack keeps them per page, keyed by a hash of each block's text and scope, with the model or pass that set each one. Text that has a label anywhere in the lab is not asked about again, so a changed page costs only its new blocks. Under full classification, changing the reviewers, their effort or the classification prompts in `classify.py` labels every page again on the next run. On the API route, more than 40 pages at once go through the Batch API.
  - **Rulings.** To correct a label, add `"lab/slug#<heading>" = { use = [...] }` to `[classification.override]` in the manifest; it applies to the text directly under that heading, also after the lab rewords it. `"lab/slug@<hash prefix>"` names one exact text instead. `prompting-guides blocks lab/slug` lists a page's blocks with their hashes and labels. A ruling that no longer matches a block is reported.
- **Reading files** are rendered from the pages and the stored labels, without a model. Each is a list of passages copied word for word, each under its page's title and address:
  - `views/skill/<lab>/general.md`, `models/<model>.md` and `environments/<environment>.md`: what to read before writing any prompt for that lab, model and environment. A model's file opens with the model's own guide and also holds the media guidance that names the model. An environment's file belongs to the lab that runs it, whatever model is used there.
  - `views/skill/<lab>/system-prompts.md`, `instruction-files.md`, `tool-descriptions.md`, `delegation.md`, `effort.md` and `media/<modality>.md`: what applies only to that kind of prompt.
  - `views/rewrite/<lab>/...`: the same general, model and environment files for a program that rewrites a typed request, holding only the paragraphs that license an edit to one. They exist when `settings.toml` names that program's rules (below); each paragraph is judged twice and kept when either judgement names an edit it licenses.
  - `views/effort.md`: each model's effort levels, default and starting level, per environment, with links to the passages that state them.
  - `views/index.json`: the list of files, for programs.

  A file too long for one read is written in parts, and its first part lists what each part holds. Guidance for one task or feature, such as a use-case guide, stays out of the reading files: the lab's `INDEX.md` marks its page. The skill includes a listed page or newly recognized primary guide in full when none of its blocks has a label. This needs no paid API calls. `prompting-guides target --model opus --env antigravity` lists the files for a target.
- The **pack** is the installed skill at `~/.agents/skills/prompting-guides`:
  - `SKILL.md`: instructions, and tables of the models, environments, reading files and aliases.
  - `views/`: the reading files.
  - `<lab>/INDEX.md`: that lab's page list.
  - `<lab>/<page>.md`: the pages themselves, unedited.
  - `index.json`: source URLs and fetch dates.
  - `ledger.json` and `classifications/`: the discovery decisions and the block labels. They hold addresses, titles and hashes, no page text.

  The pack is its own local Git repository, so every change a lab makes is a commit. It is never pushed.
- The **watcher**, LaunchAgent `local.prompting-guides.watch`, runs hourly:
  - It polls each lab's signals and indexes. When a signal or the lab’s model catalog in the manifest changes, the watcher checks every page from that lab. When only the index changes, it runs discovery and fetches new pages and any pages that previously failed.
  - Once a day it checks every page.
  - Requests are conditional wherever the server supports it, so an unchanged page isn't downloaded again; 429 and 5xx responses are retried.
  - A page that fails to download keeps its last copy and is tried again every hour. The same applies when the response is not the page itself: an HTML shell where the lab publishes Markdown, a sign-in or error page, or a body that has lost most of its headings. To accept such a response as the page, delete the pack's copy. A page is removed only when its URL returns 404 or 410 and no index of the lab lists it, when an index that was read successfully no longer lists it, or when its lab leaves the manifest.
  - Within a lab, a page whose text is identical to another's is kept once, as the copy the manifest lists; the ledger records the other.
  - The watcher renders the reading files again using the available labels and any reviews enabled for this run.
  - The watcher saves changes in the pack’s local Git history. Adding a page, updating effort levels or switching an alias between known models does not by itself trigger a notification.
  - Each run sends at most one macOS notification, and only for something the watcher can't repair:
    - a text model the catalog doesn't list, named by a new guide or a changed product alias;
    - a ruling that no longer matches any text;
    - a download that has failed for 24 hours, including a page that returns 404 while the lab's index still lists it. On machines set up to classify pages, pending link reviews and missing labels follow the same rule. Each is reported once.
  - Clicking the notification opens a new Claude Code session in this repository with the request to fix the problem typed in. This needs `terminal-notifier` (`brew install terminal-notifier`) and the Claude desktop app; without `terminal-notifier` the notification can't be clicked.
  - With a working key, the watcher retries unanswered link reviews on the first run at least 24 hours after the previous attempt, even when the lab's signals and indexes haven't changed.
  - The hourly job logs each run’s full notification details in `~/Library/Logs/prompting-guides/watch.out.log`.
  - The watcher ignores relative update times (such as "Updated: 5 minutes ago"), image addresses and numbered tab links (`#tab-panel-123`) when comparing downloads and matching saved labels to blocks.

Codex, Muse and Antigravity read `~/.agents/skills` directly. `install` links the pack into `~/.claude/skills`, `~/.grok/skills` and `~/.gemini/config/skills`.

## Install (macOS)

Requires [uv](https://docs.astral.sh/uv/) and Git. The watcher is a macOS LaunchAgent; `fetch` and the pack itself work anywhere.

```bash
git clone https://github.com/CitizenEldon/prompting-guides.git
cd prompting-guides
uv sync
.venv/bin/prompting-guides install      # fetch everything, link the skill, start the hourly watcher
.venv/bin/prompting-guides fetch [--lab openai]
.venv/bin/prompting-guides watch [--full] [--no-model | --review-new-models]
.venv/bin/prompting-guides sort         # settle what a pass without a model left waiting
.venv/bin/prompting-guides classify [--batch] [openai | openai/subagents]
.venv/bin/prompting-guides blocks openai/subagents
.venv/bin/prompting-guides render
.venv/bin/prompting-guides target --model gpt-6.3-astra --env codex [--kind system]
.venv/bin/prompting-guides status
.venv/bin/prompting-guides uninstall    # stop the watcher, remove links; the pack stays
uv run pytest -q
```

`PROMPTING_GUIDES_PACK` overrides the pack location. Logs are in `~/Library/Logs/prompting-guides/`. Watcher state is in `~/Library/Application Support/prompting-guides/state.json`, with the last copy of each index and signal in `state-cache/` beside it.

### Optional paid review

Use `watch --no-model` to skip paid calls. For paid review, run `uv sync --extra classify` and configure a command that prints the Anthropic API key in `settings.toml` beside the watcher state.

To review only new text models, schedule `prompting-guides watch --review-new-models` with these settings.

```toml
[release_review]
key_command = ["your-secret-tool", "read", "anthropic-api-key"]
usd_per_model = 2
```

The first run excludes models already in the local catalog, including future edits to their guides. On a fresh install it excludes the initial catalog. For each new model, the example allows $2 in total for the two-pass review, later edits, retries and rewrite excerpts if configured. The watcher reserves the estimated maximum before each request and replaces it with the cost of the reported tokens when a response arrives. A lost response uses the full reservation. If the next request cannot fit, paid review stops for that model. Keep `release-reviews.json` with the watcher state to preserve these totals.

This mode skips full classification even if `[classification]` is set. The limit applies only to `watch --review-new-models`. Add `[classification]` for full classification without that limit on ordinary `watch` and `classify` runs. Either mode can use `[rewrite]` to select excerpts.

```toml
[classification]
key_command = ["your-secret-tool", "read", "anthropic-api-key"]

[rewrite]                                  # optional: build views/rewrite/ for a rewriting program
core = "/path/to/its/rewrite-rules.md"     # its rules for text prompts
image_core = "/path/to/its/image-rules.md" # and for image prompts
rules_version = 1                          # change it to judge every paragraph again
```

Editing the rules files leaves stored judgements in place; new and changed paragraphs are judged under the rules as they then stand.

The key is read into memory for each run and stored nowhere. Each request's token use is appended to `classification-usage.jsonl` in the same folder. Without a key or a Claude Code sign-in, undecided candidates stay out of the pack, labels that are already stored stay in use, and unlabelled pages listed in the manifest and newly recognized primary guides appear whole in the reading files.

### Full classification on a Claude subscription

Full classification can run through the [Claude Code](https://code.claude.com/docs/en/overview) command line (`claude -p`) instead of the API. The models, effort levels, prompts and schemas are the same. The requests count against the usage allowance of the claude.ai subscription that Claude Code is signed in to on that machine. No key and no `classify` extra are needed.

```toml
[classification]
route = "claude-code"   # default: "api", which needs key_command
workers = 4             # requests at a time; default 2
```

An `ANTHROPIC_API_KEY` in the environment is not passed on, so the requests can't go to the paid API. The Batch API isn't available on this route. The labels of one `classify` command are stored when all its pages have been asked about, so name a lab or pages to store a long run in parts; pages that already have current labels are skipped. `watch --review-new-models` always uses the API.

### Daily sorting run

A watcher that runs with `--review-new-models` or `--no-model` asks no model about new or changed links and passages: it flags the links and leaves the passages without labels. `prompting-guides sort` settles them:

- When nothing waits, it asks no model and changes nothing.
- Otherwise it makes a copy of the pack and runs an ordinary `watch` pass on the copy, with the route that `[classification]` sets. The pass also picks up what the labs have changed since the last one.
- The pack takes the result by a Git fast-forward if at least one waiting link or page was settled. A run that fails, settles nothing, or finds that another pass has changed the pack in the meantime leaves the pack as it was, says why in the log and exits with status 1. What a successful run could not settle waits for the next one.

On Linux, `systemd/` holds a user service and a timer that run it every day at 05:35 New York time, between two hourly passes that start at 17 minutes past. The service expects the repository in `~/Developer/prompting-guides` and keeps its state in `~/.local/state/prompting-guides-sort/`, apart from the watcher's. Put a `settings.toml` with the `[classification]` table above there, and the `[rewrite]` table if the watcher has one. Then install and check it:

```bash
systemctl --user link ~/Developer/prompting-guides/systemd/prompting-guides-sort.service
systemctl --user enable --now ~/Developer/prompting-guides/systemd/prompting-guides-sort.timer
systemctl --user start prompting-guides-sort.service     # run it now
journalctl --user -u prompting-guides-sort.service       # what each run did, or why it changed nothing
```

The timer runs without an open session only if lingering is on (`loginctl enable-linger`).

## Licence and copyright

The code is under the MIT licence. The guides belong to their labs: this repository holds only the page list and the downloader, never the pages. Each user's own install downloads the pages into a pack that stays on their machine.

## Used by

[Bitfluent](https://github.com/CitizenEldon/bitfluent), a Mac app that rewrites prompts for the model they go to, embeds this package to install and update its own copy of the pack, or uses the shared one at `~/.agents/skills/prompting-guides` when it exists. An embedding app can ship its builder's `ledger.json` and `classifications/` in `seed/` beside the manifest. A machine without a key then uses those answers for every page whose text matches, in place of the answers an earlier version brought. A shipped decision is the model's decision on an address, or a record that the address is gone or holds the same text as another page. It applies only once a page in the pack links to that address. It fills an address this machine has not decided, and a shipped model decision also replaces any decision for the same address that is dated earlier. Links, titles and descriptions that the builder's pack recorded don't reopen a shipped decision. A difference the builder's pack didn't record, either another title or description or another page linking to the address, leaves the shipped decision applied but flags the address for review. A shipped "gone" isn't applied at all to an address with such a difference, which stays undecided. If only the model list changed, a matching shipped decision clears the review flag when the builder and the app list the same model IDs for the lab and the builder has no pending review for that address.
