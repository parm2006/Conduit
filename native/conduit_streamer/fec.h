#ifndef CONDUIT_STREAMER_FEC_H
#define CONDUIT_STREAMER_FEC_H

#include "protocol.h"
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <map>
#include <vector>

namespace conduit {
namespace fec {

inline uint8_t ComputeParityCount(uint16_t total_fragments, bool is_keyframe, uint8_t overhead_pct = 0) {
    if (total_fragments == 0) {
        return 0;
    }
    if (total_fragments == 1) {
        return is_keyframe ? 1 : 0;
    }
    const uint32_t pct = overhead_pct ? overhead_pct : (is_keyframe ? 25u : 15u);
    const uint32_t raw = (static_cast<uint32_t>(total_fragments) * pct + 99u) / 100u;
    const uint32_t upper = (std::min)(16u, static_cast<uint32_t>(total_fragments));
    return static_cast<uint8_t>((std::max)(1u, (std::min)(raw, upper)));
}

inline uint16_t PackParityIndex(uint8_t group_id, uint8_t parity_count) {
    return static_cast<uint16_t>((static_cast<uint16_t>(parity_count) << 8) | group_id);
}

inline void UnpackParityIndex(uint16_t packed, uint8_t* out_group_id, uint8_t* out_parity_count) {
    if (out_group_id) *out_group_id = static_cast<uint8_t>(packed & 0xFFu);
    if (out_parity_count) *out_parity_count = static_cast<uint8_t>((packed >> 8) & 0xFFu);
}

inline bool BuildParityPayload(const uint8_t* frame_data, size_t frame_size,
                               uint16_t total_fragments, uint8_t parity_count,
                               uint8_t group_id, std::vector<uint8_t>* out) {
    if (!frame_data || !frame_size || !total_fragments || !parity_count || group_id >= parity_count || !out) {
        return false;
    }
    const size_t chunk_size = STREAMER_MAX_PAYLOAD_SIZE;
    uint16_t xor_len = 0;
    size_t max_len = 0;
    bool any = false;

    for (uint32_t frag = group_id; frag < total_fragments; frag += parity_count) {
        const size_t offset = static_cast<size_t>(frag) * chunk_size;
        if (offset >= frame_size) break;
        const size_t len = (std::min)(chunk_size, frame_size - offset);
        xor_len ^= static_cast<uint16_t>(len);
        if (len > max_len) max_len = len;
        any = true;
    }
    if (!any || max_len == 0) {
        return false;
    }

    out->assign(2 + max_len, 0);
    (*out)[0] = static_cast<uint8_t>(xor_len & 0xFFu);
    (*out)[1] = static_cast<uint8_t>((xor_len >> 8) & 0xFFu);

    for (uint32_t frag = group_id; frag < total_fragments; frag += parity_count) {
        const size_t offset = static_cast<size_t>(frag) * chunk_size;
        if (offset >= frame_size) break;
        const size_t len = (std::min)(chunk_size, frame_size - offset);
        for (size_t i = 0; i < len; ++i) {
            (*out)[2 + i] ^= frame_data[offset + i];
        }
    }
    return true;
}

inline bool TryRecoverGroup(uint16_t total_fragments, uint8_t parity_count, uint8_t group_id,
                            const std::vector<uint8_t>& parity_payload,
                            const std::map<uint16_t, std::vector<uint8_t>>& received_data,
                            uint16_t* out_missing_frag, std::vector<uint8_t>* out_recovered) {
    if (!total_fragments || !parity_count || group_id >= parity_count ||
        parity_payload.size() < 3 || parity_payload.size() > STREAMER_MAX_FEC_PAYLOAD_SIZE ||
        !out_missing_frag || !out_recovered) {
        return false;
    }

    bool found_missing = false;
    uint16_t missing_frag = 0;
    for (uint32_t frag = group_id; frag < total_fragments; frag += parity_count) {
        if (!received_data.count(static_cast<uint16_t>(frag))) {
            if (found_missing) {
                return false; // More than 1 missing fragment in this stripe
            }
            found_missing = true;
            missing_frag = static_cast<uint16_t>(frag);
        }
    }
    if (!found_missing) {
        return false; // Group is already complete
    }

    uint16_t recovered_len = static_cast<uint16_t>(
        static_cast<uint16_t>(parity_payload[0]) |
        (static_cast<uint16_t>(parity_payload[1]) << 8));
    std::vector<uint8_t> work(parity_payload.begin() + 2, parity_payload.end());

    for (uint32_t frag = group_id; frag < total_fragments; frag += parity_count) {
        const uint16_t f = static_cast<uint16_t>(frag);
        if (f == missing_frag) continue;
        auto it = received_data.find(f);
        if (it == received_data.end()) return false;
        const auto& bytes = it->second;
        recovered_len ^= static_cast<uint16_t>(bytes.size());
        if (bytes.size() > work.size()) {
            work.resize(bytes.size(), 0);
        }
        for (size_t i = 0; i < bytes.size(); ++i) {
            work[i] ^= bytes[i];
        }
    }

    if (recovered_len == 0 || recovered_len > STREAMER_MAX_PAYLOAD_SIZE || recovered_len > work.size()) {
        return false;
    }
    work.resize(recovered_len);
    *out_missing_frag = missing_frag;
    *out_recovered = std::move(work);
    return true;
}

} // namespace fec
} // namespace conduit

#endif // CONDUIT_STREAMER_FEC_H
