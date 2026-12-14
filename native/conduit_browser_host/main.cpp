#include "json_minimal.h"

#include <windows.h>

#include <atomic>
#include <cstdint>
#include <cstring>
#include <limits>
#include <string>
#include <string_view>
#include <vector>

namespace {

constexpr uint32_t kMaxNativeMessageBytes = 64u * 1024u;
constexpr wchar_t kPipePrefix[] = L"\\\\.\\pipe\\";
constexpr wchar_t kAllowedTestPipePrefix[] = L"\\\\.\\pipe\\ConduitBrowserHandoffTest-";

enum class FrameReadStatus {
    Ok,
    Eof,
    TooLarge,
    IoError,
};

void write_stderr(std::string_view text) {
    HANDLE err = GetStdHandle(STD_ERROR_HANDLE);
    if (err == INVALID_HANDLE_VALUE || err == nullptr) {
        return;
    }
    const char* ptr = text.data();
    size_t remaining = text.size();
    while (remaining > 0) {
        DWORD chunk = static_cast<DWORD>(
            remaining > 65536u ? 65536u : remaining
        );
        DWORD written = 0;
        if (!WriteFile(err, ptr, chunk, &written, nullptr) || written == 0) {
            return;
        }
        ptr += written;
        remaining -= written;
    }
}

bool write_stdout_exact(HANDLE stdout_handle, const void* data, size_t size) {
    const auto* ptr = static_cast<const uint8_t*>(data);
    size_t remaining = size;
    while (remaining > 0) {
        DWORD chunk = static_cast<DWORD>(
            remaining > 65536u ? 65536u : remaining
        );
        DWORD written = 0;
        if (!WriteFile(stdout_handle, ptr, chunk, &written, nullptr) || written == 0) {
            return false;
        }
        ptr += written;
        remaining -= written;
    }
    return true;
}

bool write_stdout_frame(
    HANDLE stdout_handle,
    CRITICAL_SECTION* stdout_lock,
    std::string_view payload
) {
    if (payload.size() > kMaxNativeMessageBytes) {
        return false;
    }
    std::vector<uint8_t> frame(4u + payload.size());
    const uint32_t size = static_cast<uint32_t>(payload.size());
    frame[0] = static_cast<uint8_t>(size & 0xFFu);
    frame[1] = static_cast<uint8_t>((size >> 8) & 0xFFu);
    frame[2] = static_cast<uint8_t>((size >> 16) & 0xFFu);
    frame[3] = static_cast<uint8_t>((size >> 24) & 0xFFu);
    if (!payload.empty()) {
        std::memcpy(frame.data() + 4u, payload.data(), payload.size());
    }
    EnterCriticalSection(stdout_lock);
    const bool ok = write_stdout_exact(stdout_handle, frame.data(), frame.size());
    LeaveCriticalSection(stdout_lock);
    return ok;
}

bool write_error_frame(
    HANDLE stdout_handle,
    CRITICAL_SECTION* stdout_lock,
    std::string_view reason
) {
    std::string msg = "{\"type\":\"browser_handoff_error\",\"reason\":";
    msg += conduit_json::json_escape_ascii(reason);
    msg.push_back('}');
    return write_stdout_frame(stdout_handle, stdout_lock, msg);
}

bool read_stdin_exact(HANDLE stdin_handle, void* dst, size_t size, bool* eof) {
    auto* ptr = static_cast<uint8_t*>(dst);
    size_t remaining = size;
    while (remaining > 0) {
        DWORD chunk = static_cast<DWORD>(
            remaining > 65536u ? 65536u : remaining
        );
        DWORD read_bytes = 0;
        if (!ReadFile(stdin_handle, ptr, chunk, &read_bytes, nullptr)) {
            const DWORD err = GetLastError();
            *eof = (err == ERROR_BROKEN_PIPE || err == ERROR_HANDLE_EOF || err == ERROR_NO_DATA);
            return false;
        }
        if (read_bytes == 0) {
            *eof = true;
            return false;
        }
        ptr += read_bytes;
        remaining -= read_bytes;
    }
    *eof = false;
    return true;
}

FrameReadStatus read_stdin_frame(HANDLE stdin_handle, std::string& payload_out) {
    uint8_t len_buf[4]{};
    bool eof = false;
    if (!read_stdin_exact(stdin_handle, len_buf, sizeof(len_buf), &eof)) {
        return eof ? FrameReadStatus::Eof : FrameReadStatus::IoError;
    }
    const uint32_t size =
        static_cast<uint32_t>(len_buf[0]) |
        (static_cast<uint32_t>(len_buf[1]) << 8) |
        (static_cast<uint32_t>(len_buf[2]) << 16) |
        (static_cast<uint32_t>(len_buf[3]) << 24);
    if (size > kMaxNativeMessageBytes) {
        return FrameReadStatus::TooLarge;
    }
    payload_out.assign(size, '\0');
    if (size > 0 && !read_stdin_exact(stdin_handle, payload_out.data(), size, &eof)) {
        return eof ? FrameReadStatus::Eof : FrameReadStatus::IoError;
    }
    return FrameReadStatus::Ok;
}

bool is_safe_test_pipe_name(const wchar_t* pipe_name) {
    if (pipe_name == nullptr) {
        return false;
    }
    const size_t prefix_len = std::wcslen(kAllowedTestPipePrefix);
    const size_t name_len = std::wcslen(pipe_name);
    if (name_len <= prefix_len || name_len > 256u) {
        return false;
    }
    if (std::wcsncmp(pipe_name, kAllowedTestPipePrefix, prefix_len) != 0) {
        return false;
    }
    const wchar_t* tail = pipe_name + std::wcslen(kPipePrefix);
    if (std::wcsstr(tail, L"..") != nullptr) {
        return false;
    }
    for (const wchar_t* p = tail; *p != L'\0'; ++p) {
        if (*p == L'\\' || *p == L'/') {
            return false;
        }
    }
    return true;
}

// The relay deliberately performs no process enumeration or process-handle
// access. The desktop bridge derives the browser parent identity itself from
// GetNamedPipeClientProcessId, so this helper stays a plain stdio<->pipe relay.

class PipeClient {
public:
    PipeClient() = default;
    ~PipeClient() { close_handles(); }

