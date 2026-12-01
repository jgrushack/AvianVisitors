#pragma once
#include <array>
#include <cstdint>

struct Navigation {
  bool home{false};
  int delta{0};
  bool empty() const { return !home && delta == 0; }
};

enum class FrameButton : uint8_t { HOME = 0, PREVIOUS = 1, NEXT = 2 };

// The pending destination is independent of the active HTTP transaction. Home
// discards earlier pending travel; opposite taps cancel without an extra refresh.
class ButtonQueue {
 public:
  static constexpr int MAX_DELTA = 4096;
  void push(FrameButton button) {
    if (button == FrameButton::HOME) pending_ = {true, 0};
    else if (button == FrameButton::NEXT && pending_.delta < MAX_DELTA) ++pending_.delta;
    else if (button == FrameButton::PREVIOUS && pending_.delta > -MAX_DELTA) --pending_.delta;
  }
  bool empty() const { return pending_.empty(); }
  Navigation take() { auto result = pending_; pending_ = {}; return result; }
  void clear() { pending_ = {}; }
 private:
  Navigation pending_{};
};

// Hardware-independent sampler. One event per debounced press; release must also
// debounce before re-arming. Unsigned subtraction handles the millis() rollover.
class ButtonInputModel {
 public:
  static constexpr uint32_t DEBOUNCE_MS = 40;
  static constexpr uint32_t MAINTENANCE_HOLD_MS = 3000;
  void begin(uint8_t pressed, uint8_t wake_pins, bool button_wake, uint32_t now) {
    pending_.clear();
    accepted_count_ = 0;
    maintenance_ = false;
    started_ms_ = now;
    maintenance_candidate_ = !button_wake && (pressed & 1);
    ready_ = !maintenance_candidate_;
    for (unsigned i = 0; i < keys_.size(); ++i) {
      bool down = pressed & (1U << i);
      keys_[i] = {down, down, !down, now};
    }
    // EXT1 preserves a wake press already released by CPU startup. A second
    // key pressed during startup is also accepted once, even if still held.
    // A held Home on reset is reserved for the maintenance gesture.
    uint8_t initial_events = button_wake ? uint8_t(wake_pins | pressed) : uint8_t(pressed & ~1U);
    for (unsigned i = 0; i < keys_.size(); ++i)
      if (initial_events & (1U << i)) accept(static_cast<FrameButton>(i), now);
  }
  void sample(uint8_t pressed, uint32_t now) {
    if (maintenance_candidate_) {
      if (!(pressed & 1)) { maintenance_candidate_ = false; ready_ = true; }
      else if (uint32_t(now - started_ms_) >= MAINTENANCE_HOLD_MS) {
        maintenance_ = true; maintenance_candidate_ = false; ready_ = true;
      }
    }
    for (unsigned i = 0; i < keys_.size(); ++i) {
      auto &key = keys_[i];
      bool down = pressed & (1U << i);
      if (down != key.raw) { key.raw = down; key.changed_ms = now; }
      if (key.stable != key.raw && uint32_t(now - key.changed_ms) >= DEBOUNCE_MS) {
        key.stable = key.raw;
        if (!key.stable) key.armed = true;
        else if (key.armed) { key.armed = false; accept(static_cast<FrameButton>(i), now); }
      }
    }
  }
  Navigation take() { return pending_.take(); }
  bool empty() const { return pending_.empty(); }
  bool ready() const { return ready_; }
  bool maintenance() const { return maintenance_; }
  uint32_t accepted_count() const { return accepted_count_; }
  uint32_t last_press_ms() const { return last_press_ms_; }
  uint8_t held_mask(uint32_t now, uint32_t minimum_ms = 2000) const {
    uint8_t mask = 0;
    for (unsigned i = 0; i < keys_.size(); ++i)
      if (keys_[i].stable && keys_[i].raw && uint32_t(now - keys_[i].changed_ms) >= minimum_ms)
        mask |= 1U << i;
    return mask;
  }
  void clear() { pending_.clear(); }
 private:
  struct Key { bool raw{false}, stable{false}, armed{true}; uint32_t changed_ms{0}; };
  void accept(FrameButton button, uint32_t now) { pending_.push(button); ++accepted_count_; last_press_ms_ = now; }
  std::array<Key, 3> keys_{};
  ButtonQueue pending_;
  uint32_t started_ms_{0};
  uint32_t accepted_count_{0};
  uint32_t last_press_ms_{0};
  bool ready_{false}, maintenance_candidate_{false}, maintenance_{false};
};
