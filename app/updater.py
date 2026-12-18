"""GitHub release discovery and verified NSIS installer downloads."""
import ctypes
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import uuid
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from app.version import PRODUCT_VERSION

REPOSITORY = 'https://github.com/parm2006/Conduit'
API_URL = 'https://api.github.com/repos/parm2006/Conduit/releases?per_page=100'
_ALLOWED_HOSTS = (
    'api.github.com',
    'github.com',
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
)
MAX_INSTALLER_SIZE = 300 * 1024 * 1024
VERSION = re.compile(r'(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.(\d+))?')
_PYINSTALLER_ENV_KEYS = frozenset({
    '_PYI_APPLICATION_HOME_DIR',
    '_PYI_ARCHIVE_FILE',
    '_PYI_PARENT_PROCESS_LEVEL',
    '_PYI_SPLASH_IPC',
    '_MEIPASS',
    '_MEIPASS2',
    'OPENSSL_MODULES',
    'PYTHONHOME',
    'PYTHONPATH',
    'TCL_LIBRARY',
    'TK_LIBRARY',
})
logger = logging.getLogger(__name__)


def _clean_installer_env(base_env=None, *, meipass=None):
    source = os.environ if base_env is None else base_env
    meipass_value = getattr(sys, '_MEIPASS', None) if meipass is None else meipass
    norm_meipass = (
        os.path.normcase(os.path.normpath(str(meipass_value)))
        if meipass_value
        else None
    )
    cleaned = {}
    for key, value in source.items():
        upper_key = key.upper()
        if upper_key in _PYINSTALLER_ENV_KEYS:
            continue
        if upper_key == 'PATH' and norm_meipass and value:
            parts = [
                part
                for part in value.split(os.pathsep)
                if not (
                    part.strip()
                    and os.path.normcase(os.path.normpath(part.strip())) == norm_meipass
                )
            ]
            cleaned[key] = os.pathsep.join(parts)
            continue
        cleaned[key] = value
    cleaned['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    return cleaned


def version_key(value):
    match = VERSION.fullmatch(value)
    if match is None:
        raise ValueError('Unsupported release version')
    major, minor, patch, stage, number = match.groups()
    return (int(major), int(minor), int(patch),
            {None: 3, 'rc': 2, 'beta': 1, 'alpha': 0}[stage], int(number or 0))


@dataclass(frozen=True)
class Update:
    version: str
    filename: str
    url: str
    checksum_url: str
    size: int
    critical: bool = False


@dataclass(frozen=True)
class Download:
    path: Path
    sha256: str
    size: int


def select_update(releases, current=PRODUCT_VERSION, *, allow_same_version=False):
    current_key = version_key(current)
    preview = '-' in current
    candidates = []
    for release in releases:
        try:
            if release.get('draft') or (release.get('prerelease') and not preview):
                continue
            version = release['tag_name'].removeprefix('v')
            key = version_key(version)
            too_old = key < current_key if allow_same_version else key <= current_key
            if too_old or ('-' in version and not preview):
                continue
            filename = f'Conduit-v{version}-Setup.exe'
            assets = {asset['name']: asset for asset in release['assets']}
            installer, checksums = assets[filename], assets['SHA256SUMS.txt']
            prefix = f'{REPOSITORY}/releases/download/v{version}/'
            if (installer['browser_download_url'] != prefix + filename or
                    checksums['browser_download_url'] != prefix + 'SHA256SUMS.txt'):
                continue
            size = installer['size']
            if not isinstance(size, int) or not 0 < size <= MAX_INSTALLER_SIZE:
                continue
            title = release.get('name')
            critical = isinstance(title, str) and title.lstrip().lower().startswith('[critical]')
            candidates.append((key, Update(version, filename, prefix + filename,
                                           prefix + 'SHA256SUMS.txt', size, critical)))
        except (KeyError, TypeError, ValueError):
            continue
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _validate_final_url(url):
    final = urlsplit(url)
    if final.scheme != 'https' or final.hostname not in _ALLOWED_HOSTS:
        raise ValueError('Unexpected update download destination')


class _WinHttpResponse:
    """Streaming HTTPS response backed by Windows WinHTTP (SChannel + AuthRoot CTL)."""

    _ACCESS_TYPE_AUTOMATIC_PROXY = 4
    _FLAG_SECURE = 0x00800000
    _QUERY_STATUS_CODE = 19
    _QUERY_FLAG_NUMBER = 0x20000000
    _OPTION_URL = 34
    _TIMEOUT_MS = 30000

    def __init__(self, url, *, headers):
        from ctypes import wintypes

        self._closed = False
        self._handles = []
        winhttp = ctypes.WinDLL('winhttp', use_last_error=True)
        HINTERNET = wintypes.HANDLE
        winhttp.WinHttpOpen.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        winhttp.WinHttpOpen.restype = HINTERNET
        winhttp.WinHttpSetTimeouts.argtypes = [HINTERNET, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        winhttp.WinHttpSetTimeouts.restype = wintypes.BOOL
        winhttp.WinHttpConnect.argtypes = [HINTERNET, wintypes.LPCWSTR, wintypes.WORD, wintypes.DWORD]
        winhttp.WinHttpConnect.restype = HINTERNET
        winhttp.WinHttpOpenRequest.argtypes = [
            HINTERNET, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPCWSTR), wintypes.DWORD,
        ]
        winhttp.WinHttpOpenRequest.restype = HINTERNET
        winhttp.WinHttpSendRequest.argtypes = [
            HINTERNET, wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t,
        ]
        winhttp.WinHttpSendRequest.restype = wintypes.BOOL
        winhttp.WinHttpReceiveResponse.argtypes = [HINTERNET, wintypes.LPVOID]
        winhttp.WinHttpReceiveResponse.restype = wintypes.BOOL
        winhttp.WinHttpQueryHeaders.argtypes = [
            HINTERNET, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPVOID,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        winhttp.WinHttpQueryHeaders.restype = wintypes.BOOL
        winhttp.WinHttpQueryOption.argtypes = [
            HINTERNET, wintypes.DWORD, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD),
        ]
        winhttp.WinHttpQueryOption.restype = wintypes.BOOL
        winhttp.WinHttpReadData.argtypes = [
            HINTERNET, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        winhttp.WinHttpReadData.restype = wintypes.BOOL
        winhttp.WinHttpCloseHandle.argtypes = [HINTERNET]
        winhttp.WinHttpCloseHandle.restype = wintypes.BOOL
        self._winhttp = winhttp

        parts = urlsplit(url)
        if not parts.hostname:
            raise ValueError('Invalid update URL')
        target = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
        user_agent = headers.get('User-Agent', f'Conduit/{PRODUCT_VERSION}')
        extra_headers = ''.join(
            f'{key}: {value}\r\n'
            for key, value in headers.items()
            if key.lower() != 'user-agent'
        )
        try:
            h_sess = winhttp.WinHttpOpen(user_agent, self._ACCESS_TYPE_AUTOMATIC_PROXY, None, None, 0)
            if not h_sess:
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpOpen failed'))
            self._handles.append(h_sess)
            winhttp.WinHttpSetTimeouts(h_sess, self._TIMEOUT_MS, self._TIMEOUT_MS, self._TIMEOUT_MS, self._TIMEOUT_MS)
            h_conn = winhttp.WinHttpConnect(h_sess, parts.hostname, parts.port or 443, 0)
            if not h_conn:
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpConnect failed'))
            self._handles.append(h_conn)
            h_req = winhttp.WinHttpOpenRequest(h_conn, 'GET', target, None, None, None, self._FLAG_SECURE)
            if not h_req:
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpOpenRequest failed'))
            self._handles.append(h_req)
            self._h_req = h_req
            ok = winhttp.WinHttpSendRequest(
                h_req,
                extra_headers or None,
                len(extra_headers),
                None,
                0,
                0,
                0,
            )
            if not ok:
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpSendRequest failed'))
            if not winhttp.WinHttpReceiveResponse(h_req, None):
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpReceiveResponse failed'))
            status = wintypes.DWORD(0)
            status_size = wintypes.DWORD(ctypes.sizeof(status))
            if not winhttp.WinHttpQueryHeaders(
                h_req,
                self._QUERY_STATUS_CODE | self._QUERY_FLAG_NUMBER,
                None,
                ctypes.byref(status),
                ctypes.byref(status_size),
                None,
            ):
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpQueryHeaders failed'))
            if not (200 <= status.value < 300):
                raise URLError(f'HTTP {status.value}')
            url_size = wintypes.DWORD(0)
            winhttp.WinHttpQueryOption(h_req, self._OPTION_URL, None, ctypes.byref(url_size))
            if url_size.value == 0:
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpQueryOption(URL) failed'))
            url_buf = ctypes.create_unicode_buffer(max(1, (url_size.value // 2) + 1))
            if not winhttp.WinHttpQueryOption(h_req, self._OPTION_URL, url_buf, ctypes.byref(url_size)):
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpQueryOption(URL) failed'))
            self._final_url = url_buf.value
        except Exception:
            self.close()
            raise

    def geturl(self):
        return self._final_url

    def read(self, size=-1):
        from ctypes import wintypes

        if self._closed:
            return b''
        read_all = size is None or size < 0
        if not read_all and size == 0:
            return b''
        out = bytearray()
        nread = wintypes.DWORD(0)
        while read_all or len(out) < size:
            chunk_size = 128 * 1024 if read_all else min(128 * 1024, size - len(out))
            buf = ctypes.create_string_buffer(chunk_size)
            if not self._winhttp.WinHttpReadData(self._h_req, buf, chunk_size, ctypes.byref(nread)):
                raise URLError(OSError(ctypes.get_last_error(), 'WinHttpReadData failed'))
            if nread.value == 0:
                break
            out.extend(buf.raw[:nread.value])
        return bytes(out)

    def close(self):
        if self._closed:
            return
        self._closed = True
        while self._handles:
            handle = self._handles.pop()
            try:
                self._winhttp.WinHttpCloseHandle(handle)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _winhttp_fetch(url, *, headers):
    return _WinHttpResponse(url, headers=headers)


def fetch_url(url):
    if urlsplit(url).scheme != 'https':
        raise ValueError('Updates require HTTPS')
    headers = {
        'User-Agent': f'Conduit/{PRODUCT_VERSION}',
        'Accept': 'application/vnd.github+json' if url == API_URL else 'application/octet-stream',
    }
    try:
        response = urlopen(Request(url, headers=headers), timeout=30)
    except URLError as error:
        if os.name == 'nt' and isinstance(error.reason, ssl.SSLCertVerificationError):
            logger.info('Retrying update request via Windows WinHTTP after SSL verification error')
            response = _winhttp_fetch(url, headers=headers)
        else:
            raise
    try:
        _validate_final_url(response.geturl())
    except Exception:
        response.close()
        raise
    return response


def check_for_updates(current=PRODUCT_VERSION, *, fetch=fetch_url, allow_same_version=False):
    with fetch(API_URL) as response:
        data = response.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError('Release listing is too large')
    releases = json.loads(data)
    if not isinstance(releases, list):
        raise ValueError('Invalid release listing')
    return select_update(releases, current, allow_same_version=allow_same_version)


def download_update(update, directory=None, *, fetch=fetch_url):
    with fetch(update.checksum_url) as response:
        manifest = response.read(65537)
    if len(manifest) > 65536:
        raise ValueError('Checksum manifest is too large')
    digests = []
    for line in manifest.decode('utf-8-sig').splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].lstrip('*') == update.filename:
            if re.fullmatch('[0-9a-fA-F]{64}', fields[0]):
                digests.append(fields[0].lower())
    if len(digests) != 1:
        raise ValueError('Installer checksum is missing or ambiguous')
    base = Path(directory) if directory else Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Conduit' / 'updates'
    base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='download-', dir=base))
    partial = stage / 'installer.part'
    try:
        digest, size = hashlib.sha256(), 0
        with fetch(update.url) as response, partial.open('xb') as output:
            while chunk := response.read(128 * 1024):
                size += len(chunk)
                if size > update.size or size > MAX_INSTALLER_SIZE:
                    raise ValueError('Installer exceeds expected size')
                digest.update(chunk)
                output.write(chunk)
        if size != update.size or not hmac.compare_digest(digest.hexdigest(), digests[0]):
            raise ValueError('Installer verification failed')
        destination = stage / update.filename
        partial.replace(destination)
        return Download(destination, digests[0], size)
    except Exception:
        partial.unlink(missing_ok=True)
        stage.rmdir()
        raise


def verified_installer(download):
    with download.path.open('rb') as installer:
        digest = hashlib.file_digest(installer, 'sha256').hexdigest()
    if download.path.stat().st_size != download.size or not hmac.compare_digest(digest, download.sha256):
        raise ValueError('Downloaded installer changed; download it again')
    return download.path


def can_install():
    """An updater must never overwrite a source checkout or portable launch."""
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return False
    import win32com.shell.shell as shell
    from win32com.shell import shellcon
    expected = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, 0, 0)) / 'Conduit' / 'Conduit.exe'
    return Path(sys.executable).resolve() == expected.resolve()


