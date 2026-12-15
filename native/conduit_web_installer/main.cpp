// Conduit web installer (ConduitSetup.exe).
//
// A small, rarely changing bootstrapper: it finds the latest stable Conduit
// release on GitHub, downloads that release's Conduit-v<version>-Setup.exe,
// verifies its size and SHA-256 against the release's SHA256SUMS.txt, and runs
// it. It mirrors the in-app updater's rules in app/updater.py.
//
// Keep this file stable. Any change produces a new binary, and the new binary
// has to be submitted to Microsoft again before SmartScreen recognizes it.

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <bcrypt.h>
#include <commctrl.h>
#include <objbase.h>
#include <shellapi.h>
#include <winhttp.h>

#include <array>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cwchar>
#include <mutex>
#include <string>
#include <vector>

namespace {

constexpr wchar_t kLatestUrl[] = L"https://github.com/parm2006/Conduit/releases/latest";
constexpr wchar_t kTagPrefix[] = L"https://github.com/parm2006/Conduit/releases/tag/v";
constexpr wchar_t kDownloadPrefix[] = L"https://github.com/parm2006/Conduit/releases/download/v";
constexpr wchar_t kReleasesPage[] = L"https://github.com/parm2006/Conduit/releases/latest";
constexpr wchar_t kTitle[] = L"Conduit Setup";
constexpr wchar_t kUserAgent[] = L"ConduitWebInstaller/1.0";
constexpr unsigned long long kMaxInstallerBytes = 300ull * 1024 * 1024;
constexpr unsigned long long kMaxChecksumBytes = 64ull * 1024;
constexpr int kExitOk = 0;
constexpr int kExitFailed = 1;
constexpr int kExitCancelled = 2;
constexpr int kOpenPageButton = 100;

const wchar_t* const kAllowedHosts[] = {
    L"github.com",
    L"objects.githubusercontent.com",
    L"release-assets.githubusercontent.com",
};

using Digest = std::array<unsigned char, 32>;

struct Failure {
    std::wstring message;
    std::wstring detail;
};
struct Cancelled {};

enum Stage : int { kFinding = 0, kDownloading = 1, kVerifying = 2 };

struct State {
    std::atomic<bool> cancel{false};
    std::atomic<bool> done{false};
    std::atomic<int> stage{kFinding};
    std::atomic<unsigned long long> received{0};
    std::atomic<unsigned long long> total{0};
    std::mutex mutex;
    std::wstring version;
    bool ok = false;
    Failure failure;
    std::wstring tempDir;
    std::wstring installerPath;
    HANDLE lockedInstaller = INVALID_HANDLE_VALUE;
};

State g;

std::wstring WinError(const wchar_t* what, DWORD code) {
    wchar_t buffer[160];
    swprintf_s(buffer, L"%s failed (error %lu).", what, code);
    return buffer;
}

[[noreturn]] void ThrowNetwork(const wchar_t* what) {
    throw Failure{L"Conduit Setup couldn't download Conduit from GitHub. Check your internet "
                  L"connection and try again.",
                  WinError(what, GetLastError())};
}

[[noreturn]] void ThrowRelease(const wchar_t* detail) {
    throw Failure{L"Conduit Setup couldn't find a valid Conduit release on GitHub. Try again "
                  L"later, or download Conduit from the releases page.",
                  detail};
}

class Internet {
public:
    explicit Internet(HINTERNET handle = nullptr) : handle_(handle) {}
    ~Internet() {
        if (handle_) WinHttpCloseHandle(handle_);
    }
    Internet(const Internet&) = delete;
    Internet& operator=(const Internet&) = delete;
    HINTERNET get() const { return handle_; }

private:
    HINTERNET handle_;
};

class Sha256 {
public:
    Sha256() {
        if (!BCRYPT_SUCCESS(BCryptCreateHash(BCRYPT_SHA256_ALG_HANDLE, &hash_, nullptr, 0,
                                             nullptr, 0, 0))) {
            throw Failure{L"Conduit Setup couldn't check the download.", L"BCryptCreateHash failed."};
        }
    }
    ~Sha256() {
        if (hash_) BCryptDestroyHash(hash_);
    }
    Sha256(const Sha256&) = delete;
    Sha256& operator=(const Sha256&) = delete;
    void Update(const void* data, DWORD size) {
        if (!BCRYPT_SUCCESS(BCryptHashData(hash_, static_cast<PUCHAR>(const_cast<void*>(data)),
                                           size, 0))) {
            throw Failure{L"Conduit Setup couldn't check the download.", L"BCryptHashData failed."};
        }
    }
    Digest Finish() {
        Digest digest{};
        if (!BCRYPT_SUCCESS(BCryptFinishHash(hash_, digest.data(),
                                             static_cast<ULONG>(digest.size()), 0))) {
            throw Failure{L"Conduit Setup couldn't check the download.", L"BCryptFinishHash failed."};
        }
        return digest;
    }

private:
    BCRYPT_HASH_HANDLE hash_ = nullptr;
};

struct Url {
    bool https = false;
    INTERNET_PORT port = 0;
    std::wstring host;
    std::wstring path;
};

Url Crack(const std::wstring& text) {
    URL_COMPONENTS parts{};
    parts.dwStructSize = sizeof(parts);
    parts.dwSchemeLength = static_cast<DWORD>(-1);
    parts.dwHostNameLength = static_cast<DWORD>(-1);
    parts.dwUrlPathLength = static_cast<DWORD>(-1);
    parts.dwExtraInfoLength = static_cast<DWORD>(-1);
    if (!WinHttpCrackUrl(text.c_str(), static_cast<DWORD>(text.size()), 0, &parts)) {
        ThrowRelease(L"Unexpected download address.");
    }
    Url url;
    url.https = parts.nScheme == INTERNET_SCHEME_HTTPS;
    url.port = parts.nPort;
    url.host.assign(parts.lpszHostName, parts.dwHostNameLength);
    url.path.assign(parts.lpszUrlPath, parts.dwUrlPathLength);
    if (parts.dwExtraInfoLength) url.path.append(parts.lpszExtraInfo, parts.dwExtraInfoLength);
    if (url.path.empty()) url.path = L"/";
    return url;
}

void RequireAllowed(const Url& url) {
    bool allowed = false;
    for (const wchar_t* host : kAllowedHosts) {
        if (_wcsicmp(url.host.c_str(), host) == 0) allowed = true;
    }
    if (!url.https || url.port != INTERNET_DEFAULT_HTTPS_PORT || !allowed) {
        ThrowRelease(L"Unexpected download destination.");
    }
}

std::wstring QueryString(HINTERNET request, DWORD info) {
    DWORD bytes = 0;
    WinHttpQueryHeaders(request, info, WINHTTP_HEADER_NAME_BY_INDEX, WINHTTP_NO_OUTPUT_BUFFER,
                        &bytes, WINHTTP_NO_HEADER_INDEX);
    if (GetLastError() != ERROR_INSUFFICIENT_BUFFER || bytes == 0) return {};
    std::wstring value(bytes / sizeof(wchar_t) + 1, L'\0');
    if (!WinHttpQueryHeaders(request, info, WINHTTP_HEADER_NAME_BY_INDEX, &value[0], &bytes,
                             WINHTTP_NO_HEADER_INDEX)) {
        return {};
    }
    value.resize(wcslen(value.c_str()));
    return value;
}

std::wstring FinalUrl(HINTERNET request) {
    DWORD bytes = 0;
    WinHttpQueryOption(request, WINHTTP_OPTION_URL, nullptr, &bytes);
    if (bytes == 0) ThrowNetwork(L"Reading the download address");
    std::wstring value(bytes / sizeof(wchar_t) + 1, L'\0');
    if (!WinHttpQueryOption(request, WINHTTP_OPTION_URL, &value[0], &bytes)) {
        ThrowNetwork(L"Reading the download address");
    }
    value.resize(wcslen(value.c_str()));
    return value;
}

// Sends a GET request. With follow == false the caller receives redirects
// (status and Location). With follow == true the body of a 200 response is
// streamed to sink(data, size) after every hop has been checked.
template <class Begin, class Sink>
DWORD Get(HINTERNET session, const std::wstring& address, bool follow, unsigned long long maxBytes,
          std::wstring* location, Begin&& begin, Sink&& sink) {
    const Url url = Crack(address);
    RequireAllowed(url);
    Internet connection(WinHttpConnect(session, url.host.c_str(), url.port, 0));
    if (!connection.get()) ThrowNetwork(L"Connecting to GitHub");
    Internet request(WinHttpOpenRequest(connection.get(), L"GET", url.path.c_str(), nullptr,
                                        WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES,
                                        WINHTTP_FLAG_SECURE));
    if (!request.get()) ThrowNetwork(L"Creating the request");
    if (!follow) {
        DWORD feature = WINHTTP_DISABLE_REDIRECTS;
        WinHttpSetOption(request.get(), WINHTTP_OPTION_DISABLE_FEATURE, &feature, sizeof(feature));
    }
    if (!WinHttpSendRequest(request.get(), WINHTTP_NO_ADDITIONAL_HEADERS, 0,
                            WINHTTP_NO_REQUEST_DATA, 0, 0, 0)) {
        ThrowNetwork(L"Sending the request");
    }
    if (!WinHttpReceiveResponse(request.get(), nullptr)) ThrowNetwork(L"Receiving the response");
    if (g.cancel) throw Cancelled{};
    RequireAllowed(Crack(FinalUrl(request.get())));

    DWORD status = 0;
    DWORD statusSize = sizeof(status);
    if (!WinHttpQueryHeaders(request.get(), WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                             WINHTTP_HEADER_NAME_BY_INDEX, &status, &statusSize,
                             WINHTTP_NO_HEADER_INDEX)) {
        ThrowNetwork(L"Reading the response");
    }
    if (location) *location = QueryString(request.get(), WINHTTP_QUERY_LOCATION);
    if (status != 200) return status;

    unsigned long long declared = 0;
    const std::wstring length = QueryString(request.get(), WINHTTP_QUERY_CONTENT_LENGTH);
    if (!length.empty()) declared = _wcstoui64(length.c_str(), nullptr, 10);
    if (declared > maxBytes) ThrowRelease(L"The release file is larger than expected.");
    begin(declared);

    std::vector<char> buffer(64 * 1024);
    unsigned long long total = 0;
    for (;;) {
        if (g.cancel) throw Cancelled{};
        DWORD read = 0;
        if (!WinHttpReadData(request.get(), buffer.data(), static_cast<DWORD>(buffer.size()),
                             &read)) {
            ThrowNetwork(L"Downloading");
        }
        if (read == 0) break;
        total += read;
        if (total > maxBytes) ThrowRelease(L"The release file is larger than expected.");
        sink(buffer.data(), read);
    }
    if (declared != 0 && total != declared) ThrowNetwork(L"Downloading (incomplete file)");
    return status;
}

bool IsDigits(const std::wstring& text, size_t begin, size_t end) {
    if (end <= begin || end - begin > 5) return false;
    for (size_t i = begin; i < end; ++i) {
        if (text[i] < L'0' || text[i] > L'9') return false;
    }
    return true;
}

// Only stable versions such as 7.3.3, matching the updater's stable channel.
bool IsStableVersion(const std::wstring& text) {
    const size_t first = text.find(L'.');
    if (first == std::wstring::npos) return false;
    const size_t second = text.find(L'.', first + 1);
    if (second == std::wstring::npos) return false;
    return IsDigits(text, 0, first) && IsDigits(text, first + 1, second) &&
           IsDigits(text, second + 1, text.size());
}

int HexValue(wchar_t c) {
    if (c >= L'0' && c <= L'9') return c - L'0';
    if (c >= L'a' && c <= L'f') return c - L'a' + 10;
    if (c >= L'A' && c <= L'F') return c - L'A' + 10;
    return -1;
}

bool FindChecksum(const std::string& sums, const std::wstring& filename, Digest& digest) {
    size_t start = 0;
    while (start < sums.size()) {
        size_t end = sums.find('\n', start);
        if (end == std::string::npos) end = sums.size();
        std::string line = sums.substr(start, end - start);
        start = end + 1;
        while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();
        if (line.size() < 66) continue;
        size_t nameStart = 64;
        while (nameStart < line.size() && (line[nameStart] == ' ' || line[nameStart] == '\t')) {
            ++nameStart;
        }
        if (nameStart == 64) continue;
        if (nameStart < line.size() && line[nameStart] == '*') ++nameStart;
        const std::string name = line.substr(nameStart);
        if (name.size() != filename.size()) continue;
        bool same = true;
        for (size_t i = 0; i < name.size(); ++i) {
            if (static_cast<wchar_t>(static_cast<unsigned char>(name[i])) != filename[i]) {
                same = false;
                break;
            }
        }
        if (!same) continue;
        for (size_t i = 0; i < digest.size(); ++i) {
            const int high = HexValue(static_cast<wchar_t>(line[2 * i]));
            const int low = HexValue(static_cast<wchar_t>(line[2 * i + 1]));
            if (high < 0 || low < 0) return false;
            digest[i] = static_cast<unsigned char>(high * 16 + low);
        }
        return true;
    }
    return false;
}

std::wstring RandomHex() {
    unsigned char bytes[12];
    if (!BCRYPT_SUCCESS(BCryptGenRandom(nullptr, bytes, sizeof(bytes),
                                        BCRYPT_USE_SYSTEM_PREFERRED_RNG))) {
        throw Failure{L"Conduit Setup couldn't prepare a download folder.", L"BCryptGenRandom failed."};
    }
    std::wstring text;
    const wchar_t* digits = L"0123456789abcdef";
    for (unsigned char b : bytes) {
        text += digits[b >> 4];
        text += digits[b & 15];
    }
    return text;
}

void CleanupDownload() {
    if (g.lockedInstaller != INVALID_HANDLE_VALUE) {
        CloseHandle(g.lockedInstaller);
        g.lockedInstaller = INVALID_HANDLE_VALUE;
    }
    if (!g.installerPath.empty()) DeleteFileW(g.installerPath.c_str());
    if (!g.tempDir.empty()) RemoveDirectoryW(g.tempDir.c_str());
}

void Download() {
    HINTERNET opened = WinHttpOpen(kUserAgent, WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
                                   WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!opened) {
        opened = WinHttpOpen(kUserAgent, WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME,
                             WINHTTP_NO_PROXY_BYPASS, 0);
    }
    Internet session(opened);
    if (!session.get()) ThrowNetwork(L"Starting WinHTTP");
    WinHttpSetTimeouts(session.get(), 15000, 15000, 30000, 60000);

    // 1. GitHub redirects /releases/latest to /releases/tag/v<version>.
    std::wstring location;
    const DWORD latestStatus = Get(session.get(), kLatestUrl, false, 0, &location,
                                   [](unsigned long long) {}, [](const char*, DWORD) {});
    const size_t prefixLength = wcslen(kTagPrefix);
    if (latestStatus < 300 || latestStatus > 399 || location.compare(0, prefixLength, kTagPrefix) != 0) {
        ThrowRelease(L"GitHub did not report a latest release.");
    }
    const std::wstring version = location.substr(prefixLength);
    if (!IsStableVersion(version)) ThrowRelease(L"The latest release has an unexpected version.");
    {
        std::lock_guard<std::mutex> lock(g.mutex);
        g.version = version;
    }
    const std::wstring base = std::wstring(kDownloadPrefix) + version + L"/";
    const std::wstring filename = L"Conduit-v" + version + L"-Setup.exe";

    // 2. The release's checksum list.
    std::string sums;
    const DWORD sumsStatus = Get(session.get(), base + L"SHA256SUMS.txt", true, kMaxChecksumBytes,
                                 nullptr, [](unsigned long long) {},
                                 [&](const char* data, DWORD size) { sums.append(data, size); });
    if (sumsStatus != 200) ThrowRelease(L"The release has no SHA256SUMS.txt.");
    Digest expected{};
    if (!FindChecksum(sums, filename, expected)) {
        ThrowRelease(L"SHA256SUMS.txt does not list the installer.");
    }

    // 3. The installer, into a fresh private folder under %TEMP%.
    wchar_t tempRoot[MAX_PATH + 1];
    const DWORD tempLength = GetTempPathW(MAX_PATH + 1, tempRoot);
    if (tempLength == 0 || tempLength > MAX_PATH) {
        throw Failure{L"Conduit Setup couldn't find the Windows temporary folder.", WinError(L"GetTempPath", GetLastError())};
    }
    g.tempDir = std::wstring(tempRoot) + L"ConduitSetup-" + RandomHex();
    if (!CreateDirectoryW(g.tempDir.c_str(), nullptr)) {
        const DWORD code = GetLastError();
        g.tempDir.clear();
        throw Failure{L"Conduit Setup couldn't prepare a download folder.", WinError(L"CreateDirectory", code)};
    }
    g.installerPath = g.tempDir + L"\\" + filename;
    HANDLE file = CreateFileW(g.installerPath.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW,
                              FILE_ATTRIBUTE_NORMAL, nullptr);
    if (file == INVALID_HANDLE_VALUE) {
        const DWORD code = GetLastError();
        g.installerPath.clear();
        throw Failure{L"Conduit Setup couldn't save the download.", WinError(L"CreateFile", code)};
    }
    g.stage = kDownloading;
    DWORD installerStatus = 0;
    try {
        installerStatus = Get(
            session.get(), base + filename, true, kMaxInstallerBytes, nullptr,
            [](unsigned long long declared) { g.total = declared; },
            [&](const char* data, DWORD size) {
                DWORD written = 0;
                if (!WriteFile(file, data, size, &written, nullptr) || written != size) {
                    throw Failure{L"Conduit Setup couldn't save the download. Check that your drive has free space.",
                                  WinError(L"WriteFile", GetLastError())};
                }
                g.received += size;
            });
    } catch (...) {
        CloseHandle(file);
        throw;
    }
    if (!FlushFileBuffers(file)) {
        const DWORD code = GetLastError();
        CloseHandle(file);
        throw Failure{L"Conduit Setup couldn't save the download.", WinError(L"FlushFileBuffers", code)};
    }
    CloseHandle(file);
    if (installerStatus != 200) ThrowRelease(L"The release has no installer.");

    // 4. Reopen without write sharing, then hash what is actually on disk. The
    // handle stays open until the installer has started, so the verified file
    // can't be swapped in between.
    g.stage = kVerifying;
    g.lockedInstaller = CreateFileW(g.installerPath.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr,
                                    OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (g.lockedInstaller == INVALID_HANDLE_VALUE) {
        throw Failure{L"Conduit Setup couldn't check the download.", WinError(L"CreateFile", GetLastError())};
    }
    Sha256 hash;
    std::vector<char> buffer(256 * 1024);
    for (;;) {
        if (g.cancel) throw Cancelled{};
        DWORD read = 0;
        if (!ReadFile(g.lockedInstaller, buffer.data(), static_cast<DWORD>(buffer.size()), &read,
                      nullptr)) {
            throw Failure{L"Conduit Setup couldn't check the download.", WinError(L"ReadFile", GetLastError())};
        }
        if (read == 0) break;
        hash.Update(buffer.data(), read);
    }
    const Digest actual = hash.Finish();
    unsigned char difference = 0;
    for (size_t i = 0; i < actual.size(); ++i) difference |= actual[i] ^ expected[i];
    if (difference != 0) {
        throw Failure{L"The downloaded installer didn't match the release's SHA-256 checksum, so "
                      L"Conduit Setup deleted it. Try again.",
                      L"SHA-256 mismatch for " + filename + L"."};
    }
}

DWORD WINAPI Worker(LPVOID) {
    try {
        Download();
        std::lock_guard<std::mutex> lock(g.mutex);
        g.ok = true;
    } catch (const Failure& failure) {
        std::lock_guard<std::mutex> lock(g.mutex);
        g.failure = failure;
    } catch (const Cancelled&) {
    } catch (...) {
        std::lock_guard<std::mutex> lock(g.mutex);
        g.failure = Failure{L"Conduit Setup ran into an unexpected problem.", L""};
    }
    bool ok;
    {
        std::lock_guard<std::mutex> lock(g.mutex);
        ok = g.ok;
    }
    if (!ok) CleanupDownload();
    g.done = true;
    return 0;
}

std::wstring Megabytes(unsigned long long bytes) {
    wchar_t text[32];
    swprintf_s(text, L"%.1f MB", static_cast<double>(bytes) / (1024.0 * 1024.0));
    return text;
}

HRESULT CALLBACK ProgressCallback(HWND window, UINT message, WPARAM wParam, LPARAM, LONG_PTR data) {
    static std::wstring shown;
    static bool marquee = true;
    HANDLE* thread = reinterpret_cast<HANDLE*>(data);
    switch (message) {
    case TDN_CREATED:
        SendMessageW(window, TDM_SET_PROGRESS_BAR_MARQUEE, TRUE, 30);
        *thread = CreateThread(nullptr, 0, Worker, nullptr, 0, nullptr);
        if (!*thread) {
            std::lock_guard<std::mutex> lock(g.mutex);
            g.failure = Failure{L"Conduit Setup couldn't start.", WinError(L"CreateThread", GetLastError())};
            g.done = true;
        }
        break;
    case TDN_TIMER: {
        if (g.done) {
            PostMessageW(window, TDM_CLICK_BUTTON, IDCANCEL, 0);
            break;
        }
        std::wstring version;
        {
            std::lock_guard<std::mutex> lock(g.mutex);
            version = g.version;
        }
        std::wstring text;
        const int stage = g.stage;
        const unsigned long long received = g.received;
        const unsigned long long total = g.total;
        if (stage == kFinding) {
            text = L"Finding the latest version of Conduit...";
        } else if (stage == kDownloading) {
            text = L"Downloading Conduit " + version + L"...  " + Megabytes(received);
            if (total) text += L" of " + Megabytes(total);
            if (total && marquee) {
                SendMessageW(window, TDM_SET_MARQUEE_PROGRESS_BAR, FALSE, 0);
                SendMessageW(window, TDM_SET_PROGRESS_BAR_RANGE, 0, MAKELPARAM(0, 1000));
                marquee = false;
            }
            if (total) {
                SendMessageW(window, TDM_SET_PROGRESS_BAR_POS,
                             static_cast<WPARAM>(received * 1000 / total), 0);
            }
        } else {
            text = L"Checking the download...";
        }
        if (text != shown) {
            shown = text;
            SendMessageW(window, TDM_SET_ELEMENT_TEXT, TDE_CONTENT,
                         reinterpret_cast<LPARAM>(shown.c_str()));
        }
        break;
    }
    case TDN_BUTTON_CLICKED:
        if (wParam == IDCANCEL && !g.done) g.cancel = true;
        break;
    default:
        break;
    }
    return S_OK;
}

void ShowFailure(const Failure& failure) {
    TASKDIALOG_BUTTON buttons[] = {{kOpenPageButton, L"Open the download page"}};
    TASKDIALOGCONFIG config{};
    config.cbSize = sizeof(config);
    config.dwFlags = TDF_ALLOW_DIALOG_CANCELLATION | TDF_SIZE_TO_CONTENT;
    config.dwCommonButtons = TDCBF_CLOSE_BUTTON;
    config.pszWindowTitle = kTitle;
    config.pszMainIcon = TD_ERROR_ICON;
    config.pszMainInstruction = L"Conduit couldn't be downloaded";
    config.pszContent = failure.message.c_str();
    config.pszExpandedInformation = failure.detail.empty() ? nullptr : failure.detail.c_str();
    config.pButtons = buttons;
    config.cButtons = ARRAYSIZE(buttons);
    int button = 0;
    if (SUCCEEDED(TaskDialogIndirect(&config, &button, nullptr, nullptr)) && button == kOpenPageButton) {
        ShellExecuteW(nullptr, L"open", kReleasesPage, nullptr, nullptr, SW_SHOWNORMAL);
    }
}

int LaunchInstaller() {
    wchar_t system[MAX_PATH];
    if (!GetSystemDirectoryW(system, MAX_PATH)) system[0] = L'\0';
    SHELLEXECUTEINFOW execute{};
    execute.cbSize = sizeof(execute);
    execute.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI;
    execute.lpVerb = L"open";
    execute.lpFile = g.installerPath.c_str();
    execute.lpDirectory = system[0] ? system : nullptr;
    execute.nShow = SW_SHOWNORMAL;
    if (!ShellExecuteExW(&execute)) {
        const DWORD code = GetLastError();
        CleanupDownload();
        if (code == ERROR_CANCELLED) {
            ShowFailure(Failure{L"Installing Conduit needs administrator permission. Run "
                                L"ConduitSetup.exe again and choose Yes when Windows asks.",
                                L""});
            return kExitCancelled;
        }
        ShowFailure(Failure{L"Conduit Setup couldn't start the installer.", WinError(L"ShellExecuteEx", code)});
        return kExitFailed;
    }
    // The running installer now holds its own image open.
    CloseHandle(g.lockedInstaller);
    g.lockedInstaller = INVALID_HANDLE_VALUE;
    DWORD exitCode = kExitOk;
    if (execute.hProcess) {
        WaitForSingleObject(execute.hProcess, INFINITE);
        GetExitCodeProcess(execute.hProcess, &exitCode);
        CloseHandle(execute.hProcess);
    }
    CleanupDownload();
    return static_cast<int>(exitCode);
}

bool HasArgument(const wchar_t* wanted) {
    int count = 0;
    LPWSTR* args = CommandLineToArgvW(GetCommandLineW(), &count);
    bool found = false;
    for (int i = 1; args && i < count; ++i) {
        if (_wcsicmp(args[i], wanted) == 0) found = true;
    }
    if (args) LocalFree(args);
    return found;
}

}  // namespace

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, PWSTR, int) {
    HeapSetInformation(nullptr, HeapEnableTerminationOnCorruption, nullptr, 0);
    SetDllDirectoryW(L"");

    // Downloads, verifies and deletes the installer without running it.
    if (HasArgument(L"--verify-only")) {
        Worker(nullptr);
        bool ok;
        {
            std::lock_guard<std::mutex> lock(g.mutex);
            ok = g.ok;
        }
        CleanupDownload();
        return ok ? kExitOk : kExitFailed;
    }

    const HRESULT com = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    INITCOMMONCONTROLSEX controls{sizeof(controls), ICC_PROGRESS_CLASS | ICC_STANDARD_CLASSES};
    InitCommonControlsEx(&controls);

    HANDLE thread = nullptr;
    TASKDIALOGCONFIG config{};
    config.cbSize = sizeof(config);
    config.hInstance = instance;
    config.dwFlags = TDF_SHOW_MARQUEE_PROGRESS_BAR | TDF_CALLBACK_TIMER |
                     TDF_ALLOW_DIALOG_CANCELLATION | TDF_SIZE_TO_CONTENT;
    config.dwCommonButtons = TDCBF_CANCEL_BUTTON;
    config.pszWindowTitle = kTitle;
    config.pszMainIcon = MAKEINTRESOURCEW(1);
    config.pszMainInstruction = L"Getting Conduit ready";
    config.pszContent = L"Finding the latest version of Conduit...";
    config.pfCallback = ProgressCallback;
    config.lpCallbackData = reinterpret_cast<LONG_PTR>(&thread);
    config.cxWidth = 260;
    TaskDialogIndirect(&config, nullptr, nullptr, nullptr);

    if (!g.done) g.cancel = true;
    if (thread) {
        if (WaitForSingleObject(thread, 5000) != WAIT_OBJECT_0) {
            // A stalled network read; leave rather than keep the user waiting.
            CleanupDownload();
            ExitProcess(kExitCancelled);
        }
        CloseHandle(thread);
    }

    bool ok;
    Failure failure;
    {
        std::lock_guard<std::mutex> lock(g.mutex);
        ok = g.ok;
        failure = g.failure;
    }
    int result = kExitCancelled;
    if (ok && !g.cancel) {
        result = LaunchInstaller();
    } else if (ok) {
        CleanupDownload();
    } else if (!failure.message.empty()) {
        ShowFailure(failure);
        result = kExitFailed;
    }
    if (SUCCEEDED(com)) CoUninitialize();
    return result;
}
