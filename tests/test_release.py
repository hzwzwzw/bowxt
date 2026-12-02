"""Release pins and installer fail-closed behavior, with no network/root writes."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from bowxt import __version__


ROOT = Path(__file__).resolve().parents[1]
BUILD_FILES = ("Dockerfile", "compose.yaml", "manage.sh", "uv.lock")


@unittest.skipUnless(all((ROOT / name).is_file() for name in BUILD_FILES),
                     "build contract checks require a full source checkout")
class ReleasePinsTests(unittest.TestCase):
    def test_release_version_is_consistent(self):
        project = (ROOT / "pyproject.toml").read_text()
        self.assertEqual(re.search(r'^version = "([^"]+)"', project, re.M)[1], __version__)
        self.assertIn(f"ARG BOWXT_VERSION={__version__}", (ROOT / "Dockerfile").read_text())
        self.assertIn(f"image: bowxt:{__version__}", (ROOT / "compose.yaml").read_text())
        self.assertIn(f"image_name=bowxt:{__version__}", (ROOT / "manage.sh").read_text())
        self.assertIn(f'\nname = "bowxt"\nversion = "{__version__}"', (ROOT / "uv.lock").read_text())
        self.assertIn(f"## {__version__} —", (ROOT / "CHANGELOG.md").read_text())

    def test_wechat_archive_version_and_hash_match_in_both_build_paths(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        compose = (ROOT / "compose.yaml").read_text()
        values = {name: re.search(rf"^ARG {name}=(.+)$", dockerfile, re.M)[1]
                  for name in ("WECHAT_URL", "WECHAT_VERSION", "WECHAT_SHA256")}
        for name, value in values.items():
            self.assertIn(f"{name}: {value}", compose)
        version = values["WECHAT_VERSION"]
        self.assertTrue(values["WECHAT_URL"].startswith("https://"))
        self.assertIn(f"/v{version}/WeChatLinux_{version}_x86_64.deb", values["WECHAT_URL"])
        self.assertRegex(values["WECHAT_SHA256"], r"^[a-f0-9]{64}$")


@unittest.skipUnless((ROOT / "scripts/install-wechat.sh").is_file(),
                     "installer tests require a full source checkout")
class WeChatInstallerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.package = self.root / "synthetic-package.deb"
        self.package.write_bytes(b"synthetic installer test bytes, not a real package")
        self.digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        self.marker = self.root / "installation-marker"
        self.download_marker = self.root / "download-marker"
        self.executable("id", 'printf "0\\n"\n')
        self.executable("curl", '''
            printf 'download\n' > "$TEST_DOWNLOAD_MARKER"
            while [[ $# -gt 0 ]]; do
              if [[ "$1" == --output ]]; then
                cp -- "$TEST_DEB_SOURCE" "$2"
                exit 0
              fi
              shift
            done
            exit 2
        ''')
        self.executable("dpkg-deb", 'printf "%s\\n" "$TEST_PACKAGE_VERSION"\n')
        self.executable("apt-get", 'printf "%s\\n" "${@: -1}" > "$TEST_INSTALL_MARKER"\n')
        self.executable("dpkg-query", 'printf "%s" "$TEST_PACKAGE_VERSION"\n')

    def executable(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        path.chmod(0o755)

    def install(self, **overrides):
        environment = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                           WECHAT_URL="https://example.invalid/versioned-wechat.deb",
                           WECHAT_SHA256=self.digest, WECHAT_VERSION="4.1.1.8",
                           TEST_DEB_SOURCE=str(self.package), TEST_PACKAGE_VERSION="4.1.1.8",
                           TEST_INSTALL_MARKER=str(self.marker), TEST_DOWNLOAD_MARKER=str(self.download_marker))
        environment.update(overrides)
        return subprocess.run(["bash", str(ROOT / "scripts/install-wechat.sh")],
                              env=environment, capture_output=True, text=True, timeout=5)

    def test_matching_hash_and_package_version_install_and_clean_up(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        installed_path = Path(self.marker.read_text().strip())
        self.assertFalse(installed_path.exists())
        self.assertFalse(installed_path.parent.exists())

    def test_modified_download_fails_before_installation(self):
        result = self.install(WECHAT_SHA256="0" * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertIn("do not bypass verification", result.stderr)
        self.assertFalse(self.marker.exists())

    def test_wrong_package_version_fails_before_installation(self):
        result = self.install(TEST_PACKAGE_VERSION="4.1.99.1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("package version mismatch", result.stderr)
        self.assertFalse(self.marker.exists())

    def test_insecure_url_or_invalid_pin_fails_before_download(self):
        for overrides in ({"WECHAT_URL": "http://example.invalid/latest.deb"},
                          {"WECHAT_SHA256": "not-a-valid-pin"}):
            with self.subTest(overrides=overrides):
                result = self.install(**overrides)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(self.marker.exists())
                self.assertFalse(self.download_marker.exists())
