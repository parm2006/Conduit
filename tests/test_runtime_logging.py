import logging
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import run
from app.gui import run_gui, run_mainloop


class RuntimeLoggingTests(unittest.TestCase):
    def test_gui_sets_windows_taskbar_identity_before_creating_window(self):
        events = []
        shell32 = SimpleNamespace(
            SetCurrentProcessExplicitAppUserModelID=lambda app_id: events.append(app_id),
        )
        shcore = SimpleNamespace(SetProcessDpiAwareness=lambda value: None)
        with (
            patch("ctypes.windll", SimpleNamespace(shell32=shell32, shcore=shcore), create=True),
            patch("app.gui.ctk.set_appearance_mode"),
            patch("app.gui.ConduitGUI", side_effect=lambda: events.append("window")),
            patch("app.gui.run_mainloop"),
        ):
            run_gui()
        self.assertEqual(events, ["Conduit.Conduit", "window"])

    def test_console_interrupt_runs_application_cleanup(self):
        events = []

        class App:
            def mainloop(self):
                events.append("mainloop")
                raise KeyboardInterrupt

            def on_close(self):
                events.append("close")

        with self.assertRaises(KeyboardInterrupt):
            run_mainloop(App())

        self.assertEqual(events, ["mainloop", "close"])

    def test_gui_entry_point_enables_console_and_rotating_file_logging(self):
        file_handler = SimpleNamespace()
        console_handler = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch(
                    "run.RotatingFileHandler",
                    return_value=file_handler,
                ) as rotating,
                patch(
                    "run.logging.StreamHandler",
                    return_value=console_handler,
                ) as stream,
                patch("run.logging.basicConfig") as configure,
            ):
                path = run.configure_runtime_logging(Path(directory))

        self.assertEqual(path, Path(directory) / "conduit.log")
        rotating.assert_called_once_with(
            path,
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        stream.assert_called_once_with()
        configure.assert_called_once_with(
            level=logging.INFO,
            format=(
                "%(asctime)s %(levelname)s [%(threadName)s] "
                "%(name)s: %(message)s"
            ),
            handlers=[file_handler, console_handler],
            force=True,
        )

    def test_reserved_firewall_prefix_dispatches_without_starting_gui(self):
        calls = []

        result = run.main(
            [
                "--conduit-firewall-helper",
                "inspect",
                "--base-port",
                "5000",
            ],
            helper_runner=lambda arguments: calls.append(
                ("helper", arguments)
            )
            or 17,
            gui_runner=lambda: calls.append(("gui",)),
        )

        self.assertEqual(result, 17)
        self.assertEqual(
            calls,
            [("helper", ["inspect", "--base-port", "5000"])],
        )

    def test_ordinary_launch_configures_logging_and_starts_gui(self):
        calls = []

        with patch("run.configure_runtime_logging") as configure:
            result = run.main([], gui_runner=lambda: calls.append("gui"))

        self.assertEqual(result, 0)
        configure.assert_called_once_with()
        self.assertEqual(calls, ["gui"])

    def test_headless_helpers_return_exit_code_on_unhandled_exception(self):
        with self.assertLogs("run", level="ERROR"):
            fw_code = run.main(
                ["--conduit-firewall-helper", "repair", "--base-port", "28903"],
                helper_runner=lambda _args: (_ for _ in ()).throw(RuntimeError("boom")),
                gui_runner=lambda: self.fail("GUI should not start"),
            )
        self.assertEqual(fw_code, 3)

        with (
            patch("run.configure_runtime_logging"),
            patch("app.startup.run_startup_helper", side_effect=RuntimeError("boom")),
            self.assertLogs("run", level="ERROR"),
        ):
            st_code = run.main(
                ["--conduit-startup-helper", "remove"],
                gui_runner=lambda: self.fail("GUI should not start"),
            )
        self.assertEqual(st_code, 3)

    def test_conduit_self_test_runs_live_loopback_and_writes_ok(self):
        with tempfile.TemporaryDirectory() as directory:
            result_file = Path(directory) / "self-test.txt"
            code = run.main(
                ["--conduit-self-test", "--result-file", str(result_file)],
                gui_runner=lambda: self.fail("GUI should not start"),
            )
            self.assertEqual(code, 0)
            text = result_file.read_text(encoding="utf-8")
        self.assertIn("CONDUIT_SELF_TEST_OK", text)

    def test_gui_report_callback_exception_logs_even_without_stderr(self):
        from app.gui import ConduitGUI

        gui = ConduitGUI.__new__(ConduitGUI)
        try:
            raise RuntimeError("boom callback")
        except RuntimeError as error:
            exc_info = (type(error), error, error.__traceback__)
        with patch("app.gui.sys.stderr", None), self.assertLogs("app.gui", level="ERROR") as logs:
            gui.report_callback_exception(*exc_info)
        self.assertTrue(any("Unhandled UI callback exception" in entry for entry in logs.output))
        self.assertTrue(any("boom callback" in entry for entry in logs.output))

    def test_frozen_launch_exits_after_revealing_existing_instance(self):
        with (
            patch("run.configure_runtime_logging"),
            patch.object(run.sys, "frozen", True, create=True),
            patch("app.startup.signal_running_conduit_to_show", return_value=True) as signal_mock,
            patch("app.gui.run_gui") as run_gui_mock,
        ):
            code = run.main([])
        self.assertEqual(code, 0)
        signal_mock.assert_called_once_with()
        run_gui_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
