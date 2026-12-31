# Changelog

## [7.3.5] - 2026-12-29

### Added

- **Configured Networks (replacing Wi-Fi SSID startup)**: Added DPAPI-encrypted machine groups (`%LOCALAPPDATA%\Conduit\configured_networks`) backed by per-machine Ed25519 signing keys, pinned TLS certificate fingerprints, and a shared 256-bit group key so paired computers auto-connect across any Wi-Fi or LAN (home, work, lab, or Ethernet) without relying on Wi-Fi names, saved IPs, or spoofable MAC addresses. Includes a silent background watcher (`--conduit-network-watcher`) with bounded arrival bursts and zero offline polling, **Settings → Configured networks** controls (Auto toggle, Start/Connect, Remove), connected-only **Configure Network** / disabled **Configured** button gating, automatic latest-state sync on layout apply, 2nd-client join, and 1-to-1 role swap, and seamless background auto-connect with a 4-second Remote-Mode-style top-of-screen layout flash on each PC (`Ctrl+Shift+Alt+B` to adjust). Regular password + pairing setup remains available as a fallback.
- **Wire stealth and per-IP auth guard (`app/wire_stealth.py`)**: Added a 48-byte role-bound pre-TLS HMAC-SHA256 stealth knock with 120s replay tracking across TCP lanes (`28903–28905`) so non-Conduit scanners receive zero bytes and never see the TLS certificate. Sealed all UDP `28906` traffic in opaque AES-256-GCM envelopes (group-key encrypted for Configured Networks; legacy MAC-hash discovery encrypted and disabled entirely in Configured-Network-only mode). Added `PeerAuthGuard` allowing 10 free auth failures per IP, then exponential backoff (`2s`, `4s`, `8s`, `16s`, `32s`), then a 15-minute temporary IP block with a Server GUI status notice (and 6 free → backoff → 12th block for invalid pre-TLS probes).
- **One-to-one Server/Client role swap (`#31`)**: Added a **Swap** button on both the Server and Client tabs that appears strictly while a 1-to-1 connection is active (exactly one Server and one ready Client, zero partial/pending sessions) and hides automatically whenever a second Client connects or awaits replacement approval. Clicking **Swap** from either machine pauses active routing, swaps Server and Client roles, inverts the display topology by `(-dx, -dy)` so both machines keep identical relative physical positions and touching edges, and automatically reconnects using a pre-approved TLS fingerprint handoff (preserving existing trust pins and MAC-only persistence). Also added `ROLE_SWAP_UNAVAILABLE` (`23`), `ROLE_SWAP_FAILED` (`24`), and `CONFIGURED_NETWORK_FAILED` (`25`) error codes and guarded swap commits and replacement resolution against mid-prepare multi-client joins.

### Changed

- **All-profile `LocalSubnet` firewall with Public Wi-Fi risk warning**: Expanded Conduit's managed inbound firewall rules (`TCP 28903–28905`, `UDP 28906`, `RemoteAddresses = LocalSubnet`, `EdgeTraversal = False`, exact `Conduit.exe` scoping) to cover **Private, Domain, and Public** networks so work, campus, lab, and hotspot Wi-Fi work without manually changing Windows network profiles. Internet/routed traffic remains blocked, and active Public-only Wi-Fi displays a non-blocking **`Ready (Public Wi-Fi)`** warning recommending Configured Networks or a strong password.
- **One-click in-app updates (`Force update` and `Download & install`)**: Updated `app/update_panel.py`, `app/gui.py`, and `app/startup.py` so installed copies download, verify SHA-256, stop the background configured-network watcher task, send clean `disconnect_notice` messages to connected peers, close Conduit, and launch the verified installer in a single click (no second **Install update** button click or confirmation popup). Also stops watcher/legacy Wi-Fi scheduled tasks before deletion during mode switches and uninstall so upgrades avoid locked file handles. Source and portable copies continue downloading without auto-installing.
- **Installer Startup default & legacy Wi-Fi task cleanup**: Updated `installer/Conduit.nsi` to replace Wi-Fi SSID setup with **Manual**, **Configured networks only (auto-connect)** (now the default), and **Always**, automatically removing legacy `Conduit-Logon-WiFi-*` scheduled tasks during upgrades, mode switches, and uninstall.
- **Faster cold startup (`--onedir` + lazy imports)**: Switched PyInstaller packaging in `Conduit.spec` to `--onedir` with exact NSIS install/uninstall manifests (`scripts/generate_runtime_nsis.py`), pruned unused Tcl/Tk tzdata/images/non-English messages, and deferred heavy runtime imports (`cryptography`, `app.server`, `app.client`, `app.crypto`), toast `CTkToplevel`s, and Settings subpages until needed.

