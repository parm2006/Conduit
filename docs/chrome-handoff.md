# Set up Chrome window handoff on Windows

Repeat these steps on **each PC** that sends or receives windows, using the Windows account and Chrome profile you use with Conduit. The [stable v7.3.1 release](https://github.com/parm2006/Conduit/releases/tag/v7.3.1) includes the Chrome preview extension. A fresh installation also needs a small local program that connects Chrome to Conduit. This preview requires building that helper from source.

## 1. Prepare the files

Install Conduit on both PCs and confirm normal keyboard and mouse sharing works. Download the [v7.3.1 source](https://github.com/parm2006/Conduit/archive/refs/tags/v7.3.1.zip), extract it to a permanent folder, and open PowerShell in the folder containing `ConduitBrowserHost.spec`. With Python 3.11 for Windows installed, run these commands one at a time. Stop if any command fails.

```powershell
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m PyInstaller ConduitBrowserHost.spec
```

Check that `dist\ConduitBrowserHost.exe` exists. Keep it in place after setup.

## 2. Load the extension

1. Download [ConduitBrowserHandoff-v7.3.1.zip](https://github.com/parm2006/Conduit/releases/download/v7.3.1/ConduitBrowserHandoff-v7.3.1.zip) and choose **Extract All**. Alternatively, run `.\scripts\build_browser_extension.ps1` from the source folder and use `build\browser-handoff-extension`.
2. Open `chrome://extensions` in Chrome and turn on **Developer mode**.
3. Click **Load unpacked** and select the folder containing `manifest.json`. Keep that folder in place.
4. Find **ConduitBrowserHandoff** and copy its 32-letter **ID**. Use the ID displayed on this PC.

## 3. Register the local helper

In the same PowerShell window, run the following and paste the ID when prompted.

```powershell
$extensionId = Read-Host "Chrome extension ID"
.\scripts\register_browser_handoff_dev.ps1 -Browser Chrome -ExtensionId $extensionId
```

This registers the helper for your Windows account and allows the specified Chrome extension to use it. If you move the files or the ID changes, repeat registration with the current ID.

## 4. Verify both ends

Start Conduit, connect the PCs, and apply the display layout. On each PC, reload the extension at `chrome://extensions`, then click its toolbar icon under **Extensions**. Look for **Connected to local Conduit.** This confirms the local link only.

Open a regular Chrome window with a single public HTTPS page. Hold **Ctrl** and drag the window by its tab strip to the configured edge. Check that the page opens on the other PC and the original stays open. Incognito windows are unsupported.

If the popup says **Not connected**, check the helper path and the extension ID, repeat step 3, and reload the extension. If both popups show a connection, check the Conduit session and display layout. Managed browsers may restrict unpacked extensions or native messaging. Ask your administrator if either is blocked.

## Remove the preview

Under `chrome://extensions`, copy the ID before removing the extension. From the source folder run the following, then remove the extension in Chrome.

```powershell
$extensionId = Read-Host "Chrome extension ID"
.\scripts\register_browser_handoff_dev.ps1 -Browser Chrome -ExtensionId $extensionId -Mode Unregister
```
