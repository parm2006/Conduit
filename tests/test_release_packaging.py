import tempfile
import unittest
from pathlib import Path
import platform
import hashlib
import subprocess
import struct
import sys

from app.version import (
    FILE_VERSION,
    FILE_VERSION_STRING,
    NSIS_LICENSE_URL,
    NSIS_SOURCE_URL,
    PRODUCT_VERSION,
    PYINSTALLER_LICENSE_URL,
    PYINSTALLER_SOURCE_URL,
    RELEASE_SOURCE_URL,
    SOURCE_URL,
)
from scripts.generate_third_party_notices import (
    RELEASE_DISTRIBUTIONS,
    generate_notices,
)


class FakeMetadata:
    def __init__(self, values):
        self.values = values

    def get(self, name, default=None):
        return self.values.get(name, default)

    def get_all(self, name):
        value = self.values.get(name)
        return value if isinstance(value, list) else None


class FakeDistribution:
    def __init__(self, root, name, *, license_text="MIT", source=True):
        self.root = Path(root)
        self.version = "1.2.3"
        values = {
            "Name": name,
            "License": license_text,
            "Home-page": "https://example.invalid/source" if source else None,
        }
        self.metadata = FakeMetadata(values)
        self.files = [Path(f"{name}-1.2.3.dist-info/LICENSE")]
        path = self.locate_file(self.files[0])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{name} license body", encoding="utf-8")

    def locate_file(self, relative):
        return self.root / relative


