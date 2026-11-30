---
name: prompting-guides
description: Official prompting guides from AI labs (Anthropic, OpenAI, Google, xAI, Meta, Alibaba Qwen, Moonshot Kimi, Z.ai GLM, DeepSeek, MiniMax and others), stored verbatim offline, with each model's reasoning-effort levels and image/video prompting guides. Use when writing, revising, reviewing or adapting a prompt, system prompt, agent instructions, skill or tool description for a specific model; when one model prompts another; or when choosing a model's reasoning effort.
---

# Prompting guides

Every file under this folder is a lab's own page, downloaded unedited. The labs chose their words carefully: follow them as written, and quote them rather than paraphrase when you explain a recommendation. Do not fill gaps with general prompting folklore. Where a lab publishes no prompting guide, say so.

## How to use

1. Identify the target: the lab, the exact model, and the environment the prompt will run in (chat app, API, a coding agent such as Claude Code, Codex or Antigravity, or image/video generation). Product names that hide the model, such as ChatGPT's "Latest", are resolved under **Product aliases** below.
2. Open the lab's `INDEX.md` (listed under **Labs**) and read in full:
   - the lab's general pages (`models` = all), skipping pages for other environments;
   - every page listing the target model;
   - pages whose **Surfaces** match where the prompt will run.
   Paths are relative to this file. Read each page fully before writing; they are long because they're complete.
3. Apply the guidance. When the lab's pages conflict, the more specific page (model, then environment) wins over the general one, and the newer one wins over the older.
4. For reasoning effort, use **Models and reasoning effort**: pick the lowest level the lab's own guidance supports for the task, and say which page you followed.
5. Each page's source URL and fetch date are in `index.json`. If you're online and a page matters a lot or looks out of date, you may check the source; prefer the downloaded copy otherwise.

When asked to revise a prompt, return the full revised prompt, then a short list of the changes and the guidance behind each. Keep the user's intent, facts and constraints; don't add requirements they didn't state.
