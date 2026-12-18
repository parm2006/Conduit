#include "h264_encoder.h"
#include <codecapi.h>
#include <d3d10.h>
#include <dxgi.h>
#include <mfapi.h>
#include <mferror.h>
#include <wmcodecdsp.h>
#include <algorithm>
#include <chrono>

#pragma comment(lib, "mfplat.lib")
#pragma comment(lib, "mfuuid.lib")

namespace {
bool HasAnnexBIdrNal(const uint8_t* data, size_t size) {
    if (!data || size < 4) return false;
    for (size_t i = 0; i + 3 < size; ++i) {
        if (data[i] == 0 && data[i + 1] == 0) {
            if (data[i + 2] == 1 && (data[i + 3] & 0x1F) == 5) {
                return true;
            }
            if (i + 4 < size && data[i + 2] == 0 && data[i + 3] == 1 && (data[i + 4] & 0x1F) == 5) {
                return true;
            }
        }
    }
    return false;
}

bool ForceSoftwareEncoderEnv() {
    wchar_t buf[16] = {};
    const DWORD n = GetEnvironmentVariableW(L"CONDUIT_FORCE_SW_ENCODER", buf, 16);
    return n > 0 && buf[0] == L'1';
}

std::string WideToUtf8(const wchar_t* wstr) {
    if (!wstr || !wstr[0]) return {};
    const int needed = WideCharToMultiByte(CP_UTF8, 0, wstr, -1, nullptr, 0, nullptr, nullptr);
    if (needed <= 1) return {};
    std::string out(static_cast<size_t>(needed - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wstr, -1, &out[0], needed, nullptr, nullptr);
    return out;
}

std::string ReadFriendlyName(IMFAttributes* attrs, const char* fallback) {
    if (!attrs) return fallback;
    wchar_t* wide = nullptr;
    UINT32 len = 0;
    if (SUCCEEDED(attrs->GetAllocatedString(MFT_FRIENDLY_NAME_Attribute, &wide, &len)) && wide) {
        std::string name = WideToUtf8(wide);
        CoTaskMemFree(wide);
        if (!name.empty()) return name;
    }
    return fallback;
}

bool GetDeviceAdapterLuid(ID3D11Device* device, LUID* out_luid) {
    if (!device || !out_luid) return false;
    ComPtr<IDXGIDevice> dxgi_dev;
    if (FAILED(device->QueryInterface(__uuidof(IDXGIDevice), reinterpret_cast<void**>(dxgi_dev.GetAddressOf())))) {
        return false;
    }
    ComPtr<IDXGIAdapter> adapter;
    if (FAILED(dxgi_dev->GetAdapter(&adapter)) || !adapter) {
        return false;
    }
    DXGI_ADAPTER_DESC desc = {};
    if (FAILED(adapter->GetDesc(&desc))) {
        return false;
    }
    *out_luid = desc.AdapterLuid;
    return true;
}

bool ActivateMatchesLuid(IMFActivate* activate, const LUID& target_luid) {
    if (!activate) return false;
    UINT64 raw = 0;
    if (FAILED(activate->GetUINT64(MFT_ENUM_ADAPTER_LUID, &raw))) {
        return false;
    }
    LUID luid = {};
    memcpy(&luid, &raw, sizeof(luid));
    return luid.LowPart == target_luid.LowPart && luid.HighPart == target_luid.HighPart;
}

void SetLowLatency(ICodecAPI* codec_api) {
    if (!codec_api) return;
    VARIANT var = {};
    var.vt = VT_BOOL;
    var.boolVal = VARIANT_TRUE;
    if (FAILED(codec_api->SetValue(&CODECAPI_AVLowLatencyMode, &var))) {
        var = {};
        var.vt = VT_UI4;
        var.ulVal = 1;
        codec_api->SetValue(&CODECAPI_AVLowLatencyMode, &var);
    }
}
} // namespace

// Async event bridge for Windows Media Foundation hardware video encoders (QSV / NVENC / AMF).
class H264Encoder::AsyncEventHandler final : public IMFAsyncCallback {
public:
    explicit AsyncEventHandler(IMFMediaEventGenerator* gen) : m_gen(gen) {}

    STDMETHODIMP QueryInterface(REFIID iid, void** out) override {
        if (!out) return E_POINTER;
        if (iid == __uuidof(IUnknown) || iid == __uuidof(IMFAsyncCallback)) {
            *out = static_cast<IMFAsyncCallback*>(this);
            AddRef();
            return S_OK;
        }
        *out = nullptr;
        return E_NOINTERFACE;
    }

