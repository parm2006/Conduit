#ifndef CONDUIT_STREAMER_PACKET_ASSEMBLER_H
#define CONDUIT_STREAMER_PACKET_ASSEMBLER_H

#include "protocol.h"
#include <map>
#include <vector>
#include <functional>
#include <mutex>
#include <string>
#include <stdint.h>

struct AssembledFrame {
    std::vector<uint8_t> data;
    uint32_t frame_id;
    uint32_t timestamp_ms;
    bool is_keyframe;
    uint64_t first_rx_us = 0;
    uint64_t complete_us = 0;
    int cursor_in_frame = -1;
};

typedef std::function<void(AssembledFrame&&)> FrameReadyCallback;
typedef std::function<void()> KeyframeNeededCallback;

class PacketAssembler {
public:
    PacketAssembler();
    PacketAssembler(FrameReadyCallback on_frame, KeyframeNeededCallback on_keyframe_needed);
    ~PacketAssembler();

    void Initialize(FrameReadyCallback on_frame, KeyframeNeededCallback on_keyframe_needed);
    void IngestFragment(const PacketHeader& header, const uint8_t* payload, size_t payload_len);
    void Reset();
    std::string GetStats() const;

private:
    struct PendingFrame {
        uint32_t frame_id;
        uint32_t timestamp_ms;
        uint16_t total_fragments;
        uint16_t received_fragments;
        bool is_keyframe;
        uint8_t cursor_flags = 0;
        uint64_t first_rx_us = 0;
        size_t bytes = 0;
        std::map<uint16_t, std::vector<uint8_t>> fragments;
    };

    FrameReadyCallback m_on_frame;
    KeyframeNeededCallback m_on_keyframe_needed;
    mutable std::mutex m_mutex;

    size_t m_pending_bytes = 0;
    uint32_t m_latest_completed_frame;
    uint32_t m_latest_completed_keyframe = 0;
    uint64_t m_completed_frames = 0;
    uint64_t m_completed_keyframes = 0;
    uint64_t m_evicted_incomplete = 0;
    uint64_t m_evicted_incomplete_keyframes = 0;
    std::map<uint32_t, PendingFrame> m_pending_frames;
};

#endif // CONDUIT_STREAMER_PACKET_ASSEMBLER_H
