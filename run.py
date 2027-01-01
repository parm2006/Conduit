import sys
import os
import logging
import re
import socket
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Ensure the project root is in the path
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))


def _default_log_filename():
    raw_name = (socket.gethostname() or "").strip()
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-")
    return f"{safe_name}.log" if safe_name else "conduit.log"


def configure_runtime_logging(log_root=None, *, filename=None):
    root = Path(
        log_root
        or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Conduit"
    )
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / (filename or _default_log_filename())
    handlers = [
        RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s %(levelname)s [%(threadName)s] "
            "%(name)s: %(message)s"
        ),
        handlers=handlers,
        force=True,
    )
    logging.getLogger(__name__).info(
        "Conduit diagnostic logging started (log=%s)",
        log_path,
    )
    return log_path


def main(argv=None, *, helper_runner=None, gui_runner=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--conduit-self-test"]:
        from app.self_test import run_self_test

        return run_self_test(arguments[1:])
    if arguments == ["--conduit-network-watcher"]:
        configure_runtime_logging(filename="conduit-watcher.log")
        try:
            from app.network_watcher import run_network_watcher

            return run_network_watcher()
        except Exception:
            logging.getLogger(__name__).exception("Configured network watcher failed")
            return 3
    if arguments[:1] == ["--conduit-startup-helper"]:
        rest = arguments[1:]
        if rest not in (["manual"], ["enable"], ["configured"], ["remove"]):
            return 2
        configure_runtime_logging()
        try:
            from app.startup import run_startup_helper

            return run_startup_helper(rest)
        except Exception:
            logging.getLogger(__name__).exception("Startup helper failed")
            return 3
    if arguments[:1] == ["--conduit-firewall-helper"]:
        try:
            if helper_runner is None:
                from app.firewall_helper import run_firewall_helper

                helper_runner = run_firewall_helper
            return helper_runner(arguments[1:])
        except Exception:
            logging.getLogger(__name__).exception("Firewall helper failed")
            return 3

    configure_runtime_logging()
    if gui_runner is None and getattr(sys, "frozen", False):
        try:
            from app.startup import signal_running_conduit_to_show

            if signal_running_conduit_to_show():
                logging.getLogger(__name__).info(
                    "Existing Conduit instance revealed; exiting duplicate launch."
                )
                return 0
        except Exception:
            logging.getLogger(__name__).debug("Could not signal running Conduit instance")
    if gui_runner is None:
        from app.gui import run_gui

        gui_runner = run_gui
    gui_runner()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