    STDMETHODIMP_(ULONG) AddRef() override { return ++m_refs; }
    STDMETHODIMP_(ULONG) Release() override {
        const ULONG n = --m_refs;
        if (n == 0) delete this;
        return n;
    }

    STDMETHODIMP GetParameters(DWORD*, DWORD*) override { return E_NOTIMPL; }

    STDMETHODIMP Invoke(IMFAsyncResult* result) override {
        ComPtr<IMFMediaEventGenerator> gen;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (m_stopping || !m_gen) return S_OK;
            gen = m_gen;
        }

        ComPtr<IMFMediaEvent> event;
        HRESULT hr = gen->EndGetEvent(result, &event);
        if (FAILED(hr) || !event) {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!m_stopping) m_async_error = FAILED(hr) ? hr : E_FAIL;
            m_cv.notify_all();
            return S_OK;
        }

        MediaEventType type = MEUnknown;
        event->GetType(&type);
        HRESULT status = S_OK;
        event->GetStatus(&status);

        bool rearm = false;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            if (!m_stopping) {
                if (FAILED(status)) {
                    m_async_error = status;
                } else if (type == METransformNeedInput) {
                    ++m_need_input;
                } else if (type == METransformHaveOutput) {
                    ++m_have_output;
                } else if (type == MEError) {
                    m_async_error = FAILED(status) ? status : E_FAIL;
                }
                rearm = true;
            }
        }
        m_cv.notify_all();

        if (rearm) {
            hr = gen->BeginGetEvent(this, nullptr);
            if (FAILED(hr)) {
                std::lock_guard<std::mutex> lock(m_mutex);
                if (!m_stopping) m_async_error = hr;
                m_cv.notify_all();
            }
        }
        return S_OK;
    }

    bool Start() {
        ComPtr<IMFMediaEventGenerator> gen;
        {
            std::lock_guard<std::mutex> lock(m_mutex);
            m_stopping = false;
            m_async_error = S_OK;
            m_need_input = 0;
            m_have_output = 0;
            gen = m_gen;
        }
        return gen && SUCCEEDED(gen->BeginGetEvent(this, nullptr));
    }

    void Stop() {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_stopping = true;
        m_gen.Reset();
        m_cv.notify_all();
    }

    void ResetCounters() {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_need_input = 0;
        m_have_output = 0;
        m_async_error = S_OK;
    }

    bool WaitNeedInput(uint32_t timeout_ms, HRESULT* out_error) {
        std::unique_lock<std::mutex> lock(m_mutex);
        const bool ok = m_cv.wait_for(lock, std::chrono::milliseconds(timeout_ms), [this] {
            return m_stopping || FAILED(m_async_error) || m_need_input > 0;
        });
        if (out_error) *out_error = m_async_error;
        if (!ok || m_stopping || FAILED(m_async_error) || m_need_input == 0) {
            return false;
        }
        --m_need_input;
        return true;
    }

    bool WaitHaveOutput(uint32_t timeout_ms, HRESULT* out_error) {
        std::unique_lock<std::mutex> lock(m_mutex);
        const bool ok = m_cv.wait_for(lock, std::chrono::milliseconds(timeout_ms), [this] {
            return m_stopping || FAILED(m_async_error) || m_have_output > 0;
        });
        if (out_error) *out_error = m_async_error;
        if (!ok || m_stopping || FAILED(m_async_error) || m_have_output == 0) {
            return false;
        }
        --m_have_output;
        return true;
    }

    bool ConsumeHaveOutputIfReady() {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (m_have_output > 0) {
            --m_have_output;
            return true;
        }
        return false;
    }

private:
    ~AsyncEventHandler() = default;

    std::atomic<ULONG> m_refs{1};
    std::mutex m_mutex;
    std::condition_variable m_cv;
    ComPtr<IMFMediaEventGenerator> m_gen;
    uint32_t m_need_input = 0;
    uint32_t m_have_output = 0;
    HRESULT m_async_error = S_OK;
    bool m_stopping = false;
};

H264Encoder::H264Encoder()
    : m_width(0)
    , m_height(0)
    , m_target_width(0)
    , m_target_height(0)
    , m_fps(60)
    , m_bitrate_kbps(10000)
    , m_force_keyframe(true)
    , m_frame_duration(0)
    , m_sample_time(0)
    , m_dxgi_token(0)
    , m_input_stream_id(0)
    , m_output_stream_id(0)
{
}

H264Encoder::~H264Encoder() {
    Cleanup();
}