    PipeClient(const PipeClient&) = delete;
    PipeClient& operator=(const PipeClient&) = delete;

    bool connect(const wchar_t* pipe_name) {
        read_event_ = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        write_event_ = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (read_event_ == nullptr || write_event_ == nullptr) {
            close_handles();
            return false;
        }

        const uint64_t start_ms = GetTickCount64();
        uint64_t not_found_deadline_ms = start_ms + 250u;
        const uint64_t busy_deadline_ms = start_ms + 1000u;

        while (true) {
            HANDLE h = CreateFileW(
                pipe_name,
                GENERIC_READ | GENERIC_WRITE,
                0,
                nullptr,
                OPEN_EXISTING,
                FILE_FLAG_OVERLAPPED,
                nullptr
            );
            if (h != INVALID_HANDLE_VALUE) {
                pipe_ = h;
                return true;
            }
            const DWORD err = GetLastError();
            const uint64_t now_ms = GetTickCount64();
            if (err == ERROR_PIPE_BUSY) {
                if (now_ms >= busy_deadline_ms) {
                    return false;
                }
                if (!WaitNamedPipeW(pipe_name, 50u)) {
                    Sleep(50u);
                }
                continue;
            }
            if (err == ERROR_FILE_NOT_FOUND) {
                if (now_ms >= not_found_deadline_ms) {
                    return false;
                }
                Sleep(50u);
                continue;
            }
            return false;
        }
    }

    bool write_frame(std::string_view payload) {
        if (pipe_ == INVALID_HANDLE_VALUE || payload.size() > kMaxNativeMessageBytes) {
            return false;
        }
        std::vector<uint8_t> frame(4u + payload.size());
        const uint32_t size = static_cast<uint32_t>(payload.size());
        frame[0] = static_cast<uint8_t>(size & 0xFFu);
        frame[1] = static_cast<uint8_t>((size >> 8) & 0xFFu);
        frame[2] = static_cast<uint8_t>((size >> 16) & 0xFFu);
        frame[3] = static_cast<uint8_t>((size >> 24) & 0xFFu);
        if (!payload.empty()) {
            std::memcpy(frame.data() + 4u, payload.data(), payload.size());
        }
        return write_overlapped_exact(frame.data(), frame.size());
    }

    bool read_frame(std::string& payload_out) {
        uint8_t len_buf[4]{};
        if (!read_overlapped_exact(len_buf, sizeof(len_buf))) {
            return false;
        }
        const uint32_t size =
            static_cast<uint32_t>(len_buf[0]) |
            (static_cast<uint32_t>(len_buf[1]) << 8) |
            (static_cast<uint32_t>(len_buf[2]) << 16) |
            (static_cast<uint32_t>(len_buf[3]) << 24);
        if (size > kMaxNativeMessageBytes) {
            return false;
        }
        payload_out.assign(size, '\0');
        if (size > 0 && !read_overlapped_exact(payload_out.data(), size)) {
            return false;
        }
        return true;
    }

    void cancel_io() {
        if (pipe_ != INVALID_HANDLE_VALUE) {
            CancelIoEx(pipe_, nullptr);
        }
    }