### Fixed

- **Fixed Server start and Client connect failing in packaged `7.3.5` builds (`ModuleNotFoundError` hidden by lazy imports)**: PyInstaller's static import graph missed 45 dynamically lazy-imported `app.*` modules (including `app.server`, `app.client`, `app.input_handler`, `app.clipboard_handler`, `app.file_transfer.*`, and `app.browser_handoff.*`) plus `win32clipboard`, `win32pipe`, `win32ts`, `win32gui`, `win32ui`, `win32file`, and `win32security`. Updated `Conduit.spec` to bundle `collect_submodules("app")` and all PyWin32 runtime extensions while keeping `app/gui.py` lazy imports for fast cold startup. Added `ConduitGUI.report_callback_exception` and prewarm warning logs so UI callback errors are always recorded in `conduit.log` even when `sys.stderr is None`. Added mandatory release gates in `scripts/build_release.ps1`: `scripts/verify_frozen_bundle.py` (audits 100% of `app.*` modules, `_LAZY_IMPORTS`, Win32 `.pyd`s, `blake3`, `cryptography`, `conduit_streamer.dll`, and icon) and `Conduit.exe --conduit-self-test` (`app/self_test.py`, executing a live 3-lane loopback Server ↔ Client connection, Configured Networks encrypted UDP handshake, and updater checks inside the frozen `.exe`).
- **Fixed clicking the Conduit shortcut doing nothing when already running in background mode (`0x800710E0`)**: Added a cross-UIPI `Local\ConduitShowWindow` wake event (Medium integrity label, current-user `EVENT_MODIFY_STATE | SYNCHRONIZE` only) created by `ConduitGUI` and signaled by `ConduitLauncher.exe` and duplicate `Conduit.exe` launches so clicking the Desktop or Start Menu shortcut always unhides and focuses the running window instead of silently hitting Task Scheduler `TASK_INSTANCES_IGNORE_NEW`.
- **Always-active Configured Networks watcher, `✓ Configured` auto-apply, and non-blocking updates**: Immediately started the `Conduit-Logon-Network-*` watcher task after Setup, updates, startup-mode switches, and GUI launch (with COM initialization on background threads), switched the saved button label to **`✓ Configured`**, auto-applied valid unapplied `✓` topology layouts immediately after **Configure Network** finishes, added diagnostic logs for every enrollment step, and moved one-click installer staging + watcher stop onto a background worker thread so the UI stays responsive before closing.
- **Zero-touch Configured Networks auto-connect, Server wake broadcasts, and manual-disconnect rules**: Fixed Server start (`ConduitServer.start()`) to broadcast encrypted `conduit_cn_announce` bursts over `LanDiscoveryResponder` (`SO_BROADCAST = 1`) and watch `NotifyAddrChange`/sleep wake so starting the Server immediately wakes and connects Clients (including 3-PC multi-client networks). Added `discover_configured_network_server()` in `app/network_watcher.py` so Configured-Network-only Clients resolve Servers using encrypted UDP discovery (instead of disabled legacy discovery) and wake a closed Server's watcher. Fixed `_attempt_client_auto_reconnect()` to pass `saved_record` + `configured_network` instead of TCP-connecting to the display name, and transitioned active retries cleanly into passive listening after 6 failed attempts (while always re-arming passive listening on `peer_disconnected` / `cn_connect_failed` / `server_start_failed`). Expanded arrival bursts to `(0.0, 0.5, 1.5, 3.5, 7.0)` seconds for Windows boot/Wi-Fi DHCP warmup with `INFO`-level watcher diagnostics. Added volatile session-scoped `manual_disconnect.json` markers (boot epoch via `GetTickCount64` + hashed IPv4 adapter signature; never modifying `auto_connect` in `networks.dpapi`) so manual **Stop Server** / **Disconnect** stays paused only on the same Wi-Fi/boot and automatically clears on the next Wi-Fi join/change, wake from sleep, reboot, or manual **Start** / **Connect**.
- **Top-left layout flash pop-up**: Moved `layout_flash_position()` in `app/remote_map.py` from top-center to the top-left corner `(left + 12, top + 12)` of the primary display to match Remote Mode's monitor map placement.
- **Short commit ID in Settings (`#33`)**: Embedded the 7-character lowercase Git commit SHA (`app/BUILD_COMMIT.txt`) during release builds (verified by `scripts/verify_frozen_bundle.py` and `Conduit.exe --conduit-self-test`, with `.git/HEAD` fallback in source launches) and displayed it in Settings as `Stable release (XXXXXXX)` or `Preview and stable releases (XXXXXXX)` so refreshed **Force update** builds are easy to identify.
- **Automatically reopen Conduit after updates (`#32`)**: Added `Function .onInstSuccess` in `installer/Conduit.nsi` (guarded by `$InstallComplete == "1"` and `$ExistingInstallState == "upgrade"`, clearing inherited PyInstaller env vars, checking `Local\ConduitShowWindow` / `Local\ConduitAppRunning` to prevent duplicates, and running the approved Task Scheduler task), updated `installer/WizardTheme.nsh` Finish copy for upgrades, and hardened `installer/ConduitLauncher.nsi` against watcher/shortcut launch races.
- **Fixed Wi-Fi rejoin auto-apply and stuck disconnect toast**: Updated `ConduitGUI._on_server_display_inventory()` to resolve `active_cn_id` from `session.configured_network_id`, reload `pending_cn_topo` when `routing_suspended` is set after disconnect/reconnect, cancel `_auto_restore_warning_timer`, and hide `display_warning_toast`; also hid `display_warning_toast` unconditionally in `_finish_topology_apply()` on any successful topology apply.
- **Consistent taskbar feather icon across all windows**: Added `app/window_icon.py` to apply Win32 `WM_SETICON`, `GCLP_HICON` / `GCLP_HICONSM`, `iconbitmap(default=...)`, and delayed `CTkToplevel` re-application so the main window, Settings, pairing prompts, and overlays consistently display Conduit's feather icon.
- **Fixed concurrent-disconnect `AttributeError` in `WinEventDragObserver.stop()`**: Captured `_thread_id` and `_thread` into local variables before `join()` / `is_alive()` so simultaneous disconnect callbacks during role swaps clean up reliably.

