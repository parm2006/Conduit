"""Verify that a PyInstaller onedir build contains every Conduit module and native dependency."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

REQUIRED_WIN32_PYDS = (
    "win32api.pyd",
    "win32clipboard.pyd",
    "win32event.pyd",
    "win32file.pyd",
    "win32gui.pyd",
    "win32pipe.pyd",
    "win32process.pyd",
    "win32security.pyd",
    "win32ts.pyd",
    "win32ui.pyd",
)

REQUIRED_RELATIVE_PATHS = (
    Path("app/bin/conduit_streamer.dll"),
    Path("app/assets/app_icon.ico"),
    Path("app/BUILD_COMMIT.txt"),
    Path("cryptography"),
)


def expected_app_modules(repo_root: Path) -> set[str]:
    modules: set[str] = set()
    app_dir = repo_root / "app"
    for path in app_dir.rglob("*.py"):
        rel = path.relative_to(repo_root).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts:
            modules.add(".".join(parts))
    return modules


def expected_lazy_modules() -> set[str]:
    from app.gui import _LAZY_IMPORTS

    return {module_name for module_name, _attr_name in _LAZY_IMPORTS.values()}


def parse_pyz_toc(pyz_toc_path: Path) -> set[str]:
    text = pyz_toc_path.read_text(encoding="utf-8")
    return set(re.findall(r"\('([^']+)',", text))


def verify_frozen_bundle(
    pyz_toc_path: Path,
    internal_dir: Path,
    *,
    repo_root: Path | None = None,
) -> dict[str, int]:
    root = repo_root or Path(__file__).resolve().parents[1]
    if not pyz_toc_path.is_file():
        raise RuntimeError(f"PYZ TOC not found: {pyz_toc_path}")
    if not internal_dir.is_dir():
        raise RuntimeError(f"Frozen _internal directory not found: {internal_dir}")

    pyz_modules = parse_pyz_toc(pyz_toc_path)
    app_modules = expected_app_modules(root)
    lazy_modules = expected_lazy_modules()

    missing_app = sorted(app_modules - pyz_modules)
    missing_lazy = sorted(lazy_modules - pyz_modules)

    present_files = {p.name.casefold() for p in internal_dir.rglob("*") if p.is_file()}
    missing_pyds = sorted(name for name in REQUIRED_WIN32_PYDS if name.casefold() not in present_files)
    has_blake3 = any(name.startswith("blake3") and name.endswith(".pyd") for name in present_files)

    missing_paths = [
        str(rel) for rel in REQUIRED_RELATIVE_PATHS if not (internal_dir / rel).exists()
    ]
    if not has_blake3:
        missing_paths.append("blake3*.pyd")

    problems: list[str] = []
    if missing_app:
        problems.append(f"Missing app modules from PYZ ({len(missing_app)}): {', '.join(missing_app)}")
    if missing_lazy:
        problems.append(f"Missing _LAZY_IMPORTS modules from PYZ ({len(missing_lazy)}): {', '.join(missing_lazy)}")
    if missing_pyds:
        problems.append(f"Missing Win32 extensions from _internal: {', '.join(missing_pyds)}")
    if missing_paths:
        problems.append(f"Missing required runtime artifacts from _internal: {', '.join(missing_paths)}")
    commit_file = internal_dir / "app" / "BUILD_COMMIT.txt"
    if commit_file.is_file():
        commit_text = commit_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[0-9a-f]{7}", commit_text):
            problems.append(
                f"Invalid app/BUILD_COMMIT.txt content: expected 7 lowercase hex chars, got {commit_text!r}"
            )

    if problems:
        raise RuntimeError("Frozen bundle verification failed:\n" + "\n".join(problems))

    return {
        "app_modules": len(app_modules),
        "lazy_modules": len(lazy_modules),
        "win32_pyds": len(REQUIRED_WIN32_PYDS),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pyz-toc", required=True, type=Path)
    parser.add_argument("--internal-dir", required=True, type=Path)
    parser.add_argument("--repo-root", type=Path, default=None)
    args = parser.parse_args(argv)

    repo_root = args.repo_root or Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    summary = verify_frozen_bundle(args.pyz_toc, args.internal_dir, repo_root=repo_root)
    print(
        "Frozen bundle OK: "
        f"{summary['app_modules']} app modules, "
        f"{summary['lazy_modules']} lazy modules, "
        f"{summary['win32_pyds']} Win32 extensions verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
