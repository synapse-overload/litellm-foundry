"""The shared agent skills, and the entries that let Claude Code find them.

Copilot CLI and Codex read ``.agents/skills`` themselves; Claude Code reads only
``.claude/skills``. Each entry there repeats a shared skill's name and
description, which decide when an agent uses it, so the two must not drift.
"""

from pathlib import Path
import re
import tomllib
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / ".agents" / "skills"
CLAUDE = ROOT / ".claude" / "skills"

# From the Agent Skills format that all three agents read.
NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
MAXIMUM_NAME = 64
MAXIMUM_DESCRIPTION = 1024


def skills(folder: Path) -> dict[str, Path]:
    return {path.parent.name: path for path in sorted(folder.glob("*/SKILL.md"))}


def frontmatter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    opening, header, _ = text.split("---\n", 2)
    if opening:
        raise AssertionError(f"{path} must start with its frontmatter.")
    values = yaml.safe_load(header)
    assert isinstance(values, dict)
    return values


class AgentSkillTests(unittest.TestCase):
    def test_every_skill_is_named_and_described_as_the_format_requires(self):
        for folder, path in {**skills(SHARED), **skills(CLAUDE)}.items():
            with self.subTest(path.relative_to(ROOT).as_posix()):
                values = frontmatter(path)
                name, description = values.get("name"), values.get("description")
                self.assertEqual(name, folder)
                assert isinstance(name, str) and isinstance(description, str)
                self.assertRegex(name, NAME)
                self.assertLessEqual(len(name), MAXIMUM_NAME)
                self.assertTrue(description.strip())
                self.assertLessEqual(len(description), MAXIMUM_DESCRIPTION)

    def test_claude_code_finds_every_project_skill_as_the_others_do(self):
        shared = set(skills(SHARED))
        self.assertEqual(set(skills(CLAUDE)), shared)

        for name in sorted(shared):
            with self.subTest(name):
                entry = skills(CLAUDE)[name]
                self.assertEqual(frontmatter(entry), frontmatter(skills(SHARED)[name]))
                # The entry only points to the shared instructions.
                links = re.findall(r"\]\(([^)]+)\)", entry.read_text("utf-8"))
                self.assertEqual(
                    [(entry.parent / link).resolve() for link in links],
                    [skills(SHARED)[name].resolve()],
                )

    def test_the_index_lists_every_skill(self):
        index = (SHARED / "README.md").read_text(encoding="utf-8")
        for name in skills(SHARED):
            with self.subTest(name):
                self.assertIn(name, index)

    def test_the_reviewer_role_is_the_same_for_every_agent(self):
        roles = {
            "claude": frontmatter(ROOT / ".claude/agents/failure-path-reviewer.md"),
            "copilot": frontmatter(
                ROOT / ".github/agents/failure-path-reviewer.agent.md"
            ),
            "codex": tomllib.loads(
                (ROOT / ".codex/agents/failure-path-reviewer.toml").read_text("utf-8")
            ),
        }
        for agent, role in roles.items():
            with self.subTest(agent):
                self.assertEqual(role["name"], "failure-path-reviewer")
                self.assertEqual(role["description"], roles["claude"]["description"])
        # Where an agent's tools can be limited, they allow no edits and no shell.
        self.assertEqual(roles["claude"]["tools"], "Read, Grep, Glob")
        self.assertEqual(roles["copilot"]["tools"], ["read", "search"])

        skill = ".agents/skills/failure-path-reviewer/SKILL.md"
        self.assertTrue((ROOT / skill).is_file())
        bodies = [
            (ROOT / ".claude/agents/failure-path-reviewer.md").read_text("utf-8"),
            (ROOT / ".github/agents/failure-path-reviewer.agent.md").read_text("utf-8"),
            str(roles["codex"]["developer_instructions"]),
        ]
        for body in bodies:
            self.assertIn(skill, body)


if __name__ == "__main__":
    unittest.main()