void H264Encoder::Cleanup() {
    m_input_cursor_modes.clear();
    m_last_error = S_OK;
    m_recovering_output = false;
    if (m_async_handler) {
        m_async_handler->Stop();
    }
    if (m_encoder) {
        m_encoder->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
        m_encoder->ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0);
        ComPtr<IMFShutdown> shutdown;
        if (SUCCEEDED(m_encoder.As(&shutdown)) && shutdown) {
            shutdown->Shutdown();
        }
    }
    m_async_handler.Reset();
    m_event_gen.Reset();
    m_encoder.Reset();
    m_dxgi_manager.Reset();
    for (size_t i = 0; i < kNv12PoolSize; ++i) {
        m_output_views[i].Reset();
        m_nv12_textures[i].Reset();
    }
    m_nv12_index = 0;
    m_vp.Reset();
    m_vp_enumerator.Reset();
    m_video_context.Reset();
    m_video_device.Reset();
    m_context.Reset();
    m_device.Reset();
    m_is_hardware = false;
    m_is_async = false;
    m_provider_samples = false;
    m_encoder_name = "uninitialized";
}

bool H264Encoder::Initialize(ID3D11Device* pDevice, uint32_t width, uint32_t height,
                             uint32_t target_width, uint32_t target_height,
                             uint32_t fps, uint32_t bitrate_kbps) {
    Cleanup();
    if (!pDevice || width == 0 || height == 0 || target_width == 0 || target_height == 0) {
        return false;
    }

    m_device = pDevice;
    m_device->GetImmediateContext(&m_context);
    ComPtr<ID3D10Multithread> mt;
    if (SUCCEEDED(m_device.As(&mt)) && mt) {
        mt->SetMultithreadProtected(TRUE);
    }

    m_width = width;
    m_height = height;
    m_target_width = (target_width + 1) & ~1;   // Must be even for NV12
    m_target_height = (target_height + 1) & ~1; // Must be even for NV12
    m_fps = (fps > 0) ? fps : 60;
    m_bitrate_kbps = (bitrate_kbps > 0) ? bitrate_kbps : 10000;
    m_frame_duration = 10000000LL / m_fps; // 100-ns units
    m_sample_time = 0;
    m_force_keyframe = true;

    if (!SetupColorConverter()) {
        return false;
    }

    if (!SetupEncoder(m_fps, m_bitrate_kbps)) {
        return false;
    }

    return true;
}

bool H264Encoder::SetupColorConverter() {
    HRESULT hr = m_device.As(&m_video_device);
    if (FAILED(hr)) return false;

    hr = m_context.As(&m_video_context);
    if (FAILED(hr)) return false;

    // Setup Video Processor Enumerator (optimal quality scaling for crisp desktop text)
    D3D11_VIDEO_PROCESSOR_CONTENT_DESC vpDesc = {};
    vpDesc.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
    vpDesc.InputFrameRate.Numerator = m_fps;
    vpDesc.InputFrameRate.Denominator = 1;
    vpDesc.InputWidth = m_width;
    vpDesc.InputHeight = m_height;
    vpDesc.OutputFrameRate.Numerator = m_fps;
    vpDesc.OutputFrameRate.Denominator = 1;
    vpDesc.OutputWidth = m_target_width;
    vpDesc.OutputHeight = m_target_height;
    vpDesc.Usage = D3D11_VIDEO_USAGE_OPTIMAL_QUALITY;

    hr = m_video_device->CreateVideoProcessorEnumerator(&vpDesc, &m_vp_enumerator);
    if (FAILED(hr)) {
        vpDesc.Usage = D3D11_VIDEO_USAGE_PLAYBACK_NORMAL;
        hr = m_video_device->CreateVideoProcessorEnumerator(&vpDesc, &m_vp_enumerator);
    }
    if (FAILED(hr)) return false;

    hr = m_video_device->CreateVideoProcessor(m_vp_enumerator.Get(), 0, &m_vp);
    if (FAILED(hr)) return false;
    m_video_context->VideoProcessorSetStreamAutoProcessingMode(m_vp.Get(), 0, FALSE);

    // Create NV12 texture ring so async hardware MFTs never race with VideoProcessorBlt.
    D3D11_TEXTURE2D_DESC nv12Desc = {};
    nv12Desc.Width = m_target_width;
    nv12Desc.Height = m_target_height;
    nv12Desc.MipLevels = 1;
    nv12Desc.ArraySize = 1;
    nv12Desc.Format = DXGI_FORMAT_NV12;
    nv12Desc.SampleDesc.Count = 1;
    nv12Desc.Usage = D3D11_USAGE_DEFAULT;
    nv12Desc.BindFlags = D3D11_BIND_RENDER_TARGET;

    D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC outViewDesc = {};
    outViewDesc.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
    outViewDesc.Texture2D.MipSlice = 0;

    for (size_t i = 0; i < kNv12PoolSize; ++i) {
        hr = m_device->CreateTexture2D(&nv12Desc, nullptr, &m_nv12_textures[i]);
        if (FAILED(hr)) return false;

        hr = m_video_device->CreateVideoProcessorOutputView(
            m_nv12_textures[i].Get(),
            m_vp_enumerator.Get(),
            &outViewDesc,
            &m_output_views[i]
        );
        if (FAILED(hr)) return false;
    }
    m_nv12_index = 0;
    return true;
}

