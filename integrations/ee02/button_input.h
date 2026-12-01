#pragma once
#include "button_queue.h"
#include "driver/gpio.h"
#include "driver/rtc_io.h"
#include "esp_sleep.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

// Independent of the ESPHome loop: HTTP, PNG decoding, and pixel drawing may
// block that loop. This task only reads GPIOs and folds input into fixed storage.
class FrameButtonInput {
 public:
  bool start(bool button_wake, uint64_t wake_gpio_mask) {
    // Restore digital GPIO ownership after EXT1 RTC wake-up.
    for (auto pin : PINS) { rtc_gpio_hold_dis(pin); rtc_gpio_deinit(pin); }
    gpio_config_t config{};
    config.pin_bit_mask = GPIO_MASK;
    config.mode = GPIO_MODE_INPUT;
    config.pull_up_en = GPIO_PULLUP_ENABLE;
    gpio_config(&config);
    uint8_t wake_keys = 0;
    for (unsigned i = 0; i < 3; ++i)
      if (wake_gpio_mask & (1ULL << PINS[i])) wake_keys |= 1U << i;
    model_.begin(read_pressed(), wake_keys, button_wake, now_ms());
    return xTaskCreate(&FrameButtonInput::task, "frame_buttons", 2048, this, 2, &task_) == pdPASS;
  }
  Navigation take() { portENTER_CRITICAL(&mux_); auto v = model_.take(); portEXIT_CRITICAL(&mux_); return v; }
  bool pending() { portENTER_CRITICAL(&mux_); bool v = !model_.empty(); portEXIT_CRITICAL(&mux_); return v; }
  bool ready() { portENTER_CRITICAL(&mux_); bool v = model_.ready(); portEXIT_CRITICAL(&mux_); return v; }
  bool maintenance() { portENTER_CRITICAL(&mux_); bool v = model_.maintenance(); portEXIT_CRITICAL(&mux_); return v; }
  uint32_t last_press_ms() { portENTER_CRITICAL(&mux_); auto v = model_.last_press_ms(); portEXIT_CRITICAL(&mux_); return v; }
  uint32_t accepted_count() { portENTER_CRITICAL(&mux_); auto v = model_.accepted_count(); portEXIT_CRITICAL(&mux_); return v; }
  uint8_t held_mask() { portENTER_CRITICAL(&mux_); auto v = model_.held_mask(now_ms()); portEXIT_CRITICAL(&mux_); return v; }
  void clear() { portENTER_CRITICAL(&mux_); model_.clear(); portEXIT_CRITICAL(&mux_); }
  static uint8_t read_pressed() {
    uint8_t value = 0;
    for (unsigned i = 0; i < 3; ++i) if (!gpio_get_level(PINS[i])) value |= 1U << i;
    return value;
  }
  static uint64_t configure_wakeup(uint8_t held_keys) {
    // A stuck/held key must not cause immediate wake -> boot -> sleep loops.
    // It is re-enabled at the following timer wake; other keys still work now.
    // Exclude only keys held for >=2s, never a fresh press racing sleep entry.
    // A new low after this snapshot remains enabled and wakes via EXT1.
    uint64_t released_mask = 0;
    for (unsigned i = 0; i < 3; ++i)
      if (!(held_keys & (1U << i))) released_mask |= 1ULL << PINS[i];
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_EXT1);
    if (released_mask) esp_sleep_enable_ext1_wakeup(released_mask, ESP_EXT1_WAKEUP_ANY_LOW);
    return released_mask;
  }
 private:
  static constexpr gpio_num_t PINS[3] = {GPIO_NUM_2, GPIO_NUM_3, GPIO_NUM_5};
  static constexpr uint64_t GPIO_MASK = (1ULL << 2) | (1ULL << 3) | (1ULL << 5);
  static uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }
  static void task(void *argument) {
    auto *self = static_cast<FrameButtonInput *>(argument);
    for (;;) {
      auto pressed = read_pressed();
      auto now = now_ms();
      portENTER_CRITICAL(&self->mux_);
      self->model_.sample(pressed, now);
      portEXIT_CRITICAL(&self->mux_);
      vTaskDelay(pdMS_TO_TICKS(15) ? pdMS_TO_TICKS(15) : 1);
    }
  }
  portMUX_TYPE mux_ = portMUX_INITIALIZER_UNLOCKED;
  ButtonInputModel model_;
  TaskHandle_t task_{nullptr};
};
inline FrameButtonInput frame_buttons;
