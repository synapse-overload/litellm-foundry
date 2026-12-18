# Vendored agent skills

Third-party skills kept outside the folders that agents scan, so that none
loads them on its own. To use one, ask the agent to read its `SKILL.md`.

`microsoft-foundry` describes itself as being for quota, capacity, deployments
and RBAC (role-based access control), which is most of what this repository
is about, and its mandatory first step installs Azure Developer CLI
(command-line interface) extensions. Loaded automatically, it ran during a
code review. For this repository's own account, `uv run foundry` comes first:
it keeps the firewall journal and never prints keys.

## microsoft-foundry

Do not edit this skill by hand. To update it, replace its folder with the
upstream copy and update this file.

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