void H264Encoder::ApplyRateControl(IMFTransform* encoder, uint32_t bitrate_kbps) {
    if (!encoder || bitrate_kbps == 0) return;
    ComPtr<ICodecAPI> codecApi;
    if (FAILED(encoder->QueryInterface(__uuidof(ICodecAPI), reinterpret_cast<void**>(codecApi.GetAddressOf())))) {
        return;
    }
    const UINT32 bps = bitrate_kbps * 1000u;
    VARIANT var = {};
    var.vt = VT_UI4;
    var.ulVal = bps;
    codecApi->SetValue(&CODECAPI_AVEncCommonMeanBitRate, &var);

    // 350ms VBV window balances Wi-Fi burst control with crisp text sharpness.
    var.vt = VT_UI4;
    var.ulVal = static_cast<UINT32>((static_cast<uint64_t>(bps) * 35u) / 100u);
    codecApi->SetValue(&CODECAPI_AVEncCommonBufferSize, &var);
}

bool H264Encoder::SetBitrate(uint32_t bitrate_kbps) {
    const uint32_t clamped = (std::max)(500u, (std::min)(bitrate_kbps, 40000u));
    m_bitrate_kbps = clamped;
    if (!m_encoder) return false;
    ApplyRateControl(m_encoder.Get(), clamped);
    return true;
}

