#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>

namespace conduit_json {

enum class JsonStatus {
    Ok,
    InvalidJson,
    NotObject,
};

struct HelloFields {
    bool has_type = false;
    bool type_is_string = false;
    std::string type;
    bool has_instance_id = false;
    bool instance_id_is_string = false;
    std::string browser_instance_id;
    size_t instance_id_codepoints = 0;
};

inline bool is_valid_utf8(std::string_view input) {
    const size_t n = input.size();
    size_t i = 0;
    while (i < n) {
        const auto b0 = static_cast<uint8_t>(input[i]);
        if (b0 <= 0x7Fu) {
            ++i;
        } else if ((b0 & 0xE0u) == 0xC0u) {
            if (b0 < 0xC2u || i + 1 >= n) {
                return false;
            }
            const auto b1 = static_cast<uint8_t>(input[i + 1]);
            if ((b1 & 0xC0u) != 0x80u) {
                return false;
            }
            i += 2;
        } else if ((b0 & 0xF0u) == 0xE0u) {
            if (i + 2 >= n) {
                return false;
            }
            const auto b1 = static_cast<uint8_t>(input[i + 1]);
            const auto b2 = static_cast<uint8_t>(input[i + 2]);
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) {
                return false;
            }
            if (b0 == 0xE0u && b1 < 0xA0u) {
                return false;  // overlong
            }
            if (b0 == 0xEDu && b1 >= 0xA0u) {
                return false;  // UTF-16 surrogate
            }
            i += 3;
        } else if ((b0 & 0xF8u) == 0xF0u) {
            if (b0 > 0xF4u || i + 3 >= n) {
                return false;
            }
            const auto b1 = static_cast<uint8_t>(input[i + 1]);
            const auto b2 = static_cast<uint8_t>(input[i + 2]);
            const auto b3 = static_cast<uint8_t>(input[i + 3]);
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u || (b3 & 0xC0u) != 0x80u) {
                return false;
            }
            if (b0 == 0xF0u && b1 < 0x90u) {
                return false;  // overlong
            }
            if (b0 == 0xF4u && b1 > 0x8Fu) {
                return false;  // > U+10FFFF
            }
            i += 4;
        } else {
            return false;
        }
    }
    return true;
}

inline size_t count_utf8_codepoints(std::string_view utf8) {
    size_t count = 0;
    for (char ch : utf8) {
        if ((static_cast<uint8_t>(ch) & 0xC0u) != 0x80u) {
            ++count;
        }
    }
    return count;
}