## [7.3.4] - 2026-12-18

### Changed

- **Hardware H.264 streaming overhaul (QSV / NVENC / AMF, zero-RTT FEC, reorder/skip playback, live ABR)**: Enumerates true GPU hardware H.264 Media Foundation encoders via `MFTEnumEx` (matching D3D11 adapter LUID, 3-slot NV12 ring, `OptimalQuality` scaling, large GOP on-demand IDR, clean `MF_E_TRANSFORM_STREAM_CHANGE` handling, software fallback), adds viewport-sized GPU downscaling and a dedicated bounded async UDP send thread, adds backward-compatible striped XOR FEC (~25% IDR / ~15% P-frame, no NACK stalls), replaces strict drop-on-gap with a `12 ms` reorder buffer that skips unrecovered missing frames and continues smoothly (`1, 2, 3, 5` → skip `4`, display `5` with background IDR refresh), upgrades presentation to triple-buffered `Present(0, 0)`, adds closed-loop live ABR (`stream_bitrate`), and replaces forced kick-outs to Server view on transient video stalls with a non-blocking `Reconnecting video...` badge.
- **Strict MAC-only persistence and resolution**: Conduit no longer saves or falls back to any peer IPv4 address (`ip` or `successful_hosts`) in `preferences.json` or the TLS trust store. After connecting by IP once, only the peer's MAC address (plus Windows machine name, port, `machine_id`, and certificate fingerprint) is stored; future connections resolve the live IP via ARP verification and multi-interface LAN discovery and show the connected IP only while the session is active.
- **High-res crisp Remote Mode video & resilient Wi-Fi transport**: Kept DXVA/Direct3D11 video processors free of hardware auto-processing blur filters, auto-resized the D3D11 swap chain to the real viewport client size (including `<Configure>` and `show_overlay`), added explicit H.264 350ms VBV + profile fallback + burst packet pacing, raised fallback JPEG limits to `1920x1200` (`1440x900` compact) using `LANCZOS` resampling and `4:4:4` chroma subsampling, and tuned Wi-Fi stall/fallback timeouts to tolerate jitter without false drops.
- **Bulletproof Remote Mode / Wi-Fi resilience**: Enabled OS-level TCP keepalives (`10s` idle, `3s` probe interval) across control, data, and file lanes, decoupled heartbeat acknowledgments from blocking send locks with 64 KiB chunked TLS writes, raised transient handshake/heartbeat/handoff tolerances, added silent MAC-only Client auto-reconnect, and added automatic Server topology restore when a Client reconnects with matching displays after a temporary drop.
- **Single-EXE dist cleanup**: Updated `scripts/build_release.ps1` to purge stale `Conduit-v*.exe` outputs before building.