class ReleaseMetadataTests(unittest.TestCase):
    def test_product_and_tool_metadata_is_canonical(self):
        self.assertEqual(PRODUCT_VERSION, "7.3.5")
        self.assertEqual(FILE_VERSION, (7, 3, 5, 0))
        self.assertEqual(FILE_VERSION_STRING, "7.3.5.0")
        self.assertEqual(SOURCE_URL, "https://github.com/parm2006/Conduit")
        self.assertEqual(
            RELEASE_SOURCE_URL,
            "https://github.com/parm2006/Conduit/tree/v7.3.5",
        )
        for value in (
            PYINSTALLER_LICENSE_URL,
            PYINSTALLER_SOURCE_URL,
            NSIS_LICENSE_URL,
            NSIS_SOURCE_URL,
        ):
            self.assertTrue(value.startswith("https://"))

    def test_release_inventory_names_exact_installed_distributions(self):
        self.assertEqual(
            RELEASE_DISTRIBUTIONS,
            tuple(sorted(RELEASE_DISTRIBUTIONS, key=str.casefold)),
        )
        self.assertIn("PyInstaller", RELEASE_DISTRIBUTIONS)
        self.assertIn("Pillow", RELEASE_DISTRIBUTIONS)
        self.assertIn("pywin32", RELEASE_DISTRIBUTIONS)
        self.assertIn("customtkinter", RELEASE_DISTRIBUTIONS)

    def test_notice_generation_is_deterministic_and_omits_private_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            distributions = {
                name: FakeDistribution(root, name)
                for name in ("Zulu", "alpha")
            }
            factory = lambda name: distributions[name]

            first = generate_notices(
                ("Zulu", "alpha"),
                distribution_factory=factory,
            )
            second = generate_notices(
                ("alpha", "Zulu"),
                distribution_factory=factory,
            )

        self.assertEqual(first, second)
        self.assertLess(first.index("alpha 1.2.3"), first.index("Zulu 1.2.3"))
        self.assertNotIn(str(root), first)
        self.assertIn("alpha license body", first)
        self.assertIn(NSIS_SOURCE_URL, first)
        self.assertIn(f"Python {platform.python_version()} runtime", first)
        self.assertIn("Tcl/Tk runtime", first)

    def test_notice_generation_names_bundled_assets_and_exact_licenses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            customtkinter = FakeDistribution(root, "customtkinter")
            customtkinter.metadata.values["License"] = (
                "Creative Commons Zero v1.0 Universal"
            )
            notice = generate_notices(
                ("customtkinter",),
                distribution_factory=lambda name: customtkinter,
            )

        self.assertIn("Conduit is licensed under GPL-3.0-only.", notice)
        self.assertIn("Declared license: MIT", notice)
        self.assertNotIn("Declared license: Creative Commons Zero", notice)
        self.assertIn("Roboto Regular and Roboto Medium", notice)
        self.assertIn("Copyright 2011 Google Inc.", notice)
        self.assertIn("Apache License 2.0", notice)
        self.assertIn("NSIS LZMA module", notice)
        self.assertIn("Common Public License 1.0", notice)
        self.assertIn("special linking exception", notice)

    def test_notice_generation_fails_closed_without_license_or_source(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_license = FakeDistribution(directory, "missing")
            missing_license.files = []
            with self.assertRaises(ValueError):
                generate_notices(
                    ("missing",),
                    distribution_factory=lambda name: missing_license,
                )

        with tempfile.TemporaryDirectory() as directory:
            missing_source = FakeDistribution(
                directory,
                "missing",
                source=False,
            )
            with self.assertRaises(ValueError):
                generate_notices(
                    ("missing",),
                    distribution_factory=lambda name: missing_source,
                )


class PyInstallerSpecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]

    def test_canonical_spec_is_unignored(self):
        ignore = (self.root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.spec", ignore)
        self.assertIn("!Conduit.spec", ignore)

    def test_spec_builds_onedir_windowed_bundle_with_pruned_tcl_data(self):
        spec = (self.root / "Conduit.spec").read_text(encoding="utf-8")
        required = (
            "run.py",
            "exclude_binaries=True",
            'name="Conduit"',
            "COLLECT(",
            'name=f"Conduit-v{PRODUCT_VERSION}"',
            "console=False",
            "app_icon.ico",
            "app/assets",
            "LICENSE",
            "THIRD_PARTY_NOTICES.txt",
            "version=",
            "_keep_bundled_data",
            '"tzdata"',
            '"images"',
            'startswith("en")',
        )
        for marker in required:
            with self.subTest(marker=marker):
                self.assertIn(marker, spec)
        self.assertNotIn("encoding", spec.split("_keep_bundled_data", 1)[1].split("pyz =", 1)[0])

    def test_spec_includes_firewall_and_pywin32_hidden_imports(self):
        spec = (self.root / "Conduit.spec").read_text(encoding="utf-8")
        for module in (
            'collect_submodules("app")',
            "app.configured_networks",
            "app.network_watcher",
            "app.firewall_helper",
            "app.windows_firewall",
            "win32clipboard",
            "win32com.client",
            "win32com.shell.shell",
            "win32file",
            "win32gui",
            "win32pipe",
            "win32security",
            "win32ts",
            "win32ui",
            "pythoncom",
            "pywintypes",
            "win32api",
            "win32event",
            "win32process",
        ):
            with self.subTest(module=module):
                self.assertIn(module, spec)


class FrozenBundleVerificationTests(unittest.TestCase):
    def _populate_internal(self, internal_dir: Path) -> None:
        from scripts.verify_frozen_bundle import REQUIRED_WIN32_PYDS

        (internal_dir / "win32").mkdir(parents=True, exist_ok=True)
        for name in REQUIRED_WIN32_PYDS:
            (internal_dir / "win32" / name).write_bytes(b"pyd")
        (internal_dir / "blake3").mkdir(parents=True, exist_ok=True)
        (internal_dir / "blake3" / "blake3.cp314-win_amd64.pyd").write_bytes(b"pyd")
        (internal_dir / "cryptography").mkdir(parents=True, exist_ok=True)
        (internal_dir / "app" / "bin").mkdir(parents=True, exist_ok=True)
        (internal_dir / "app" / "bin" / "conduit_streamer.dll").write_bytes(b"dll")
        (internal_dir / "app" / "assets").mkdir(parents=True, exist_ok=True)
        (internal_dir / "app" / "assets" / "app_icon.ico").write_bytes(b"ico")
        (internal_dir / "app" / "BUILD_COMMIT.txt").write_text("898ad7b", encoding="utf-8")

    def _write_toc(self, toc_path: Path, modules: set[str]) -> None:
        lines = [f"('{name}', 'C:/fake/{name}.py', 'PYMODULE')," for name in sorted(modules)]
        toc_path.write_text("\n".join(lines), encoding="utf-8")

    def test_verify_frozen_bundle_passes_when_complete(self):
        from scripts.verify_frozen_bundle import (
            expected_app_modules,
            expected_lazy_modules,
            verify_frozen_bundle,
        )

        root = Path(__file__).resolve().parents[1]
        modules = expected_app_modules(root) | expected_lazy_modules()
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            internal_dir = tmp / "_internal"
            self._populate_internal(internal_dir)
            toc_path = tmp / "PYZ-00.toc"
            self._write_toc(toc_path, modules)
            summary = verify_frozen_bundle(toc_path, internal_dir, repo_root=root)
        self.assertGreater(summary["app_modules"], 50)
        self.assertGreater(summary["lazy_modules"], 10)

    def test_verify_frozen_bundle_rejects_missing_app_module_and_win32_pyd(self):
        from scripts.verify_frozen_bundle import (
            expected_app_modules,
            expected_lazy_modules,
            verify_frozen_bundle,
        )

        root = Path(__file__).resolve().parents[1]
        modules = (expected_app_modules(root) | expected_lazy_modules()) - {"app.server"}
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            internal_dir = tmp / "_internal"
            self._populate_internal(internal_dir)
            (internal_dir / "win32" / "win32clipboard.pyd").unlink()
            toc_path = tmp / "PYZ-00.toc"
            self._write_toc(toc_path, modules)
            with self.assertRaises(RuntimeError) as ctx:
                verify_frozen_bundle(toc_path, internal_dir, repo_root=root)
        self.assertIn("app.server", str(ctx.exception))
        self.assertIn("win32clipboard.pyd", str(ctx.exception))

    def test_verify_frozen_bundle_rejects_missing_or_corrupt_build_commit(self):
        from scripts.verify_frozen_bundle import (
            expected_app_modules,
            expected_lazy_modules,
            verify_frozen_bundle,
        )

        root = Path(__file__).resolve().parents[1]
        modules = expected_app_modules(root) | expected_lazy_modules()
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            internal_dir = tmp / "_internal"
            self._populate_internal(internal_dir)
            toc_path = tmp / "PYZ-00.toc"
            self._write_toc(toc_path, modules)
            (internal_dir / "app" / "BUILD_COMMIT.txt").write_text("INVALID", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                verify_frozen_bundle(toc_path, internal_dir, repo_root=root)
            self.assertIn("BUILD_COMMIT.txt", str(ctx.exception))
            (internal_dir / "app" / "BUILD_COMMIT.txt").unlink()
            with self.assertRaises(RuntimeError) as ctx:
                verify_frozen_bundle(toc_path, internal_dir, repo_root=root)
            self.assertIn("BUILD_COMMIT.txt", str(ctx.exception))


class NsisInstallerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]
        cls.script = (cls.root / "installer" / "Conduit.nsi").read_text(
            encoding="utf-8"
        )
        cls.lower = cls.script.casefold()

    def test_installer_requires_admin_and_rejects_silent_install(self):
        self.assertIn("RequestExecutionLevel admin", self.script)
        self.assertIn("IfSilent", self.script)
        self.assertIn("Silent installation is not supported", self.script)
        self.assertIn("SetErrorLevel", self.script)
        self.assertIn("Quit", self.script)

    def test_firewall_consent_is_explicit_and_before_file_copy(self):
        self.assertIn("Page custom FirewallConsentPage", self.script)
        self.assertIn("Yes - Continue", self.script)
        self.assertIn("No - Cancel installation", self.script)
        self.assertIn("Allow LocalSubnet connections on Private, Domain, and Public networks", self.script)
        self.assertIn("disable only that exact executable", self.script)
        self.assertLess(
            self.script.index("Page custom FirewallConsentPage"),
            self.script.index('File "..\\dist\\Conduit-v${PRODUCT_VERSION}\\Conduit.exe"'),
        )
        self.assertIn("Function FirewallConsentNo", self.script)
        self.assertIn("!define MUI_CUSTOMFUNCTION_ABORT OnUserAbort", self.script)
        self.assertIn("Function OnUserAbort", self.script)

    def test_upgrade_auto_reopens_conduit_and_guards_duplicate_launch(self):
        on_success = self.script.split("Function .onInstSuccess\n", 1)[1].split("FunctionEnd", 1)[0]
        self.assertIn('${If} $InstallComplete == "1"', on_success)
        self.assertIn('${AndIf} $ExistingInstallState == "upgrade"', on_success)
        self.assertIn("!insertmacro ClearPyInstallerEnv", on_success)
        self.assertIn("Local\\ConduitShowWindow", on_success)
        self.assertIn("Local\\ConduitAppRunning", on_success)
        self.assertIn('nsExec::ExecToStack \'"$SYSDIR\\schtasks.exe" /Run /TN "$StartupTaskName"\'', on_success)
        theme = (self.root / "installer" / "WizardTheme.nsh").read_text(encoding="utf-8")
        finish_fn = theme.split("Function Finish\n", 1)[1].split("FunctionEnd", 1)[0]
        self.assertIn('${If} $ExistingInstallState == "upgrade"', finish_fn)
        self.assertIn("Conduit is updated", finish_fn)
        self.assertIn("reopen automatically", finish_fn)
        launcher = (self.root / "installer" / "ConduitLauncher.nsi").read_text(encoding="utf-8")
        self.assertIn("Local\\ConduitAppRunning", launcher)
        self.assertIn("Sleep 250", launcher)

    def test_firewall_consent_no_is_terminal_for_the_installer_run(self):
        no_handler = self.script[
            self.script.index("Function FirewallConsentNo"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function FirewallConsentNo"),
            )
        ]
        yes_handler = self.script[
            self.script.index("Function FirewallConsentYes"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function FirewallConsentYes"),
            )
        ]

        self.assertIn('StrCpy $FirewallConsentGranted "denied"', no_handler)
        self.assertIn(
            "EnableWindow $FirewallConsentYesButton 0",
            no_handler,
        )
        self.assertIn(
            "EnableWindow $FirewallConsentNoButton 0",
            no_handler,
        )
        self.assertNotIn("MessageBox", no_handler)
        self.assertIn("Pop $0", no_handler)
        self.assertIn(
            "SendMessage $HWNDPARENT ${WM_COMMAND} 2 0",
            no_handler,
        )
        self.assertNotIn("${WM_CLOSE}", no_handler)
        self.assertNotIn("Quit", no_handler)
        self.assertIn(
            '${If} $FirewallConsentGranted == "denied"',
            yes_handler,
        )
        self.assertIn("Pop $0", yes_handler)
        self.assertIn("Return", yes_handler)

    def test_installer_shortcuts_explicitly_use_packaged_conduit_icon(self):
        desktop_shortcut = (
            'CreateShortCut "$DESKTOP\\Conduit.lnk" '
            '"$INSTDIR\\ConduitLauncher.exe" "" "$INSTDIR\\Conduit.exe" 0'
        )
        start_menu_shortcut = (
            'CreateShortCut "$SMPROGRAMS\\Conduit.lnk" '
            '"$INSTDIR\\ConduitLauncher.exe" "" "$INSTDIR\\Conduit.exe" 0'
        )

        self.assertIn(desktop_shortcut, self.script)
        self.assertIn(start_menu_shortcut, self.script)
        self.assertGreaterEqual(
            self.script.count('Delete "$SMPROGRAMS\\Conduit.lnk"'),
            2,
        )

    def test_searchable_launcher_is_installed_and_removed_in_every_cleanup_path(self):
        self.assertIn('File "..\\dist\\ConduitLauncher.exe"', self.script)
        for name in ('CleanupPartialInstall', 'CleanupUpgradeRemnants', 'CleanupTransactionFiles'):
            body = self.script.split('Function ' + name + '\n', 1)[1].split('FunctionEnd', 1)[0]
            self.assertIn('Delete "$INSTDIR\\ConduitLauncher.exe"', body)
        uninstall = self.script.split('Section "Uninstall"', 1)[1]
        self.assertIn('Delete "$INSTDIR\\ConduitLauncher.exe"', uninstall)
        launcher = (Path(__file__).resolve().parents[1] / 'installer' / 'ConduitLauncher.nsi').read_text()
        self.assertIn('RequestExecutionLevel user', launcher)
        self.assertIn('Local\\ConduitShowWindow', launcher)
        self.assertIn('OpenEventW', launcher)
        self.assertIn('SetEvent', launcher)
        self.assertIn('ReadRegStr $0 HKLM "Software\\Conduit" "LaunchTaskName"', launcher)
        self.assertIn('/Run /TN "$0"', launcher)
        self.assertIn('SetErrorLevel 3', launcher)
        self.assertNotIn('/Create', launcher)
        # The native NSIS Startup page sets $StartupHelperMode and runs headless before shortcuts are made.
        self.assertNotIn('--conduit-startup-helper setup', self.script)
        self.assertIn('Page custom StartupOptionsPage StartupOptionsLeave', self.script)
        self.assertIn('StrCpy $StartupHelperMode "configured"', self.script)
        self.assertIn('Configured networks only (auto-connect)', self.script)
        self.assertNotIn('Specific Wi-Fi', self.script)
        self.assertNotIn('CURRENT_WIFI_PLACEHOLDER', self.script)
        self.assertNotIn('wifi-networks.txt', self.script)
        self.assertNotIn('wlanapi', self.script)
        self.assertNotIn('System::Alloc', self.script)
        self.assertLess(
            self.script.index('Page custom FirewallConsentPage'),
            self.script.index('Page custom StartupOptionsPage StartupOptionsLeave'),
        )
        self.assertLess(
            self.script.index('Page custom StartupOptionsPage StartupOptionsLeave'),
            self.script.index('!insertmacro MUI_PAGE_INSTFILES'),
        )
        manual = self.script.index('--conduit-startup-helper $StartupHelperMode')
        shortcuts = self.script.index('CreateShortCut "$SMPROGRAMS')
        self.assertLess(manual, shortcuts)

    def test_verified_repair_is_the_final_fallible_step_before_completion(self):
        repair = (
            '"$INSTDIR\\Conduit.exe" --conduit-firewall-helper '
            "repair --base-port 28903"
        )
        self.assertIn(repair, self.script)
        self.assertNotIn(
            '"$INSTDIR\\Conduit.exe" --conduit-firewall-helper '
            "inspect --base-port 28903",
            self.script,
        )
        self.assertIn("Call RollbackInstall", self.script)
        self.assertGreater(
            self.script.index(repair),
            self.script.index("WriteRegStr HKLM \"Software\\Conduit\""),
        )
        after_repair = self.script[self.script.index(repair):]
        self.assertLess(
            after_repair.index('StrCpy $InstallComplete "1"'),
            after_repair.index("install_complete:"),
        )

    def test_uninstall_removes_rule_before_executable(self):
        remove = (
            '"$INSTDIR\\Conduit.exe" --conduit-firewall-helper remove'
        )
        self.assertEqual(self.script.count(remove), 1)
        uninstall = self.script.index('Section "Uninstall"')
        remove_at = self.script.index(remove, uninstall)
        delete_at = self.script.index('Delete "$INSTDIR\\Conduit.exe"', uninstall)
        self.assertLess(remove_at, delete_at)

    def test_uninstall_continues_when_firewall_cleanup_is_denied(self):
        uninstall = self.script[
            self.script.index('Section "Uninstall"'):
            self.script.index("SectionEnd", self.script.index('Section "Uninstall"'))
        ]

        self.assertIn("could not remove its firewall rule", uninstall)
        self.assertIn("IfSilent uninstall_firewall_warning_done 0", uninstall)
        self.assertLess(
            uninstall.index("IfSilent uninstall_firewall_warning_done 0"),
            uninstall.index("could not remove its firewall rule"),
        )
        self.assertGreater(
            uninstall.index("uninstall_firewall_warning_done:"),
            uninstall.index("could not remove its firewall rule"),
        )
        self.assertIn('Delete "$INSTDIR\\Conduit.exe"', uninstall)
        self.assertNotIn("Uninstall was cancelled", uninstall)
        self.assertNotIn("SetErrorLevel 4", uninstall)
        firewall_cleanup = uninstall[uninstall.index('--conduit-firewall-helper remove'):]
        self.assertNotIn("Quit", firewall_cleanup)

    def test_installer_classifies_exact_packaged_upgrade_and_partial_remnants(self):
        self.assertNotIn("MUI_PAGE_DIRECTORY", self.script)
        self.assertIn('StrCpy $INSTDIR "$PROGRAMFILES64\\Conduit"', self.script)
        self.assertIn("Var ExistingInstallState", self.script)
        self.assertIn("Function ClassifyExistingInstall", self.script)
        self.assertIn('ReadRegStr $0 HKLM "Software\\Conduit" "InstallDir"', self.script)
        self.assertIn(
            'ReadRegStr $1 HKLM "${UNINSTALL_KEY}" "UninstallString"',
            self.script,
        )
        self.assertIn('StrCmp $0 "$INSTDIR"', self.script)
        self.assertIn("FindFirst", self.script)
        for filename in (
            "Conduit.exe",
            "Uninstall.exe",
            "Conduit Source.url",
            "Conduit.installing",
            "THIRD_PARTY_NOTICES.txt",
            "LICENSE",
        ):
            with self.subTest(filename=filename):
                self.assertIn(filename, self.script)
        self.assertIn('StrCpy $ExistingInstallState "upgrade"', self.script)
        self.assertIn('StrCpy $ExistingInstallState "partial"', self.script)
        self.assertIn("unknown_install_contents", self.script)
        self.assertNotIn('$"', self.script)
        self.assertIn("classify_done:\n  ClearErrors\n  Return", self.script)

    def test_existing_install_is_not_mutated_before_firewall_consent(self):
        consent = self.script.index("Function FirewallConsentLeave")
        preparation = self.script.index("Function PrepareExistingInstall")
        section = self.script.index('Section "Conduit"')
        prepare_call = self.script.index("Call PrepareExistingInstall", section)

        self.assertLess(consent, section)
        self.assertLess(preparation, section)
        self.assertGreater(prepare_call, section)
        self.assertIn("Var TransactionFilesWritten", self.script)
        self.assertIn('StrCpy $TransactionFilesWritten "1"', self.script)
        abort = self.script[
            self.script.index("Function OnUserAbort"):
            self.script.index("FunctionEnd", self.script.index("Function OnUserAbort"))
        ]
        self.assertIn('${If} $TransactionFilesWritten == "1"', abort)
        self.assertNotIn('IfFileExists "$INSTDIR\\Conduit.exe"', abort)

    def test_install_cannot_be_cancelled_after_existing_install_mutation_starts(self):
        section = self.script[
            self.script.index('Section "Conduit"'):
            self.script.index("SectionEnd", self.script.index('Section "Conduit"'))
        ]
        disable_cancel = section.index("GetDlgItem $2 $HWNDPARENT 2")
        prepare = section.index("Call PrepareExistingInstall")

        self.assertLess(disable_cancel, prepare)
        self.assertIn("EnableWindow $2 0", section[disable_cancel:prepare])

    def test_upgrade_uses_reversible_exact_executable_lock_preflight(self):
        preflight = self.script[
            self.script.index("Function PreflightUpgrade"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function PreflightUpgrade"),
            )
        ]
        self.assertIn("Conduit.upgrade-lock-test", preflight)
        self.assertIn(
            'Rename "$INSTDIR\\Conduit.exe" '
            '"$INSTDIR\\Conduit.upgrade-lock-test"',
            preflight,
        )
        self.assertIn(
            'Rename "$INSTDIR\\Conduit.upgrade-lock-test" '
            '"$INSTDIR\\Conduit.exe"',
            preflight,
        )
        self.assertIn("IfErrors", preflight)

    def test_upgrade_waits_for_exact_uninstaller_before_new_file_copy(self):
        section = self.script[self.script.index('Section "Conduit"'):]
        prepare = section.index("Call PrepareExistingInstall")
        old_uninstall = section.index(
            "ExecWait '\"$INSTDIR\\Uninstall.exe\" /S _?=$INSTDIR'"
        )
        cleanup_old_install = section.index(
            "Call CleanupUpgradeRemnants", old_uninstall
        )
        enumerate_remaining = section.index(
            'FindFirst $2 $3 "$INSTDIR\\*"', old_uninstall
        )
        verify_empty = section.index("upgrade_directory_not_empty")
        copy_new = section.index('File "..\\dist\\Conduit-v${PRODUCT_VERSION}\\Conduit.exe"')

        self.assertLess(prepare, old_uninstall)
        self.assertLess(old_uninstall, cleanup_old_install)
        self.assertLess(cleanup_old_install, enumerate_remaining)
        self.assertLess(old_uninstall, verify_empty)
        self.assertLess(verify_empty, copy_new)
        self.assertIn("upgrade_ready:\n    ClearErrors", section)
        self.assertNotIn(
            'IfFileExists "$INSTDIR\\*.*" upgrade_directory_not_empty',
            section,
        )

    def test_upgrade_cleans_only_known_installer_remnants_after_uninstall(self):
        section = self.script[self.script.index('Section "Conduit"'):]
        old_uninstall = section.index(
            "ExecWait '\"$INSTDIR\\Uninstall.exe\" /S _?=$INSTDIR'"
        )
        cleanup_call = section.index("Call CleanupUpgradeRemnants", old_uninstall)
        enumerate_remaining = section.index(
            'FindFirst $2 $3 "$INSTDIR\\*"',
            cleanup_call,
        )
        self.assertLess(old_uninstall, cleanup_call)
        self.assertLess(cleanup_call, enumerate_remaining)

        cleanup = self.script[
            self.script.index("Function CleanupUpgradeRemnants"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function CleanupUpgradeRemnants"),
            )
        ]
        self.assertIn("upgrade_conduit_del_loop:", cleanup)
        self.assertIn("upgrade_uninst_del_loop:", cleanup)
        for filename in (
            "Conduit.exe",
            "Uninstall.exe",
            "Conduit Source.url",
            "Conduit.installing",
            "THIRD_PARTY_NOTICES.txt",
            "LICENSE",
        ):
            with self.subTest(filename=filename):
                self.assertIn(f'Delete "$INSTDIR\\{filename}"', cleanup)
        self.assertNotIn("RMDir /r", cleanup)
        self.assertIn("Close Conduit completely", cleanup)

    def test_partial_recovery_deletes_allowlist_without_executing_disk_content(self):
        partial = self.script[
            self.script.index("Function CleanupPartialInstall"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function CleanupPartialInstall"),
            )
        ]
        for filename in (
            "Conduit.exe",
            "Uninstall.exe",
            "Conduit Source.url",
            "Conduit.installing",
            "THIRD_PARTY_NOTICES.txt",
            "LICENSE",
        ):
            with self.subTest(filename=filename):
                self.assertIn(f'Delete "$INSTDIR\\{filename}"', partial)
        self.assertIn("IfErrors", partial)
        self.assertNotIn("Exec", partial)
        self.assertNotIn("ExecWait", partial)
        self.assertNotIn("RMDir /r", partial)
        self.assertNotIn("$LOCALAPPDATA", self.script)

    def test_install_rollback_does_not_mutate_firewall_outside_repair(self):
        rollback = self.script[
            self.script.index("Function RollbackInstall"):
            self.script.index("FunctionEnd", self.script.index("Function RollbackInstall"))
        ]
        self.assertNotIn("--conduit-firewall-helper", rollback)
        self.assertIn("Call CleanupTransactionFiles", rollback)
        cleanup = self.script[
            self.script.index("Function CleanupTransactionFiles"):
            self.script.index(
                "FunctionEnd",
                self.script.index("Function CleanupTransactionFiles"),
            )
        ]
        self.assertIn(
            'Delete "$INSTDIR\\Conduit.exe"',
            cleanup,
        )

    def test_installer_carries_license_source_and_notices(self):
        for marker in (
            "LICENSE",
            "THIRD_PARTY_NOTICES.txt",
            RELEASE_SOURCE_URL,
            "Conduit Source.url",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.script)

    def test_installer_contains_no_broad_or_shell_firewall_behavior(self):
        forbidden = (
            "netsh.exe",
            " netsh ",
            "powershell",
            "disable-netfirewall",
            "publicprofile",
            "currentprofile",
            "advfirewall",
        )
        for marker in forbidden:
            with self.subTest(marker=marker):
                self.assertNotIn(marker, self.lower)

    def test_installer_bundles_and_registers_browser_handoff_safely(self):
        self.assertIn("BrowserHandoff", self.script)
        self.assertIn("Function ClassifyBrowserHandoffDir", self.script)
        self.assertIn("Function ClassifyBrowserExtensionDir", self.script)
        self.assertIn('StrCmp $3 "BrowserHandoff"', self.script)
        self.assertIn('StrCmp $5 "extension"', self.script)
        for filename in (
            "ConduitBrowserHost.exe",
            "${NATIVE_HOST_NAME}.json",
            "manifest.json",
            "background.js",
            "open_window.js",
            "protocol.js",
            "snapshot.js",
            "url_policy.js",
            "popup.html",
            "popup.js",
        ):
            with self.subTest(filename=filename):
                self.assertIn(filename, self.script)

        reg_macro = self.script[
            self.script.index("!macro RegisterBrowserHandoffHost"):
            self.script.index("!macroend", self.script.index("!macro RegisterBrowserHandoffHost"))
        ]
        self.assertIn("SetRegView 64", reg_macro)
        self.assertIn("SetRegView 32", reg_macro)
        self.assertGreater(reg_macro.index("SetRegView 32"), reg_macro.index("SetRegView 64"))
        self.assertIn('DeleteRegKey HKCU "${CHROME_NMH_KEY}"', reg_macro)
        self.assertIn('DeleteRegKey HKCU "${EDGE_NMH_KEY}"', reg_macro)
        self.assertIn('WriteRegStr HKLM "${CHROME_NMH_KEY}"', reg_macro)
        self.assertIn('WriteRegStr HKLM "${EDGE_NMH_KEY}"', reg_macro)

        unreg_macro = self.script[
            self.script.index("!macro UnregisterBrowserHandoffHost"):
            self.script.index("!macroend", self.script.index("!macro UnregisterBrowserHandoffHost"))
        ]
        self.assertIn("SetRegView 64", unreg_macro)
        self.assertIn("SetRegView 32", unreg_macro)
        self.assertGreater(unreg_macro.index("SetRegView 32"), unreg_macro.index("SetRegView 64"))
        self.assertIn('DeleteRegKey HKLM "${CHROME_NMH_KEY}"', unreg_macro)
        self.assertIn('DeleteRegKey HKLM "${EDGE_NMH_KEY}"', unreg_macro)

        delete_macro = self.script[
            self.script.index("!macro DeleteBrowserHandoffFiles"):
            self.script.index("!macroend", self.script.index("!macro DeleteBrowserHandoffFiles"))
        ]
        self.assertNotIn("RMDir /r", delete_macro)
        self.assertIn('Delete "$INSTDIR\\BrowserHandoff\\ConduitBrowserHost.exe"', delete_macro)

        for block_name, marker in (
            ("CleanupPartialInstall", "Function CleanupPartialInstall"),
            ("CleanupUpgradeRemnants", "Function CleanupUpgradeRemnants"),
            ("CleanupTransactionFiles", "Function CleanupTransactionFiles"),
        ):
            body = self.script.split(marker + "\n", 1)[1].split("FunctionEnd", 1)[0]
            self.assertIn("!insertmacro UnregisterBrowserHandoffHost", body, block_name)
            self.assertIn("!insertmacro DeleteBrowserHandoffFiles", body, block_name)
            self.assertLess(
                body.index("!insertmacro UnregisterBrowserHandoffHost"),
                body.index("!insertmacro DeleteBrowserHandoffFiles"),
                block_name,
            )

        section = self.script.split('Section "Conduit"', 1)[1].split("SectionEnd", 1)[0]
        self.assertIn('File "..\\dist\\ConduitBrowserHost.exe"', section)
        self.assertIn("!insertmacro RegisterBrowserHandoffHost", section)
        self.assertLess(
            section.index("!insertmacro RegisterBrowserHandoffHost"),
            section.index("--conduit-firewall-helper repair"),
        )

        uninstall = self.script.split('Section "Uninstall"\n', 1)[1].split("SectionEnd", 1)[0]
        self.assertIn("!insertmacro UnregisterBrowserHandoffHost", uninstall)
        self.assertIn("!insertmacro DeleteBrowserHandoffFiles", uninstall)
        self.assertLess(
            uninstall.index("!insertmacro UnregisterBrowserHandoffHost"),
            uninstall.index("!insertmacro DeleteBrowserHandoffFiles"),
        )
        self.assertLess(
            uninstall.index("!insertmacro DeleteBrowserHandoffFiles"),
            uninstall.index('RMDir "$INSTDIR"'),
        )

    def test_installer_clears_pyinstaller_env_retries_lock_and_suppresses_silent_uninstall_popups(self):
        self.assertNotIn("System::Alloc", self.script)
        self.assertNotIn("wlanapi", self.lower)
        clear_macro = self.script[
            self.script.index("!macro ClearPyInstallerEnv"):
            self.script.index("!macroend", self.script.index("!macro ClearPyInstallerEnv"))
        ]
        for env_name in (
            "_PYI_APPLICATION_HOME_DIR",
            "_PYI_ARCHIVE_FILE",
            "_PYI_PARENT_PROCESS_LEVEL",
            "_PYI_SPLASH_IPC",
            "_MEIPASS",
            "_MEIPASS2",
            "OPENSSL_MODULES",
            "PYTHONHOME",
            "PYTHONPATH",
            "TCL_LIBRARY",
            "TK_LIBRARY",
        ):
            self.assertIn(f'SetEnvironmentVariableW(w "{env_name}", p 0)', clear_macro)
        self.assertIn(
            'SetEnvironmentVariableW(w "PYINSTALLER_RESET_ENVIRONMENT", w "1")',
            clear_macro,
        )

        on_init = self.script[
            self.script.index("Function .onInit"):
            self.script.index("FunctionEnd", self.script.index("Function .onInit"))
        ]
        self.assertIn("!insertmacro ClearPyInstallerEnv", on_init)

        section = self.script.split('Section "Conduit"', 1)[1].split("SectionEnd", 1)[0]
        self.assertIn("!insertmacro ClearPyInstallerEnv", section)
        self.assertLess(
            section.index("!insertmacro ClearPyInstallerEnv"),
            section.index('ExecWait \'"$INSTDIR\\Uninstall.exe" /S _?=$INSTDIR\''),
        )

        uninstall = self.script[
            self.script.index('Section "Uninstall"'):
            self.script.index("SectionEnd", self.script.index('Section "Uninstall"'))
        ]
        self.assertIn("!insertmacro ClearPyInstallerEnv", uninstall)
        self.assertIn("IfSilent uninstall_startup_error_done 0", uninstall)
        self.assertLess(
            uninstall.index("IfSilent uninstall_startup_error_done 0"),
            uninstall.index("could not remove its startup tasks"),
        )

        preflight = self.script[
            self.script.index("Function PreflightUpgrade"):
            self.script.index("FunctionEnd", self.script.index("Function PreflightUpgrade"))
        ]
        self.assertIn("upgrade_lock_retry_loop:", preflight)

    def test_clear_pyinstaller_env_macro_actually_clears_child_environment(self):
        import json
        import os
        import shutil

        makensis = shutil.which("makensis")
        if not makensis:
            for candidate in (
                Path(os.environ.get("ProgramFiles(x86)", "")) / "NSIS" / "makensis.exe",
                Path(os.environ.get("ProgramFiles", "")) / "NSIS" / "makensis.exe",
            ):
                if candidate.is_file():
                    makensis = str(candidate)
                    break
        if not makensis:
            self.skipTest("makensis.exe is not installed")

        clear_macro = self.script[
            self.script.index("!macro ClearPyInstallerEnv"):
            self.script.index("!macroend", self.script.index("!macro ClearPyInstallerEnv")) + len("!macroend")
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            probe_exe = root / "env_probe.exe"
            probe_py = root / "probe.py"
            out_json = root / "child_env.json"
            nsi = root / "probe.nsi"
            probe_py.write_text(
                "import json, os, pathlib, sys\n"
                "pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n",
                encoding="utf-8",
            )
            nsi.write_text(
                "\n".join([
                    "Unicode True",
                    "RequestExecutionLevel user",
                    "SilentInstall silent",
                    f'OutFile "{probe_exe}"',
                    clear_macro,
                    'Section "Probe"',
                    "  !insertmacro ClearPyInstallerEnv",
                    f"  ExecWait '\"{sys.executable}\" \"{probe_py}\" \"{out_json}\"' $0",
                    "SectionEnd",
                ]),
                encoding="utf-8",
            )
            subprocess.run([makensis, "/V2", str(nsi)], check=True)
            dirty_vars = {
                "_PYI_APPLICATION_HOME_DIR": "C:\\temp\\_MEI99999",
                "_PYI_ARCHIVE_FILE": "C:\\Program Files\\Conduit\\Conduit.exe",
                "_PYI_PARENT_PROCESS_LEVEL": "1",
                "_PYI_SPLASH_IPC": "1234",
                "_MEIPASS": "C:\\temp\\_MEI99999",
                "_MEIPASS2": "C:\\temp\\_MEI99999",
                "OPENSSL_MODULES": "C:\\temp\\_MEI99999\\ossl-modules",
                "PYTHONHOME": "C:\\temp\\_MEI99999",
                "PYTHONPATH": "C:\\temp\\_MEI99999",
                "TCL_LIBRARY": "C:\\temp\\_MEI99999\\_tcl_data",
                "TK_LIBRARY": "C:\\temp\\_MEI99999\\_tk_data",
            }
            env = dict(os.environ, **dirty_vars)
            subprocess.run([str(probe_exe)], env=env, check=True)
            observed = json.loads(out_json.read_text(encoding="utf-8"))

        upper_observed = {k.upper(): v for k, v in observed.items()}
        for key in dirty_vars:
            self.assertNotIn(key.upper(), upper_observed)
        self.assertEqual(upper_observed.get("PYINSTALLER_RESET_ENVIRONMENT"), "1")

    def test_installer_installs_and_removes_onedir_runtime_without_rmdir_r(self):
        self.assertIn('!include "..\\build\\conduit-runtime-install.nsh"', self.script)
        self.assertIn('!include "..\\build\\conduit-runtime-uninstall.nsh"', self.script)
        self.assertIn('!insertmacro InstallRuntimeFiles', self.script)
        self.assertNotIn("RMDir /r", self.script)
        self.assertIn('StrCmp $3 "_internal"', self.script)
        self.assertIn('kernel32::GetFileAttributesW(w "$INSTDIR\\_internal")', self.script)
        self.assertIn("IntOp $0 $0 & 0x400", self.script)

        for fn_name in ("CleanupPartialInstall", "CleanupUpgradeRemnants", "CleanupTransactionFiles"):
            body = self.script.split(f"Function {fn_name}\n", 1)[1].split("FunctionEnd", 1)[0]
            self.assertIn("!insertmacro DeleteRuntimeFiles", body, fn_name)

        rollback = self.script.split("Function CleanupTransactionFiles\n", 1)[1].split("FunctionEnd", 1)[0]
        self.assertLess(
            rollback.index("--conduit-startup-helper remove"),
            rollback.index("!insertmacro DeleteRuntimeFiles"),
        )

        uninstall = self.script.split('Section "Uninstall"\n', 1)[1].split("SectionEnd", 1)[0]
        self.assertIn("!insertmacro DeleteRuntimeFiles", uninstall)
        self.assertLess(
            uninstall.index("--conduit-startup-helper remove"),
            uninstall.index("!insertmacro DeleteRuntimeFiles"),
        )
        self.assertLess(
            uninstall.index("--conduit-firewall-helper remove"),
            uninstall.index("!insertmacro DeleteRuntimeFiles"),
        )
        self.assertLess(
            uninstall.index("!insertmacro DeleteRuntimeFiles"),
            uninstall.index('RMDir "$INSTDIR"'),
        )


class RuntimeNsisGeneratorTests(unittest.TestCase):
    def test_generator_emits_deterministic_exact_macros_and_rejects_symlinks(self):
        from scripts.generate_runtime_nsis import generate_runtime_nsis

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            internal = root / "_internal"
            (internal / "a" / "nested").mkdir(parents=True)
            (internal / "b").mkdir(parents=True)
            (internal / "top.dll").write_bytes(b"top")
            (internal / "b" / "lib.pyd").write_bytes(b"lib")
            (internal / "a" / "nested" / "data.bin").write_bytes(b"data")

            install_out = root / "install.nsh"
            uninstall_out = root / "uninstall.nsh"
            file_count, dir_count = generate_runtime_nsis(internal, install_out, uninstall_out)
            self.assertEqual((file_count, dir_count), (3, 3))

            install_text = install_out.read_text(encoding="utf-8")
            uninstall_text = uninstall_out.read_text(encoding="utf-8")
            self.assertIn("!macro InstallRuntimeFiles", install_text)
            self.assertIn('SetOutPath "$INSTDIR\\_internal\\a\\nested"', install_text)
            self.assertIn('SetOutPath "$INSTDIR"', install_text)
            self.assertIn("!macro DeleteRuntimeFiles PREFIX", uninstall_text)
            self.assertNotIn("RMDir /r", uninstall_text)
            self.assertLess(
                uninstall_text.index('RMDir "$INSTDIR\\_internal\\a\\nested"'),
                uninstall_text.index('RMDir "$INSTDIR\\_internal\\a"'),
            )
            self.assertIn('RMDir "$INSTDIR\\_internal"', uninstall_text)

            bad_dir = root / "bad_internal"
            bad_dir.mkdir()
            (bad_dir / "evil$var.dll").write_bytes(b"x")
            with self.assertRaises(ValueError):
                generate_runtime_nsis(bad_dir, install_out, uninstall_out)

            # Verify symlink rejection if supported by OS/privileges.
            sym_dir = root / "sym_internal"
            sym_dir.mkdir()
            outside = root / "outside.dll"
            outside.write_bytes(b"outside")
            link = sym_dir / "link.dll"
            try:
                link.symlink_to(outside)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    generate_runtime_nsis(sym_dir, install_out, uninstall_out)


class ReleaseBuildScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.script = (root / "scripts" / "build_release.ps1").read_text(
            encoding="utf-8"
        )
        cls.lower = cls.script.casefold()

    def test_build_gate_runs_in_security_first_order(self):
        ordered = (
            "# generate app icon",
            "# compileall",
            "# unittest",
            "# git diff --check",
            "# generate_third_party_notices.py",
            "# PyInstaller",
            "# --conduit-firewall-helper",
            "# Build native browser handoff host",
            "# Stage browser handoff extension",
            "# makensis",
        )
        positions = [self.lower.index(marker.casefold()) for marker in ordered]
        self.assertEqual(positions, sorted(positions))

    def test_build_uses_python_icon_generator(self):
        self.assertIn('"scripts\\generate_app_icon.py"', self.script)
        self.assertNotIn("generate_app_icon.ps1", self.script)

    def test_native_failures_and_artifacts_are_checked(self):
        self.assertIn("$LASTEXITCODE", self.script)
        self.assertIn("Test-Path", self.script)
        self.assertIn("throw", self.script)
        self.assertIn("-Wait", self.script)
        self.assertIn("-PassThru", self.script)
        self.assertIn("helper exit code", self.lower)

    def test_release_build_removes_exact_stale_outputs_before_packaging(self):
        executable_cleanup = 'Remove-Item -LiteralPath $ConduitExecutable'
        installer_cleanup = 'Remove-Item -LiteralPath $InstallerExecutable'
        pyinstaller = '# PyInstaller'

        self.assertIn(executable_cleanup, self.script)
        self.assertIn(installer_cleanup, self.script)
        self.assertIn("$BrowserHostExecutable", self.script)
        self.assertIn("$LauncherExecutable", self.script)
        self.assertIn("$Checksums", self.script)
        self.assertLess(
            self.script.index(executable_cleanup),
            self.script.index("# compileall"),
        )
        self.assertLess(
            self.script.index(installer_cleanup),
            self.script.index("# compileall"),
        )
        self.assertLess(
            self.script.index("# compileall"),
            self.script.index(pyinstaller),
        )

    def test_release_build_directory_exists_before_notice_generation(self):
        create_directory = "New-Item -ItemType Directory -Path $BuildDirectory"
        notice_gen = "# generate_third_party_notices.py"
        self.assertIn(create_directory, self.script)
        self.assertLess(
            self.script.index(create_directory),
            self.script.index(notice_gen),
        )
        self.assertNotIn("Copy-Item -LiteralPath $notices", self.script)

    def test_supported_build_is_the_only_nsis_entry_point(self):
        root = Path(__file__).resolve().parents[1]
        installer = (root / "installer" / "Conduit.nsi").read_text(
            encoding="utf-8"
        )

        self.assertIn("!ifndef CONDUIT_RELEASE_BUILD", installer)
        self.assertIn("!error", installer)
        self.assertIn("CONDUIT_RELEASE_BUILD", self.script)
        self.assertIn('/DCONDUIT_RELEASE_BUILD=1', self.script)

    def test_fresh_helper_smoke_precedes_nsis_assembly(self):
        executable_check = 'Test-Path -LiteralPath $ConduitExecutable'
        helper_smoke = '# --conduit-firewall-helper'
        browser_host = '# Build native browser handoff host'
        nsis = '# makensis'
        installer_check = 'Test-Path -LiteralPath $InstallerExecutable'

        self.assertLess(
            self.script.index(executable_check),
            self.script.index(helper_smoke),
        )
        self.assertLess(self.script.index(helper_smoke), self.script.index(browser_host))
        self.assertLess(self.script.index(browser_host), self.script.index(nsis))
        self.assertGreater(
            self.script.rindex(installer_check),
            self.script.index(nsis),
        )

    def test_nsis_is_found_locally_and_never_downloaded(self):
        self.assertIn("MakensisPath", self.script)
        self.assertIn("Get-Command", self.script)
        self.assertIn("NSIS", self.script)
        for forbidden in (
            "invoke-webrequest",
            "start-bitstransfer",
            "winget install",
            "choco install",
        ):
            self.assertNotIn(forbidden, self.lower)

    def test_optional_signing_invokes_an_explicit_tool_without_shell_eval(self):
        self.assertIn("SigningToolPath", self.script)
        self.assertIn("SigningArguments", self.script)
        self.assertNotIn("Invoke-Expression", self.script)

    def test_release_identity_is_clean_tagged_and_recorded(self):
        self.assertIn("git status --porcelain", self.script)
        self.assertIn("tag --points-at HEAD", self.script)
        self.assertNotIn("describe --exact-match --tags", self.script)
        self.assertIn("DevelopmentBuild", self.script)
        self.assertIn("RELEASE_MANIFEST.txt", self.script)
        self.assertIn("SHA256SUMS.txt", self.script)
        self.assertNotIn("git archive", self.script)
        self.assertIn("build_browser_host.ps1", self.script)
        self.assertIn("build_browser_extension.ps1", self.script)
        hashed_block = self.script[
            self.script.index("$HashedArtifacts = @("):
            self.script.index(")", self.script.index("$HashedArtifacts = @("))
        ]
        self.assertIn("$InstallerExecutable", hashed_block)
        self.assertNotIn("$ConduitExecutable", hashed_block)

    def test_inner_executable_is_signed_before_installer_assembly(self):
        executable_signing = '"Conduit executable signing"'
        browser_host_signing = '"Conduit browser host signing"'
        launcher_signing = '"Conduit launcher signing"'
        installer_assembly = "# makensis"
        installer_signing = '"Conduit installer signing"'
        self.assertLess(
            self.script.index(executable_signing),
            self.script.index(installer_assembly),
        )
        self.assertLess(
            self.script.index(browser_host_signing),
            self.script.index(installer_assembly),
        )
        self.assertLess(
            self.script.index(launcher_signing),
            self.script.index(installer_assembly),
        )
        self.assertGreater(
            self.script.index(installer_signing),
            self.script.index(installer_assembly),
        )

    def test_frozen_bundle_audit_and_self_test_precede_nsis_assembly(self):
        commit_write = self.script.index("BUILD_COMMIT.txt")
        pyinstaller = self.script.index("# PyInstaller")
        audit = self.script.index("scripts\\verify_frozen_bundle.py")
        self_test = self.script.index("--conduit-self-test")
        nsis = self.script.index("# makensis")
        self.assertLess(commit_write, pyinstaller)
        self.assertLess(pyinstaller, audit)
        self.assertLess(audit, self_test)
        self.assertLess(self_test, nsis)
        self.assertIn("CONDUIT_SELF_TEST_OK", self.script)
        spec = (Path(__file__).resolve().parents[1] / "Conduit.spec").read_text(encoding="utf-8")
        self.assertIn("BUILD_COMMIT_FILE", spec)
        self.assertIn('datas.append((str(BUILD_COMMIT_FILE), "app"))', spec)


class ReleasePublishScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]
        cls.script_path = cls.root / "scripts" / "publish_release.ps1"
        cls.script = cls.script_path.read_text(encoding="utf-8")
        cls.lower = cls.script.casefold()

    def test_publish_script_has_no_secrets_private_paths_or_shell_eval(self):
        forbidden = (
            "Invoke-Expression",
            "C:\\Users\\",
            "gho_",
            "ghp_",
            "Conduit-wizard-preview",
        )
        for marker in forbidden:
            with self.subTest(marker=marker):
                self.assertNotIn(marker.casefold(), self.lower)

    def test_publish_script_enforces_security_gates_in_order(self):
        ordered = (
            "# Validate release notes path and contents",
            "# Validate Prerelease flag matches version string",
            "# Verify PyInstaller bootloader has Control Flow Guard (GuardCF = 0x4000)",
            "# Build release binaries via build_release.ps1",
            "# Verify native browser host has Control Flow Guard (GuardCF = 0x4000)",
            "# Run mandatory Windows Defender CLI scans on all binaries",
            "# Validate RELEASE_MANIFEST.txt",
            "# Cross-verify SHA256SUMS.txt against actual files on disk",
            "# Push branch(es) and release tag to remote git repository",
            "# Publish GitHub release via gh CLI",
        )
        positions = [self.lower.index(marker.casefold()) for marker in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("NotesFile", self.script)
        self.assertIn("Prerelease", self.script)
        self.assertIn("0x4000", self.script)
        self.assertIn("build_release.ps1", self.script)
        self.assertIn("ConduitBrowserHost.exe", self.script)
        self.assertIn("MpCmdRun.exe", self.script)
        self.assertIn("SHA256SUMS.txt", self.script)
        self.assertIn("GitPushArgs", self.script)
        self.assertIn("GhCreateArgs", self.script)

        assets_block = self.script[
            self.script.index("$Assets = @("):
            self.script.index(")", self.script.index("$Assets = @("))
        ]
        self.assertIn("$Installer", assets_block)
        self.assertIn("$ChecksumsFile", assets_block)
        self.assertNotIn("$Executable", assets_block)
        self.assertNotIn("$SourceArchive", assets_block)
        self.assertNotIn("$ExtensionArchive", assets_block)
        self.assertNotIn("$ReleaseManifest", assets_block)
        self.assertNotIn("$NoticesFile", assets_block)

    def test_publish_script_parses_cleanly_in_powershell(self):
        command = (
            "$errors = $null; $tokens = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{self.script_path}', [ref]$tokens, [ref]$errors); "
            "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr or result.stdout)

    def test_publish_script_fails_closed_when_notes_file_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_notes = Path(directory) / "does-not-exist.md"
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self.script_path),
                    "-NotesFile",
                    str(missing_notes),
                    "-DryRun",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Release notes file was not found", result.stderr + result.stdout)


class ReleaseDependencyLockTests(unittest.TestCase):
    def test_release_lock_covers_runtime_dependencies_and_notices(self):
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name

        root = Path(__file__).resolve().parents[1]
        def requirements(filename):
            return [Requirement(line.strip())
                    for line in (root / filename).read_text(encoding='utf-8').splitlines()
                    if line.strip() and not line.lstrip().startswith('#')]

        locked = {canonicalize_name(item.name): item
                  for item in requirements('requirements-release.txt')}
        notices = {canonicalize_name(name) for name in RELEASE_DISTRIBUTIONS}
        for runtime in requirements('requirements.txt'):
            name = canonicalize_name(runtime.name)
            with self.subTest(dependency=name):
                self.assertIn(name, locked)
                self.assertIn(name, notices)
                pins = list(locked[name].specifier)
                self.assertEqual(len(pins), 1)
                self.assertEqual(pins[0].operator, '==')
                self.assertIn(pins[0].version, runtime.specifier)

    def test_release_dependency_graph_is_exactly_pinned(self):
        root = Path(__file__).resolve().parents[1]
        lock = root / "requirements-release.txt"
        self.assertTrue(lock.is_file())
        requirements = [
            line.strip()
            for line in lock.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertTrue(requirements)
        self.assertTrue(all("==" in requirement for requirement in requirements))
        self.assertFalse(any(">=" in requirement for requirement in requirements))
        for expected in (
            "cryptography==50.0.0",
            "customtkinter==5.2.2",
            "pillow==12.3.0",
            "pynput==1.7.7",
            "pyinstaller==6.22.0",
            "pywin32==312",
        ):
            self.assertIn(expected, [item.casefold() for item in requirements])


class ProjectLicenseAndAssetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]

    def test_project_applies_gpl_3_only_consistently(self):
        copyright_notice = (self.root / "COPYRIGHT").read_text(encoding="utf-8")
        readme = (self.root / "README.md").read_text(encoding="utf-8")
        contributing = (self.root / "CONTRIBUTING.md").read_text(
            encoding="utf-8"
        )
        installer = (self.root / "installer" / "Conduit.nsi").read_text(
            encoding="utf-8"
        )
        for text in (copyright_notice, readme, contributing, installer):
            self.assertIn("GPL-3.0-only", text)
        self.assertNotIn("GPL-3.0-or-later", installer)

    def test_application_icon_is_original_multiresolution_artwork(self):
        icon = self.root / "app" / "assets" / "app_icon.ico"
        source = self.root / "app" / "assets" / "app_icon_source.png"
        generator = self.root / "scripts" / "generate_app_icon.py"
        self.assertTrue(source.is_file())
        self.assertTrue(generator.is_file())
        self.assertEqual(
            hashlib.sha256(source.read_bytes()).hexdigest().upper(),
            "E62F2AF96DAF712AEC6D54ED0CBD5A82442790AF4ED57F775D6598820761C532",
        )
        self.assertNotEqual(
            hashlib.sha256(icon.read_bytes()).hexdigest().upper(),
            "1234C017C871EB2E20D36F668F93E066CDCB93DB464D5CEF9D7A5BF83506D28C",
        )
        reserved, kind, image_count = struct.unpack("<HHH", icon.read_bytes()[:6])
        self.assertEqual((reserved, kind), (0, 1))
        self.assertGreaterEqual(image_count, 7)
        copyright_notice = (self.root / "COPYRIGHT").read_text(encoding="utf-8")
        self.assertIn("Conduit icon artwork", copyright_notice)

    def test_python_icon_generator_tightly_centers_visible_artwork(self):
        source = self.root / "app" / "assets" / "app_icon_source.png"
        generator = self.root / "scripts" / "generate_app_icon.py"
        self.assertTrue(generator.is_file())

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            subprocess.run(
                [
                    sys.executable,
                    str(generator),
                    "--source",
                    str(source),
                    "--output-dir",
                    str(output),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            from PIL import Image

            with Image.open(output / "app_icon.png") as image:
                alpha = image.getchannel("A")
                visible = alpha.point(lambda value: 255 if value > 8 else 0)
                left, top, right, bottom = visible.getbbox()
                horizontal_margins = (left, image.width - right)
                vertical_margins = (top, image.height - bottom)
                occupied = (right - left, bottom - top)

        self.assertLessEqual(abs(horizontal_margins[0] - horizontal_margins[1]), 1)
        self.assertLessEqual(abs(vertical_margins[0] - vertical_margins[1]), 1)
        self.assertGreaterEqual(max(occupied), 252)


class ReleaseDocumentationTests(unittest.TestCase):
    def test_readme_documents_supported_release_and_firewall_behavior(self):
        root = Path(__file__).resolve().parents[1]
        readme = (root / "README.md").read_text(encoding="utf-8")
        required = (
            "scripts\\build_release.ps1",
            "Conduit.exe",
            "TCP ports 28903-28905",
            "Private networks",
            "local subnet",
            "No cancels installation",
            "unsigned development build",
            "GPL-3.0",
            SOURCE_URL,
            "Uninstall",
            "firewall rule",
            "removes old release outputs before compilation",
            "up to two Clients",
            "Windows machine name",
            "15 seconds",
            "Apply",
            "newest clipboard",
            "on-paste file relay",
        )
        for marker in required:
            with self.subTest(marker=marker):
                self.assertIn(marker, readme)


class WebInstallerTests(unittest.TestCase):
    """The stable ConduitSetup.exe web installer is pinned across releases."""

    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.root = root
        cls.binary = root / "installer" / "web" / "ConduitSetup.exe"
        cls.pin = root / "installer" / "web" / "ConduitSetup.exe.sha256"
        cls.source = (root / "native" / "conduit_web_installer" / "main.cpp").read_text(
            encoding="utf-8"
        )
        cls.build_script = (root / "scripts" / "build_web_installer.ps1").read_text(
            encoding="utf-8"
        )
        cls.release_script = (root / "scripts" / "build_release.ps1").read_text(
            encoding="utf-8"
        )
        cls.publish_script = (root / "scripts" / "publish_release.ps1").read_text(
            encoding="utf-8"
        )

    def test_committed_binary_matches_pin(self):
        pinned = self.pin.read_text(encoding="ascii").split()[0].lower()
        self.assertRegex(pinned, r"^[0-9a-f]{64}$")
        self.assertEqual(hashlib.sha256(self.binary.read_bytes()).hexdigest(), pinned)

    def test_binary_is_hardened_and_runs_as_invoker(self):
        try:
            import pefile
        except ImportError:
            self.skipTest("pefile is not installed")
        pe = pefile.PE(str(self.binary))
        try:
            self.assertTrue(pe.OPTIONAL_HEADER.DllCharacteristics & 0x4000, "GuardCF")
            self.assertTrue(pe.OPTIONAL_HEADER.DllCharacteristics & 0x0100, "NX")
            self.assertTrue(pe.OPTIONAL_HEADER.DllCharacteristics & 0x0040, "ASLR")
            imports = {entry.dll.decode().lower() for entry in pe.DIRECTORY_ENTRY_IMPORT}
            image = pe.get_memory_mapped_image()
        finally:
            pe.close()
        self.assertEqual(
            imports,
            {"kernel32.dll", "user32.dll", "shell32.dll", "ole32.dll", "comctl32.dll",
             "winhttp.dll", "bcrypt.dll"},
        )
        self.assertIn(b'requestedExecutionLevel level="asInvoker"', image)

    def test_source_mirrors_updater_download_rules(self):
        from app import updater

        for host in updater._ALLOWED_HOSTS:
            if host != "api.github.com":
                self.assertIn(f'L"{host}"', self.source)
        self.assertNotIn('L"api.github.com"', self.source)
        self.assertEqual(updater.MAX_INSTALLER_SIZE, 300 * 1024 * 1024)
        self.assertIn("kMaxInstallerBytes = 300ull * 1024 * 1024", self.source)
        self.assertIn(f'L"{updater.REPOSITORY}/releases/latest"', self.source)
        self.assertIn(f'L"{updater.REPOSITORY}/releases/download/v"', self.source)
        self.assertIn('L"SHA256SUMS.txt"', self.source)
        self.assertIn('L"Conduit-v" + version + L"-Setup.exe"', self.source)
        self.assertIn("FILE_SHARE_READ", self.source)
        self.assertIn("WINHTTP_FLAG_SECURE", self.source)

    def test_build_is_reproducible_msvc_guardcf(self):
        for flag in ("/guard:cf", "/GUARD:CF", "/Brepro", "/sdl", "/WX",
                     "level='asInvoker'", "/MANIFEST:EMBED"):
            self.assertIn(flag, self.build_script)

    def test_release_build_copies_pinned_binary_without_signing(self):
        script = self.release_script
        self.assertIn('installer\\web\\ConduitSetup.exe.sha256', script)
        self.assertIn("Copy-Item -LiteralPath $WebInstallerSource", script)
        hashed = script[script.index("$HashedArtifacts = @("):]
        hashed = hashed[:hashed.index(")")]
        self.assertIn("$WebInstallerExecutable", hashed)
        self.assertNotIn("build_web_installer.ps1", script)
        self.assertNotIn("@($WebInstaller", script)

    def test_publish_uploads_pinned_web_installer(self):
        script = self.publish_script
        self.assertIn('$VerifiedHashes["ConduitSetup.exe"] -ne $PinnedWebInstallerHash', script)
        assets = script[script.index("$Assets = @("):]
        assets = assets[:assets.index(")")]
        self.assertIn("$WebInstaller", assets)
        scans = script[script.index("$BinariesToScan = @("):]
        scans = scans[:scans.index(")")]
        self.assertIn("$WebInstaller", scans)


if __name__ == "__main__":
    unittest.main()