    void close_handles() {
        if (pipe_ != INVALID_HANDLE_VALUE) {
            CloseHandle(pipe_);
            pipe_ = INVALID_HANDLE_VALUE;
        }
        if (read_event_ != nullptr) {
            CloseHandle(read_event_);
            read_event_ = nullptr;
        }
        if (write_event_ != nullptr) {
            CloseHandle(write_event_);
            write_event_ = nullptr;
        }
    }

private:
    HANDLE pipe_ = INVALID_HANDLE_VALUE;
    HANDLE read_event_ = nullptr;
    HANDLE write_event_ = nullptr;

    bool read_overlapped_exact(void* dst, size_t size) {
        auto* ptr = static_cast<uint8_t*>(dst);
        size_t remaining = size;
        while (remaining > 0) {
            if (pipe_ == INVALID_HANDLE_VALUE || read_event_ == nullptr) {
                return false;
            }
            const DWORD chunk = static_cast<DWORD>(
                remaining > 65536u ? 65536u : remaining
            );
            OVERLAPPED ov{};
            ov.hEvent = read_event_;
            ResetEvent(read_event_);
            DWORD transferred = 0;
            if (!ReadFile(pipe_, ptr, chunk, &transferred, &ov)) {
                const DWORD err = GetLastError();
                if (err != ERROR_IO_PENDING) {
                    return false;
                }
                WaitForSingleObject(read_event_, INFINITE);
                if (!GetOverlappedResult(pipe_, &ov, &transferred, TRUE)) {
                    return false;
                }
            } else {
                if (!GetOverlappedResult(pipe_, &ov, &transferred, FALSE) && transferred == 0) {
                    return false;
                }
            }
            if (transferred == 0) {
                return false;
            }
            ptr += transferred;
            remaining -= transferred;
        }
        return true;
    }

    bool write_overlapped_exact(const void* src, size_t size) {
        const auto* ptr = static_cast<const uint8_t*>(src);
        size_t remaining = size;
        while (remaining > 0) {
            if (pipe_ == INVALID_HANDLE_VALUE || write_event_ == nullptr) {
                return false;
            }
            const DWORD chunk = static_cast<DWORD>(
                remaining > 65536u ? 65536u : remaining
            );
            OVERLAPPED ov{};
            ov.hEvent = write_event_;
            ResetEvent(write_event_);
            DWORD transferred = 0;
            if (!WriteFile(pipe_, ptr, chunk, &transferred, &ov)) {
                const DWORD err = GetLastError();
                if (err != ERROR_IO_PENDING) {
                    return false;
                }
                WaitForSingleObject(write_event_, INFINITE);
                if (!GetOverlappedResult(pipe_, &ov, &transferred, TRUE)) {
                    return false;
                }
            } else {
                if (!GetOverlappedResult(pipe_, &ov, &transferred, FALSE) && transferred == 0) {
                    return false;
                }
            }
            if (transferred == 0) {
                return false;
            }
            ptr += transferred;
            remaining -= transferred;
        }
        return true;
    }
};

struct RelayContext {
    PipeClient* pipe = nullptr;
    HANDLE stdout_handle = INVALID_HANDLE_VALUE;
    CRITICAL_SECTION* stdout_lock = nullptr;
    std::atomic<bool> stop_reader{false};
    std::atomic<bool> disconnect_reported{false};

    void report_disconnect_once() {
        if (!disconnect_reported.exchange(true)) {
            write_error_frame(stdout_handle, stdout_lock, "bridge_disconnected");
        }
    }
};

DWORD WINAPI pipe_reader_thread(LPVOID param) {
    auto* ctx = static_cast<RelayContext*>(param);
    std::string payload;
    while (!ctx->stop_reader.load()) {
        if (!ctx->pipe->read_frame(payload)) {
            if (!ctx->stop_reader.load()) {
                ctx->report_disconnect_once();
            }
            return 0;
        }
        if (conduit_json::parse_json_object(payload) != conduit_json::JsonStatus::Ok) {
            if (!ctx->stop_reader.load()) {
                ctx->report_disconnect_once();
            }
            return 0;
        }
        if (!write_stdout_frame(ctx->stdout_handle, ctx->stdout_lock, payload)) {
            return 0;
        }
    }
    return 0;
}

std::string build_bridge_hello(std::string_view instance_id, DWORD host_pid) {
    std::string json = "{\"type\":\"bridge_hello\",\"browser_instance_id\":";
    json += conduit_json::json_escape_ascii(instance_id);
    json += ",\"host_pid\":";
    json += std::to_string(static_cast<uint64_t>(host_pid));
    json.push_back('}');
    return json;
}

}  // namespace