### Fixed

- **Fixed in-app updates failing with missing Python modules & cascading popups**: Stripped inherited PyInstaller bootloader variables (`_PYI_APPLICATION_HOME_DIR`, `_PYI_ARCHIVE_FILE`, `_PYI_PARENT_PROCESS_LEVEL`, `_PYI_SPLASH_IPC`, `_MEIPASS`, `_MEIPASS2`, `OPENSSL_MODULES`, `PYTHONHOME`, `PYTHONPATH`, `TCL_LIBRARY`, `TK_LIBRARY`, and temporary `_MEI` `PATH` entries) and set `PYINSTALLER_RESET_ENVIRONMENT=1` in `app/updater.py` and `installer/Conduit.nsi` (`.onInit`, pre-uninstall, and `Section "Uninstall"`) so child helpers no longer look for modules inside an exited app's temp folder (fixing upgrades from `7.3.3` too), and refreshed GitHub release metadata when clicking **Download update** in `app/update_panel.py` so same-version refreshes never fail size verification.
- **Consolidated installer failures into one clear dialog**: Suppressed duplicate error popups during silent upgrades (`/S`), included the exact failing reason and exit code in Setup failure dialogs, added a 5-second exit-wait retry loop in `PreflightUpgrade` for a just-exiting `Conduit.exe`, and caught unhandled helper exceptions cleanly in `run.py` so headless installer helpers never stack PyInstaller error dialogs.

## [7.3.3] - 2026-12-13

### Added

- Stable `ConduitSetup.exe` web installer (MSVC C++17, Control Flow Guard, about 280 KB). It finds the latest stable release on GitHub, downloads `Conduit-v<version>-Setup.exe`, checks the file's size and SHA-256 against `SHA256SUMS.txt` (holding the file locked from the check until launch), and runs it. The same pinned binary (`installer\web\ConduitSetup.exe`) ships with every release, so Windows SmartScreen reputation builds once instead of resetting with each new installer.
- Native C++17 `ConduitBrowserHost.exe` Win32 stdio-to-named-pipe relay (~143 KB with Control Flow Guard), replacing the second PyInstaller native-host binary.
- Pinned Chromium extension key and deterministic ID (`gbfkiojnaidaamihoaikgddkcmfeafma`) so `Setup.exe` bundles the unpacked extension and host manifest and automatically registers Chrome and Edge native messaging under `HKLM` (cleanly removed on uninstall or upgrade).
- **Open extension folder** and **Copy folder path** controls in **⚙ Settings → Browser handoff**, plus an updated [docs/chrome-handoff.md](docs/chrome-handoff.md) guide.
- Live **Remote Mode** toggling while the Server is running so you can switch Remote Mode on or off without restarting the Server or disconnecting Clients.
- MAC-address-based saved machines & **⚙ Settings → Machine info**: first connection by IP saves each peer's Windows name, current IPv4 address, and MAC address; saved Servers appear by name (while showing the resolved IP underneath), automatically update if renamed, resolve DHCP IP changes via ARP and privacy-preserving LAN discovery, and keep TLS certificate trust pinned across IP changes. Both **IP** and **MAC** are shown in **Settings → Machine info**.
- **Force update** button in **⚙ Settings → Updates** to re-download, SHA-256 verify, and reinstall the latest published release for the current channel even when the version number matches (e.g. a refreshed `7.3.3` build).

