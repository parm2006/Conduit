# Changelog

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
