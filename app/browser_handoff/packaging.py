"""Packaging and manifest helpers for Conduit's bundled browser handoff."""

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import sys


NATIVE_HOST_NAME = "com.conduit.browser_handoff"
SHIPPING_EXTENSION_FILES = (
    "manifest.json",
    "background.js",
    "open_window.js",
    "protocol.js",
    "snapshot.js",
    "url_policy.js",
    "popup.html",
    "popup.js",
)
_EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")


def extension_id_from_key(key_b64: str) -> str:
    """Derive a deterministic Chromium extension ID from a Base64 SPKI DER key."""
    from cryptography.hazmat.primitives import serialization

    if not isinstance(key_b64, str) or not key_b64.strip():
        raise ValueError("Extension manifest key must be a non-empty Base64 string")
    if key_b64 != key_b64.strip():
        raise ValueError("Extension manifest key must not contain surrounding whitespace")
    try:
        der = base64.b64decode(key_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error) as error:
        raise ValueError("Extension manifest key is not valid Base64") from error
    try:
        serialization.load_der_public_key(der)
    except Exception as error:
        raise ValueError("Extension manifest key is not a valid DER public key") from error
    digest = hashlib.sha256(der).digest()[:16]
    return "".join(chr(ord("a") + (byte >> 4)) + chr(ord("a") + (byte & 0x0F)) for byte in digest)


def extension_id_from_manifest(manifest_path: Path) -> str:
    """Read a Chromium manifest.json file and compute its pinned extension ID."""
    path = Path(manifest_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "key" not in data:
        raise ValueError("Extension manifest is missing a pinned 'key' field")
    return extension_id_from_key(data["key"])


def native_host_manifest(
    extension_id: str,
    host_path: str = "ConduitBrowserHost.exe",
    description: str = "Conduit local browser-handoff host",
) -> dict:
    """Build the Chromium Native Messaging host manifest dictionary."""
    if not isinstance(extension_id, str) or not _EXTENSION_ID_RE.fullmatch(extension_id):
        raise ValueError("Invalid Chromium extension ID")
    if not isinstance(host_path, str) or not host_path:
        raise ValueError("Native host path must be non-empty")
    return {
        "name": NATIVE_HOST_NAME,
        "description": description,
        "path": host_path,
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }


def extension_folder_path(
    *,
    frozen=None,
    executable=None,
    program_files=None,
    repo_root=None,
) -> Path:
    """Resolve the unpacked Chrome/Edge extension directory for this Conduit install."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else bool(frozen)
    if is_frozen:
        exe_path = Path(executable if executable is not None else sys.executable).resolve()
        return exe_path.parent / "BrowserHandoff" / "extension"

    pf_base = (
        Path(program_files)
        if program_files is not None
        else Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    )
    installed = pf_base / "Conduit" / "BrowserHandoff" / "extension"
    if installed.is_dir():
        return installed

    root = (
        Path(repo_root)
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    staged = root / "build" / "browser-handoff-extension"
    if staged.is_dir():
        return staged
    return root / "extension" / "ConduitBrowserHandoff"