### Changed

- Streamlined GitHub release uploads to `Conduit-v7.3.3-Setup.exe` and `SHA256SUMS.txt` (with `LICENSE` and `THIRD_PARTY_NOTICES.txt` installed inside `C:\Program Files\Conduit\`).
- Reduced antivirus false-positive risk in the unsigned installer: `ConduitBrowserHost.exe` is now a pure stdio-to-pipe relay with no process enumeration (Conduit derives the browser identity from the pipe client itself), and Setup no longer calls Wi-Fi APIs directly — **+ Current Wi-Fi** in Setup saves the connected network when installation finishes.

### Fixed

- Fixed intermittent `Ctrl` + drag KVM fallthrough/snap-back by continuing to suppress normal screen switching after a Chrome drag claims the edge band, and cleared `MoveTracker` sessions promptly when `Ctrl + W` closes a source window or a drag is superseded.
- Automatically wake Chrome unelevated (via Windows Explorer shell automation) and reuse its lone blank window when a browser handoff targets a PC where Chrome has no open windows, while revoking stale browser capabilities cleanly on Chrome/client disconnect and keeping Server capture-overlay focus during incoming handoffs.
- Reduced false Client disconnects over Wi-Fi by increasing the heartbeat watchdog timeout (`6s` -> `15s`) and edge handoff timeout (`0.75s` -> `2.5s`), and recovering cleanly back to the Server on a single transient handoff timeout without dropping the Client connection.
- Eliminated file-transfer throughput bottlenecks: enabled `TCP_NODELAY` and 1 MiB socket buffers on the Client/Server file lane, increased the sender sliding window (`1 MiB` -> `4 MiB`) with multi-file pipelining and per-chunk incompressible bailout, kept a persistent read handle + 1-record decrypt cache (and removed unnecessary ephemeral `fsync`) in `StagedFile`, switched `VirtualPastePublisher`'s COM STA loop to event-driven `MsgWaitForMultipleObjects` with throttled Explorer popup observation, and switched transfer toast speeds to a rolling 2-second window.
- Fixed keyboard `Tab` / `Shift+Tab` traversal and `Enter`/`Space` button activation across every page: fixed Windows **NumLock** (`0x08`) blocking traversal/activation, fixed `TopologyEditor.keyboard_clients()` crashing on the **Server (Host)** tab (`PlacedMachine.group.machine_id`), fixed same-row left-to-right Tab ordering (e.g. **Settings → Startup**), and excluded read-only status/detail textboxes from focus.
- Fixed GitHub update checks and downloads failing with `SSLCertVerificationError` on Windows machines missing newly rotated root CAs (e.g. Sectigo `E46`) in the static OpenSSL store by falling back to Windows native WinHTTP (SChannel + AuthRoot CTL) with identical HTTPS and GitHub host validation.

## [7.3.2] - 2026-12-13

### Added

- Built-in update discovery in **⚙ Settings** with background startup checks, size/SHA-256 verification, and elevated Program Files installer staging.
- BLAKE3 hashing for local digests and negotiated file-content verification (`blake3` preferred with `sha256` fallback for older peers), using memory-mapped source hashing with a Windows deny-write/delete handle.
- Chrome handoff setup guide ([docs/chrome-handoff.md](docs/chrome-handoff.md)).

### Fixed

- Wake the Server window out of background/minimized mode when a new Client connects or awaits replacement approval (while staying hidden during connection reload).
- Guard `--conduit-check-wifi` with a session-scoped named mutex (`Local\ConduitAppRunning`) so Wi-Fi reconnect events never spawn an extra instance while Conduit is already open.
- Detect Windows 11 Explorer `OperationStatusWindow` copy/conflict prompts during virtual file pastes, accurately report `"Waiting for Windows Explorer"`, and bring the dialog in front of non-Explorer windows.
- Hardened error/traceback redaction in production logs, constant-time digest comparisons (`hmac.compare_digest`), and strict `stream_start` IPv4/port/rate bounds validation.
- Nonblocking 5-second background file manifest preparation, decimal (`KB`/`MB`/`GB`/`TB`) file sizes, first-paste offer-race locking, stale queued paste cancellation (`StaleQueuedPaste`), edge-crossing unlock while Explorer copies, and 15-second receiver stall timeout (`TransferStalledTimeout`).
- Native H.264 IDR UDP burst pacing (`PaceBurst`), out-of-order IDR preservation, Annex-B IDR fallback, encoder output recovery, cursor-in-frame policy metadata, and 150% DPI / safe entry-warp geometry.

## [7.3.2-beta.3] - 2026-12-13

### Fixed

- Display file-transfer sizes in base-1000 decimal units (`KB`/`MB`/`GB`/`TB`) with clean rounding rollover at `999.95`.
- Allow cursor screen-edge crossing while Windows Explorer is actively copying or displaying a file prompt, while still latching during paste injection and cancelled-directory cleanup.
- Re-emit `"Waiting for Windows Explorer"` when a queued paste starts and when an Explorer file-collision prompt opens mid-copy.
- Cancel stale queued file pastes (`StaleQueuedPaste`) after 2 seconds when the foreground window has changed so unrelated windows no longer receive late `Ctrl+V` injections.

## [7.3.2-beta.2] - 2026-12-13

### Added

- BLAKE3 hashing for local digests and negotiated file-content verification (`blake3` preferred with `sha256` fallback for older peers), using memory-mapped source hashing with a Windows deny-write/delete handle.
- Chrome handoff setup guide ([docs/chrome-handoff.md](docs/chrome-handoff.md)).

### Fixed

- Nonblocking 5-second background file manifest preparation, first-paste offer-race locking, disconnect cleanup, 15-second receiver read-stall timeout (`TransferStalledTimeout`), and nonblocking Tk transfer-status draining.
- Native H.264 IDR UDP burst pacing (`PaceBurst`), out-of-order IDR preservation, Annex-B IDR fallback, encoder output recovery, cursor-in-frame policy metadata, and 150% DPI / safe entry-warp geometry.

## [7.3.2-beta.1] - 2026-11-22

### Added

- Updates tab with background checks on installed launches, verified installer downloads, and explicit installation. Preview builds receive newer preview and stable releases; stable builds receive stable releases only.

### Fixed

- Remote-control capture windows use Conduit's infinity icon, and source launches have their own Windows taskbar identity.
- Session teardown releases the registry lock before disconnect callbacks, preventing callbacks waiting for the GUI from deadlocking session reads.
- Native video loopback tests select an available UDP port instead of a fixed port that Windows may reserve.

This is a prerelease for further multi-computer testing. Future Velopack migration is tracked in #27.

## [7.3.1] - 2026-11-07

### Fixed

- Made installed Conduit shortcuts searchable in Windows with a dedicated launcher, whether automatic sign-in startup is enabled or disabled.

- Fixed first-time installation failing to create the approved launch task.
- Kept native video resize and cleanup off the GUI thread to prevent a renderer deadlock from blocking background-mode recovery and exit.
- Conduit now runs elevated to control apps such as Windhawk; direct executable and portable launches request administrator approval.

### Added

- Approve installed Conduit once during setup, then launch it from the desktop or Start menu without repeated administrator prompts.
- Choose automatic launch at sign-in separately for each computer in the installer.
