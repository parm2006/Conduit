#include "packet_assembler.h"
#include "fec.h"
#include <cstdio>
#include <vector>

int main() {
    PacketAssembler assembler;
    int called = 0;
    assembler.Initialize([&](AssembledFrame&& frame) {
        assembler.Reset(); // callback must run outside assembler lock
        if (frame.data.empty()) return;
        ++called;
    }, [] {});
    PacketHeader header = {};
    header.frame_id = 1; header.total_fragments = 1;
    const uint8_t data = 7;
    assembler.IngestFragment(header, &data, 1);
    if (called != 1) return 1;
    header.frame_id = 2; header.total_fragments = 2; header.fragment_index = 0;
    assembler.IngestFragment(header, &data, 1);
    header.total_fragments = 3; header.fragment_index = 1;
    assembler.IngestFragment(header, &data, 1);
    if (called != 1) return 2; // inconsistent authenticated fragments must not complete
    assembler.Reset();
    header.frame_id = 3; header.total_fragments = 65535; header.fragment_index = 0;
    assembler.IngestFragment(header, &data, 1); // impossible frame count: reject before allocation
    header.total_fragments = 1;
    assembler.IngestFragment(header, &data, 1);
    if (called != 2) return 3;

    // FEC recovery test: 6 fragments (last fragment shorter), 2 parity stripes.
    // Drop fragment 1 (stripe 1) AND fragment 4 (stripe 0) -> both recover in 0 ms!
    {
        const size_t frame_size = 5 * STREAMER_MAX_PAYLOAD_SIZE + 321;
        std::vector<uint8_t> original(frame_size);
        for (size_t i = 0; i < frame_size; ++i) original[i] = static_cast<uint8_t>((i * 29 + 11) & 0xFF);
        const uint16_t total_frags = static_cast<uint16_t>((frame_size + STREAMER_MAX_PAYLOAD_SIZE - 1) / STREAMER_MAX_PAYLOAD_SIZE);
        const uint8_t parity_count = 2;

        PacketAssembler fec_asm;
        std::vector<AssembledFrame> out;
        fec_asm.Initialize([&](AssembledFrame&& f) { out.push_back(std::move(f)); }, [] {});

        for (uint16_t frag = 0; frag < total_frags; ++frag) {
            if (frag == 1 || frag == 4) continue; // simulate 2 lost packets in distinct stripes
            const size_t off = static_cast<size_t>(frag) * STREAMER_MAX_PAYLOAD_SIZE;
            const size_t len = (frame_size - off < STREAMER_MAX_PAYLOAD_SIZE) ? (frame_size - off) : STREAMER_MAX_PAYLOAD_SIZE;
            PacketHeader h = {};
            h.frame_id = 10;
            h.total_fragments = total_frags;
            h.fragment_index = frag;
            h.flags = STREAMER_FLAG_KEYFRAME;
            fec_asm.IngestFragment(h, original.data() + off, len);
        }
        if (!out.empty()) return 4;

        for (uint8_t g = 0; g < parity_count; ++g) {
            std::vector<uint8_t> parity;
            if (!conduit::fec::BuildParityPayload(original.data(), original.size(), total_frags, parity_count, g, &parity)) return 5;
            PacketHeader h = {};
            h.frame_id = 10;
            h.total_fragments = total_frags;
            h.fragment_index = conduit::fec::PackParityIndex(g, parity_count);
            h.flags = STREAMER_FLAG_KEYFRAME | STREAMER_FLAG_FEC_PARITY;
            fec_asm.IngestFragment(h, parity.data(), parity.size());
        }
        if (out.size() != 1) return 6;
        if (out[0].data != original) return 7;
        const auto stats = fec_asm.GetStatsStruct();
        if (stats.fec_recovered_fragments != 2 || stats.fec_recovered_frames != 1) return 8;
    }

    // Out-of-order P-frame grace: frame 5 completing first must NOT evict pending frame 4.
    {
        PacketAssembler ooo;
        std::vector<uint32_t> order;
        ooo.Initialize([&](AssembledFrame&& f) { order.push_back(f.frame_id); }, [] {});
        PacketHeader h4 = {};
        h4.frame_id = 4; h4.total_fragments = 2; h4.fragment_index = 0;
        ooo.IngestFragment(h4, &data, 1);
        PacketHeader h5 = {};
        h5.frame_id = 5; h5.total_fragments = 1; h5.fragment_index = 0;
        ooo.IngestFragment(h5, &data, 1);
        h4.fragment_index = 1;
        ooo.IngestFragment(h4, &data, 1);
        if (order.size() != 2 || order[0] != 5 || order[1] != 4) return 9;
    }

    std::puts("assembler callback, metadata consistency, FEC recovery, and OOO grace passed");
    return 0;
}
