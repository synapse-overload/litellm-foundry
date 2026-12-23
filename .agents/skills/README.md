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
frontmatter, and run `uv run pytest tests/test_agent_skills.py`, which fails when
they differ.

- [failure-path-reviewer](failure-path-reviewer/SKILL.md): read-only review of
  interrupted, cancelled, or repeated operations.
- [verify-proxy-contract](verify-proxy-contract/SKILL.md): offline evidence for
  changes to the LiteLLM adapter and proxy accounting.

## The reviewer role

One role exists: `failure-path-reviewer`, an independent reviewer that
follows the skill of the same name in a fresh context. Implementation roles
would only repeat [`AGENTS.md`](../../AGENTS.md). Each agent has its own file
format, and only two of them can take away the tools to edit:

| Agent | File | Read-only by |
| --- | --- | --- |
| Claude Code | `.claude/agents/failure-path-reviewer.md` | its tools: `Read`, `Grep`, `Glob` |
| Copilot CLI | `.github/agents/failure-path-reviewer.agent.md` | its tools: `read`, `search` |
| Codex | `.codex/agents/failure-path-reviewer.toml` | its instructions only |

Without a shell it cannot run `git diff`, so pass it the diff or the commit
range. The three files share their name, description and instructions, which
`tests/test_agent_skills.py` checks.

The vendored `microsoft-foundry` skill is kept in
[`.agents/vendor/`](../vendor/README.md), where no agent loads it on its own.
