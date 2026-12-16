"""Documentation checks: .venv/bin/python -m unittest discover -s tests -p test_incident_runbook.py"""

import re
import shlex
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from tools.muse_client.cli import build_parser


ROOT = Path(__file__).resolve().parent.parent
RUNBOOK = ROOT / "docs/RUNBOOK.vi.md"
DOC = RUNBOOK.read_text(encoding="utf-8")


class IncidentRunbookTest(unittest.TestCase):
    def test_every_incident_has_symptom_cause_check_and_fix(self):
        expected = [f"A{i}" for i in range(1, 5)] + [
            f"B{i}" for i in range(5, 10)
        ] + [f"C{i}" for i in range(10, 16)]
        rows = re.findall(r"^\| ([ABC]\d+) \| (.*) \|$", DOC, re.MULTILINE)
        self.assertEqual([incident for incident, _ in rows], expected)
        self.assertEqual(
            DOC.count("| Mục | Triệu chứng | Nguyên nhân | Lệnh kiểm tra | Cách sửa |"),
            3,
        )
        for incident, row in rows:
            with self.subTest(incident=incident):
                fields = row.split(" | ")
                self.assertEqual(len(fields), 4)
                self.assertTrue(all(field.strip() for field in fields))
                self.assertIn("`", fields[2], "Check must include a command")

    def test_repo_links_scripts_and_cli(self):
        readme = (ROOT / "README.vi.md").read_text(encoding="utf-8")
        self.assertIn("](docs/RUNBOOK.vi.md)", readme)
        links = re.findall(r"\]\(((?:\.\./)?[\w/.-]+\.md(?:#[^)]+)?)\)", DOC)
        self.assertTrue(links)
        for link in links:
            with self.subTest(link=link):
                path, _, fragment = link.partition("#")
                target = RUNBOOK.parent / path
                self.assertTrue(target.is_file(), link)
                if fragment:
                    headings = re.findall(
                        r"^#+ (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE
                    )
                    anchors = [
                        re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
                        for heading in headings
                    ]
                    self.assertIn(fragment, anchors)
        sources = re.findall(
            r"(?:hooks/[\w-]+\.sh|windows-autostart\.ps1|requirements\.txt)", DOC
        )
        self.assertIn("hooks/recover-daemon.sh", sources)
        for source in set(sources):
            self.assertTrue((ROOT / source).is_file(), source)

        cli = re.findall(r"`?\.venv/bin/python -m tools\.muse_client ([^`\n]+)", DOC)
        self.assertTrue(cli)
        parser = build_parser()
        for command in set(cli):
            with self.subTest(command=command):
                argv = shlex.split(command)
                if "--help" in argv:
                    with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as result:
                        parser.parse_args(argv)
                    self.assertEqual(result.exception.code, 0)
                else:
                    self.assertTrue(callable(parser.parse_args(argv).func))

    def test_no_literal_addresses_or_credentials(self):
        ipv4 = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", DOC)
        self.assertLessEqual(set(ipv4), {"127.0.0.1"})
        self.assertNotRegex(DOC, r"(?i)(?<![\w:])(?:[0-9a-f]{0,4}:){2,}[0-9a-f]{0,4}(?![\w:])")
        self.assertNotRegex(DOC, r"(?<![\w-])[A-Za-z0-9_-]{43,}(?![\w-])")
        self.assertNotRegex(DOC, r"(?<![\w<])[A-HJ-NP-Z2-9]{8}(?![\w>])")
        self.assertNotRegex(DOC, r"(?i)\bBearer\s+[A-Za-z0-9_-]+")
        self.assertNotRegex(
            DOC, r"""(?:MUSE_UM_ACCOUNT_TOKEN|RELAY_(?:PANEL|INVOKE)_KEY)\s*=\s*['"]?[\w-]+"""
        )


if __name__ == "__main__":
    unittest.main()
