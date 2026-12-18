#include "packet_assembler.h"
#include "fec.h"
#include "video_cursor_policy.h"
#include "latency_trace.h"

namespace {
constexpr size_t kMaxPendingBytes = 16 * 1024 * 1024;
constexpr size_t kMaxPendingFrames = 32;
constexpr size_t kMaxFragments = (kMaxPendingBytes + STREAMER_MAX_PAYLOAD_SIZE - 1) / STREAMER_MAX_PAYLOAD_SIZE;
constexpr int32_t kReorderGraceFrames = 4;
constexpr uint64_t kReorderGraceUs = 20000;
constexpr uint64_t kHardEvictAgeUs = 25000;
} // namespace

PacketAssembler::PacketAssembler()
    : m_latest_completed_frame(0)
{
}

PacketAssembler::PacketAssembler(FrameReadyCallback on_frame, KeyframeNeededCallback on_keyframe_needed)
    : m_on_frame(std::move(on_frame))
    , m_on_keyframe_needed(std::move(on_keyframe_needed))
    , m_latest_completed_frame(0)
{
}

void PacketAssembler::Initialize(FrameReadyCallback on_frame, KeyframeNeededCallback on_keyframe_needed) {
    Reset();
    std::lock_guard<std::mutex> lock(m_mutex);
    m_on_frame = std::move(on_frame);
    m_on_keyframe_needed = std::move(on_keyframe_needed);
}

PacketAssembler::~PacketAssembler() {
    Reset();
}

void PacketAssembler::Reset() {
    std::lock_guard<std::mutex> lock(m_mutex);
    m_pending_frames.clear();
    m_pending_bytes = 0;
    m_latest_completed_frame = 0;
    m_latest_completed_keyframe = 0;
    m_completed_bitmap = 0;
    m_completed_frames = 0;
    m_completed_keyframes = 0;
    m_evicted_incomplete = 0;
    m_evicted_incomplete_keyframes = 0;
    m_fec_recovered_fragments = 0;
    m_fec_recovered_frames = 0;
}

PacketAssembler::Stats PacketAssembler::GetStatsStruct() const {
    std::lock_guard<std::mutex> lock(m_mutex);
    return {
        m_completed_frames,
        m_completed_keyframes,
        m_evicted_incomplete,
        m_evicted_incomplete_keyframes,
        m_fec_recovered_fragments,
        m_fec_recovered_frames,
    };
}

std::string PacketAssembler::GetStats() const {
    const Stats s = GetStatsStruct();
    return "assembled=" + std::to_string(s.completed_frames) +
        " assembled_kf=" + std::to_string(s.completed_keyframes) +
        " evicted_incomplete=" + std::to_string(s.evicted_incomplete) +
        " evicted_kf=" + std::to_string(s.evicted_incomplete_keyframes) +
        " fec_recovered_frags=" + std::to_string(s.fec_recovered_fragments) +
        " fec_recovered_frames=" + std::to_string(s.fec_recovered_frames) + "\n";
}

bool PacketAssembler::IsCompletedLocked(uint32_t frame_id) const {
    if (!m_latest_completed_frame) return false;
    const int32_t delta = static_cast<int32_t>(m_latest_completed_frame - frame_id);
    if (delta < 0) return false;
    if (delta >= 64) return true;
    return (m_completed_bitmap & (1ULL << delta)) != 0;
}

void PacketAssembler::MarkCompletedLocked(uint32_t frame_id) {
    if (!m_latest_completed_frame) {
        m_latest_completed_frame = frame_id;
        m_completed_bitmap = 1ULL;
        return;
    }
    const int32_t diff = static_cast<int32_t>(frame_id - m_latest_completed_frame);
    if (diff > 0) {
        if (diff >= 64) m_completed_bitmap = 1ULL;
        else m_completed_bitmap = (m_completed_bitmap << diff) | 1ULL;
        m_latest_completed_frame = frame_id;
    } else {
        const int32_t back = -diff;
        if (back < 64) m_completed_bitmap |= (1ULL << back);
    }
}

