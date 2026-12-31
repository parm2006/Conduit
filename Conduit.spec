# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path.cwd()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.version import FILE_VERSION, FILE_VERSION_STRING, PRODUCT_VERSION


ASSETS = ROOT / "app" / "assets"
NOTICES = ROOT / "build" / "THIRD_PARTY_NOTICES.txt"
BUILD_COMMIT_FILE = ROOT / "build" / "BUILD_COMMIT.txt"
VERSION_FILE = ROOT / "build" / "Conduit-version.txt"
VERSION_FILE.parent.mkdir(parents=True, exist_ok=True)
VERSION_FILE.write_text(
    f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={FILE_VERSION},
    prodvers={FILE_VERSION},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Conduit contributors'),
          StringStruct('FileDescription', 'Conduit'),
          StringStruct('FileVersion', '{FILE_VERSION_STRING}'),
          StringStruct('InternalName', 'Conduit'),
          StringStruct('LegalCopyright', 'Copyright (C) 2026 Conduit contributors'),
          StringStruct('OriginalFilename', 'Conduit.exe'),
          StringStruct('ProductName', 'Conduit'),
          StringStruct('ProductVersion', f'{PRODUCT_VERSION}')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)""",
    encoding="utf-8",
)

hidden_imports = sorted(
    set(
        collect_submodules("app")
        + [
            "app.configured_networks",
            "app.wire_stealth",
            "app.network_watcher",
            "app.startup",
            "app.firewall_helper",
            "app.windows_firewall",
            "ntsecuritycon",
            "pynput.keyboard._win32",
            "pynput.mouse._win32",
            "pythoncom",
            "pywintypes",
            "win32api",
            "win32clipboard",
            "win32com.client",
            "win32com.server",
            "win32com.server.exception",
            "win32com.shell",
            "win32com.shell.shell",
            "win32com.shell.shellcon",
            "win32con",
            "win32event",
            "win32file",
            "win32gui",
            "win32pipe",
            "win32process",
            "win32security",
            "win32ts",
            "win32ui",
            "winerror",
        ]
    )
)

datas = collect_data_files("customtkinter") + [
    (str(ASSETS / "app_icon.ico"), "app/assets"),
    (str(ROOT / "LICENSE"), "."),
    (str(NOTICES), "."),
    (str(ROOT / "app" / "bin" / "conduit_streamer.dll"), "app/bin"),
]
if BUILD_COMMIT_FILE.is_file():
    datas.append((str(BUILD_COMMIT_FILE), "app"))

a = Analysis(
    ["run.py"],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
def _keep_bundled_data(dest_path):
    parts = dest_path.replace("\\", "/").lower().split("/")
    if len(parts) >= 2 and parts[0] == "_tcl_data" and parts[1] == "tzdata":
        return False
    if len(parts) >= 2 and parts[0] == "_tk_data" and parts[1] == "images":
        return False
    if (
        len(parts) >= 3
        and parts[0] in ("_tcl_data", "_tk_data")
        and parts[1] == "msgs"
        and parts[2].endswith(".msg")
        and not parts[2].startswith("en")
    ):
        return False
    return True


a.datas = [entry for entry in a.datas if _keep_bundled_data(entry[0])]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Conduit",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    # Remote input must reach elevated windows on the controlled computer.
    uac_admin=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ASSETS / "app_icon.ico"),
    version=str(VERSION_FILE),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=f"Conduit-v{PRODUCT_VERSION}",
)
