"""The Playwright dependency step survives a broken apt mirror (no network: fake sudo/node)."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "install-playwright-deps.sh"


class InstallPlaywrightDepsTest(unittest.TestCase):
    def run_script(self, *, apt_ok_on: int, launches: bool, required: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "apt/sources.list.d").mkdir(parents=True)
            (root / "apt/sources.list").write_text("deb http://archive.ubuntu.com/ubuntu jammy main\n")
            bins = root / "bin"
            bins.mkdir()
            count = root / "count"
            fakes = {
                # sudo runs sed for real and counts the install-deps attempts
                "sudo": f'[ "$1" = sed ] && exec "$@"\necho x >> {count}\n'
                f'[ "$(wc -l < {count})" -ge {apt_ok_on} ]\n',
                "node": "exit 0\n" if launches else "exit 1\n",
            }
            for name, body in fakes.items():
                path = bins / name
                path.write_text("#!/bin/sh\n" + body)
                path.chmod(path.stat().st_mode | stat.S_IXUSR)
            env = {
                **os.environ,
                "PATH": f"{bins}:{os.environ['PATH']}",
                "PLAYWRIGHT_DEPS_PAUSE": "0",
                "PLAYWRIGHT_APT_DIR": str(root / "apt"),
                "PLAYWRIGHT_DEPS_REQUIRED": "1" if required else "0",
            }
            result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
            return result, len(count.read_text().split()), (root / "apt/sources.list").read_text()

    def test_healthy_mirror_installs_once_and_keeps_the_sources(self):
        result, tries, sources = self.run_script(apt_ok_on=1, launches=False)
        self.assertEqual((result.returncode, tries), (0, 1))
        self.assertIn("archive.ubuntu.com", sources)

    @unittest.skipUnless(os.uname().sysname == "Linux", "GNU sed -i")
    def test_a_failed_attempt_switches_the_mirror_and_retries(self):
        result, tries, sources = self.run_script(apt_ok_on=2, launches=False)
        self.assertEqual((result.returncode, tries), (0, 2))
        self.assertIn("azure.archive.ubuntu.com", sources)

    def test_apt_down_continues_only_when_chromium_launches(self):
        self.assertEqual(self.run_script(apt_ok_on=9, launches=True)[0].returncode, 0)
        self.assertEqual(self.run_script(apt_ok_on=9, launches=False)[0].returncode, 1)
        self.assertEqual(self.run_script(apt_ok_on=9, launches=True, required=True)[0].returncode, 1)


if __name__ == "__main__":
    unittest.main()