int wmain(int argc, wchar_t** argv) {
    std::wstring pipe_name;
    bool has_custom_pipe = false;
    for (int i = 1; i < argc; ++i) {
        if (std::wcscmp(argv[i], L"--conduit-pipe") == 0) {
            if (i + 1 >= argc || !is_safe_test_pipe_name(argv[i + 1])) {
                write_stderr("native host stopped: invalid_pipe_name\n");
                return 1;
            }
            pipe_name = argv[++i];
            has_custom_pipe = true;
        } else if (std::wcsncmp(argv[i], L"--conduit-pipe=", 15) == 0) {
            const wchar_t* value = argv[i] + 15;
            if (!is_safe_test_pipe_name(value)) {
                write_stderr("native host stopped: invalid_pipe_name\n");
                return 1;
            }
            pipe_name = value;
            has_custom_pipe = true;
        }
    }

    if (!has_custom_pipe) {
        DWORD session_id = 0;
        if (!ProcessIdToSessionId(GetCurrentProcessId(), &session_id)) {
            write_stderr("native host stopped: session_lookup_failed\n");
            return 1;
        }
        pipe_name = std::wstring(kPipePrefix) + L"ConduitBrowserHandoff-" + std::to_wstring(session_id);
    }

    HANDLE stdin_handle = GetStdHandle(STD_INPUT_HANDLE);
    HANDLE stdout_handle = GetStdHandle(STD_OUTPUT_HANDLE);
    if (stdin_handle == INVALID_HANDLE_VALUE || stdin_handle == nullptr ||
        stdout_handle == INVALID_HANDLE_VALUE || stdout_handle == nullptr) {
        return 1;
    }

    CRITICAL_SECTION stdout_lock;
    InitializeCriticalSection(&stdout_lock);

    PipeClient pipe;
    RelayContext relay_ctx;
    relay_ctx.pipe = &pipe;
    relay_ctx.stdout_handle = stdout_handle;
    relay_ctx.stdout_lock = &stdout_lock;

    HANDLE reader_thread = nullptr;
    bool connected = false;
    int exit_code = 0;

    std::string payload;
    conduit_json::HelloFields hello_fields;

    while (true) {
        const FrameReadStatus status = read_stdin_frame(stdin_handle, payload);
        if (status == FrameReadStatus::Eof) {
            exit_code = 0;
            break;
        }
        if (status == FrameReadStatus::TooLarge) {
            write_stderr("native host stopped: frame_too_large\n");
            exit_code = 1;
            break;
        }
        if (status == FrameReadStatus::IoError) {
            exit_code = 0;
            break;
        }

        const auto json_status = conduit_json::parse_json_object(
            payload,
            connected ? nullptr : &hello_fields
        );
        if (json_status == conduit_json::JsonStatus::InvalidJson) {
            write_stderr("native host stopped: invalid_json\n");
            exit_code = 1;
            break;
        }
        if (json_status == conduit_json::JsonStatus::NotObject) {
            write_stderr("native host stopped: invalid_message\n");
            exit_code = 1;
            break;
        }

        if (!connected) {
            if (!hello_fields.has_type || !hello_fields.type_is_string ||
                hello_fields.type != "browser_handoff_hello") {
                if (!write_error_frame(stdout_handle, &stdout_lock, "hello_required")) {
                    exit_code = 0;
                    break;
                }
                continue;
            }
            if (!hello_fields.has_instance_id || !hello_fields.instance_id_is_string ||
                hello_fields.instance_id_codepoints == 0 ||
                hello_fields.instance_id_codepoints > 256u) {
                if (!write_error_frame(stdout_handle, &stdout_lock, "invalid_browser_instance")) {
                    exit_code = 0;
                    break;
                }
                continue;
            }

            const std::string bridge_hello = build_bridge_hello(
                hello_fields.browser_instance_id,
                GetCurrentProcessId()
            );

            if (!pipe.connect(pipe_name.c_str()) || !pipe.write_frame(bridge_hello)) {
                write_error_frame(stdout_handle, &stdout_lock, "bridge_disconnected");
                exit_code = 0;
                break;
            }

            connected = true;
            reader_thread = CreateThread(nullptr, 0, pipe_reader_thread, &relay_ctx, 0, nullptr);
            if (reader_thread == nullptr) {
                write_error_frame(stdout_handle, &stdout_lock, "bridge_disconnected");
                exit_code = 0;
                break;
            }
            continue;
        }

        if (!pipe.write_frame(payload)) {
            relay_ctx.report_disconnect_once();
            exit_code = 0;
            break;
        }
    }

    relay_ctx.stop_reader.store(true);
    pipe.cancel_io();
    if (reader_thread != nullptr) {
        WaitForSingleObject(reader_thread, 2000u);
        CloseHandle(reader_thread);
        reader_thread = nullptr;
    }
    pipe.close_handles();
    DeleteCriticalSection(&stdout_lock);
    return exit_code;
}
