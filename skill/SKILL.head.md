---
name: prompting-guides
description: Official prompting guides from AI labs (Anthropic, OpenAI, Google, xAI, Meta, Alibaba Qwen, Moonshot Kimi, Z.ai GLM, DeepSeek, MiniMax and others), stored verbatim offline, with each model's reasoning-effort levels and image/video prompting guides. Use when writing, revising, reviewing or adapting a prompt, system prompt, agent instructions, skill or tool description for a specific model; when one model prompts another; or when choosing a model's reasoning effort.
---

# Prompting guides

The files under `views/` hold the passages AI labs publish about writing prompts, sorted by the model, the environment and the kind of prompt they apply to. Every passage is the lab's own text, unedited. The labs chose their words carefully: follow them as written, and quote them rather than paraphrase when you explain a recommendation. Do not fill gaps with general prompting folklore. Where a lab publishes no prompting guidance, tell the user so.

## How to use

1. Find the target in the tables below: the model under **Models**, and where the prompt will run under **Environments**. Leave the environment out for the API or a product that isn't listed. Product names that hide the model, such as ChatGPT's "Latest", are resolved under **Product aliases**.
2. Read in full, in parallel, the lab's general file, the model's file and the environment's file. Add the file under **By kind of prompt** for what you are writing: a system prompt, an instruction file or skill, a tool description, a brief for a subagent or another agent, or an image, video or audio prompt. When the environment's lab is not the model's lab, such as Claude in Antigravity, also read the environment's lab's file for that kind of prompt: it holds what the environment's maker says about its own rules, skills and agents. Paths are relative to this file. Each file ends with an `end of` line. A file in parts opens with a list of what each part holds: read its first part in full, then the parts that bear on what you are writing.
3. Tell the user which files you read. If you couldn't read one in full, say which.
4. Check the lab's page list, `<lab>/INDEX.md`, for a page marked "one task or feature" that matches what you are writing, such as a use-case guide or a guide to one product feature, and read it. Open the lab's pages themselves whenever you need more: the text around a passage, or API details.

Apply the guidance as written. When passages conflict, a passage for the model wins over one for the environment, and either wins over a general passage. Between passages equally specific, the one the lab dated later wins (`lab-date`, where the lab gives a date). A passage marked `models=`, `environments=` or `client=` applies only there.

For reasoning effort, read `views/effort.md` and the lab's effort file listed under **Reasoning effort**. Pick the lowest level that the lab's own guidance supports for the task, and tell the user which passage you followed.

When asked to revise a prompt, return the full revised prompt, then a short list of the changes and the guidance behind each. Keep the user's intent, facts and constraints; don't add requirements they didn't state.
