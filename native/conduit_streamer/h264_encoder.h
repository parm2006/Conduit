#ifndef CONDUIT_STREAMER_H264_ENCODER_H
#define CONDUIT_STREAMER_H264_ENCODER_H

#include <windows.h>
#include <d3d11.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <wrl/client.h>
#include <atomic>
#include <condition_variable>
#include <map>
#include <memory>
#include <mutex>
#include <stdint.h>
#include <string>
#include <vector>

using Microsoft::WRL::ComPtr;

struct EncodedPacket {
    std::vector<uint8_t> data;
    bool is_keyframe;
    uint32_t frame_id;
    uint32_t timestamp_ms;
    int cursor_in_frame = -1;
};

class H264Encoder {
public:
    static constexpr size_t kNv12PoolSize = 3;

    H264Encoder();
    ~H264Encoder();

    bool Initialize(ID3D11Device* pDevice, uint32_t width, uint32_t height,
                    uint32_t target_width, uint32_t target_height,
                    uint32_t fps = 60, uint32_t bitrate_kbps = 10000);
    void Cleanup();

    // Request immediate IDR keyframe
    void RequestKeyframe();

    // Dynamically adjust target CBR bitrate without restarting the encoder
    bool SetBitrate(uint32_t bitrate_kbps);

    // Encode a captured D3D11 texture into H.264 NALUs
    bool EncodeFrame(ID3D11Texture2D* pTexture, uint32_t frame_id,
                     std::vector<EncodedPacket>* out_packets,
                     int cursor_in_frame = -1);

    uint32_t GetOutputWidth() const { return m_target_width; }
    uint32_t GetOutputHeight() const { return m_target_height; }
    uint32_t GetBitrateKbps() const { return m_bitrate_kbps; }
    bool IsHardware() const { return m_is_hardware; }
    const std::string& GetEncoderName() const { return m_encoder_name; }
    HRESULT GetLastError() const { return m_last_error; }

private:
    class AsyncEventHandler;

    bool SetupColorConverter();
    bool SetupEncoder(uint32_t fps, uint32_t bitrate_kbps);
    bool SetupHardwareEncoder(uint32_t fps, uint32_t bitrate_kbps);
    bool SetupSoftwareEncoder(uint32_t fps, uint32_t bitrate_kbps);
    bool ConfigureEncoderTransform(IMFTransform* encoder, uint32_t fps, uint32_t bitrate_kbps,
                                   bool is_async, bool is_hardware);
    void ApplyRateControl(IMFTransform* encoder, uint32_t bitrate_kbps);
    bool DrainOneOutput(uint32_t frame_id, std::vector<EncodedPacket>* out_packets,
                        HRESULT* out_hr);
    void ResetAsyncCounters();

    uint32_t m_width;
    uint32_t m_height;
    uint32_t m_target_width;
    uint32_t m_target_height;
    uint32_t m_fps;
    uint32_t m_bitrate_kbps;
    bool m_force_keyframe;
    bool m_is_hardware = false;
    bool m_is_async = false;
    bool m_provider_samples = false;
    std::string m_encoder_name = "uninitialized";
    LONGLONG m_frame_duration;
    LONGLONG m_sample_time;
    std::map<LONGLONG, int> m_input_cursor_modes;
    HRESULT m_last_error = S_OK;
    bool m_recovering_output = false;
    size_t m_nv12_index = 0;

    ComPtr<ID3D11Device> m_device;
    ComPtr<ID3D11DeviceContext> m_context;

    // D3D11 Video Processor for BGRA -> NV12 and Scaling (ring-buffered for async HW MFTs)
    ComPtr<ID3D11VideoDevice> m_video_device;
    ComPtr<ID3D11VideoContext> m_video_context;
    ComPtr<ID3D11VideoProcessorEnumerator> m_vp_enumerator;
    ComPtr<ID3D11VideoProcessor> m_vp;
    ComPtr<ID3D11Texture2D> m_nv12_textures[kNv12PoolSize];
    ComPtr<ID3D11VideoProcessorOutputView> m_output_views[kNv12PoolSize];

    // Media Foundation Transform (H.264 Encoder)
    ComPtr<IMFTransform> m_encoder;
    ComPtr<IMFDXGIDeviceManager> m_dxgi_manager;
    ComPtr<IMFMediaEventGenerator> m_event_gen;
    ComPtr<AsyncEventHandler> m_async_handler;
    UINT m_dxgi_token;
    DWORD m_input_stream_id;
    DWORD m_output_stream_id;
};

#endif // CONDUIT_STREAMER_H264_ENCODER_H