def launch_installer(download):
    if not can_install():
        raise RuntimeError('Install Conduit with Setup to enable in-app installation')
    path = stage_installer(download)
    import win32api
    # Neither executable nor working directory may be writable by an unelevated process.
    process = subprocess.Popen(
        [str(path)],
        cwd=win32api.GetSystemDirectory(),
        env=_clean_installer_env(),
    )
    # The app exits after handoff, so cleanup cannot depend on one of its threads.
    # Keep the installer available for setup, then remove it at the next reboot.
    import win32file
    import win32con
    try:
        win32file.MoveFileEx(str(path), None, win32con.MOVEFILE_DELAY_UNTIL_REBOOT)
        win32file.MoveFileEx(str(path.parent), None, win32con.MOVEFILE_DELAY_UNTIL_REBOOT)
    except OSError:
        logger.warning('Protected update staging could not be scheduled for cleanup')
    return process


def stage_installer(download):
    """Copy into an admin-owned directory, verifying the copied bytes.

    Explicit ownership matters: an elevated user's normal SID must not retain
    implicit WRITE_DAC ownership rights when running without elevation later.
    """
    import win32con
    import win32file
    import win32security
    import pywintypes
    import ntsecuritycon
    from win32com.shell import shell, shellcon

    if download.path.name != Path(download.path.name).name or not re.fullmatch(
            r'Conduit-v\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?-Setup\.exe', download.path.name):
        raise ValueError('Invalid installer filename')
    administrators = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid)
    system = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid)
    acl = win32security.ACL()
    for sid in (administrators, system):
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, 3, ntsecuritycon.FILE_ALL_ACCESS, sid)
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(administrators, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    descriptor.SetSecurityDescriptorControl(win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    # Program Files prevents a medium-integrity process replacing a parent directory.
    base = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, 0, 0))
    directory = base / f'Conduit-Update-{uuid.uuid4().hex}'
    win32file.CreateDirectory(str(directory), attributes)
    destination = directory / download.path.name
    try:
        handle = win32file.CreateFile(str(destination), win32con.GENERIC_WRITE, 0,
                                     attributes, win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
        digest, size = hashlib.sha256(), 0
        try:
            with download.path.open('rb') as source:
                while chunk := source.read(128 * 1024):
                    size += len(chunk)
                    if size > download.size:
                        raise ValueError('Installer changed during staging')
                    digest.update(chunk)
                    win32file.WriteFile(handle, chunk)
        finally:
            handle.Close()
        if size != download.size or not hmac.compare_digest(digest.hexdigest(), download.sha256):
            raise ValueError('Installer changed during staging')
        verified_installer(Download(destination, download.sha256, download.size))
        return destination
    except Exception:
        destination.unlink(missing_ok=True)
        directory.rmdir()
        raise
