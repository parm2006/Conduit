# Conduit 7.3.2-beta.1

A fast Windows wireless KVM for sharing your mouse, keyboard, newest clipboard item, on-paste file relay, low-latency native hardware video streaming, and cross-machine browser window handoff across one Server and up to two Clients on the same local network.

[![Download Latest Release](https://img.shields.io/github/v/release/parm2006/Conduit?label=Download%20Latest%20Release)](https://github.com/parm2006/Conduit/releases/latest)

For preview testing, install [7.3.2-beta.1](https://github.com/parm2006/Conduit/releases/tag/v7.3.2-beta.1) on each computer. The latest stable release remains available through the download link above.

---

## ✨ Features

- **Cross-Machine Browser Window Handoff (Chrome Preview)**: Drag Google Chrome tabs and windows across connected PCs by simply dragging them to the screen edge. Copy tabs or cut/move windows across displays with dedicated keybinds.
- **Multi-PC Control**: Seamless cursor and keyboard routing across one Server and up to two Clients with multi-monitor support.
- **Hardware Input Pipeline**: Native hardware scan-code injection and 1:1 synchronized absolute cursor coordinate projection across machines.
- **Native Hardware Video Streaming**: Native 60 FPS DXGI Desktop Duplication capture, hardware H.264 MFT encoding/decoding, AES-GCM encrypted UDP transport, and Direct3D 11 swapchain presentation.
  > [!NOTE]
  > Video stream transfer is in active development. While it is fully functional, hardware-accelerated, and provides low-latency synchronized cursor control, it is not yet 100% perfect across all network conditions and setups, but is in a solid, usable state.
- **Shared Clipboard & Files**: Syncs the global newest clipboard item (text, images, HTML/RTF) and provides an on-paste file relay for files and folders.
- **Visual Display Arrangement**: Displays each Windows machine name in the layout; drag and snap screen edges, then click **Apply**.
- **Secure by Default**: Authenticated pairing, TLS identity, AES-GCM authenticated media encryption, and private network firewall rules.
- **Remote Mode**: Before starting the Server, enable the bottom Remote Mode switch. Only the Client monitor you control is shown fullscreen on the Server primary display, with its aspect ratio preserved. Choose the pointer and quality under **Settings → Remote video**. The switch stays locked until the Server stops and defaults off on a fresh launch.

The live monitor map stays at the Server primary screen's upper-left corner, including while the GUI is hidden. It is 70% opaque, click-through, unlabeled, and grouped by computer color. Its active squircle tile grows 15% with a white outline. Moving the cursor into the surrounding hide region temporarily hides the map. Server monitors are never streamed.

Connection reload waits three seconds for Clients, restores accepted positions by machine identity, and invokes the existing layout checkmark. Invalid layouts reveal the GUI with the normal validation highlights. Later arrivals require a manual checkmark press. Reload preserves the current Remote Mode choice.

---

## 🚀 Quick Start (Recommended)

1. **Install**: Run the installer on each Windows 10/11 PC from [Releases](https://github.com/parm2006/Conduit/releases/latest).
2. **Start Server**: On your host PC, select **Server (Host)**, enter a shared password, and click **Start Server**.
3. **Connect Clients**: On client PCs, enter the Server IP, port, and password, then click **Connect** (a third Client may replace one of the two connected Clients; unanswered requests close after 15 seconds).
4. **Pair & Arrange**: Approve the pairing code on first connect, arrange the screens so edges touch, and select **Apply**.

Approve administrator access once during installation. The installed desktop and Start menu shortcuts launch Conduit through an approved per-user Windows scheduled task, without repeated UAC prompts. Choose **Open on startup** in Setup or under **⚙ Settings → Startup** on each PC. It starts unchecked. **Always** opens Conduit at Windows sign-in, even offline. **Specific networks only** checks connected Wi-Fi at sign-in and after a successful Wi-Fi connection. Add up to 10 names with **+** or **Add current Wi-Fi**, then save. Names are case-sensitive and encrypted for the current Windows user. If Windows blocks Wi-Fi access, automatic matching is skipped.

Manual launch works everywhere. Quitting keeps Conduit closed until the next matching connection or enabled sign-in. Switching networks does not close it. A matching name can open the app on public Wi-Fi and grants no extra firewall or pairing permissions. Uninstall removes the scheduled tasks. Install using your own Windows administrator account; these shortcuts are configured for that account.

Conduit runs elevated so remote mouse and keyboard input can reach elevated apps such as Windhawk. Opening the executable directly, including a portable copy, still requests administrator approval. When running from source with `run.bat`, use an administrator terminal for the same input access.

---

## 🌐 Browser Window Handoff (Chrome Preview)

Conduit supports bidirectional transfer of active Google Chrome tabs and windows across connected computers.

### 🖱️ Gestures & Keybinds

| Gesture / Hotkey | Action | Description |
| --- | --- | --- |
| **`Ctrl` + Drag Tab to Edge** | **Copy Window / Tabs** | Drag a Chrome tab or window to the configured screen edge while holding `Ctrl`. Opens the tabs on the adjacent PC while keeping your original window intact. |
| **`Ctrl + W` + Drag Tab to Edge** | **Move Window / Tabs (Cut)** | Drag a Chrome tab or window to the screen edge while holding `Ctrl + W`. Opens the tabs on the adjacent PC and automatically closes the source window. |
| **Normal Edge Transition** | **Standard KVM** | Moving the mouse or dragging any regular window to the screen edge seamlessly transitions the cursor/input without touching your browser. Conduit automatically falls back to standard KVM if the extension is not installed. |

### 🔌 Chrome Extension Setup (Step-by-Step)

Chrome requires loading the extension as an **unpacked folder** (not uploading the `.zip` file directly):

#### Option A: From Release Download
1. Download **`ConduitBrowserHandoff-v7.3.0.zip`** from the [Releases page](https://github.com/parm2006/Conduit/releases/latest).
2. Right-click the `.zip` file and select **Extract All...** to extract it into a folder (e.g., `Downloads\ConduitBrowserHandoff-v7.3.0`).
3. In Google Chrome, go to:
   ```text
   chrome://extensions
   ```
4. Turn **ON** the **Developer mode** toggle in the top-right corner.
5. Click the **Load unpacked** button in the top-left toolbar.
6. In the folder picker dialog, select the extracted folder (the directory containing `manifest.json`) and click **Select Folder**.

#### Option B: From Git Repository / Source
1. In `chrome://extensions` with **Developer mode ON**, click **Load unpacked**.
2. Select the repository folder path:
   ```text
   build\browser-handoff-extension
   ```
   *(This folder is built automatically by `scripts\build_browser_extension.ps1` or `run.bat`).*

Once loaded, the extension connects automatically to Conduit's local native messaging host (`com.conduit.browser_handoff`). When Conduit starts, the extension icon indicates a connected state.

---

## ⌨️ Server Hotkeys

Use these on the physical Server keyboard:

| Hotkey | Action |
| --- | --- |
| Hold `Ctrl`, tap `Space` twice | Return roaming cursor to the center of the Server primary display |
| `Ctrl + Alt + Shift + B` | Toggle synchronized background mode |
| `Ctrl + Alt + Shift + R` | Reconnect and restore local control |
| `Ctrl + Alt + Shift + Esc` | Close Conduit across all connected machines |

---

## 🔒 Network & Firewall

Conduit uses TCP ports 28903-28905 and UDP port 28906. The installer creates managed firewall rules restricted to Private networks and the local subnet. Choosing No cancels installation. Uninstall cleanly removes Conduit's firewall rules.

Run only one Server instance per port range. Close the installed Conduit app before testing the source version through `run.bat`, including any copy hidden in background mode. Windows listeners reserve their ports exclusively; a second instance reports a startup error instead of sharing connections with the first.

---

## Code Signing and Privacy

Conduit release binaries and installers are unsigned open-source community builds. They do not include an Authenticode digital signature.

Downloads are published on the [GitHub Releases page](https://github.com/parm2006/Conduit/releases/latest). Always verify downloaded files against the release's [SHA-256 checksums](https://github.com/parm2006/Conduit/releases/latest/download/SHA256SUMS.txt). Conduit's data handling is described in the [privacy policy](PRIVACY.md).

---

## 🛠️ Building & Development

<details>
<summary>Run from Source or Build Release (Click to expand)</summary>

### Run from Source
```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe run.py
```

### Keyboard navigation

Use **Tab** or **Shift+Tab** to move through visible controls. **Enter** or **Space** activates a focused button, tab or switch. In text fields, Space types a space. Use **Down** or **F4** to open the server address list. In the display grid, **Enter** or **Space** cycles through clients and the arrow keys move the selected client. Tab to the checkmark to apply.

### Remote video testing

Run the same test build on both PCs. Enable **Remote Mode** before starting the Server. In **Settings → Remote video** on the Server, choose **Server cursor** for immediate local feedback or **Client cursor** to see the pointer captured with the remote image. Save, return to the Server display and cross back to apply changes. A capture driver that already embeds the pointer in the desktop image can still show it in Server cursor mode.

Start with **Balanced** (14 Mbps), then compare **Detail** (22 Mbps) while scrolling text or dragging a window. Try **Low bandwidth** (8 Mbps) if motion stalls. These are native H.264 bitrate targets. If the first H.264 frame never arrives or video stalls, Conduit switches to JPEG over the paired connection for that client session. Enable **Compatibility mode** to skip UDP from the start. JPEG video fits within 1280 × 800, drops to 800 × 500 on a slow connection, and periodically refreshes unchanged images. For a source checkout, rebuild the DLL with `scripts/build_streamer.ps1` before testing.

### IP addresses

Open **⚙ Settings → IP addresses** to see this PC’s IPv4 address when idle, the current server and numbered clients when hosting, or the server and your own client number and address when connected. This view updates automatically. The Client connection form remembers only the most recent successful server and port.

### Updates

The Settings gear stays neutral. Its dot is green when current, yellow for a pending update, red for a release whose title starts with `[Critical]`, and gray when the status is unknown.

Starting with **7.3.2-beta.1**, installed copies check GitHub at launch and show update status at the top of **⚙ Settings**. Choose **Download update**, then **Install update** after verification. Installation closes Conduit and disconnects active sessions; the normal installer retains its consent screens. Reopen Conduit after setup completes. Install the prerelease manually once on each computer to enable this updater.

Preview builds accept newer previews and stable releases. Stable builds accept stable releases only. Checks never downgrade the application. An offline check or failed download leaves the running version untouched. Source and portable copies support manual checks/downloads; run Setup to enable installation from the app.

Downloads come from this repository's GitHub releases and must match the published SHA-256 checksum and asset size. This verifies download integrity, not an independent publisher signature. Each update release must include its matching `Conduit-v<version>-Setup.exe` and `SHA256SUMS.txt`. Preferences and trusted peers stay in their existing locations. Velopack migration is tracked in [issue #27](https://github.com/parm2006/Conduit/issues/27).

Before installation, the elevated app copies and verifies the installer in an administrator-owned staging directory in Program Files, then starts setup from a protected working directory. Protected staging is scheduled for removal on the next Windows reboot.

### Build a Release
Install `requirements-release.txt` and NSIS 3.12, then run:
```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_release.ps1
```

The build script removes old release outputs before compilation and produces `Conduit.exe`, the installer, and release assets. Pass `-DevelopmentBuild` for an unsigned development build before tagging.

### Test the source branch

Double-click `run.bat` to install the declared requirements and launch the GUI. It works from any current directory. For automated checks from a terminal:

```bat
run.bat --test
run.bat --smoke-test
```

The smoke test briefly opens the real GUI using fake endpoints, checks the toggle and native viewer/map lifecycle, and closes it without pairing or capturing input. Native capture tests require an interactive Windows desktop. Multi-computer verification steps are in `PHYSICAL_TESTING.md`.

</details>

---

## 📄 License & Contributing

Conduit is open source under GPL-3.0-only. Source code is available at https://github.com/parm2006/Conduit. Contributions and security reports: see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
