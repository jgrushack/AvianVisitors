#pragma once
#include "button_queue.h"
#include <cmath>
#include <cstdint>
#include <string>

struct FrameSession {
  Navigation active{};
  std::string event_id, cycle_id, requested_version, outcome{"boot"};
  uint32_t sleep_seconds{1200}, schedule_received_ms{0};
  uint32_t wifi_ms{0}, command_start_ms{0}, command_ms{0};
  uint32_t download_start_ms{0}, download_decode_ms{0}, operation_id{0};
  float battery_voltage{NAN};
  unsigned attempts{0}, event_sequence{0};
  bool transaction_active{false}, response_valid{false}, busy{false};
  bool started{false}, controls_ready{false}, button_wake{false};
  bool downloading{false}, deadline_reached{false}, input_ok{false};
  bool battery_sampled{false};
  static constexpr uint32_t NORMAL_AWAKE_BUDGET_MS = 180000;
  static constexpr uint32_t DOWNLOAD_BUDGET_MS = 90000;
  bool expired(uint32_t now, bool maintenance) const {
    return !maintenance && (deadline_reached || now >= NORMAL_AWAKE_BUDGET_MS);
  }
  uint32_t remaining_sleep(uint32_t now) const {
    // Without a response, the fallback is a full 20-minute sleep from now.
    if (!schedule_received_ms) return 1200;
    uint32_t elapsed = (now - schedule_received_ms) / 1000;
    return sleep_seconds > elapsed ? sleep_seconds - elapsed : 1;
  }
};
inline FrameSession frame_session;
