import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import customtkinter as ctk

from app.file_transfer.toast import TransferToast
from app.topology_toast import DisplayChangeWarningToast, TopologyIdentificationToast
from app.update_navigation import UpdateNavigation


class StartupPerformanceTests(unittest.TestCase):
    def test_importing_app_gui_defers_heavy_runtime_modules(self):
        script = (
            "import json, sys\n"
            "import app.gui\n"
            "loaded = {\n"
            "    name: (name in sys.modules)\n"
            "    for name in ('cryptography', 'app.server', 'app.client', 'app.crypto')\n"
            "}\n"
            "print(json.dumps(loaded))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
        loaded = json.loads(result.stdout.strip())
        for name, is_loaded in loaded.items():
            with self.subTest(module=name):
                self.assertFalse(is_loaded, f"{name} was imported eagerly by app.gui")

    def test_lazy_attr_resolution_and_mock_patching_work_on_app_gui(self):
        import app.gui as gui_mod

        sentinel = object()
        with patch("app.gui.ConduitServer", sentinel):
            self.assertIs(gui_mod._resolve("ConduitServer"), sentinel)
            self.assertIs(gui_mod.ConduitServer, sentinel)
        self.assertIsNot(gui_mod._resolve("ConduitServer"), sentinel)
        with self.assertRaises(AttributeError):
            _ = gui_mod._resolve("DefinitelyDoesNotExist")

    def test_toast_windows_are_created_lazily_and_hide_safely_before_show(self):
        root = ctk.CTk()
        root.withdraw()
        try:
            transfer = TransferToast(root, lambda _job: False)
            topology = TopologyIdentificationToast(root)
            warning = DisplayChangeWarningToast(root)
            self.assertIsNone(transfer.window)
            self.assertIsNone(topology.window)
            self.assertIsNone(warning.window)

            transfer.raise_if_visible()
            transfer._hide()
            topology.hide()
            warning.hide()
            self.assertIsNone(transfer.window)
            self.assertIsNone(topology.window)
            self.assertIsNone(warning.window)

            self.assertFalse(
                any(isinstance(child, ctk.CTkToplevel) for child in root.winfo_children())
            )
        finally:
            for token in root.tk.call("after", "info"):
                root.tk.call("after", "cancel", token)
            root.destroy()

    def test_update_navigation_defers_settings_subpages_until_accessed(self):
        root = ctk.CTk()
        root.withdraw()
        try:
            root.grid_columnconfigure(0, weight=1)
            root.grid_rowconfigure(0, weight=1)
            roles = ctk.CTkTabview(root)
            roles.grid(row=0, column=0, sticky="nsew")
            roles.add("Server (Host)")
            roles.add("Client")
            with patch("app.update_panel.check_for_updates", return_value=None), \
                    patch("app.update_panel.can_install", return_value=False):
                nav = UpdateNavigation(root, roles, on_close=lambda: None)

            self.assertEqual(
                list(nav.sections.keys()),
                ["Configured networks", "Startup", "Machine info", "Remote video", "Browser handoff"],
            )
            self.assertEqual(nav.sections._built, {})
            self.assertIsNotNone(nav.panel)

            _ = nav.browser_open_folder_button
            self.assertIn("Browser handoff", nav.sections._built)
            self.assertNotIn("Startup", nav.sections._built)
            self.assertNotIn("Machine info", nav.sections._built)
            self.assertNotIn("Remote video", nav.sections._built)

            _ = nav.sections["Remote video"]
            self.assertIn("Remote video", nav.sections._built)
            self.assertIsNotNone(nav.browser_copy_folder_button)
            self.assertIsNotNone(nav.browser_guide_button)
            self.assertIsNotNone(nav.browser_feedback)
        finally:
            for token in root.tk.call("after", "info"):
                root.tk.call("after", "cancel", token)
            root.destroy()


if __name__ == "__main__":
    unittest.main()
