#pragma once
#include "driver/gpio.h"
#include "esp_sleep.h"
#include "esp_random.h"

// EE02 GPIO43 drives the panel load switch and has no external pull-down.
inline void release_panel_power_hold() {
  gpio_hold_dis(GPIO_NUM_43);
  gpio_hold_dis(GPIO_NUM_6);
  gpio_deep_sleep_hold_dis();
  gpio_pullup_dis(GPIO_NUM_43);
  gpio_pulldown_dis(GPIO_NUM_43);
  gpio_set_direction(GPIO_NUM_43, GPIO_MODE_OUTPUT);
  gpio_set_level(GPIO_NUM_43, 0);
  // EE02 battery divider is only needed for explicit voltage sampling.
  gpio_pullup_dis(GPIO_NUM_6);
  gpio_pulldown_dis(GPIO_NUM_6);
  gpio_set_direction(GPIO_NUM_6, GPIO_MODE_OUTPUT);
  gpio_set_level(GPIO_NUM_6, 0);
}

inline void set_battery_sense_enable(bool enabled) {
  gpio_pullup_dis(GPIO_NUM_6);
  gpio_pulldown_dis(GPIO_NUM_6);
  gpio_set_direction(GPIO_NUM_6, GPIO_MODE_OUTPUT);
  gpio_set_level(GPIO_NUM_6, enabled ? 1 : 0);
}

inline void hold_panel_power_off() {
  // Drive panel control lines low without pull-ups before cutting VCC.
  for (gpio_num_t pin : {GPIO_NUM_44, GPIO_NUM_41, GPIO_NUM_38}) {
    gpio_pullup_dis(pin);
    gpio_pulldown_dis(pin);
    gpio_set_direction(pin, GPIO_MODE_OUTPUT);
    gpio_set_level(pin, 0);
  }
  gpio_pullup_dis(GPIO_NUM_43);
  gpio_pulldown_dis(GPIO_NUM_43);
  gpio_set_direction(GPIO_NUM_43, GPIO_MODE_OUTPUT);
  gpio_set_level(GPIO_NUM_43, 0);
  gpio_hold_en(GPIO_NUM_43);
  gpio_pullup_dis(GPIO_NUM_6);
  gpio_pulldown_dis(GPIO_NUM_6);
  gpio_set_direction(GPIO_NUM_6, GPIO_MODE_OUTPUT);
  gpio_set_level(GPIO_NUM_6, 0);
  gpio_hold_en(GPIO_NUM_6);
  gpio_deep_sleep_hold_en();
}
