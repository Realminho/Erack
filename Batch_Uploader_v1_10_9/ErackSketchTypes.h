#pragma once
#include <Arduino.h>
#include <stdint.h>

struct UiButton {
  int x;
  int y;
  int w;
  int h;
  const char *label;
};

struct RackBox { int x, y, w, h; };

enum RackTouchController : uint8_t {
  RACK_TOUCH_NONE = 0,
  RACK_TOUCH_FT6X36,
  RACK_TOUCH_GT911,
  RACK_TOUCH_CST816,
  RACK_TOUCH_CST226
};

struct RackTouchPoint {
  bool touched;
  uint16_t raw_x;
  uint16_t raw_y;
  int x;   // logical landscape GUI coordinate: 0..959
  int y;   // logical landscape GUI coordinate: 0..319
};

struct InitOp {
  uint8_t  cmd;
  uint8_t  len;        // data 바이트 수
  uint16_t delay_ms;   // 이 op 전송 후 대기
  uint8_t  data[16];
};

struct RackLabelState {
  String shelf_id;
  String lot_id;
  int quantity;
  String unit;
  bool has_background_override;
  uint16_t background_override;
};

enum RackScreen : uint8_t {
  RACK_SCREEN_MAIN = 0,
  RACK_SCREEN_SETTINGS = 1,
  RACK_SCREEN_TEXT_SIZES = 2,
  RACK_SCREEN_WCS_SETTINGS = 3,
  RACK_SCREEN_WCS_KEYPAD = 4,
  RACK_SCREEN_WIFI_LIST = 5,
  RACK_SCREEN_WIFI_PASSWORD = 6,
  RACK_SCREEN_TOUCH_TEST = 7,
  RACK_SCREEN_TOUCH_CAL = 8
};

enum RackUiMode : uint8_t {
  RACK_UI_QTY = 0,
  RACK_UI_SENSOR = 1,
  RACK_UI_WCS = 2
};