bool H264Encoder::ConfigureEncoderTransform(IMFTransform* encoder, uint32_t fps,
                                            uint32_t bitrate_kbps, bool is_async,
                                            bool is_hardware) {
    if (!encoder) return false;

    ComPtr<IMFAttributes> attrs;
    if (SUCCEEDED(encoder->GetAttributes(&attrs)) && attrs && is_async) {
        if (FAILED(attrs->SetUINT32(MF_TRANSFORM_ASYNC_UNLOCK, TRUE))) {
            return false;
        }
    }

    // Bind D3D11 DXGI device manager so hardware encoders consume GPU NV12 textures zero-copy.
    m_dxgi_manager.Reset();
    m_dxgi_token = 0;
    HRESULT hr = MFCreateDXGIDeviceManager(&m_dxgi_token, &m_dxgi_manager);
    if (SUCCEEDED(hr)) {
        hr = m_dxgi_manager->ResetDevice(m_device.Get(), m_dxgi_token);
        if (SUCCEEDED(hr)) {
            const HRESULT d3d_hr = encoder->ProcessMessage(
                MFT_MESSAGE_SET_D3D_MANAGER,
                reinterpret_cast<ULONG_PTR>(m_dxgi_manager.Get()));
            if (is_hardware && FAILED(d3d_hr)) {
                return false;
            }
        }
    } else if (is_hardware) {
        return false;
    }

    DWORD inCount = 0, outCount = 0;
    m_input_stream_id = 0;
    m_output_stream_id = 0;
    if (SUCCEEDED(encoder->GetStreamCount(&inCount, &outCount)) && inCount > 0 && outCount > 0) {
        DWORD inIds[4] = {};
        DWORD outIds[4] = {};
        if (SUCCEEDED(encoder->GetStreamIDs((std::min)(inCount, 4ul), inIds, (std::min)(outCount, 4ul), outIds))) {
            m_input_stream_id = inIds[0];
            m_output_stream_id = outIds[0];
        }
    }

    // Configure low latency mode and rate control via ICodecAPI before setting media types.
    ComPtr<ICodecAPI> codecApi;
    if (SUCCEEDED(encoder->QueryInterface(__uuidof(ICodecAPI), reinterpret_cast<void**>(codecApi.GetAddressOf())))) {
        SetLowLatency(codecApi.Get());

        VARIANT var = {};
        var.vt = VT_UI4;
        var.ulVal = eAVEncCommonRateControlMode_CBR;
        codecApi->SetValue(&CODECAPI_AVEncCommonRateControlMode, &var);

        ApplyRateControl(encoder, bitrate_kbps);

        // Large GOP (on-demand IDR instead of periodic 2s IDR bandwidth spikes).
        var.vt = VT_UI4;
        var.ulVal = fps * 30u;
        codecApi->SetValue(&CODECAPI_AVEncMPVGOPSize, &var);

        var.vt = VT_UI4;
        var.ulVal = 0; // 0 B-frames for zero reordering latency
        codecApi->SetValue(&CODECAPI_AVEncMPVDefaultBPictureCount, &var);

        var.vt = VT_UI4;
        var.ulVal = 33; // Low-latency speed/quality balance
        codecApi->SetValue(&CODECAPI_AVEncCommonQualityVsSpeed, &var);

        var.vt = VT_BOOL;
        var.boolVal = VARIANT_TRUE;
        codecApi->SetValue(&CODECAPI_AVEncH264CABACEnable, &var);
    }

    // Set Output Media Type (H.264)
    ComPtr<IMFMediaType> outType;
    hr = MFCreateMediaType(&outType);
    if (FAILED(hr)) return false;

    outType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    outType->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_H264);
    outType->SetUINT32(MF_MT_AVG_BITRATE, bitrate_kbps * 1000u);
    MFSetAttributeSize(outType.Get(), MF_MT_FRAME_SIZE, m_target_width, m_target_height);
    MFSetAttributeRatio(outType.Get(), MF_MT_FRAME_RATE, fps, 1);
    MFSetAttributeRatio(outType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
    outType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);

    HRESULT setOutHr = E_FAIL;
    const UINT32 profiles[] = {
        eAVEncH264VProfile_High,
        eAVEncH264VProfile_Main,
        eAVEncH264VProfile_Base,
    };
    for (UINT32 profile : profiles) {
        outType->SetUINT32(MF_MT_MPEG2_PROFILE, profile);
        setOutHr = encoder->SetOutputType(m_output_stream_id, outType.Get(), 0);
        if (SUCCEEDED(setOutHr)) {
            break;
        }
    }
    if (FAILED(setOutHr)) return false;

    // Set Input Media Type (NV12)
    ComPtr<IMFMediaType> inType;
    hr = MFCreateMediaType(&inType);
    if (FAILED(hr)) return false;

    inType->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    inType->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
    MFSetAttributeSize(inType.Get(), MF_MT_FRAME_SIZE, m_target_width, m_target_height);
    MFSetAttributeRatio(inType.Get(), MF_MT_FRAME_RATE, fps, 1);
    MFSetAttributeRatio(inType.Get(), MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
    inType->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);

    hr = encoder->SetInputType(m_input_stream_id, inType.Get(), 0);
    if (FAILED(hr)) return false;

    MFT_OUTPUT_STREAM_INFO streamInfo = {};
    if (SUCCEEDED(encoder->GetOutputStreamInfo(m_output_stream_id, &streamInfo))) {
        m_provider_samples = (streamInfo.dwFlags &
            (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
    } else {
        m_provider_samples = false;
    }

    if (is_async) {
        ComPtr<IMFMediaEventGenerator> gen;
        if (FAILED(encoder->QueryInterface(__uuidof(IMFMediaEventGenerator),
                                           reinterpret_cast<void**>(gen.GetAddressOf()))) || !gen) {
            return false;
        }
        m_event_gen = gen;
        m_async_handler.Attach(new AsyncEventHandler(gen.Get()));
        if (!m_async_handler->Start()) {
            m_async_handler->Stop();
            m_async_handler.Reset();
            m_event_gen.Reset();
            return false;
        }
    }

    hr = encoder->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
    if (FAILED(hr)) return false;
    hr = encoder->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
    if (FAILED(hr)) return false;

    return true;
}

bool H264Encoder::SetupHardwareEncoder(uint32_t fps, uint32_t bitrate_kbps) {
    MFT_REGISTER_TYPE_INFO inInfo = { MFMediaType_Video, MFVideoFormat_NV12 };
    MFT_REGISTER_TYPE_INFO outInfo = { MFMediaType_Video, MFVideoFormat_H264 };

    IMFActivate** activates = nullptr;
    UINT32 count = 0;
    const UINT32 flags = MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_ASYNCMFT |
                         MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER;
    HRESULT hr = MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER, flags, &inInfo, &outInfo, &activates, &count);
    if (FAILED(hr) || !activates || count == 0) {
        if (activates) CoTaskMemFree(activates);
        return false;
    }

    LUID adapter_luid = {};
    const bool have_luid = GetDeviceAdapterLuid(m_device.Get(), &adapter_luid);

    // Try matching GPU adapter LUID first, then any remaining hardware MFTs.
    std::vector<UINT32> order;
    order.reserve(count);
    if (have_luid) {
        for (UINT32 i = 0; i < count; ++i) {
            if (ActivateMatchesLuid(activates[i], adapter_luid)) order.push_back(i);
        }
    }
    for (UINT32 i = 0; i < count; ++i) {
        if (!have_luid || !ActivateMatchesLuid(activates[i], adapter_luid)) order.push_back(i);
    }

    bool ok = false;
    for (UINT32 idx : order) {
        IMFActivate* act = activates[idx];
        if (!act) continue;

        UINT32 is_hw_flag = 0;
        act->GetUINT32(MF_TRANSFORM_FLAGS_Attribute, &is_hw_flag);
        // Only accept true hardware MFTs in this pass; software fallback is explicit below.
        if ((is_hw_flag & MFT_ENUM_FLAG_HARDWARE) == 0) continue;

        ComPtr<IMFTransform> candidate;
        if (FAILED(act->ActivateObject(__uuidof(IMFTransform), reinterpret_cast<void**>(candidate.GetAddressOf()))) || !candidate) {
            continue;
        }

        UINT32 async_flag = 0;
        ComPtr<IMFAttributes> attrs;
        if (SUCCEEDED(candidate->GetAttributes(&attrs)) && attrs) {
            attrs->GetUINT32(MF_TRANSFORM_ASYNC, &async_flag);
        }
        const bool is_async = async_flag != 0;
        const std::string friendly = ReadFriendlyName(act, "hw_h264");

        if (ConfigureEncoderTransform(candidate.Get(), fps, bitrate_kbps, is_async, true)) {
            m_encoder = candidate;
            m_is_hardware = true;
            m_is_async = is_async;
            m_encoder_name = "hw:" + friendly;
            ok = true;
            break;
        }

        if (m_async_handler) {
            m_async_handler->Stop();
            m_async_handler.Reset();
        }
        m_event_gen.Reset();
        m_dxgi_manager.Reset();
        ComPtr<IMFShutdown> shutdown;
        if (SUCCEEDED(candidate.As(&shutdown)) && shutdown) shutdown->Shutdown();
    }

    for (UINT32 i = 0; i < count; ++i) {
        if (activates[i]) activates[i]->Release();
    }
    CoTaskMemFree(activates);
    return ok;
}