void PacketAssembler::IngestFragment(const PacketHeader& header, const uint8_t* payload, size_t payload_len) {
    const bool is_fec = (header.flags & STREAMER_FLAG_FEC_PARITY) != 0;
    const size_t max_payload = is_fec ? STREAMER_MAX_FEC_PAYLOAD_SIZE : STREAMER_MAX_PAYLOAD_SIZE;
    if (!payload || !payload_len || payload_len > max_payload || !header.total_fragments ||
        header.total_fragments > kMaxFragments) {
        return;
    }

    uint8_t fec_group = 0;
    uint8_t fec_count = 0;
    if (is_fec) {
        if (payload_len < 3) return;
        conduit::fec::UnpackParityIndex(header.fragment_index, &fec_group, &fec_count);
        if (!fec_count || fec_count > 16 || fec_group >= fec_count) return;
    } else if (header.fragment_index >= header.total_fragments) {
        return;
    }

    const bool keyframe = (header.flags & STREAMER_FLAG_KEYFRAME) != 0;
    std::unique_lock<std::mutex> lock(m_mutex);

    if (m_latest_completed_frame) {
        if (IsCompletedLocked(header.frame_id)) return;
        const int32_t behind = static_cast<int32_t>(m_latest_completed_frame - header.frame_id);
        if (behind > 0) {
            const bool newer_than_last_kf = !m_latest_completed_keyframe ||
                static_cast<int32_t>(header.frame_id - m_latest_completed_keyframe) > 0;
            const bool allow_out_of_order_idr = keyframe && newer_than_last_kf;
            const bool allow_out_of_order_p = !keyframe && behind <= kReorderGraceFrames && newer_than_last_kf;
            if (!allow_out_of_order_idr && !allow_out_of_order_p) {
                return;
            }
        }
    }

    bool request_keyframe = false;
    auto notify = [&] {
        auto callback = m_on_keyframe_needed;
        lock.unlock();
        if (request_keyframe && callback) callback();
    };
    auto record_incomplete_eviction = [&](const PendingFrame& evicted) {
        ++m_evicted_incomplete;
        if (evicted.is_keyframe) ++m_evicted_incomplete_keyframes;
    };

    if (!m_pending_frames.count(header.frame_id)) {
        while (m_pending_frames.size() >= kMaxPendingFrames) {
            auto oldest = m_pending_frames.begin();
            request_keyframe = request_keyframe || oldest->second.is_keyframe;
            record_incomplete_eviction(oldest->second);
            m_pending_bytes -= oldest->second.bytes;
            m_pending_frames.erase(oldest);
        }
    }

    const uint64_t now_us = conduit::QpcNowUs();
    auto& pending = m_pending_frames[header.frame_id];
    const uint8_t cursor_flags = header.flags & (STREAMER_FLAG_CURSOR_KNOWN | STREAMER_FLAG_CURSOR_IN_FRAME);
    if (pending.fragments.empty() && pending.parity_packets.empty()) {
        pending.frame_id = header.frame_id;
        pending.timestamp_ms = header.timestamp_ms;
        pending.total_fragments = header.total_fragments;
        pending.received_fragments = 0;
        pending.is_keyframe = keyframe;
        pending.first_rx_us = now_us;
        pending.bytes = 0;
        pending.cursor_flags = cursor_flags;
        pending.parity_count = is_fec ? fec_count : 0;
        pending.used_fec = false;
    } else if (pending.total_fragments != header.total_fragments ||
               pending.timestamp_ms != header.timestamp_ms ||
               pending.is_keyframe != keyframe ||
               pending.cursor_flags != cursor_flags ||
               (is_fec && pending.parity_count != 0 && pending.parity_count != fec_count)) {
        record_incomplete_eviction(pending);
        m_pending_bytes -= pending.bytes;
        m_pending_frames.erase(header.frame_id);
        request_keyframe = true;
        notify();
        return;
    }

    if (is_fec) {
        if (!pending.parity_count) pending.parity_count = fec_count;
        if (!pending.parity_packets.count(fec_group)) {
            if (payload_len > kMaxPendingBytes - m_pending_bytes) {
                record_incomplete_eviction(pending);
                m_pending_bytes -= pending.bytes;
                m_pending_frames.erase(header.frame_id);
                request_keyframe = true;
                notify();
                return;
            }
            pending.parity_packets[fec_group].assign(payload, payload + payload_len);
            pending.bytes += payload_len;
            m_pending_bytes += payload_len;
        }
    } else {
        if (!pending.fragments.count(header.fragment_index)) {
            if (payload_len > kMaxPendingBytes - m_pending_bytes) {
                record_incomplete_eviction(pending);
                m_pending_bytes -= pending.bytes;
                m_pending_frames.erase(header.frame_id);
                request_keyframe = true;
                notify();
                return;
            }
            pending.fragments[header.fragment_index].assign(payload, payload + payload_len);
            pending.bytes += payload_len;
            m_pending_bytes += payload_len;
            ++pending.received_fragments;
        }
    }

    // Attempt zero-RTT striped XOR FEC recovery whenever parity packets are present.
    if (pending.received_fragments < pending.total_fragments &&
        pending.parity_count > 0 && !pending.parity_packets.empty()) {
        for (const auto& entry : pending.parity_packets) {
            if (pending.received_fragments >= pending.total_fragments) break;
            uint16_t missing_frag = 0;
            std::vector<uint8_t> recovered;
            if (conduit::fec::TryRecoverGroup(
                    pending.total_fragments, pending.parity_count, entry.first,
                    entry.second, pending.fragments, &missing_frag, &recovered)) {
                if (!pending.fragments.count(missing_frag)) {
                    if (recovered.size() <= kMaxPendingBytes - m_pending_bytes) {
                        m_pending_bytes += recovered.size();
                        pending.bytes += recovered.size();
                        pending.fragments[missing_frag] = std::move(recovered);
                        ++pending.received_fragments;
                        pending.used_fec = true;
                        ++m_fec_recovered_fragments;
                    }
                }
            }
        }
    }

    if (pending.received_fragments != pending.total_fragments) {
        notify();
        return;
    }

    AssembledFrame frame;
    size_t data_bytes = 0;
    for (const auto& fragment : pending.fragments) data_bytes += fragment.second.size();
    frame.data.reserve(data_bytes);
    for (const auto& fragment : pending.fragments) {
        frame.data.insert(frame.data.end(), fragment.second.begin(), fragment.second.end());
    }
    frame.frame_id = pending.frame_id;
    frame.timestamp_ms = pending.timestamp_ms;
    frame.is_keyframe = pending.is_keyframe;
    frame.first_rx_us = pending.first_rx_us;
    frame.cursor_in_frame = conduit::CursorPolicyFromFlags(pending.cursor_flags);
    frame.complete_us = conduit::QpcNowUs();

    ++m_completed_frames;
    if (frame.is_keyframe) ++m_completed_keyframes;
    if (pending.used_fec) ++m_fec_recovered_frames;
    if (frame.is_keyframe &&
        (!m_latest_completed_keyframe || static_cast<int32_t>(frame.frame_id - m_latest_completed_keyframe) > 0)) {
        m_latest_completed_keyframe = frame.frame_id;
    }
    MarkCompletedLocked(frame.frame_id);

    auto completed_it = m_pending_frames.find(frame.frame_id);
    if (completed_it != m_pending_frames.end()) {
        m_pending_bytes -= completed_it->second.bytes;
        m_pending_frames.erase(completed_it);
    }

    auto it = m_pending_frames.begin();
    while (it != m_pending_frames.end()) {
        const int32_t behind = static_cast<int32_t>(frame.frame_id - it->first);
        if (behind > 0 && (frame.is_keyframe || !it->second.is_keyframe)) {
            const uint64_t age_us = (now_us >= it->second.first_rx_us) ? (now_us - it->second.first_rx_us) : 0;
            const bool keep_for_reorder = !frame.is_keyframe &&
                behind <= kReorderGraceFrames && age_us < kReorderGraceUs;
            if (!keep_for_reorder || age_us >= kHardEvictAgeUs) {
                record_incomplete_eviction(it->second);
                m_pending_bytes -= it->second.bytes;
                it = m_pending_frames.erase(it);
                continue;
            }
        }
        ++it;
    }

    auto callback = m_on_frame;
    notify();
    if (callback) callback(std::move(frame));
}
