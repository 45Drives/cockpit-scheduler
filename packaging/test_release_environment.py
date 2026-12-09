import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"


def shell_join(argv):
    return " ".join(shlex.quote(a) for a in argv)


class PackageReleaseEnvironmentTests(unittest.TestCase):
    def run_make(self, makefile, *args):
        self.assertFalse((PACKAGING / ".env").exists(), "Do not load local credentials")
        env = os.environ.copy()
        for key in ("OS_PACKAGE_RELEASE", "MAKEFLAGS", "MFLAGS", "MAKELEVEL"):
            env.pop(key, None)
        return subprocess.run(
            ["make", "--no-print-directory", "-s", "-f", str(makefile), *args],
            cwd=PACKAGING,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        ).stdout.strip()

    def release_probe(self):
        command = shell_join([
            sys.executable,
            "-c",
            'import os; print(os.environ.get("OS_PACKAGE_RELEASE", "built_from_source"))',
        ])
        return "_qa_print_release: ; @" + command

    def test_deb_rules_export_release_through_build_make(self):
        for distro, release in (
            ("debian-bookworm", "bookworm"),
            ("debian-trixie", "trixie"),
            ("ubuntu-focal", "focal"),
            ("ubuntu-jammy", "jammy"),
        ):
            with self.subTest(distro=distro):
                command = "$(MAKE) " + shell_join([
                    "--no-print-directory", "-s", "-f", str(ROOT / "Makefile"),
                    "--eval", self.release_probe(), "_qa_print_release",
                ])
                actual = self.run_make(
                    PACKAGING / distro / "rules",
                    "--eval", "_qa_build_release: ; @" + command,
                    "_qa_build_release",
                )
                self.assertEqual(actual, release)

    def test_rpm_release_and_source_fallback(self):
        for release in (None, "el8", "el9"):
            with self.subTest(release=release):
                args = ["--eval", self.release_probe(), "_qa_print_release"]
                if release:
                    args.append("OS_PACKAGE_RELEASE=" + release)
                self.assertEqual(
                    self.run_make(ROOT / "Makefile", *args),
                    release or "built_from_source",
                )


if __name__ == "__main__":
    unittest.main()