namespace detail {

constexpr int kMaxJsonDepth = 64;

inline void append_utf8_codepoint(uint32_t cp, std::string& out) {
    if (cp <= 0x7Fu) {
        out.push_back(static_cast<char>(cp));
    } else if (cp <= 0x7FFu) {
        out.push_back(static_cast<char>(0xC0u | (cp >> 6)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else if (cp <= 0xFFFFu) {
        out.push_back(static_cast<char>(0xE0u | (cp >> 12)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    } else {
        out.push_back(static_cast<char>(0xF0u | (cp >> 18)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 12) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
    }
}

inline bool hex_digit(char ch, uint32_t& value) {
    if (ch >= '0' && ch <= '9') {
        value = static_cast<uint32_t>(ch - '0');
        return true;
    }
    if (ch >= 'a' && ch <= 'f') {
        value = static_cast<uint32_t>(ch - 'a' + 10);
        return true;
    }
    if (ch >= 'A' && ch <= 'F') {
        value = static_cast<uint32_t>(ch - 'A' + 10);
        return true;
    }
    return false;
}

class Parser {
public:
    explicit Parser(std::string_view input) : input_(input) {}

    JsonStatus parse_root(HelloFields* out_fields) {
        if (!is_valid_utf8(input_)) {
            return JsonStatus::InvalidJson;
        }
        skip_ws();
        if (pos_ >= input_.size()) {
            return JsonStatus::InvalidJson;
        }
        const bool root_is_object = (input_[pos_] == '{');
        if (!parse_value(0, root_is_object ? out_fields : nullptr)) {
            return JsonStatus::InvalidJson;
        }
        skip_ws();
        if (pos_ != input_.size()) {
            return JsonStatus::InvalidJson;
        }
        return root_is_object ? JsonStatus::Ok : JsonStatus::NotObject;
    }

private:
    std::string_view input_;
    size_t pos_ = 0;

    void skip_ws() {
        while (pos_ < input_.size()) {
            char ch = input_[pos_];
            if (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
                ++pos_;
            } else {
                break;
            }
        }
    }

    bool parse_hex4(uint32_t& out) {
        if (pos_ + 4 > input_.size()) {
            return false;
        }
        uint32_t result = 0;
        for (size_t i = 0; i < 4; ++i) {
            uint32_t digit = 0;
            if (!hex_digit(input_[pos_ + i], digit)) {
                return false;
            }
            result = (result << 4) | digit;
        }
        pos_ += 4;
        out = result;
        return true;
    }

    bool parse_string(std::string* decoded) {
        if (pos_ >= input_.size() || input_[pos_] != '"') {
            return false;
        }
        ++pos_;
        if (decoded) {
            decoded->clear();
        }
        while (pos_ < input_.size()) {
            const auto ch = static_cast<uint8_t>(input_[pos_]);
            if (ch == '"') {
                ++pos_;
                return true;
            }
            if (ch < 0x20u) {
                return false;  // unescaped control character
            }
            if (ch == '\\') {
                ++pos_;
                if (pos_ >= input_.size()) {
                    return false;
                }
                const char esc = input_[pos_++];
                char simple = '\0';
                switch (esc) {
                    case '"': simple = '"'; break;
                    case '\\': simple = '\\'; break;
                    case '/': simple = '/'; break;
                    case 'b': simple = '\b'; break;
                    case 'f': simple = '\f'; break;
                    case 'n': simple = '\n'; break;
                    case 'r': simple = '\r'; break;
                    case 't': simple = '\t'; break;
                    case 'u': {
                        uint32_t cp = 0;
                        if (!parse_hex4(cp)) {
                            return false;
                        }
                        if (cp >= 0xD800u && cp <= 0xDBFFu) {
                            if (pos_ + 2 > input_.size() || input_[pos_] != '\\' || input_[pos_ + 1] != 'u') {
                                return false;
                            }
                            pos_ += 2;
                            uint32_t low = 0;
                            if (!parse_hex4(low) || low < 0xDC00u || low > 0xDFFFu) {
                                return false;
                            }
                            cp = 0x10000u + (((cp - 0xD800u) << 10) | (low - 0xDC00u));
                        } else if (cp >= 0xDC00u && cp <= 0xDFFFu) {
                            return false;  // lone low surrogate
                        }
                        if (decoded) {
                            append_utf8_codepoint(cp, *decoded);
                        }
                        continue;
                    }
                    default:
                        return false;
                }
                if (decoded) {
                    decoded->push_back(simple);
                }
            } else {
                if (decoded) {
                    decoded->push_back(static_cast<char>(ch));
                }
                ++pos_;
            }
        }
        return false;
    }

    bool parse_number() {
        if (pos_ < input_.size() && input_[pos_] == '-') {
            ++pos_;
        }
        if (pos_ >= input_.size()) {
            return false;
        }
        if (input_[pos_] == '0') {
            ++pos_;
            if (pos_ < input_.size() && input_[pos_] >= '0' && input_[pos_] <= '9') {
                return false;  // leading zero not allowed
            }
        } else if (input_[pos_] >= '1' && input_[pos_] <= '9') {
            while (pos_ < input_.size() && input_[pos_] >= '0' && input_[pos_] <= '9') {
                ++pos_;
            }
        } else {
            return false;
        }
        if (pos_ < input_.size() && input_[pos_] == '.') {
            ++pos_;
            if (pos_ >= input_.size() || input_[pos_] < '0' || input_[pos_] > '9') {
                return false;
            }
            while (pos_ < input_.size() && input_[pos_] >= '0' && input_[pos_] <= '9') {
                ++pos_;
            }
        }
        if (pos_ < input_.size() && (input_[pos_] == 'e' || input_[pos_] == 'E')) {
            ++pos_;
            if (pos_ < input_.size() && (input_[pos_] == '+' || input_[pos_] == '-')) {
                ++pos_;
            }
            if (pos_ >= input_.size() || input_[pos_] < '0' || input_[pos_] > '9') {
                return false;
            }
            while (pos_ < input_.size() && input_[pos_] >= '0' && input_[pos_] <= '9') {
                ++pos_;
            }
        }
        return true;
    }

    bool parse_literal(std::string_view lit) {
        if (input_.substr(pos_, lit.size()) != lit) {
            return false;
        }
        pos_ += lit.size();
        return true;
    }

    bool parse_array(int depth) {
        if (depth >= kMaxJsonDepth) {
            return false;
        }
        ++pos_;  // '['
        skip_ws();
        if (pos_ < input_.size() && input_[pos_] == ']') {
            ++pos_;
            return true;
        }
        while (true) {
            if (!parse_value(depth + 1, nullptr)) {
                return false;
            }
            skip_ws();
            if (pos_ >= input_.size()) {
                return false;
            }
            if (input_[pos_] == ']') {
                ++pos_;
                return true;
            }
            if (input_[pos_] != ',') {
                return false;
            }
            ++pos_;
            skip_ws();
        }
    }

    bool parse_object(int depth, HelloFields* out_fields) {
        if (depth >= kMaxJsonDepth) {
            return false;
        }
        ++pos_;  // '{'
        skip_ws();
        if (pos_ < input_.size() && input_[pos_] == '}') {
            ++pos_;
            return true;
        }
        std::string key;
        std::string str_val;
        while (true) {
            const bool want_key = (depth == 0 && out_fields != nullptr);
            if (!parse_string(want_key ? &key : nullptr)) {
                return false;
            }
            skip_ws();
            if (pos_ >= input_.size() || input_[pos_] != ':') {
                return false;
            }
            ++pos_;
            skip_ws();
            if (want_key && key == "type") {
                if (pos_ < input_.size() && input_[pos_] == '"') {
                    if (!parse_string(&str_val)) {
                        return false;
                    }
                    out_fields->has_type = true;
                    out_fields->type_is_string = true;
                    out_fields->type = str_val;
                } else {
                    if (!parse_value(depth + 1, nullptr)) {
                        return false;
                    }
                    out_fields->has_type = true;
                    out_fields->type_is_string = false;
                    out_fields->type.clear();
                }
            } else if (want_key && key == "browser_instance_id") {
                if (pos_ < input_.size() && input_[pos_] == '"') {
                    if (!parse_string(&str_val)) {
                        return false;
                    }
                    out_fields->has_instance_id = true;
                    out_fields->instance_id_is_string = true;
                    out_fields->instance_id_codepoints = count_utf8_codepoints(str_val);
                    out_fields->browser_instance_id = str_val;
                } else {
                    if (!parse_value(depth + 1, nullptr)) {
                        return false;
                    }
                    out_fields->has_instance_id = true;
                    out_fields->instance_id_is_string = false;
                    out_fields->browser_instance_id.clear();
                    out_fields->instance_id_codepoints = 0;
                }
            } else {
                if (!parse_value(depth + 1, nullptr)) {
                    return false;
                }
            }
            skip_ws();
            if (pos_ >= input_.size()) {
                return false;
            }
            if (input_[pos_] == '}') {
                ++pos_;
                return true;
            }
            if (input_[pos_] != ',') {
                return false;
            }
            ++pos_;
            skip_ws();
        }
    }

    bool parse_value(int depth, HelloFields* out_fields) {
        skip_ws();
        if (pos_ >= input_.size()) {
            return false;
        }
        const char ch = input_[pos_];
        switch (ch) {
            case '{': return parse_object(depth, out_fields);
            case '[': return parse_array(depth);
            case '"': return parse_string(nullptr);
            case 't': return parse_literal("true");
            case 'f': return parse_literal("false");
            case 'n': return parse_literal("null");
            default:
                if (ch == '-' || (ch >= '0' && ch <= '9')) {
                    return parse_number();
                }
                return false;
        }
    }
};

inline void append_u16_escape(uint16_t code_unit, std::string& out) {
    static constexpr char kHex[] = "0123456789abcdef";
    out.push_back('\\');
    out.push_back('u');
    out.push_back(kHex[(code_unit >> 12) & 0xFu]);
    out.push_back(kHex[(code_unit >> 8) & 0xFu]);
    out.push_back(kHex[(code_unit >> 4) & 0xFu]);
    out.push_back(kHex[code_unit & 0xFu]);
}

}  // namespace detail

inline JsonStatus parse_json_object(std::string_view input, HelloFields* out_fields = nullptr) {
    if (out_fields) {
        *out_fields = HelloFields{};
    }
    detail::Parser parser(input);
    return parser.parse_root(out_fields);
}

inline std::string json_escape_ascii(std::string_view utf8) {
    std::string out;
    out.reserve(utf8.size() + 2);
    out.push_back('"');
    const size_t n = utf8.size();
    size_t i = 0;
    while (i < n) {
        const auto b0 = static_cast<uint8_t>(utf8[i]);
        if (b0 < 0x80u) {
            ++i;
            switch (b0) {
                case '"': out.append("\\\""); break;
                case '\\': out.append("\\\\"); break;
                case '\b': out.append("\\b"); break;
                case '\f': out.append("\\f"); break;
                case '\n': out.append("\\n"); break;
                case '\r': out.append("\\r"); break;
                case '\t': out.append("\\t"); break;
                default:
                    if (b0 < 0x20u) {
                        detail::append_u16_escape(b0, out);
                    } else {
                        out.push_back(static_cast<char>(b0));
                    }
                    break;
            }
        } else if ((b0 & 0xE0u) == 0xC0u && i + 1 < n) {
            const uint32_t cp =
                ((static_cast<uint32_t>(b0) & 0x1Fu) << 6) |
                (static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 1])) & 0x3Fu);
            detail::append_u16_escape(static_cast<uint16_t>(cp), out);
            i += 2;
        } else if ((b0 & 0xF0u) == 0xE0u && i + 2 < n) {
            const uint32_t cp =
                ((static_cast<uint32_t>(b0) & 0x0Fu) << 12) |
                ((static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 1])) & 0x3Fu) << 6) |
                (static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 2])) & 0x3Fu);
            detail::append_u16_escape(static_cast<uint16_t>(cp), out);
            i += 3;
        } else if ((b0 & 0xF8u) == 0xF0u && i + 3 < n) {
            uint32_t cp =
                ((static_cast<uint32_t>(b0) & 0x07u) << 18) |
                ((static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 1])) & 0x3Fu) << 12) |
                ((static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 2])) & 0x3Fu) << 6) |
                (static_cast<uint32_t>(static_cast<uint8_t>(utf8[i + 3])) & 0x3Fu);
            cp -= 0x10000u;
            const auto high = static_cast<uint16_t>(0xD800u + (cp >> 10));
            const auto low = static_cast<uint16_t>(0xDC00u + (cp & 0x3FFu));
            detail::append_u16_escape(high, out);
            detail::append_u16_escape(low, out);
            i += 4;
        } else {
            detail::append_u16_escape(0xFFFDu, out);
            ++i;
        }
    }
    out.push_back('"');
    return out;
}

}  // namespace conduit_json