bool H264Encoder::SetupSoftwareEncoder(uint32_t fps, uint32_t bitrate_kbps) {
    ComPtr<IMFTransform> candidate;
    HRESULT hr = CoCreateInstance(CLSID_CMSH264EncoderMFT, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_IMFTransform, reinterpret_cast<void**>(candidate.GetAddressOf()));
    if (FAILED(hr) || !candidate) return false;

    if (!ConfigureEncoderTransform(candidate.Get(), fps, bitrate_kbps, false, false)) {
        m_dxgi_manager.Reset();
        return false;
    }

    m_encoder = candidate;
    m_is_hardware = false;
    m_is_async = false;
    m_encoder_name = "sw:CMSH264EncoderMFT";
    return true;
}

bool H264Encoder::SetupEncoder(uint32_t fps, uint32_t bitrate_kbps) {
    if (!ForceSoftwareEncoderEnv() && SetupHardwareEncoder(fps, bitrate_kbps)) {
        return true;
    }
    return SetupSoftwareEncoder(fps, bitrate_kbps);
}

void H264Encoder::RequestKeyframe() {
    m_force_keyframe = true;
}

void H264Encoder::ResetAsyncCounters() {
    if (m_async_handler) {
        m_async_handler->ResetCounters();
    }
}

bool H264Encoder::DrainOneOutput(uint32_t frame_id, std::vector<EncodedPacket>* out_packets,
                                 HRESULT* out_hr) {
    if (out_hr) *out_hr = E_FAIL;
    MFT_OUTPUT_DATA_BUFFER outputData = {};
    outputData.dwStreamID = m_output_stream_id;

    ComPtr<IMFSample> callerSample;
    ComPtr<IMFMediaBuffer> callerBuffer;
    if (!m_provider_samples) {
        MFT_OUTPUT_STREAM_INFO streamInfo = {};
        HRESULT infoHr = m_encoder->GetOutputStreamInfo(m_output_stream_id, &streamInfo);
        if (FAILED(infoHr)) { if (out_hr) *out_hr = infoHr; return false; }

        HRESULT hr = MFCreateSample(&callerSample);
        if (FAILED(hr)) { if (out_hr) *out_hr = hr; return false; }

        const DWORD bufSize = streamInfo.cbSize > 0 ? streamInfo.cbSize : 512 * 1024;
        hr = MFCreateMemoryBuffer(bufSize, &callerBuffer);
        if (FAILED(hr)) { if (out_hr) *out_hr = hr; return false; }

        hr = callerSample->AddBuffer(callerBuffer.Get());
        if (FAILED(hr)) { if (out_hr) *out_hr = hr; return false; }
        outputData.pSample = callerSample.Get();
    }

    DWORD status = 0;
    HRESULT hr = m_encoder->ProcessOutput(0, 1, &outputData, &status);
    if (hr == MF_E_TRANSFORM_STREAM_CHANGE) {
        if (outputData.pEvents) {
            outputData.pEvents->Release();
            outputData.pEvents = nullptr;
        }
        ComPtr<IMFMediaType> newType;
        if (SUCCEEDED(m_encoder->GetOutputAvailableType(m_output_stream_id, 0, &newType)) && newType) {
            m_encoder->SetOutputType(m_output_stream_id, newType.Get(), 0);
        }
        MFT_OUTPUT_STREAM_INFO updatedInfo = {};
        if (SUCCEEDED(m_encoder->GetOutputStreamInfo(m_output_stream_id, &updatedInfo))) {
            m_provider_samples = (updatedInfo.dwFlags &
                (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES | MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
        }
        if (m_is_async) {
            if (out_hr) *out_hr = MF_E_TRANSFORM_NEED_MORE_INPUT;
            return false;
        }
        outputData.dwStatus = 0;
        outputData.pSample = callerSample ? callerSample.Get() : nullptr;
        hr = m_encoder->ProcessOutput(0, 1, &outputData, &status);
    }
    if (outputData.pEvents) {
        outputData.pEvents->Release();
        outputData.pEvents = nullptr;
    }
    if (out_hr) *out_hr = hr;
    if (FAILED(hr)) {
        return false;
    }
    if (!outputData.pSample) {
        if (out_hr) *out_hr = E_UNEXPECTED;
        return false;
    }

    ComPtr<IMFSample> sampleHolder;
    if (callerSample && outputData.pSample == callerSample.Get()) sampleHolder = callerSample;
    else sampleHolder.Attach(outputData.pSample);

    DWORD totalLength = 0;
    hr = sampleHolder->GetTotalLength(&totalLength);
    if (FAILED(hr) || totalLength == 0) {
        if (out_hr) *out_hr = FAILED(hr) ? hr : E_UNEXPECTED;
        return false;
    }

    ComPtr<IMFMediaBuffer> contigBuffer;
    hr = sampleHolder->ConvertToContiguousBuffer(&contigBuffer);
    if (FAILED(hr) || !contigBuffer) {
        if (out_hr) *out_hr = FAILED(hr) ? hr : E_UNEXPECTED;
        return false;
    }

    BYTE* pData = nullptr;
    DWORD currentLength = 0;
    hr = contigBuffer->Lock(&pData, nullptr, &currentLength);
    if (FAILED(hr)) {
        if (out_hr) *out_hr = hr;
        return false;
    }
    if (!pData || currentLength == 0) {
        contigBuffer->Unlock();
        if (out_hr) *out_hr = E_UNEXPECTED;
        return false;
    }

    EncodedPacket packet = {};
    packet.data.assign(pData, pData + currentLength);
    contigBuffer->Unlock();

    packet.frame_id = frame_id;
    packet.timestamp_ms = static_cast<uint32_t>(m_sample_time / 10000);
    LONGLONG output_time = -1;
    if (SUCCEEDED(sampleHolder->GetSampleTime(&output_time))) {
        packet.timestamp_ms = static_cast<uint32_t>(output_time / 10000);
        auto metadata = m_input_cursor_modes.find(output_time);
        if (metadata != m_input_cursor_modes.end()) {
            packet.cursor_in_frame = metadata->second;
            m_input_cursor_modes.erase(m_input_cursor_modes.begin(), std::next(metadata));
        }
    }

    UINT32 cleanPoint = 0;
    sampleHolder->GetUINT32(MFSampleExtension_CleanPoint, &cleanPoint);
    packet.is_keyframe = (cleanPoint != 0) || HasAnnexBIdrNal(packet.data.data(), packet.data.size());

    if (m_recovering_output && !packet.is_keyframe) {
        m_force_keyframe = true;
        return true;
    }
    if (packet.is_keyframe) {
        m_recovering_output = false;
        m_force_keyframe = false;
    }

    out_packets->push_back(std::move(packet));
    return true;
}

bool H264Encoder::EncodeFrame(ID3D11Texture2D* pTexture, uint32_t frame_id,
                              std::vector<EncodedPacket>* out_packets,
                              int cursor_in_frame) {
    m_last_error = S_OK;
    if (!pTexture || !m_encoder || !out_packets) return false;

    auto output_failed = [&](HRESULT error) {
        m_last_error = error;
        m_force_keyframe = true;
        m_recovering_output = true;
        m_input_cursor_modes.clear();
        out_packets->clear(); // Partial drain output is unsafe after an unknown loss.
        // Reset async counters BEFORE flushing so fresh METransformNeedInput events are not lost.
        ResetAsyncCounters();
        if (SUCCEEDED(m_encoder->ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0))) {
            m_encoder->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
        }
        return false;
    };

    // For async hardware encoders, wait for METransformNeedInput (drain any ready output first).
    if (m_is_async && m_async_handler) {
        while (m_async_handler->ConsumeHaveOutputIfReady()) {
            HRESULT drain_hr = S_OK;
            if (!DrainOneOutput(frame_id, out_packets, &drain_hr)) {
                if (drain_hr != MF_E_TRANSFORM_NEED_MORE_INPUT) {
                    return output_failed(drain_hr);
                }
            }
        }
        HRESULT async_hr = S_OK;
        if (!m_async_handler->WaitNeedInput(100, &async_hr)) {
            if (FAILED(async_hr)) return output_failed(async_hr);
            return !out_packets->empty();
        }
    }

    // 1. GPU Color conversion & scaling: BGRA -> NV12 into ring slot
    const size_t slot = m_nv12_index;
    m_nv12_index = (m_nv12_index + 1) % kNv12PoolSize;

    D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC inViewDesc = {};
    inViewDesc.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
    inViewDesc.Texture2D.MipSlice = 0;

    ComPtr<ID3D11VideoProcessorInputView> inputView;
    HRESULT hr = m_video_device->CreateVideoProcessorInputView(
        pTexture,
        m_vp_enumerator.Get(),
        &inViewDesc,
        &inputView
    );
    if (FAILED(hr)) return false;

    D3D11_VIDEO_PROCESSOR_STREAM stream = {};
    stream.Enable = TRUE;
    stream.pInputSurface = inputView.Get();

    hr = m_video_context->VideoProcessorBlt(
        m_vp.Get(),
        m_output_views[slot].Get(),
        0,
        1,
        &stream
    );
    if (FAILED(hr)) return false;

    // 2. Wrap NV12 texture in IMFMediaBuffer
    ComPtr<IMFMediaBuffer> inputBuffer;
    hr = MFCreateDXGISurfaceBuffer(
        __uuidof(ID3D11Texture2D),
        m_nv12_textures[slot].Get(),
        0,
        FALSE,
        &inputBuffer
    );
    if (FAILED(hr)) return false;

    ComPtr<IMFSample> inputSample;
    hr = MFCreateSample(&inputSample);
    if (FAILED(hr)) return false;

    hr = inputSample->AddBuffer(inputBuffer.Get());
    if (FAILED(hr)) return false;

    const LONGLONG this_sample_time = m_sample_time;
    inputSample->SetSampleTime(this_sample_time);
    inputSample->SetSampleDuration(m_frame_duration);
    m_sample_time += m_frame_duration;

    if (m_force_keyframe) {
        ComPtr<ICodecAPI> codecApi;
        HRESULT requested = m_encoder.As(&codecApi);
        if (SUCCEEDED(requested)) {
            VARIANT var = {};
            var.vt = VT_UI4;
            var.ulVal = 1;
            requested = codecApi->SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &var);
        }
        if (SUCCEEDED(requested)) m_force_keyframe = false;
        else m_last_error = requested;
    }

    // 3. Feed input into encoder
    hr = m_encoder->ProcessInput(m_input_stream_id, inputSample.Get(), 0);
    if (FAILED(hr)) {
        if (hr != MF_E_NOTACCEPTING) {
            m_last_error = hr;
            m_force_keyframe = true;
        }
        return false;
    }
    m_input_cursor_modes[this_sample_time] = cursor_in_frame;
    while (m_input_cursor_modes.size() > 64) {
        m_input_cursor_modes.erase(m_input_cursor_modes.begin());
    }

    // 4. Drain encoded output
    if (m_is_async && m_async_handler) {
        HRESULT async_hr = S_OK;
        if (m_async_handler->WaitHaveOutput(100, &async_hr)) {
            do {
                HRESULT drain_hr = S_OK;
                if (!DrainOneOutput(frame_id, out_packets, &drain_hr)) {
                    if (drain_hr == MF_E_TRANSFORM_NEED_MORE_INPUT) break;
                    return output_failed(drain_hr);
                }
            } while (m_async_handler->ConsumeHaveOutputIfReady());
        } else if (FAILED(async_hr)) {
            return output_failed(async_hr);
        }
        return !out_packets->empty();
    }

    while (true) {
        HRESULT drain_hr = S_OK;
        if (!DrainOneOutput(frame_id, out_packets, &drain_hr)) {
            if (drain_hr == MF_E_TRANSFORM_NEED_MORE_INPUT) {
                break;
            }
            return output_failed(drain_hr);
        }
    }

    return !out_packets->empty();
}
