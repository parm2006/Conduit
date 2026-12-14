# Set up Chrome window handoff on Windows

Repeat these steps on **each PC** that sends or receives windows, using the Windows account and Chrome (or Edge) profile you use with Conduit.

Beginning in Conduit **7.3.3**, the Windows installer from [Releases](https://github.com/parm2006/Conduit/releases/latest) automatically bundles and registers the local native-messaging helper (`ConduitBrowserHost.exe`) and unpacked extension files inside `C:\Program Files\Conduit\BrowserHandoff\`. No separate ZIP download, Python install, or PowerShell registration script is required.

## 1. Install Conduit

1. Download and run `Conduit-v*-Setup.exe` from the [latest Conduit release](https://github.com/parm2006/Conduit/releases/latest) on each PC.
2. Confirm normal keyboard and mouse sharing works between the PCs.

## 2. Load the extension (one-time per PC)

Because Chromium blocks installers from silently activating unpacked extensions, load the installed folder once in Chrome (or Edge):

1. Open Conduit, click the **⚙ Settings** button in the bottom-right corner, and open **Browser handoff**.
2. Click **Open extension folder** (or navigate to `C:\Program Files\Conduit\BrowserHandoff\extension`).
3. Open `chrome://extensions` in Chrome (or `edge://extensions` in Edge) and turn on **Developer mode**.
4. Click **Load unpacked** and select that `extension` folder containing `manifest.json`. Keep the folder in place (the extension ID `gbfkiojnaidaamihoaikgddkcmfeafma` is pinned automatically).

## 3. Verify both ends

1. Start Conduit, connect the PCs, and apply the display layout.
2. Open Chrome on each PC once and click the **ConduitBrowserHandoff** toolbar icon under **Extensions** to confirm it shows **Connected to local Conduit.** (After the extension is installed once, Conduit can also wake a closed Chrome window automatically on the receiving PC when you drag tabs across.)
3. Open a regular Chrome window with a public HTTPS page, hold **Ctrl** (to copy) or **Ctrl + W** (to move and close the source window), and drag the window by its tab strip across the configured screen edge. Incognito windows are unsupported.

If the popup says **Not connected**, confirm Conduit is running on that PC, reload the extension at `chrome://extensions`, and check whether a browser policy restricts unpacked extensions or `HKLM` native messaging hosts (`com.conduit.browser_handoff`).

## Upgrading from Conduit 7.3.2 or earlier

If you previously registered a per-user development host under `7.3.2` or earlier (`HKCU`), unregister the old development entry from an earlier source checkout so Chrome uses the installed `HKLM` registration cleanly:

```powershell
.\scripts\register_browser_handoff_dev.ps1 -Browser Chrome -Mode Unregister
```

Uninstalling Conduit automatically unregisters `com.conduit.browser_handoff` from Chrome and Edge and removes `C:\Program Files\Conduit\BrowserHandoff\`.

## Running from a source checkout (developers)

When running Conduit from source instead of the installer:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_browser_host.ps1
.\scripts\build_browser_extension.ps1
.\scripts\register_browser_handoff_dev.ps1 -Browser All
```

After updating native host code from source, rebuild and update your local dev registration with `.\scripts\update_browser_handoff_dev.ps1`. To remove the development registration later, run `.\scripts\register_browser_handoff_dev.ps1 -Browser All -Mode Unregister`.
