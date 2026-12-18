import hashlib
import io
from pathlib import Path
import ssl
import tempfile
import unittest
from urllib.error import URLError
from unittest.mock import patch

from app.updater import (
    API_URL,
    Download,
    _clean_installer_env,
    download_update,
    fetch_url,
    launch_installer,
    select_update,
    stage_installer,
    verified_installer,
)


def release(version, *, preview=False, data=b'installer'):
    name = f'Conduit-v{version}-Setup.exe'
    base = f'https://github.com/parm2006/Conduit/releases/download/v{version}/'
    return dict(tag_name=f'v{version}', prerelease=preview, draft=False, assets=[
        dict(name=name, size=len(data), browser_download_url=base + name),
        dict(name='SHA256SUMS.txt', browser_download_url=base + 'SHA256SUMS.txt'),
    ])


class UpdaterTests(unittest.TestCase):
    def test_critical_title_marker(self):
        item = release('9.0.0')
        self.assertFalse(select_update([item], '8.0.0').critical)
        item['name'] = '[Critical] Conduit 9.0.0'
        self.assertTrue(select_update([item], '8.0.0').critical)

    def test_source_launch_cannot_install(self):
        with patch('app.updater.can_install', return_value=False), patch('app.updater.stage_installer') as stage:
            with self.assertRaises(RuntimeError): launch_installer(None)
            stage.assert_not_called()

    def test_install_launches_protected_copy_and_schedules_cleanup(self):
        path = Path('C:/Program Files/Conduit-Update-test/Conduit-v7.3.4-Setup.exe')
        dirty_env = {
            'SystemRoot': 'C:/Windows',
            'LOCALAPPDATA': 'C:/Users/test/AppData/Local',
            'PATH': 'C:/Temp/_MEI12345;C:/Windows/System32',
            '_PYI_APPLICATION_HOME_DIR': 'C:/Temp/_MEI12345',
            '_PYI_ARCHIVE_FILE': 'C:/Program Files/Conduit/Conduit.exe',
            '_PYI_PARENT_PROCESS_LEVEL': '1',
            '_PYI_SPLASH_IPC': '1234',
            '_MEIPASS': 'C:/Temp/_MEI12345',
            '_MEIPASS2': 'C:/Temp/_MEI12345',
            'OPENSSL_MODULES': 'C:/Temp/_MEI12345/ossl-modules',
            'PYTHONHOME': 'C:/Temp/_MEI12345',
            'PYTHONPATH': 'C:/Temp/_MEI12345',
            'TCL_LIBRARY': 'C:/Temp/_MEI12345/_tcl_data',
            'TK_LIBRARY': 'C:/Temp/_MEI12345/_tk_data',
        }
        with (patch.dict('app.updater.os.environ', dirty_env, clear=True),
              patch.object(__import__('sys'), '_MEIPASS', 'C:/Temp/_MEI12345', create=True),
              patch('app.updater.can_install', return_value=True),
              patch('app.updater.stage_installer', return_value=path),
              patch('app.updater.subprocess.Popen') as launch,
              patch('win32api.GetSystemDirectory', return_value='C:/Windows/System32'),
              patch('win32file.MoveFileEx') as cleanup):
            process = launch_installer(None)
        launch.assert_called_once()
        args, kwargs = launch.call_args
        self.assertEqual(args, ([str(path)],))
        self.assertEqual(kwargs['cwd'], 'C:/Windows/System32')
        passed_env = {k.upper(): v for k, v in kwargs['env'].items()}
        for banned in (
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
        ):
            self.assertNotIn(banned, passed_env)
        self.assertEqual(passed_env['PYINSTALLER_RESET_ENVIRONMENT'], '1')
        self.assertEqual(passed_env['SYSTEMROOT'], 'C:/Windows')
        self.assertNotIn('_MEI12345', passed_env['PATH'])
        self.assertIn('C:/Windows/System32', passed_env['PATH'])
        self.assertIs(process, launch.return_value)
        self.assertEqual(cleanup.call_count, 2)

    def test_clean_installer_env_strips_pyinstaller_and_meipass_vars(self):
        cleaned = _clean_installer_env(
            {
                'SystemRoot': r'C:\Windows',
                'LocalAppData': r'C:\Users\parth\AppData\Local',
                'Path': r'C:\Users\parth\AppData\Local\Temp\_MEI999\;' + r'C:\Windows\System32',
                '_pyi_application_home_dir': r'C:\Users\parth\AppData\Local\Temp\_MEI999',
                '_PYI_ARCHIVE_FILE': r'C:\Program Files\Conduit\Conduit.exe',
                '_PYI_PARENT_PROCESS_LEVEL': '1',
                '_PYI_SPLASH_IPC': '999',
                '_meipass': r'C:\Users\parth\AppData\Local\Temp\_MEI999',
                '_meipass2': r'C:\Users\parth\AppData\Local\Temp\_MEI999',
                'openssl_modules': r'C:\Users\parth\AppData\Local\Temp\_MEI999\ossl-modules',
                'pythonhome': r'C:\Users\parth\AppData\Local\Temp\_MEI999',
                'PYTHONPATH': r'C:\Users\parth\AppData\Local\Temp\_MEI999',
                'tcl_library': r'C:\Users\parth\AppData\Local\Temp\_MEI999\tcl',
                'TK_LIBRARY': r'C:\Users\parth\AppData\Local\Temp\_MEI999\tk',
            },
            meipass=r'C:\Users\parth\AppData\Local\Temp\_MEI999',
        )
        self.assertEqual(
            cleaned,
            {
                'SystemRoot': r'C:\Windows',
                'LocalAppData': r'C:\Users\parth\AppData\Local',
                'Path': r'C:\Windows\System32',
                'PYINSTALLER_RESET_ENVIRONMENT': '1',
            },
        )

    def test_windows_staging_uses_explicit_security_and_verifies_copy(self):
        import win32api
        import win32con
        import win32security
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally:
            token.Close()
        real_sid = win32security.CreateWellKnownSid
        # Run real Win32 secure file creation without requiring administrator
        # elevation in tests; production uses Administrators ownership.
        def test_sid(kind):
            return user if kind == win32security.WinBuiltinAdministratorsSid else real_sid(kind)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'Conduit-v7.3.2-Setup.exe'
            source.write_bytes(b'installer')
            download = Download(source, hashlib.sha256(b'installer').hexdigest(), 9)
            with patch('win32com.shell.shell.SHGetFolderPath', return_value=directory), patch('win32security.CreateWellKnownSid', side_effect=test_sid):
                staged = stage_installer(download)
            self.assertEqual(staged.read_bytes(), b'installer')
            descriptor = win32security.GetFileSecurity(str(staged), win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
            self.assertEqual(descriptor.GetSecurityDescriptorOwner(), user)
            acl = descriptor.GetSecurityDescriptorDacl()
            self.assertTrue(all(acl.GetAce(i)[2] in (user, real_sid(win32security.WinLocalSystemSid)) for i in range(acl.GetAceCount())))
            source.write_bytes(b'tampered!')
            self.assertEqual(staged.read_bytes(), b'installer')
            with patch('win32com.shell.shell.SHGetFolderPath', return_value=directory), patch('win32security.CreateWellKnownSid', side_effect=test_sid):
                with self.assertRaises(ValueError): stage_installer(download)

    def test_channels_and_numeric_preview_order(self):
        releases = [release('7.3.2-beta.2', preview=True), release('7.3.2-beta.10', preview=True), release('7.3.1')]
        self.assertIsNone(select_update(releases, '7.3.1'))
        self.assertEqual(select_update(releases, '7.3.2-beta.1').version, '7.3.2-beta.10')
        self.assertEqual(select_update([release('7.3.2')], '7.3.2-beta.10').version, '7.3.2')
        self.assertIsNone(select_update([release('7.3.1')], '7.3.2-beta.1'))

    def test_allow_same_version_selects_matching_release_for_force_update(self):
        releases = [release('7.3.3'), release('7.3.2')]
        self.assertIsNone(select_update(releases, '7.3.3'))
        forced = select_update(releases, '7.3.3', allow_same_version=True)
        self.assertIsNotNone(forced)
        self.assertEqual(forced.version, '7.3.3')
        self.assertIsNone(select_update([release('7.3.2')], '7.3.3', allow_same_version=True))

    def test_drafts_missing_checksums_and_foreign_urls_are_ignored(self):
        bad = release('9.0.0'); bad['assets'][0]['browser_download_url'] = 'https://evil.example/setup.exe'
        draft = release('8.0.0'); draft['draft'] = True
        missing = release('10.0.0'); missing['assets'].pop()
        self.assertIsNone(select_update([bad, draft, missing], '7.3.1'))

    def test_download_verifies_content_and_rechecks_before_install(self):
        update = select_update([release('7.3.2')], '7.3.1')
        digest = hashlib.sha256(b'installer').hexdigest()
        def fetch(url):
            return io.BytesIO((digest + '  ' + update.filename).encode() if url.endswith('.txt') else b'installer')
        with tempfile.TemporaryDirectory() as directory:
            downloaded = download_update(update, Path(directory), fetch=fetch)
            self.assertEqual(verified_installer(downloaded), downloaded.path)
            downloaded.path.write_bytes(b'tampered')
            with self.assertRaises(ValueError): verified_installer(downloaded)

    def test_corrupt_download_does_not_leave_executable(self):
        update = select_update([release('7.3.2')], '7.3.1')
        def fetch(url):
            return io.BytesIO(('0' * 64 + '  ' + update.filename).encode() if url.endswith('.txt') else b'installer')
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError): download_update(update, Path(directory), fetch=fetch)
            self.assertEqual(list(Path(directory).rglob('*.exe')), [])

    def test_fetch_url_falls_back_to_winhttp_on_windows_ssl_error(self):
        class FakeResponse(io.BytesIO):
            def __init__(self, payload, final_url):
                super().__init__(payload)
                self._final_url = final_url
                self.was_closed = False

            def geturl(self):
                return self._final_url

            def close(self):
                self.was_closed = True
                super().close()

        ssl_error = URLError(ssl.SSLCertVerificationError(1, 'unable to get issuer certificate'))
        good = FakeResponse(b'[]', API_URL)
        with (
            patch('app.updater.os.name', 'nt'),
            patch('app.updater.urlopen', side_effect=ssl_error),
            patch('app.updater._winhttp_fetch', return_value=good) as winhttp_fetch,
        ):
            response = fetch_url(API_URL)
            self.assertIs(response, good)
            self.assertEqual(response.read(), b'[]')
            winhttp_fetch.assert_called_once()

        bad = FakeResponse(b'evil', 'https://evil.example/Conduit-v7.3.3-Setup.exe')
        with (
            patch('app.updater.os.name', 'nt'),
            patch('app.updater.urlopen', side_effect=ssl_error),
            patch('app.updater._winhttp_fetch', return_value=bad),
        ):
            with self.assertRaises(ValueError):
                fetch_url(API_URL)
            self.assertTrue(bad.was_closed)

        dns_error = URLError(OSError('temporary failure in name resolution'))
        with (
            patch('app.updater.os.name', 'nt'),
            patch('app.updater.urlopen', side_effect=dns_error),
            patch('app.updater._winhttp_fetch') as winhttp_fetch,
        ):
            with self.assertRaises(URLError):
                fetch_url(API_URL)
            winhttp_fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
