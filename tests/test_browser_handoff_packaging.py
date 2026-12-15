import json
from pathlib import Path
import tempfile
import unittest

from app.browser_handoff.packaging import (
    NATIVE_HOST_NAME,
    SHIPPING_EXTENSION_FILES,
    extension_folder_path,
    extension_id_from_key,
    extension_id_from_manifest,
    native_host_manifest,
)


ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension" / "ConduitBrowserHandoff"
PINNED_EXTENSION_ID = "gbfkiojnaidaamihoaikgddkcmfeafma"


class BrowserHandoffPackagingTests(unittest.TestCase):
    def test_pinned_manifest_key_derives_expected_extension_id(self):
        manifest_path = EXTENSION / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertIn("key", manifest)
        self.assertEqual(extension_id_from_key(manifest["key"]), PINNED_EXTENSION_ID)
        self.assertEqual(extension_id_from_manifest(manifest_path), PINNED_EXTENSION_ID)

        with self.assertRaises(ValueError):
            extension_id_from_key("not-valid-base64!")
        with self.assertRaises(ValueError):
            native_host_manifest("invalid-id")

    def test_native_host_manifest_uses_exact_origin_and_relative_host(self):
        manifest = native_host_manifest(PINNED_EXTENSION_ID)
        self.assertEqual(manifest, {
            "name": NATIVE_HOST_NAME,
            "description": "Conduit local browser-handoff host",
            "path": "ConduitBrowserHost.exe",
            "type": "stdio",
            "allowed_origins": [f"chrome-extension://{PINNED_EXTENSION_ID}/"],
        })

    def test_extension_folder_resolution_prefers_installed_then_staged_then_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            source = repo / "extension" / "ConduitBrowserHandoff"
            staged = repo / "build" / "browser-handoff-extension"
            pf = root / "ProgramFiles"
            installed = pf / "Conduit" / "BrowserHandoff" / "extension"

            self.assertEqual(
                extension_folder_path(
                    frozen=True,
                    executable=pf / "Conduit" / "Conduit.exe",
                    program_files=pf,
                    repo_root=repo,
                ),
                installed,
            )
            self.assertEqual(
                extension_folder_path(frozen=False, program_files=pf, repo_root=repo),
                source,
            )
            staged.mkdir(parents=True)
            self.assertEqual(
                extension_folder_path(frozen=False, program_files=pf, repo_root=repo),
                staged,
            )
            installed.mkdir(parents=True)
            self.assertEqual(
                extension_folder_path(frozen=False, program_files=pf, repo_root=repo),
                installed,
            )

    def test_host_updater_rebuilds_to_unique_path_and_preserves_registration_origins(self):
        updater = ROOT / "scripts" / "update_browser_handoff_dev.ps1"
        self.assertTrue(updater.is_file(), "both PCs need a native-host rebuild command")
        script = updater.read_text(encoding="utf-8")
        for required in (
            "BuildOnly",
            "NewGuid",
            "build_browser_host.ps1",
            "allowed_origins",
            "Copy-Item",
            "$Manifest.path =",
            "build_browser_extension.ps1",
        ):
            self.assertIn(required, script)
        self.assertNotIn("ConduitBrowserHost.spec", script)
        self.assertNotIn("Stop-Process", script)
        self.assertNotIn("Remove-Item", script)

    def test_shipping_manifest_and_popup_are_present_without_diagnostic_probe(self):
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["action"]["default_popup"], "popup.html")
        self.assertTrue((EXTENSION / "popup.html").is_file())
        self.assertTrue((EXTENSION / "popup.js").is_file())
        for filename in SHIPPING_EXTENSION_FILES:
            self.assertTrue((EXTENSION / filename).is_file(), filename)
        self.assertFalse(any("probe" in path.name.lower() for path in EXTENSION.glob("*.js")))

    def test_dev_build_script_excludes_tests_and_writes_utf8_no_bom_manifest(self):
        script = (ROOT / "scripts" / "build_browser_extension.ps1").read_text(encoding="utf-8")

        self.assertIn("ConduitBrowserHandoff-dev.zip", script)
        self.assertIn("ManifestOutputPath", script)
        self.assertIn("SkipZip", script)
        self.assertIn("UTF8Encoding]::new($false)", script)
        self.assertIn("manifest.json", script)
        self.assertIn("tests", script)
        self.assertIn("ConduitBrowserHandoff", script)

    def test_native_cpp_host_build_and_dev_registration_scripts_exist(self):
        self.assertFalse((ROOT / "ConduitBrowserHost.spec").exists())
        build_host = (ROOT / "scripts" / "build_browser_host.ps1").read_text(encoding="utf-8")
        registration = (ROOT / "scripts" / "register_browser_handoff_dev.ps1").read_text(encoding="utf-8")

        self.assertIn("/guard:cf", build_host)
        self.assertIn("/GUARD:CF", build_host)
        self.assertIn("0x4000", build_host)
        self.assertIn("kernel32.lib", build_host)
        self.assertIn("ValidatePattern", registration)
        self.assertIn("chrome-extension://", registration)
        self.assertIn("build_browser_host.ps1", registration)
