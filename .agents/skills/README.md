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

## Vendored: microsoft-foundry

Do not edit this skill by hand. To update it, replace its folder with the
upstream copy and update this file.

Copilot CLI and Codex load it on their own, and its description covers much of
what this repository is about: quota, capacity, deployments, RBAC (role-based
access control). For this repository's own account, prefer `uv run foundry`,
which keeps the firewall journal and never prints keys. Claude Code has no entry
for it.

- Source: <https://github.com/microsoft/azure-skills>, under
  `.github/plugins/azure-skills/skills/microsoft-foundry`
- Version: 1.2.40 (from its `SKILL.md`), installed 2026-12-13
- License: MIT (Massachusetts Institute of Technology license), reproduced below

The skill tells agents to run its `scripts/check-and-setup-dependencies` script
first. That script requires the Azure Developer CLI (command-line interface) and
installs its `microsoft.foundry` and `azure.ai.evaluations` extensions if they
are missing.

```text
MIT License

Copyright 2025 (c) Microsoft Corporation.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE
```
