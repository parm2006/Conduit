"""Canonical Conduit release metadata."""

from pathlib import Path
import re
import sys

PRODUCT_NAME = "Conduit"
PRODUCT_VERSION = "7.3.5"
FILE_VERSION = (7, 3, 5, 0)
FILE_VERSION_STRING = ".".join(str(part) for part in FILE_VERSION)
SOURCE_URL = "https://github.com/parm2006/Conduit"
RELEASE_SOURCE_URL = f"{SOURCE_URL}/tree/v{PRODUCT_VERSION}"
BUILD_COMMIT_FILENAME = "BUILD_COMMIT.txt"
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

PYINSTALLER_SOURCE_URL = "https://github.com/pyinstaller/pyinstaller/tree/v6.22.0"
PYINSTALLER_LICENSE_URL = (
    "https://pyinstaller.org/en/stable/license.html"
)
NSIS_SOURCE_URL = "https://github.com/kichik/nsis/tree/v3.12"
NSIS_LICENSE_URL = "https://nsis.sourceforge.io/License"


def _normalize_commit(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not _COMMIT_RE.fullmatch(stripped):
        return None
    return stripped[:7].lower()


def read_git_head_commit(repo_root: Path | None = None) -> str | None:
    """Read the current 7-char lowercase Git HEAD commit SHA without a subprocess."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    git_dir = root / ".git"
    head_path = git_dir / "HEAD"
    try:
        if not head_path.is_file():
            return None
        head = head_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return _normalize_commit(head)
    ref_name = head.split(":", 1)[1].strip()
    if not ref_name or ref_name.startswith("/") or ".." in ref_name.split("/"):
        return None
    ref_path = git_dir / ref_name
    try:
        if ref_path.is_file():
            return _normalize_commit(ref_path.read_text(encoding="utf-8"))
    except OSError:
        return None
    packed_refs = git_dir / "packed-refs"
    try:
        if packed_refs.is_file():
            for line in packed_refs.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith("^"):
                    continue
                parts = stripped.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref_name:
                    return _normalize_commit(parts[0])
    except OSError:
        return None
    return None


def get_build_commit(
    *,
    frozen: bool | None = None,
    meipass: str | Path | None = None,
    module_file: str | Path | None = None,
) -> str | None:
    """Return the embedded 7-char build commit SHA (or Git HEAD in source launches)."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    bundle_root = getattr(sys, "_MEIPASS", None) if meipass is None else meipass
    candidates: list[Path] = []
    if bundle_root:
        candidates.append(Path(bundle_root) / "app" / BUILD_COMMIT_FILENAME)
    base_file = Path(module_file if module_file is not None else __file__).resolve()
    candidates.append(base_file.with_name(BUILD_COMMIT_FILENAME))
    for candidate in candidates:
        try:
            if candidate.is_file():
                parsed = _normalize_commit(candidate.read_text(encoding="utf-8"))
                if parsed is not None:
                    return parsed
        except OSError:
            continue
    if not is_frozen:
        return read_git_head_commit(base_file.parents[1])
    return None


def release_channel_label(
    version: str = PRODUCT_VERSION,
    *,
    commit: str | None = None,
) -> str:
    base = "Preview and stable releases" if "-" in version else "Stable release"
    short = _normalize_commit(commit) if commit is not None else get_build_commit()
    return f"{base} ({short})" if short else base
