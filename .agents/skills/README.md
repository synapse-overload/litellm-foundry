# Project skills

Skills are procedures an agent loads when a task calls for them, in the open
Agent Skills format: a folder with a `SKILL.md` whose `name` and `description`
decide when it is used. Rules that apply to every change belong in
[`AGENTS.md`](../../AGENTS.md), which all three agents used here read.

| Agent | Reads skills from |
| --- | --- |
| GitHub Copilot CLI | `.agents/skills/` |
| OpenAI Codex CLI | `.agents/skills/` |
| Claude Code | `.claude/skills/` only |

Checked on 2026-12-18 with Copilot CLI 1.0.128 (`copilot skill list`), Codex CLI
0.177.3 and Claude Code 2.1.352. For Claude Code, each skill has a short entry
in `.claude/skills/` that repeats its `name` and `description` and points here.
A symbolic link would need developer mode on Windows, and Git checks links out
as plain text files without it.

To add or change a skill, edit it here, give the Claude Code entry the same
frontmatter, and run `uv run test tests.test_agent_skills`, which fails when
they differ.

- [failure-path-reviewer](failure-path-reviewer/SKILL.md): read-only review of
  interrupted, cancelled, or repeated operations.
- [verify-proxy-contract](verify-proxy-contract/SKILL.md): offline evidence for
  changes to the LiteLLM adapter and proxy accounting.

The vendored `microsoft-foundry` skill is kept in
[`.agents/vendor/`](../vendor/README.md), where no agent loads it on its own.
