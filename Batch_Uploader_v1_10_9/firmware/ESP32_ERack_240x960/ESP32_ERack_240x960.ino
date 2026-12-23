// E-Rack ESP32-S3 / HD371001C40 240x960 integration.
// MQTT-SPEC.md (2026-11): per-cell WCS MQTT 3.1.1, QoS1, OTA.
// OTA v13 FW 1.10.0: optional identity + Broker migration extension; standard WCS {version,url} unchanged.
// FW_VERSION identifies the flashed image; config-only commands ignore version ordering.
// LCD init/GPIO/RGB scan settings copied from display_text.ino supplied by PCB maker.
// CRITICAL: vendor LCD has an ACTIVE 400x960 transport, visible 240x942
//            at x=120, y=18. Do not replace with 240x960 RGB timing.
// Other E-Rack UI, sensors, encoder, touch, MQTT are retained from v52 AUTO FIT.
// Orientation v1.10.2: persistent Settings > ROTATE 180; touch follows screen orientation.
// Touch v1.12.3: supplied display_touch_test protocol, CST 0x5A/0x1A, no reset pulse.
// Historical touch v1.10.6: P5 wiring locked to IO16/15/7/6, safe reset + I2C detection;
//                  batch-reads GT911 config, sanity-checks touch packets and
//                  logs raw capacitive touches before navigating to SETTINGS.
// Touch v1.10.5: safe passive CTP probe, slow-I2C recovery, diagnostic Settings;
// Touch v1.10.4: vendor display_text.ino has NO touch implementation;
//                  this firmware probes controller on the P5 I2C touch pins.
//                  A valid touch anywhere on MAIN opens Settings, all modes.
//                  Touch controller identification and board wiring need hardware verification.
//                  Never write a guessed GT911 configuration on automatic startup.
//                  Added active I2C/raw touch diagnostics for fault isolation.
// Initial hardware integration version: actual integrated sketch has not been flashed/tested.
#define ERACK_LCD_PROFILE 240
#include <Arduino.h>
#include "ErackSketchTypes.h"
#include <WiFi.h>
#include <PubSubClient.h>
#define FW_VERSION "1.13.3"
#include "ErackMqtt311.h"
#include "ErackOTA.h"
#include <Preferences.h>
#include "esp_mac.h"  // ESP32-S3 eFuse factory MAC for commissioning
#include <Wire.h>
#include "ErackTouchPackets.h"
#include "ErackTouchCalibration.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_heap_caps.h"
#include "esp_cpu.h"
#include "esp_err.h"

// All type headers must precede Arduino's auto-generated .ino prototypes.
// Declare this custom-return-type function explicitly before the first body.
static ErackTouchSample rackTouchReadRaw(uint16_t &rawX, uint16_t &rawY);

// Prevent Arduino's default immediate validation of the new OTA image.
extern "C" bool verifyRollbackLater(void) { return true; }

// RackShelfLabel ESP32-S3 v27 - keep Settings PREVIEW shelf header size stable through A999
// Based on v26. Only the Settings PREVIEW header fitting width is changed so
// A100..A999 do not suddenly drop to a smaller font than A01..A99.
// ==========================================================
// D450C2505V0
// ESP32-S3-WROOM-1
// D450C2505V0: visible 320 x 960, RGB transport 400 x 960 (80-pixel left overscan)
// PSRAM 없이 no_fb + bounce buffer 방식으로 "글씨 출력"
//
// 원리:
//   no_fb 모드에서는 esp_lcd_panel_draw_bitmap() 을 쓸 수 없다.
//   대신 1비트/픽셀 흑백 캔버스(48KB)를 내부 SRAM에 두고,
//   RGB DMA 가 bounce buffer 를 요구할 때마다
//   그 구간을 RGB565 두 가지 색(전경/배경)으로 실시간 확장한다.
//
//   RGB transport 400 x 960 x 2byte = 768KB -> 내부 SRAM 불가
//   1bpp transport canvas 400 x 960 / 8 = 48KB -> 내부 SRAM 가능
// ==========================================================

// LCD 초기화 제어 핀
#define LCD_RST    4
#define LCD_SDA    1
#define LCD_SCK    2
#define LCD_CS     42

// RGB 제어 핀
#define LCD_PCLK   41
#define LCD_DE     40
#define LCD_VSYNC  39
#define LCD_HSYNC  38

// Screen geometry is independent from the GPIO pin assignments above.
// 320 = known working D450C2505V0 transport (400 px with 80 px overscan).
// 240 = experimental 240x960 ST7701-type profile. VERIFY actual panel
// initialization sequence, RGB timings, overscan and photo pinout before use.
#ifndef ERACK_LCD_PROFILE
#define ERACK_LCD_PROFILE 320
#endif
// This new-board build is only for the vendor-tested HD371001C40 240x960.
// Although physical glass is 240-wide, the vendor's working RGB scan is 400 pixels.
#if ERACK_LCD_PROFILE != 240
#error "Use this sketch only for the verified HD371001C40 240x960 PCB"
#endif
#define LCD_WIDTH 400
#define LCD_HEIGHT 960
#define LCD_VISIBLE_WIDTH 240
#define LCD_VISIBLE_X0 120
#define LCD_VISIBLE_Y0 18
#define LCD_VISIBLE_HEIGHT 942

// 20라인 분량의 내부 RAM bounce buffer
#define BOUNCE_LINES          20
#define BOUNCE_BUFFER_PIXELS  (LCD_WIDTH * BOUNCE_LINES)

// 1bpp 캔버스 (가로 픽셀 수는 반드시 8의 배수)
#define CANVAS_STRIDE  (LCD_WIDTH / 8)                 // 50 byte / row
#define CANVAS_BYTES   (CANVAS_STRIDE * LCD_HEIGHT)    // 48000 byte
#define CANVAS_PIXELS  (LCD_WIDTH * LCD_HEIGHT)

static esp_lcd_panel_handle_t panel_handle = nullptr;

// 1bpp 흑백 캔버스. 둘 다 ISR이 접근할 수 있도록 내부 SRAM에 둔다.
// canvas       : 다음 화면을 그리는 back buffer
// canvas_front : RGB DMA가 현재 스캔하는 front buffer
// 프레임 경계에서만 두 포인터를 교환해 전체 화면 redraw 중 깜빡임/찢어짐을 줄인다.
static uint8_t *canvas = nullptr;
static uint8_t *canvas_front = nullptr;
static volatile bool canvas_swap_pending = false;
static bool canvas_single_buffer = false;

// 그리기 중 사용하는 색과, 실제 스캔 중인 프레임의 색을 분리한다.
static volatile uint16_t fg_color = 0xFFFF;   // next frame foreground
static volatile uint16_t bg_color = 0x0000;   // next frame background
static volatile uint16_t scan_fg_color = 0xFFFF;
static volatile uint16_t scan_bg_color = 0x0000;
static volatile uint16_t pending_fg_color = 0xFFFF;
static volatile uint16_t pending_bg_color = 0x0000;

// RGB DMA 콜백 호출 횟수
static volatile uint32_t bounce_count = 0;

// 화면 회전 (0,2 = 세로 / 1,3 = 가로)
// D450C2505V0 기본은 세로 320x960
static uint8_t gfx_rotation = 1; // v24: 180-degree corrected landscape by default

// D450C2505V0는 표시 해상도는 320x960이지만, 4.58" ST7701S bar 계열은
// RGB 타이밍에서 왼쪽 80픽셀 overscan을 포함해 400 active clocks/line을 쓰는 구성이 있다.
// 따라서 DMA/타이밍은 400x960을 유지하고, 실제 그림은 x=80..399의 320픽셀에 그린다.
static int view_px0 = LCD_VISIBLE_X0;
static int view_w   = LCD_VISIBLE_WIDTH;
static int view_h   = LCD_VISIBLE_HEIGHT;
static int view_py0 = LCD_VISIBLE_Y0;

// ---------------- ISR 진단용 ----------------
// 드라이버가 실제로 넘겨주는 pos_px / len_bytes 를 기록한다.
// 문서상 pos_px 는 "프레임 내 픽셀 오프셋"이지만 실제로 그런지 측정으로 확인.
#define TRACE_N 16
static volatile int      trace_pos[TRACE_N];
static volatile int      trace_len[TRACE_N];
static volatile int      trace_idx = TRACE_N;      // TRACE_N = 기록 중지
static volatile uint32_t isr_max_pos     = 0;
static volatile uint32_t isr_cycles_max  = 0;
static volatile uint32_t isr_cycles_last = 0;

// 프레임 내 위치 계산 방식
//   0 = pos_px 를 문서대로 픽셀 오프셋으로 신뢰
//   1 = pos_px 를 믿지 않고 직접 센다 (진단용)
//   2 = pos_px 를 바이트 오프셋으로 보고 2로 나눔
//
// 기본값은 1: 실제 bounce callback 순서대로 직접 프레임 위치를 센다. /posmode 0으로 공식 pos_px 동작도 비교 가능.
static volatile int pos_mode = 1;

static volatile int frame_pos   = 0;    // 우리가 직접 세는 프레임 내 픽셀 위치
static volatile int last_pos_px = -1;

// 패널 초기화 테이블 항목 (정의가 함수들보다 위에 있어야 Arduino 빌더의
// 자동 프로토타입 삽입 지점보다 앞서므로 여기 둔다)
// GUI button type must appear before Arduino auto-generates function prototypes.

// UiButton moved to ErackSketchTypes.h


// Shared type for resolution-independent UI rectangles. Kept above Arduino
// auto-generated function prototypes.

// RackBox moved to ErackSketchTypes.h


// Capacitive touch controller types. These are intentionally declared near
// the top because Arduino auto-generates function prototypes before later code.

// RackTouchController moved to ErackSketchTypes.h


// RackTouchPoint moved to ErackSketchTypes.h


// InitOp moved to ErackSketchTypes.h


// g++ 시뮬레이터에는 Arduino 빌더의 자동 프로토타입이 없으므로 직접 선언
// (handleCommand 가 뒤에 정의된 이들을 호출한다)
bool initializeRGBPanel();
void deinitRGBPanel();
bool applyPanelSetup(uint8_t variant);
static void rackMqttConnectTask(void *parameter);
static void rackStartMqttConnectAsync();
static void rackFinishMqttConnectAsync();


// ==========================================================
// 5x7 ASCII 폰트 (0x20 ~ 0x7E, 95자)
// 1바이트 = 세로 1열, bit0 = 맨 위 행
// ==========================================================
static const uint8_t FONT5X7[95][5] = {
  {0x00,0x00,0x00,0x00,0x00}, // ' '
  {0x00,0x00,0x5F,0x00,0x00}, // '!'
  {0x00,0x07,0x00,0x07,0x00}, // '"'
  {0x14,0x7F,0x14,0x7F,0x14}, // '#'
  {0x24,0x2A,0x7F,0x2A,0x12}, // '$'
  {0x23,0x13,0x08,0x64,0x62}, // '%'
  {0x36,0x49,0x55,0x22,0x50}, // '&'
  {0x00,0x05,0x03,0x00,0x00}, // '''
  {0x00,0x1C,0x22,0x41,0x00}, // '('
  {0x00,0x41,0x22,0x1C,0x00}, // ')'
  {0x14,0x08,0x3E,0x08,0x14}, // '*'
  {0x08,0x08,0x3E,0x08,0x08}, // '+'
  {0x00,0x50,0x30,0x00,0x00}, // ','
  {0x08,0x08,0x08,0x08,0x08}, // '-'
  {0x00,0x60,0x60,0x00,0x00}, // '.'
  {0x20,0x10,0x08,0x04,0x02}, // '/'
  {0x3E,0x51,0x49,0x45,0x3E}, // '0'
  {0x00,0x42,0x7F,0x40,0x00}, // '1'
  {0x42,0x61,0x51,0x49,0x46}, // '2'
  {0x21,0x41,0x45,0x4B,0x31}, // '3'
  {0x18,0x14,0x12,0x7F,0x10}, // '4'
  {0x27,0x45,0x45,0x45,0x39}, // '5'
  {0x3C,0x4A,0x49,0x49,0x30}, // '6'
  {0x01,0x71,0x09,0x05,0x03}, // '7'
  {0x36,0x49,0x49,0x49,0x36}, // '8'
  {0x06,0x49,0x49,0x29,0x1E}, // '9'
  {0x00,0x36,0x36,0x00,0x00}, // ':'
  {0x00,0x56,0x36,0x00,0x00}, // ';'
  {0x00,0x08,0x14,0x22,0x41}, // '<'
  {0x14,0x14,0x14,0x14,0x14}, // '='
  {0x41,0x22,0x14,0x08,0x00}, // '>'
  {0x02,0x01,0x51,0x09,0x06}, // '?'
  {0x32,0x49,0x79,0x41,0x3E}, // '@'
  {0x7E,0x11,0x11,0x11,0x7E}, // 'A'
  {0x7F,0x49,0x49,0x49,0x36}, // 'B'
  {0x3E,0x41,0x41,0x41,0x22}, // 'C'
  {0x7F,0x41,0x41,0x22,0x1C}, // 'D'
  {0x7F,0x49,0x49,0x49,0x41}, // 'E'
  {0x7F,0x09,0x09,0x01,0x01}, // 'F'
  {0x3E,0x41,0x41,0x51,0x32}, // 'G'
  {0x7F,0x08,0x08,0x08,0x7F}, // 'H'
  {0x00,0x41,0x7F,0x41,0x00}, // 'I'
  {0x20,0x40,0x41,0x3F,0x01}, // 'J'
  {0x7F,0x08,0x14,0x22,0x41}, // 'K'
  {0x7F,0x40,0x40,0x40,0x40}, // 'L'
  {0x7F,0x02,0x04,0x02,0x7F}, // 'M'
  {0x7F,0x04,0x08,0x10,0x7F}, // 'N'
  {0x3E,0x41,0x41,0x41,0x3E}, // 'O'
  {0x7F,0x09,0x09,0x09,0x06}, // 'P'
  {0x3E,0x41,0x51,0x21,0x5E}, // 'Q'
  {0x7F,0x09,0x19,0x29,0x46}, // 'R'
  {0x46,0x49,0x49,0x49,0x31}, // 'S'
  {0x01,0x01,0x7F,0x01,0x01}, // 'T'
  {0x3F,0x40,0x40,0x40,0x3F}, // 'U'
  {0x1F,0x20,0x40,0x20,0x1F}, // 'V'
  {0x7F,0x20,0x18,0x20,0x7F}, // 'W'
  {0x63,0x14,0x08,0x14,0x63}, // 'X'
  {0x03,0x04,0x78,0x04,0x03}, // 'Y'
  {0x61,0x51,0x49,0x45,0x43}, // 'Z'
  {0x00,0x00,0x7F,0x41,0x41}, // '['
  {0x02,0x04,0x08,0x10,0x20}, // '\'
  {0x41,0x41,0x7F,0x00,0x00}, // ']'
  {0x04,0x02,0x01,0x02,0x04}, // '^'
  {0x40,0x40,0x40,0x40,0x40}, // '_'
  {0x00,0x01,0x02,0x04,0x00}, // '`'
  {0x20,0x54,0x54,0x54,0x78}, // 'a'
  {0x7F,0x48,0x44,0x44,0x38}, // 'b'
  {0x38,0x44,0x44,0x44,0x20}, // 'c'
  {0x38,0x44,0x44,0x48,0x7F}, // 'd'
  {0x38,0x54,0x54,0x54,0x18}, // 'e'
  {0x08,0x7E,0x09,0x01,0x02}, // 'f'
  {0x08,0x14,0x54,0x54,0x3C}, // 'g'
  {0x7F,0x08,0x04,0x04,0x78}, // 'h'
  {0x00,0x44,0x7D,0x40,0x00}, // 'i'
  {0x20,0x40,0x44,0x3D,0x00}, // 'j'
  {0x00,0x7F,0x10,0x28,0x44}, // 'k'
  {0x00,0x41,0x7F,0x40,0x00}, // 'l'
  {0x7C,0x04,0x18,0x04,0x78}, // 'm'
  {0x7C,0x08,0x04,0x04,0x78}, // 'n'
  {0x38,0x44,0x44,0x44,0x38}, // 'o'
  {0x7C,0x14,0x14,0x14,0x08}, // 'p'
  {0x08,0x14,0x14,0x18,0x7C}, // 'q'
  {0x7C,0x08,0x04,0x04,0x08}, // 'r'
  {0x48,0x54,0x54,0x54,0x20}, // 's'
  {0x04,0x3F,0x44,0x40,0x20}, // 't'
  {0x3C,0x40,0x40,0x20,0x7C}, // 'u'
  {0x1C,0x20,0x40,0x20,0x1C}, // 'v'
  {0x3C,0x40,0x30,0x40,0x3C}, // 'w'
  {0x44,0x28,0x10,0x28,0x44}, // 'x'
  {0x0C,0x50,0x50,0x50,0x3C}, // 'y'
  {0x44,0x64,0x54,0x4C,0x44}, // 'z'
  {0x00,0x08,0x36,0x41,0x00}, // '{'
  {0x00,0x00,0x7F,0x00,0x00}, // '|'
  {0x00,0x41,0x36,0x08,0x00}, // '}'
  {0x04,0x02,0x04,0x08,0x04}, // '~'
};

// 글리프 1칸 = 6 x 8 (5x7 + 오른쪽/아래 1픽셀 여백)
#define GLYPH_W  6
#define GLYPH_H  8


// ==========================================================
// 9비트 SPI 전송
//
// 첫 번째 비트:
// 0 = Command
// 1 = Data
//
// 이후 8비트 데이터 전송
// ==========================================================
void lcdWrite9Bit(bool isData, uint8_t value)
{
  digitalWrite(LCD_CS, LOW);

  // 첫 번째 D/C 비트
  digitalWrite(LCD_SCK, LOW);
  digitalWrite(LCD_SDA, isData ? HIGH : LOW);
  delayMicroseconds(2);

  digitalWrite(LCD_SCK, HIGH);
  delayMicroseconds(2);

  // 데이터 8비트, MSB first
  for (int bit = 7; bit >= 0; bit--) {
    digitalWrite(LCD_SCK, LOW);

    if (value & (1 << bit)) {
      digitalWrite(LCD_SDA, HIGH);
    } else {
      digitalWrite(LCD_SDA, LOW);
    }

    delayMicroseconds(2);

    digitalWrite(LCD_SCK, HIGH);
    delayMicroseconds(2);
  }

  digitalWrite(LCD_SCK, LOW);
  digitalWrite(LCD_CS, HIGH);

  delayMicroseconds(2);
}


void lcdCommand(uint8_t command)
{
  lcdWrite9Bit(false, command);
}


void lcdData(uint8_t data)
{
  lcdWrite9Bit(true, data);
}


// ==========================================================
// LCD 하드웨어 리셋
// ==========================================================
void resetLCD()
{
  Serial.println("LCD hardware reset");

  digitalWrite(LCD_RST, HIGH);
  delay(10);

  digitalWrite(LCD_RST, LOW);
  delay(200);

  digitalWrite(LCD_RST, HIGH);
  delay(200);
}


// ==========================================================
// 패널 초기화 (테이블 방식)
//
// 이 패널: 4" 400x960 IPS bar, 구동 IC = ST7701S (판매 페이지 스펙, NOTES §8.7)
//
// ST7701S는 Sleep Out만으로는 동작하지 않고, Command2 BK0/BK1 뱅크의
// 라인 수(LNESET)·전원·감마·GIP 레지스터를 채워야 게이트 스캔이 성립한다.
// 정답 값은 유리 설계 종속이라 제조사 initcode가 필요하다. 아래 A/B는
// 공개적으로 널리 도는 ST7701S 레퍼런스 시퀀스 2계열을 400x960(960라인)에
// 맞춰 넣은 것 — 바이트 단위 보증은 없고, 제조사 코드가 오면 교체한다.
//
// /init 0|1|2 시리얼 명령으로 재플래시 없이 바꿔가며 시험할 수 있다.
// ==========================================================

// 0: 기존 최소 초기화 (반응 확인용)
// BEGIN vendor-tested HD371001C40 LCD initialization block (display_text.ino)
static const InitOp INIT_MINIMAL[] = {
  {0x01, 0, 150, {}},          // Software Reset
  {0x11, 0, 150, {}},          // Sleep Out
  {0x3A, 1,  10, {0x66}},      // Pixel Format 18bit
  {0x13, 0,  10, {}},          // Normal Display Mode On
  {0x29, 0, 100, {}},          // Display On
};

// 1: ST7701S 레퍼런스 A (480x480계 공개 시퀀스 기반, LNESET만 960라인으로)
static const InitOp INIT_ST7701S_A[] = {
  {0x11, 0, 120, {}},                                   // Sleep Out
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x10}},             // Command2 BK0
  {0xC0, 2, 0, {0x77,0x00}},                            // LNESET: (0x77+1)*8 = 960
  {0xC1, 2, 0, {0x0D,0x02}},                            // PORCTRL: VBP 13 / VFP 2
  {0xC2, 2, 0, {0x31,0x05}},                            // INVSET
  {0xCC, 1, 0, {0x10}},
  {0xB0,16, 0, {0x00,0x11,0x18,0x0E,0x11,0x06,0x07,0x08,
                0x07,0x22,0x04,0x12,0x0F,0xAA,0x31,0x18}},  // 감마+
  {0xB1,16, 0, {0x00,0x11,0x19,0x0E,0x12,0x07,0x08,0x08,
                0x08,0x22,0x04,0x11,0x11,0xA9,0x32,0x18}},  // 감마-
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x11}},             // Command2 BK1 (전원/GIP)
  {0xB0, 1, 0, {0x60}},                                 // VRHS
  {0xB1, 1, 0, {0x30}},                                 // VCOM
  {0xB2, 1, 0, {0x87}},                                 // VGH
  {0xB3, 1, 0, {0x80}},
  {0xB5, 1, 0, {0x49}},                                 // VGL
  {0xB7, 1, 0, {0x85}},
  {0xB8, 1, 0, {0x21}},
  {0xC1, 1, 0, {0x78}},
  {0xC2, 1, 10, {0x78}},
  {0xD0, 1, 0, {0x88}},
  {0xE0, 3, 0, {0x00,0x1B,0x02}},                       // ---- GIP ----
  {0xE1,11, 0, {0x08,0xA0,0x00,0x00,0x07,0xA0,0x00,0x00,0x00,0x44,0x44}},
  {0xE2,12, 0, {0x11,0x11,0x44,0x44,0xED,0xA0,0x00,0x00,0xEC,0xA0,0x00,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x11,0x11}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x0A,0xE9,0xD8,0xA0,0x0C,0xEB,0xD8,0xA0,
                0x0E,0xED,0xD8,0xA0,0x10,0xEF,0xD8,0xA0}},
  {0xE6, 4, 0, {0x00,0x00,0x11,0x11}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x09,0xE8,0xD8,0xA0,0x0B,0xEA,0xD8,0xA0,
                0x0D,0xEC,0xD8,0xA0,0x0F,0xEE,0xD8,0xA0}},
  {0xEB, 7, 0, {0x02,0x00,0xE4,0xE4,0x88,0x00,0x40}},
  {0xEC, 2, 0, {0x3C,0x00}},
  {0xED,16, 0, {0xAB,0x89,0x76,0x54,0x02,0xFF,0xFF,0xFF,
                0xFF,0xFF,0xFF,0x20,0x45,0x67,0x98,0xBA}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x00}},             // Command1 복귀
  {0x36, 1, 0, {0x00}},                                 // MADCTL
  {0x3A, 1, 0, {0x66}},                                 // 18bit (현 배선에서 원색 확인됨)
  {0x13, 0, 10, {}},
  {0x29, 0, 50, {}},                                    // Display On
};

// 2: ST7701S 레퍼런스 B (60/A0 GIP 계열, 바 패널 덤프에서 흔한 형태)
static const InitOp INIT_ST7701S_B[] = {
  {0x11, 0, 120, {}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x10}},
  {0xC0, 2, 0, {0x77,0x00}},                            // 960 라인
  {0xC1, 2, 0, {0x11,0x02}},
  {0xC2, 2, 0, {0x37,0x08}},
  {0xCC, 1, 0, {0x30}},
  {0xB0,16, 0, {0x00,0x0E,0x15,0x0F,0x11,0x08,0x08,0x08,
                0x08,0x23,0x04,0x13,0x12,0x2B,0x34,0x1F}},
  {0xB1,16, 0, {0x00,0x0E,0x95,0x0F,0x13,0x07,0x09,0x08,
                0x08,0x22,0x04,0x10,0x0E,0x2C,0x34,0x1F}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x11}},
  {0xB0, 1, 0, {0x45}},
  {0xB1, 1, 0, {0x13}},
  {0xB2, 1, 0, {0x07}},
  {0xB3, 1, 0, {0x80}},
  {0xB5, 1, 0, {0x07}},
  {0xB7, 1, 0, {0x85}},
  {0xB8, 1, 0, {0x20}},
  {0xC1, 1, 0, {0x78}},
  {0xC2, 1, 10, {0x78}},
  {0xD0, 1, 0, {0x88}},
  {0xE0, 3, 0, {0x00,0x00,0x02}},
  {0xE1,11, 0, {0x08,0x00,0x0A,0x00,0x07,0x00,0x09,0x00,0x00,0x33,0x33}},
  {0xE2,13, 0, {0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x0E,0x60,0xA0,0xA0,0x10,0x60,0xA0,0xA0,
                0x0A,0x60,0xA0,0xA0,0x0C,0x60,0xA0,0xA0}},
  {0xE6, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x0D,0x60,0xA0,0xA0,0x0F,0x60,0xA0,0xA0,
                0x09,0x60,0xA0,0xA0,0x0B,0x60,0xA0,0xA0}},
  {0xEB, 7, 0, {0x02,0x01,0xE4,0xE4,0x44,0x00,0x40}},
  {0xEC, 2, 0, {0x02,0x01}},
  {0xED,16, 0, {0xAB,0x89,0x76,0x54,0x01,0xFF,0xFF,0xFF,
                0xFF,0xFF,0xFF,0x10,0x45,0x67,0x98,0xBA}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x00}},
  {0x36, 1, 0, {0x00}},
  {0x3A, 1, 0, {0x66}},
  {0x13, 0, 10, {}},
  {0x29, 0, 50, {}},
};

// 3: ST7701S 바 패널 실덤프 (Arduino_GFX discussion #267 의 type10 —
//    4.58" 320x960 바 유리용으로 올라온 시퀀스. 우리 판매자가 보낸 PDF와
//    같은 모델 계열이라 GIP가 맞을 가능성이 가장 높다. BK3 언락(EF 08),
//    C2 01 02, C3 02(RGB 모드), 바 전용 GIP 포함)
static const InitOp INIT_ST7701S_C[] = {   // 업체 제공 initcode (c47a...TXT) 그대로
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xef, 1,  0, {0x08}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x10}},
  {0xc0, 2,  0, {0x77,0x00}},
  {0xc1, 2,  0, {0x11,0x0c}},
  {0xc2, 2,  0, {0x07,0x02}},
  {0xcc, 1,  0, {0x30}},
  {0xB0,16,  0, {0x06,0xCF,0x14,0x0C,0x0F,0x03,0x00,0x0A,0x07,0x1B,0x03,0x12,0x10,0x25,0x36,0x1E}},
  {0xB1,16,  0, {0x0C,0xD4,0x18,0x0C,0x0E,0x06,0x03,0x06,0x08,0x23,0x06,0x12,0x10,0x30,0x2F,0x1F}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x11}},
  {0xb0, 1,  0, {0x73}},
  {0xb1, 1,  0, {0x7C}},
  {0xb2, 1,  0, {0x83}},
  {0xb3, 1,  0, {0x80}},
  {0xb5, 1,  0, {0x49}},
  {0xb7, 1,  0, {0x87}},
  {0xb8, 1,  0, {0x33}},
  {0xb9, 2,  0, {0x10,0x1f}},
  {0xbb, 1,  0, {0x03}},
  {0xc1, 1,  0, {0x08}},
  {0xc2, 1,  0, {0x08}},
  {0xd0, 1,  0, {0x88}},
  {0xe0, 6,  0, {0x00,0x00,0x02,0x00,0x00,0x0c}},
  {0xe1,11,  0, {0x05,0x96,0x07,0x96,0x06,0x96,0x08,0x96,0x00,0x44,0x44}},
  {0xe2,12,  0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xe3, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe4, 2,  0, {0x44,0x44}},
  {0xe5,16,  0, {0x0d,0xd4,0x28,0x8c,0x0f,0xd6,0x28,0x8c,0x09,0xd0,0x28,0x8c,0x0b,0xd2,0x28,0x8c}},
  {0xe6, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe7, 2,  0, {0x44,0x44}},
  {0xe8,16,  0, {0x0e,0xd5,0x28,0x8c,0x10,0xd7,0x28,0x8c,0x0a,0xd1,0x28,0x8c,0x0c,0xd3,0x28,0x8c}},
  {0xeb, 6,  0, {0x00,0x01,0xe4,0xe4,0x44,0x00}},
  {0xed,16,  0, {0xf3,0xc1,0xba,0x0f,0x66,0x77,0x44,0x55,0x55,0x44,0x77,0x66,0xf0,0xab,0x1c,0x3f}},
  {0xef, 6,  0, {0x10,0x0d,0x04,0x08,0x3f,0x1f}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xe8, 2,  0, {0x00,0x0e}},
  {0x11, 0,120, {}},
  {0xe8, 2, 10, {0x00,0x0c}},
  {0xe8, 2,  0, {0x40,0x00}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x00}},
  {0x36, 1,  0, {0x00}},
  {0x3A, 1,  0, {0x66}},
  {0x29, 0, 20, {}},
};


// 4: 업체 샘플 프로젝트(07_lvgl_demo_v9)의 lcd_init_cmds 그대로.
//    (TXT와 다르게 C1=0E 0C, B0=5C.., MADCTL=0x10, TE on, 0x11 두 번)
static const InitOp INIT_ST7701S_D[] = {
  {0xFF, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xEF, 1,  0, {0x08}},
  {0xFF, 5,  0, {0x77,0x01,0x00,0x00,0x10}},
  {0xC0, 2,  0, {0x77,0x00}},
  {0xC1, 2,  0, {0x0E,0x0C}},
  {0xC2, 2,  0, {0x07,0x02}},
  {0xCC, 1,  0, {0x30}},
  {0xCD, 1,  0, {0x00}},
  {0xB0,16,  0, {0x00,0x17,0x1F,0x0E,0x11,0x06,0x0D,0x08,0x07,0x26,0x03,0x11,0x0F,0x2A,0x31,0x1C}},
  {0xB1,16,  0, {0x00,0x17,0x1F,0x0D,0x11,0x07,0x0C,0x08,0x08,0x26,0x04,0x11,0x0F,0x2A,0x31,0x1C}},
  {0xFF, 5,  0, {0x77,0x01,0x00,0x00,0x11}},
  {0xB0, 1,  0, {0x5C}},
  {0xB1, 1,  0, {0x68}},
  {0xB2, 1,  0, {0x85}},
  {0xB3, 1,  0, {0x80}},
  {0xB5, 1,  0, {0x49}},
  {0xB7, 1,  0, {0x87}},
  {0xB8, 1,  0, {0x22}},
  {0xB9, 2,  0, {0x10,0x1F}},
  {0xBB, 1,  0, {0x03}},
  {0xC1, 1,  0, {0x88}},
  {0xC2, 1,  0, {0x88}},
  {0xD0, 1,  0, {0x88}},
  {0xE0, 6,  0, {0x00,0x00,0x02,0x00,0x00,0x0C}},
  {0xE1,11,  0, {0x03,0x96,0x05,0x96,0x02,0x96,0x04,0x96,0x00,0x44,0x44}},
  {0xE2,12,  0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xE3, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2,  0, {0x44,0x44}},
  {0xE5,16,  0, {0x0B,0xD4,0x28,0x8C,0x0D,0xD6,0x28,0x8C,0x07,0xD0,0x28,0x8C,0x09,0xD2,0x28,0x8C}},
  {0xE6, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2,  0, {0x44,0x44}},
  {0xE8,16,  0, {0x0A,0xD5,0x28,0x8C,0x0C,0xD7,0x28,0x8C,0x06,0xD1,0x28,0x8C,0x08,0xD3,0x28,0x8C}},
  {0xEB, 6,  0, {0x00,0x01,0xE4,0xE4,0x44,0x00}},
  {0xED,16,  0, {0xFF,0x45,0x67,0xFC,0x01,0x3F,0xAB,0xFF,0xFF,0xBA,0xF3,0x10,0xCF,0x76,0x54,0xFF}},
  {0xEF, 6,  0, {0x10,0x0D,0x04,0x08,0x3F,0x1F}},
  {0xFF, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xE8, 2,  0, {0x00,0x0E}},
  {0x11, 0,  0, {}},
  {0xE8, 2,  0, {0x00,0x0C}},
  {0xE8, 2,  0, {0x40,0x00}},
  {0xFF, 5,  0, {0x77,0x01,0x00,0x00,0x00}},
  {0x3A, 1,  0, {0x66}},
  {0x36, 1,  0, {0x10}},
  {0x35, 1,  0, {0x00}},
  {0x11, 0,120, {}},
  {0x29, 0, 20, {}},
};

// 5: 업체 TXT 적용 전에 흰색/검정이 실제로 나오던 바 패널 덤프(복원본).
static const InitOp INIT_ST7701S_E[] = {
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x13}},
  {0xEF, 1, 0, {0x08}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x10}},
  {0xC0, 2, 0, {0x77,0x00}},
  {0xC1, 2, 0, {0x09,0x08}},
  {0xC2, 2, 0, {0x01,0x02}},
  {0xC3, 1, 0, {0x02}},
  {0xCC, 1, 0, {0x10}},
  {0xB0,16, 0, {0x40,0x14,0x59,0x10,0x12,0x08,0x03,0x09,0x05,0x1E,0x05,0x14,0x10,0x68,0x33,0x15}},
  {0xB1,16, 0, {0x40,0x08,0x53,0x09,0x11,0x09,0x02,0x07,0x09,0x1A,0x04,0x12,0x12,0x64,0x29,0x29}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x11}},
  {0xB0, 1, 0, {0x6D}},
  {0xB1, 1, 0, {0x1D}},
  {0xB2, 1, 0, {0x87}},
  {0xB3, 1, 0, {0x80}},
  {0xB5, 1, 0, {0x49}},
  {0xB7, 1, 0, {0x85}},
  {0xB8, 1, 0, {0x20}},
  {0xC1, 1, 0, {0x78}},
  {0xC2, 1, 0, {0x78}},
  {0xD0, 1, 0, {0x88}},
  {0xE0, 3, 0, {0x00,0x00,0x02}},
  {0xE1,11, 0, {0x02,0x8C,0x00,0x00,0x03,0x8C,0x00,0x00,0x00,0x33,0x33}},
  {0xE2,13, 0, {0x33,0x33,0x33,0x33,0xC9,0x3C,0x00,0x00,0xCA,0x3C,0x00,0x00,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x05,0xCD,0x82,0x82,0x01,0xC9,0x82,0x82,0x07,0xCF,0x82,0x82,0x03,0xCB,0x82,0x82}},
  {0xE6, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x06,0xCE,0x82,0x82,0x02,0xCA,0x82,0x82,0x08,0xD0,0x82,0x82,0x04,0xCC,0x82,0x82}},
  {0xEB, 7, 0, {0x08,0x01,0xE4,0xE4,0x88,0x00,0x40}},
  {0xEC, 3, 0, {0x00,0x00,0x00}},
  {0xED,16, 0, {0xFF,0xF0,0x07,0x65,0x4F,0xFC,0xC2,0x2F,0xF2,0x2C,0xCF,0xF4,0x56,0x70,0x0F,0xFF}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x00}},
  {0x11, 0,120, {}},
  {0x35, 1, 0, {0x00}},
  {0x3A, 1, 0, {0x66}},
  {0x29, 0,50, {}},
};

// 6: 업체 TXT 값 그대로, Sleep Out 만 Command1 에서 보내도록 순서 수정.
//    TXT 원본은 0x11 을 BK3 선택 상태로 보내고, /rd 에서 켜짐 상태가 안 나왔다.
static const InitOp INIT_ST7701S_F[] = {
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xef, 1,  0, {0x08}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x10}},
  {0xc0, 2,  0, {0x77,0x00}},
  {0xc1, 2,  0, {0x11,0x0c}},
  {0xc2, 2,  0, {0x07,0x02}},
  {0xcc, 1,  0, {0x30}},
  {0xB0,16,  0, {0x06,0xCF,0x14,0x0C,0x0F,0x03,0x00,0x0A,0x07,0x1B,0x03,0x12,0x10,0x25,0x36,0x1E}},
  {0xB1,16,  0, {0x0C,0xD4,0x18,0x0C,0x0E,0x06,0x03,0x06,0x08,0x23,0x06,0x12,0x10,0x30,0x2F,0x1F}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x11}},
  {0xb0, 1,  0, {0x73}},
  {0xb1, 1,  0, {0x7C}},
  {0xb2, 1,  0, {0x83}},
  {0xb3, 1,  0, {0x80}},
  {0xb5, 1,  0, {0x49}},
  {0xb7, 1,  0, {0x87}},
  {0xb8, 1,  0, {0x33}},
  {0xb9, 2,  0, {0x10,0x1f}},
  {0xbb, 1,  0, {0x03}},
  {0xc1, 1,  0, {0x08}},
  {0xc2, 1,  0, {0x08}},
  {0xd0, 1,  0, {0x88}},
  {0xe0, 6,  0, {0x00,0x00,0x02,0x00,0x00,0x0c}},
  {0xe1,11,  0, {0x05,0x96,0x07,0x96,0x06,0x96,0x08,0x96,0x00,0x44,0x44}},
  {0xe2,12,  0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xe3, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe4, 2,  0, {0x44,0x44}},
  {0xe5,16,  0, {0x0d,0xd4,0x28,0x8c,0x0f,0xd6,0x28,0x8c,0x09,0xd0,0x28,0x8c,0x0b,0xd2,0x28,0x8c}},
  {0xe6, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe7, 2,  0, {0x44,0x44}},
  {0xe8,16,  0, {0x0e,0xd5,0x28,0x8c,0x10,0xd7,0x28,0x8c,0x0a,0xd1,0x28,0x8c,0x0c,0xd3,0x28,0x8c}},
  {0xeb, 6,  0, {0x00,0x01,0xe4,0xe4,0x44,0x00}},
  {0xed,16,  0, {0xf3,0xc1,0xba,0x0f,0x66,0x77,0x44,0x55,0x55,0x44,0x77,0x66,0xf0,0xab,0x1c,0x3f}},
  {0xef, 6,  0, {0x10,0x0d,0x04,0x08,0x3f,0x1f}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xe8, 2,  0, {0x00,0x0e}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x00}},
  {0x11, 0,120, {}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xe8, 2, 10, {0x00,0x0c}},
  {0xe8, 2,  0, {0x00,0x00}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x00}},
  {0x36, 1,  0, {0x00}},
  {0x3A, 1,  0, {0x66}},
  {0x29, 0, 20, {}},
};

// 7: 업체 TXT 값에서 BK3 의 E8 시퀀스를 뺀 것. Sleep Out 은 변형 5 처럼 Command1 에서.
//    /rd 에서 변형 6 은 화면 ON 이지만 슬립/부스터 OFF 로 읽혔다.
static const InitOp INIT_ST7701S_G[] = {
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x13}},
  {0xef, 1,  0, {0x08}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x10}},
  {0xc0, 2,  0, {0x77,0x00}},
  {0xc1, 2,  0, {0x11,0x0c}},
  {0xc2, 2,  0, {0x07,0x02}},
  {0xcc, 1,  0, {0x30}},
  {0xB0,16,  0, {0x06,0xCF,0x14,0x0C,0x0F,0x03,0x00,0x0A,0x07,0x1B,0x03,0x12,0x10,0x25,0x36,0x1E}},
  {0xB1,16,  0, {0x0C,0xD4,0x18,0x0C,0x0E,0x06,0x03,0x06,0x08,0x23,0x06,0x12,0x10,0x30,0x2F,0x1F}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x11}},
  {0xb0, 1,  0, {0x73}},
  {0xb1, 1,  0, {0x7C}},
  {0xb2, 1,  0, {0x83}},
  {0xb3, 1,  0, {0x80}},
  {0xb5, 1,  0, {0x49}},
  {0xb7, 1,  0, {0x87}},
  {0xb8, 1,  0, {0x33}},
  {0xb9, 2,  0, {0x10,0x1f}},
  {0xbb, 1,  0, {0x03}},
  {0xc1, 1,  0, {0x08}},
  {0xc2, 1,  0, {0x08}},
  {0xd0, 1,  0, {0x88}},
  {0xe0, 6,  0, {0x00,0x00,0x02,0x00,0x00,0x0c}},
  {0xe1,11,  0, {0x05,0x96,0x07,0x96,0x06,0x96,0x08,0x96,0x00,0x44,0x44}},
  {0xe2,12,  0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xe3, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe4, 2,  0, {0x44,0x44}},
  {0xe5,16,  0, {0x0d,0xd4,0x28,0x8c,0x0f,0xd6,0x28,0x8c,0x09,0xd0,0x28,0x8c,0x0b,0xd2,0x28,0x8c}},
  {0xe6, 4,  0, {0x00,0x00,0x33,0x33}},
  {0xe7, 2,  0, {0x44,0x44}},
  {0xe8,16,  0, {0x0e,0xd5,0x28,0x8c,0x10,0xd7,0x28,0x8c,0x0a,0xd1,0x28,0x8c,0x0c,0xd3,0x28,0x8c}},
  {0xeb, 6,  0, {0x00,0x01,0xe4,0xe4,0x44,0x00}},
  {0xed,16,  0, {0xf3,0xc1,0xba,0x0f,0x66,0x77,0x44,0x55,0x55,0x44,0x77,0x66,0xf0,0xab,0x1c,0x3f}},
  {0xef, 6,  0, {0x10,0x0d,0x04,0x08,0x3f,0x1f}},
  {0xff, 5,  0, {0x77,0x01,0x00,0x00,0x00}},
  {0x11, 0,120, {}},
  {0x36, 1,  0, {0x00}},
  {0x3A, 1,  0, {0x66}},
  {0x29, 0, 20, {}},
};

// 8: 변형 5 를 기준으로 업체 TXT 값을 묶음별로 골라 넣는 조합 (/mix N).
//    bit0 BK0 설정(C1,C2,CC)  bit1 감마(B0,B1)  bit2 전원(BK1)  bit3 GIP(E0~EF)
//    /mix 0 은 변형 5 와 같은 값이다.
static const InitOp MIX_HEAD[] = {
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x13}},
  {0xEF, 1, 0, {0x08}},
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x10}},
  {0xC0, 2, 0, {0x77,0x00}},
  {0xC3, 1, 0, {0x02}},
};
static const InitOp MIX_BK0_OLD[] = {
  {0xC1, 2, 0, {0x09,0x08}},
  {0xC2, 2, 0, {0x01,0x02}},
  {0xCC, 1, 0, {0x10}},
};
static const InitOp MIX_BK0_NEW[] = {
  {0xC1, 2, 0, {0x11,0x0C}},
  {0xC2, 2, 0, {0x07,0x02}},
  {0xCC, 1, 0, {0x30}},
};
static const InitOp MIX_GAMMA_OLD[] = {
  {0xB0,16, 0, {0x40,0x14,0x59,0x10,0x12,0x08,0x03,0x09,0x05,0x1E,0x05,0x14,0x10,0x68,0x33,0x15}},
  {0xB1,16, 0, {0x40,0x08,0x53,0x09,0x11,0x09,0x02,0x07,0x09,0x1A,0x04,0x12,0x12,0x64,0x29,0x29}},
};
static const InitOp MIX_GAMMA_NEW[] = {
  {0xB0,16, 0, {0x06,0xCF,0x14,0x0C,0x0F,0x03,0x00,0x0A,0x07,0x1B,0x03,0x12,0x10,0x25,0x36,0x1E}},
  {0xB1,16, 0, {0x0C,0xD4,0x18,0x0C,0x0E,0x06,0x03,0x06,0x08,0x23,0x06,0x12,0x10,0x30,0x2F,0x1F}},
};
static const InitOp MIX_BK1[] = {
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x11}},
};
static const InitOp MIX_POWER_OLD[] = {
  {0xB0, 1, 0, {0x6D}},
  {0xB1, 1, 0, {0x1D}},
  {0xB2, 1, 0, {0x87}},
  {0xB3, 1, 0, {0x80}},
  {0xB5, 1, 0, {0x49}},
  {0xB7, 1, 0, {0x85}},
  {0xB8, 1, 0, {0x20}},
  {0xC1, 1, 0, {0x78}},
  {0xC2, 1, 0, {0x78}},
  {0xD0, 1, 0, {0x88}},
};
static const InitOp MIX_POWER_NEW[] = {
  {0xB0, 1, 0, {0x73}},
  {0xB1, 1, 0, {0x7C}},
  {0xB2, 1, 0, {0x83}},
  {0xB3, 1, 0, {0x80}},
  {0xB5, 1, 0, {0x49}},
  {0xB7, 1, 0, {0x87}},
  {0xB8, 1, 0, {0x33}},
  {0xB9, 2, 0, {0x10,0x1F}},
  {0xBB, 1, 0, {0x03}},
  {0xC1, 1, 0, {0x08}},
  {0xC2, 1, 0, {0x08}},
  {0xD0, 1, 0, {0x88}},
};
static const InitOp MIX_GIP_OLD[] = {
  {0xE0, 3, 0, {0x00,0x00,0x02}},
  {0xE1,11, 0, {0x02,0x8C,0x00,0x00,0x03,0x8C,0x00,0x00,0x00,0x33,0x33}},
  {0xE2,13, 0, {0x33,0x33,0x33,0x33,0xC9,0x3C,0x00,0x00,0xCA,0x3C,0x00,0x00,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x05,0xCD,0x82,0x82,0x01,0xC9,0x82,0x82,0x07,0xCF,0x82,0x82,0x03,0xCB,0x82,0x82}},
  {0xE6, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x06,0xCE,0x82,0x82,0x02,0xCA,0x82,0x82,0x08,0xD0,0x82,0x82,0x04,0xCC,0x82,0x82}},
  {0xEB, 7, 0, {0x08,0x01,0xE4,0xE4,0x88,0x00,0x40}},
  {0xEC, 3, 0, {0x00,0x00,0x00}},
  {0xED,16, 0, {0xFF,0xF0,0x07,0x65,0x4F,0xFC,0xC2,0x2F,0xF2,0x2C,0xCF,0xF4,0x56,0x70,0x0F,0xFF}},
};
static const InitOp MIX_GIP_NEW[] = {
  {0xE0, 6, 0, {0x00,0x00,0x02,0x00,0x00,0x0C}},
  {0xE1,11, 0, {0x05,0x96,0x07,0x96,0x06,0x96,0x08,0x96,0x00,0x44,0x44}},
  {0xE2,12, 0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x0D,0xD4,0x28,0x8C,0x0F,0xD6,0x28,0x8C,0x09,0xD0,0x28,0x8C,0x0B,0xD2,0x28,0x8C}},
  {0xE6, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x0E,0xD5,0x28,0x8C,0x10,0xD7,0x28,0x8C,0x0A,0xD1,0x28,0x8C,0x0C,0xD3,0x28,0x8C}},
  {0xEB, 6, 0, {0x00,0x01,0xE4,0xE4,0x44,0x00}},
  {0xED,16, 0, {0xF3,0xC1,0xBA,0x0F,0x66,0x77,0x44,0x55,0x55,0x44,0x77,0x66,0xF0,0xAB,0x1C,0x3F}},
  {0xEF, 6, 0, {0x10,0x0D,0x04,0x08,0x3F,0x1F}},
};
static const InitOp MIX_GIP_SAMPLE[] = {   // 업체 샘플 프로젝트의 GIP (/mix 16)
  {0xE0, 6, 0, {0x00,0x00,0x02,0x00,0x00,0x0C}},
  {0xE1,11, 0, {0x03,0x96,0x05,0x96,0x02,0x96,0x04,0x96,0x00,0x44,0x44}},
  {0xE2,12, 0, {0x00,0x00,0x03,0x03,0x00,0x00,0x02,0x00,0x00,0x00,0x02,0x00}},
  {0xE3, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE4, 2, 0, {0x44,0x44}},
  {0xE5,16, 0, {0x0B,0xD4,0x28,0x8C,0x0D,0xD6,0x28,0x8C,0x07,0xD0,0x28,0x8C,0x09,0xD2,0x28,0x8C}},
  {0xE6, 4, 0, {0x00,0x00,0x33,0x33}},
  {0xE7, 2, 0, {0x44,0x44}},
  {0xE8,16, 0, {0x0A,0xD5,0x28,0x8C,0x0C,0xD7,0x28,0x8C,0x06,0xD1,0x28,0x8C,0x08,0xD3,0x28,0x8C}},
  {0xEB, 6, 0, {0x00,0x01,0xE4,0xE4,0x44,0x00}},
  {0xED,16, 0, {0xFF,0x45,0x67,0xFC,0x01,0x3F,0xAB,0xFF,0xFF,0xBA,0xF3,0x10,0xCF,0x76,0x54,0xFF}},
  {0xEF, 6, 0, {0x10,0x0D,0x04,0x08,0x3F,0x1F}},
};
static const InitOp MIX_TAIL[] = {
  {0xFF, 5, 0, {0x77,0x01,0x00,0x00,0x00}},
  {0x11, 0,120, {}},
  {0x35, 1, 0, {0x00}},
  {0x3A, 1, 0, {0x66}},
  {0x29, 0,50, {}},
};

static uint8_t mix_mask = 8;   // 실기: 업체 GIP 를 넣은 /mix 8 이 가장 좋음 (글자 표시됨)

static uint8_t panel_init_variant = 8;   // 부팅 기본값 = mix (변형 5 + 업체 GIP)

// LNESET(라인 수) 오버라이드. DG(듀얼게이트) 유리는 이 값의 해석이 다를 수
// 있어서 /lines 명령으로 960 외 값(480 등)을 실험할 수 있게 한다.
static uint16_t lneset_lines = 1000;  // 실기: 1000 에서 양쪽 끝까지 표시됨

// 현재 RGB 픽셀클럭. 10MHz 시작 (240x960 에서 약 36fps).
// 데이터시트상 DOTCLK 주기 최소 33ns -> 최대 약 30MHz.
// /pclk 명령으로 런타임 변경 가능 (esp_lcd_rgb_panel_set_pclk).
static uint32_t pclk_hz_current = 10000000;  // 흰색이 나온 값. 20MHz 는 어두워짐

// RGB 포치 (런타임 조절: /porch HBP VBP — 패널을 지웠다 다시 만든다).
// 수직은 C 초기화의 PORCTRL(C1: VBP 9 / VFP 8)에 정렬: VPW2 + VBP7 = 9.
// 수평은 실측 튜닝 대상 (t4 테두리 잘림 보정).
static uint32_t cfg_hbp = 20;
static uint32_t cfg_hfp = 20;
static uint32_t cfg_vbp = 10;
static uint32_t cfg_vfp = 10;
static uint8_t  cfg_pneg = 0;   // PCLK 샘플링 에지 (/pneg 0|1)
static uint32_t inv_fix_at = 0;  // 0 이 아니면 이 시각에 0x20 전송

static float fpsNow()
{
  return pclk_hz_current /
         (float)((LCD_WIDTH + 10 + cfg_hbp + cfg_hfp) *
                 (LCD_HEIGHT + 10 + cfg_vbp + cfg_vfp));
}

static const char *initVariantName(uint8_t v)
{
  return v == 0 ? "minimal"
       : v == 1 ? "ST7701S-A"
       : v == 2 ? "ST7701S-B"
                : v == 3 ? "ST7701S-C(TXT)"
                : v == 4 ? "ST7701S-D(sample)"
                : v == 5 ? "ST7701S-E(old bar)"
                : v == 6 ? "ST7701S-F(TXT fixed)"
                : v == 7 ? "ST7701S-G(TXT no E8)"
                : "mix";
}

static void runInitTable(const InitOp *ops, int count)
{
  for (int i = 0; i < count; i++) {
    lcdCommand(ops[i].cmd);

    for (int j = 0; j < ops[i].len; j++) {
      lcdData(ops[i].data[j]);
    }

    if (ops[i].delay_ms) {
      delay(ops[i].delay_ms);
    }
  }
}

// 하드웨어 리셋 후 선택한 초기화 시퀀스를 처음부터 전송한다.
// RGB DMA가 도는 중에 불러도 안전 (SPI 라인은 RGB와 독립).
void runPanelInit(uint8_t variant)
{
  panel_init_variant = variant;

  resetLCD();

  Serial.printf("panel init: %s\n", initVariantName(variant));

  switch (variant) {
    case 1:
      runInitTable(INIT_ST7701S_A, sizeof(INIT_ST7701S_A) / sizeof(InitOp));
      break;
    case 2:
      runInitTable(INIT_ST7701S_B, sizeof(INIT_ST7701S_B) / sizeof(InitOp));
      break;
    case 3:
      runInitTable(INIT_ST7701S_C, sizeof(INIT_ST7701S_C) / sizeof(InitOp));
      break;
    case 4:
      runInitTable(INIT_ST7701S_D, sizeof(INIT_ST7701S_D) / sizeof(InitOp));
      break;
    case 5:
      runInitTable(INIT_ST7701S_E, sizeof(INIT_ST7701S_E) / sizeof(InitOp));
      break;
    case 6:
      runInitTable(INIT_ST7701S_F, sizeof(INIT_ST7701S_F) / sizeof(InitOp));
      break;
    case 7:
      runInitTable(INIT_ST7701S_G, sizeof(INIT_ST7701S_G) / sizeof(InitOp));
      break;
    case 8:
#define RUN_T(t) runInitTable(t, sizeof(t) / sizeof(InitOp))
      RUN_T(MIX_HEAD);
      if (mix_mask & 1) { RUN_T(MIX_BK0_NEW); } else { RUN_T(MIX_BK0_OLD); }
      if (mix_mask & 2) { RUN_T(MIX_GAMMA_NEW); } else { RUN_T(MIX_GAMMA_OLD); }
      RUN_T(MIX_BK1);
      if (mix_mask & 4) { RUN_T(MIX_POWER_NEW); } else { RUN_T(MIX_POWER_OLD); }
      if (mix_mask & 16) { RUN_T(MIX_GIP_SAMPLE); }
      else if (mix_mask & 8) { RUN_T(MIX_GIP_NEW); }
      else { RUN_T(MIX_GIP_OLD); }
      RUN_T(MIX_TAIL);
#undef RUN_T
      break;
    default:
      runInitTable(INIT_MINIMAL, sizeof(INIT_MINIMAL) / sizeof(InitOp));
      break;
  }

  // /lines 오버라이드: BK0 다시 열어 LNESET만 바꾼다
  if (variant != 0 && lneset_lines != 960) {
    static const uint8_t SEL_BK0[5]  = {0x77, 0x01, 0x00, 0x00, 0x10};
    static const uint8_t SEL_CMD1[5] = {0x77, 0x01, 0x00, 0x00, 0x00};

    lcdCommand(0xFF);
    for (int i = 0; i < 5; i++) lcdData(SEL_BK0[i]);

    lcdCommand(0xC0);
    lcdData((uint8_t)(lneset_lines / 8 - 1));
    lcdData(0x00);

    lcdCommand(0xFF);
    for (int i = 0; i < 5; i++) lcdData(SEL_CMD1[i]);

    Serial.printf("LNESET override: %u lines\n", lneset_lines);
  }

  Serial.println("panel init done");
}

void initializeLCDController()
{
  runPanelInit(panel_init_variant);
}


// END vendor-tested LCD initialization block

// ==========================================================
// RGB 드라이버가 데이터를 요구할 때 실행되는 콜백 (ISR 문맥)
//
// 1bpp 캔버스의 [pos_px, pos_px + n) 구간을
// RGB565 전경/배경색으로 확장한다.
//
// ISR 안에서는 플래시를 건드리면 안 되므로
// canvas 는 반드시 내부 SRAM 이어야 한다.
// ==========================================================
static bool IRAM_ATTR fillBounceBuffer(
  esp_lcd_panel_handle_t panel,
  void *bounce_buf,
  int pos_px,
  int len_bytes,
  void *user_ctx
)
{
  const uint32_t t0 = esp_cpu_get_cycle_count();

  uint16_t *dst = static_cast<uint16_t *>(bounce_buf);
  const int n = len_bytes / (int)sizeof(uint16_t);

  bounce_count++;

  // --- 진단: 드라이버가 넘겨준 값 기록 ---
  {
    const int ti = trace_idx;
    if (ti < TRACE_N) {
      trace_pos[ti] = pos_px;
      trace_len[ti] = len_bytes;
      trace_idx     = ti + 1;
    }
    if ((uint32_t)pos_px > isr_max_pos) isr_max_pos = (uint32_t)pos_px;
  }

  // --- 프레임 내 시작 위치 결정 ---
  // pos_px == 0 또는 역행은 새 프레임 시작으로 본다.
  const bool new_frame = (pos_px == 0 || pos_px < last_pos_px);
  if (new_frame) {
    frame_pos = 0;

    // back buffer 완성 후 요청된 swap은 프레임 경계에서만 수행한다.
    // main loop는 canvas_swap_pending 동안 canvas를 다시 그리지 않으므로
    // ISR과 GUI가 같은 버퍼를 동시에 수정하지 않는다.
    if (canvas_swap_pending && !canvas_single_buffer && canvas != nullptr && canvas_front != nullptr) {
      uint8_t *old_front = canvas_front;
      canvas_front = canvas;
      canvas = old_front;
      scan_fg_color = pending_fg_color;
      scan_bg_color = pending_bg_color;
      canvas_swap_pending = false;
    }
  }
  last_pos_px = pos_px;

  const uint16_t fg = scan_fg_color;
  const uint16_t bg = scan_bg_color;
  const uint8_t *cv = canvas_front;

  int start_px;

  switch (pos_mode) {
    case 0:  start_px = pos_px;        break;   // 문서대로
    case 2:  start_px = pos_px >> 1;   break;   // 바이트 오프셋 가정
    default: start_px = frame_pos;     break;   // 자체 카운터 (기본)
  }

  frame_pos = start_px + n;
  if (frame_pos >= CANVAS_PIXELS) {
    frame_pos = 0;
  }

  // 캔버스가 없으면 단색으로 채운다
  if (cv == nullptr) {
    for (int i = 0; i < n; i++) {
      dst[i] = bg;
    }
    return false;
  }

  int i = 0;

  // 8픽셀 정렬 고속 경로
  // bounce = 8000px, frame = 384000px 이므로 start_px 는 항상 8의 배수다
  if ((start_px & 7) == 0) {
    const uint8_t *src = cv + (start_px >> 3);
    const uint8_t *end = cv + CANVAS_BYTES;

    int blocks = n >> 3;

    while (blocks > 0 && src < end) {
      const uint8_t v = *src++;

      dst[0] = (v & 0x80) ? fg : bg;
      dst[1] = (v & 0x40) ? fg : bg;
      dst[2] = (v & 0x20) ? fg : bg;
      dst[3] = (v & 0x10) ? fg : bg;
      dst[4] = (v & 0x08) ? fg : bg;
      dst[5] = (v & 0x04) ? fg : bg;
      dst[6] = (v & 0x02) ? fg : bg;
      dst[7] = (v & 0x01) ? fg : bg;

      dst += 8;
      i   += 8;
      blocks--;
    }
  }

  // 나머지 (정렬이 깨졌거나 캔버스 범위를 넘어간 경우)
  for (; i < n; i++) {
    const int q = start_px + i;

    if (q < CANVAS_PIXELS) {
      *dst++ = (cv[q >> 3] & (0x80 >> (q & 7))) ? fg : bg;
    } else {
      *dst++ = bg;
    }
  }

  const uint32_t dt = esp_cpu_get_cycle_count() - t0;
  isr_cycles_last = dt;
  if (dt > isr_cycles_max) isr_cycles_max = dt;

  return false;
}


// ==========================================================
// 그래픽 기본 함수 (캔버스에 그림 -> 다음 프레임부터 화면 반영)
// ==========================================================

// 물리 좌표 기준 픽셀 쓰기
static inline void canvasSet(int px, int py, bool on)
{
  if ((unsigned)px >= (unsigned)LCD_WIDTH)  return;
  if ((unsigned)py >= (unsigned)LCD_HEIGHT) return;

  uint8_t *b = &canvas[py * CANVAS_STRIDE + (px >> 3)];
  const uint8_t mask = 0x80 >> (px & 7);

  if (on) {
    *b |= mask;
  } else {
    *b &= (uint8_t)~mask;
  }
}


void gfxSetRotation(uint8_t r)
{
  gfx_rotation = r & 3;
}


int gfxWidth()
{
  return (gfx_rotation & 1) ? view_h : view_w;
}


int gfxHeight()
{
  return (gfx_rotation & 1) ? view_w : view_h;
}


// 논리 좌표 -> 물리 좌표 변환 후 쓰기
void gfxPixel(int x, int y, bool on)
{
  if (canvas == nullptr) return;

  int px, py;

  // 뷰포트 크기 기준으로 회전 변환 — 죽은 가장자리(§9.11)를 피해
  // 살아있는 영역 [0,view_w) x [0,view_h) 안에만 그린다
  switch (gfx_rotation) {
    default:
    case 0:
      px = x;
      py = y;
      break;
    case 1:
      px = view_w - 1 - y;
      py = x;
      break;
    case 2:
      px = view_w - 1 - x;
      py = view_h - 1 - y;
      break;
    case 3:
      px = y;
      py = view_h - 1 - x;
      break;
  }

  canvasSet(px + view_px0, py + view_py0, on);
}


void gfxClear(bool on)
{
  if (canvas == nullptr) return;

  memset(canvas, on ? 0xFF : 0x00, CANVAS_BYTES);
}


void gfxFillRect(int x, int y, int w, int h, bool on)
{
  for (int j = 0; j < h; j++) {
    for (int i = 0; i < w; i++) {
      gfxPixel(x + i, y + j, on);
    }
  }
}


void gfxRect(int x, int y, int w, int h, int thickness, bool on)
{
  gfxFillRect(x, y, w, thickness, on);
  gfxFillRect(x, y + h - thickness, w, thickness, on);
  gfxFillRect(x, y, thickness, h, on);
  gfxFillRect(x + w - thickness, y, thickness, h, on);
}


// 글자 1개. 반환값은 다음 글자의 x 좌표
int gfxChar(int x, int y, char c, int size, bool on, bool transparent)
{
  if (size < 1) size = 1;

  uint8_t idx;

  if (c < 0x20 || c > 0x7E) {
    idx = (uint8_t)('?' - 0x20);
  } else {
    idx = (uint8_t)(c - 0x20);
  }

  const uint8_t *glyph = FONT5X7[idx];

  for (int col = 0; col < GLYPH_W; col++) {
    const uint8_t bits = (col < 5) ? glyph[col] : 0x00;

    for (int row = 0; row < GLYPH_H; row++) {
      const bool lit = (row < 7) && (bits & (1 << row));

      if (!lit && transparent) continue;

      const bool value = lit ? on : !on;

      if (size == 1) {
        gfxPixel(x + col, y + row, value);
      } else {
        gfxFillRect(x + col * size, y + row * size, size, size, value);
      }
    }
  }

  return x + GLYPH_W * size;
}


int gfxTextWidth(const char *s, int size)
{
  if (size < 1) size = 1;
  return (int)strlen(s) * GLYPH_W * size;
}


// 문자열. 반환값은 다음 글자의 x 좌표
int gfxText(int x, int y, const char *s, int size, bool on, bool transparent)
{
  int cx = x;

  while (*s) {
    cx = gfxChar(cx, y, *s++, size, on, transparent);
  }

  return cx;
}


// 가로 가운데 정렬
void gfxTextCenter(int y, const char *s, int size, bool on)
{
  const int w = gfxTextWidth(s, size);
  gfxText((gfxWidth() - w) / 2, y, s, size, on, false);
}


// ==========================================================
// 시리얼 콘솔 (입력한 줄을 화면에 차례대로 쌓는다)
// ==========================================================
#define CONSOLE_MAX_ROWS  48
#define CONSOLE_MAX_COLS  80

static char console_lines[CONSOLE_MAX_ROWS][CONSOLE_MAX_COLS + 1];
static int  console_count  = 0;
static int  console_size   = 3;
static bool demo_mode      = true;


int consoleRows()
{
  int r = gfxHeight() / (GLYPH_H * console_size);

  if (r > CONSOLE_MAX_ROWS) r = CONSOLE_MAX_ROWS;
  if (r < 1)                r = 1;

  return r;
}


int consoleCols()
{
  int c = gfxWidth() / (GLYPH_W * console_size);

  if (c > CONSOLE_MAX_COLS) c = CONSOLE_MAX_COLS;
  if (c < 1)                c = 1;

  return c;
}


void consoleRedraw()
{
  gfxClear(false);

  const int rows = consoleRows();
  const int cols = consoleCols();

  for (int i = 0; i < console_count && i < rows; i++) {
    char line[CONSOLE_MAX_COLS + 1];

    strncpy(line, console_lines[i], cols);
    line[cols] = '\0';

    gfxText(0, i * GLYPH_H * console_size, line, console_size, true, false);
  }
}


void consolePush(const char *text)
{
  const int rows = consoleRows();

  if (console_count >= rows) {
    // 한 줄 위로 스크롤
    for (int i = 0; i < rows - 1; i++) {
      strcpy(console_lines[i], console_lines[i + 1]);
    }
    console_count = rows - 1;
  }

  strncpy(console_lines[console_count], text, CONSOLE_MAX_COLS);
  console_lines[console_count][CONSOLE_MAX_COLS] = '\0';
  console_count++;

  consoleRedraw();
}


void consoleClear()
{
  console_count = 0;
  gfxClear(false);
}


// ==========================================================
// 데모 화면
// ==========================================================
static int      demo_screen    = 0;
static uint32_t demo_last_ms   = 0;
static uint32_t demo_last_fps  = 0;
static uint32_t demo_last_cnt  = 0;
static uint32_t demo_fps       = 0;


void demoScreenTitle()
{
  gfxClear(false);

  gfxRect(6, 6, gfxWidth() - 12, gfxHeight() - 12, 3, true);

  gfxTextCenter(60,  "ESP32-S3", 5, true);
  gfxTextCenter(120, "RGB LCD", 5, true);

  gfxFillRect(30, 190, gfxWidth() - 60, 4, true);

  gfxTextCenter(220, "320 x 960", 4, true);
  gfxTextCenter(280, "NO PSRAM", 3, true);
  gfxTextCenter(320, "1bpp CANVAS", 3, true);
  gfxTextCenter(360, "BOUNCE BUFFER", 3, true);

  gfxFillRect(30, 420, gfxWidth() - 60, 4, true);

  gfxTextCenter(460, "HELLO WORLD", 4, true);
  gfxTextCenter(520, "0123456789", 4, true);

  gfxFillRect(30, 580, gfxWidth() - 60, 4, true);

  gfxTextCenter(620, "TYPE IN SERIAL MONITOR", 2, true);
  gfxTextCenter(650, "TO WRITE YOUR OWN TEXT", 2, true);
  gfxTextCenter(690, "/help FOR COMMANDS", 2, true);
}


void demoScreenSizes()
{
  gfxClear(false);

  gfxText(4, 10, "FONT SIZE TEST", 3, true, false);
  gfxFillRect(4, 44, gfxWidth() - 8, 3, true);

  int y = 60;

  for (int s = 1; s <= 6; s++) {
    char buf[64];
    snprintf(buf, sizeof(buf), "size%d ABCDEFabcdef0123456789", s);

    // 화면 폭을 넘지 않도록 자른다
    const int max_cols = (gfxWidth() - 8) / (GLYPH_W * s);

    if (max_cols < (int)sizeof(buf) && max_cols >= 0) {
      buf[max_cols] = '\0';
    }

    gfxText(4, y, buf, s, true, false);
    y += GLYPH_H * s + 20;
  }

  // 반전(흰 바탕 검은 글씨) 표시
  gfxFillRect(4, y + 10, gfxWidth() - 8, GLYPH_H * 4 + 16, true);
  gfxText(12, y + 18, "INVERTED", 4, false, false);
}


void demoScreenAscii()
{
  gfxClear(false);

  gfxText(4, 10, "ASCII 0x20-0x7E", 3, true, false);
  gfxFillRect(4, 44, gfxWidth() - 8, 3, true);

  const int size = 3;
  const int cols = gfxWidth() / (GLYPH_W * size);

  int x = 4;
  int y = 60;

  for (int c = 0x20; c <= 0x7E; c++) {
    gfxChar(x, y, (char)c, size, true, false);

    x += GLYPH_W * size;

    if ((c - 0x20 + 1) % cols == 0) {
      x = 4;
      y += GLYPH_H * size + 4;
    }
  }
}


void demoScreenStats()
{
  gfxClear(false);

  gfxText(4, 10, "LIVE STATS", 3, true, false);
  gfxFillRect(4, 44, gfxWidth() - 8, 3, true);

  char buf[48];
  int y = 64;

  snprintf(buf, sizeof(buf), "up   %lus", (unsigned long)(millis() / 1000));
  gfxText(4, y, buf, 3, true, false);
  y += 34;

  snprintf(buf, sizeof(buf), "heap %luk", (unsigned long)(ESP.getFreeHeap() / 1024));
  gfxText(4, y, buf, 3, true, false);
  y += 34;

  snprintf(buf, sizeof(buf), "isr  %lu", (unsigned long)bounce_count);
  gfxText(4, y, buf, 3, true, false);
  y += 34;

  snprintf(buf, sizeof(buf), "fps  %lu", (unsigned long)demo_fps);
  gfxText(4, y, buf, 3, true, false);
  y += 34;

  snprintf(buf, sizeof(buf), "rot  %u", gfx_rotation);
  gfxText(4, y, buf, 3, true, false);
  y += 48;

  gfxText(4, y, "TYPE IN SERIAL", 2, true, false);
  y += 24;
  gfxText(4, y, "TO WRITE HERE", 2, true, false);
}


void runDemo()
{
  const uint32_t now = millis();

  // 1초마다 fps 갱신 (프레임당 콜백 48회)
  if (now - demo_last_fps >= 1000) {
    const uint32_t c = bounce_count;
    demo_fps      = (c - demo_last_cnt) / (CANVAS_PIXELS / BOUNCE_BUFFER_PIXELS);
    demo_last_cnt = c;
    demo_last_fps = now;

    if (demo_screen == 3) {
      demoScreenStats();
    }
  }

  if (now - demo_last_ms < 4000) return;

  demo_last_ms = now;
  demo_screen  = (demo_screen + 1) & 3;

  switch (demo_screen) {
    case 0: demoScreenTitle();  break;
    case 1: demoScreenSizes();  break;
    case 2: demoScreenAscii();  break;
    case 3: demoScreenStats();  break;
  }

  Serial.printf("demo screen %d\n", demo_screen);
}


// ==========================================================
// 기하 진단용 테스트 패턴
//
// 특히 /t 1 (전체 흰색) 이 결정적이다.
//   화면 전체가 하얗다        -> 캔버스 -> 화면 매핑 정상
//   위 절반만 하얗고 아래 검정 -> pos_px 가 픽셀이 아닌 바이트 단위로 증가
// ==========================================================
void testPattern(int n)
{
  demo_mode     = false;
  console_count = 0;

  const int W = gfxWidth();
  const int H = gfxHeight();

  switch (n) {
    case 0:   // 전체 검정
      gfxClear(false);
      break;

    case 1:   // 전체 흰색  <-- 핵심 판별 패턴
      gfxClear(true);
      break;

    case 2:   // 위 절반 흰색 / 아래 절반 검정
      gfxClear(false);
      gfxFillRect(0, 0, W, H / 2, true);
      break;

    case 3:   // 왼쪽 절반 흰색 / 오른쪽 절반 검정
      gfxClear(false);
      gfxFillRect(0, 0, W / 2, H, true);
      break;

    case 4:   // 테두리 + 중앙 십자 + 좌상단 큰 사각 + 우하단 작은 사각
      gfxClear(false);
      gfxRect(0, 0, W, H, 4, true);
      gfxFillRect(0, H / 2 - 2, W, 4, true);
      gfxFillRect(W / 2 - 2, 0, 4, H, true);
      gfxFillRect(10, 10, 80, 80, true);
      gfxFillRect(W - 50, H - 50, 40, 40, true);
      break;

    case 5:   // 가로 줄무늬 (40px 주기, 20px 흰색)
      gfxClear(false);
      for (int y = 0; y < H; y += 40) gfxFillRect(0, y, W, 20, true);
      break;

    case 6:   // 세로 줄무늬 (40px 주기, 20px 흰색)
      gfxClear(false);
      for (int x = 0; x < W; x += 40) gfxFillRect(x, 0, 20, H, true);
      break;

    case 7:   // 위/중앙/아래 큰 글씨
      gfxClear(false);
      gfxText(4, 0,          "TOP",    6, true, false);
      gfxText(4, H / 2 - 24, "MIDDLE", 6, true, false);
      gfxText(4, H - 48,     "BOTTOM", 6, true, false);
      break;

    default:
      Serial.println("pattern 0-7");
      return;
  }

  Serial.printf("pattern %d drawn (%d x %d)\n", n, W, H);
}


// ==========================================================
// ISR 트레이스 출력
// ==========================================================
void printTrace()
{
  isr_max_pos = 0;
  trace_idx   = 0;          // 기록 시작

  delay(300);               // 몇 프레임 지나가길 기다림

  const int cnt = trace_idx;

  Serial.println();
  Serial.println("---- bounce ISR trace ----");
  Serial.printf("frame = %d x %d = %d px, bounce = %d px\n",
                LCD_WIDTH, LCD_HEIGHT, CANVAS_PIXELS, BOUNCE_BUFFER_PIXELS);
  Serial.printf("기대: pos_px 가 %d 씩 증가, len_bytes = %d\n",
                BOUNCE_BUFFER_PIXELS, BOUNCE_BUFFER_PIXELS * 2);

  for (int i = 0; i < cnt && i < TRACE_N; i++) {
    const int d = (i > 0) ? (trace_pos[i] - trace_pos[i - 1]) : 0;
    Serial.printf("  [%2d] pos_px=%7d  len_bytes=%6d  delta=%7d\n",
                  i, trace_pos[i], trace_len[i], d);
  }

  Serial.printf("max pos_px seen : %lu  (frame pixels = %d)\n",
                (unsigned long)isr_max_pos, CANVAS_PIXELS);
  Serial.printf("pos_mode        : %d (0=pos_px 1=자체카운터 2=pos_px/2)\n", pos_mode);
  Serial.printf("ISR cycles      : last=%lu max=%lu (240MHz, 예산 %d cycles)\n",
                (unsigned long)isr_cycles_last,
                (unsigned long)isr_cycles_max,
                (int)(240000000.0 * BOUNCE_LINES *
                      (LCD_WIDTH + 10 + cfg_hbp + cfg_hfp) /
                      (double)pclk_hz_current));
  Serial.println("--------------------------");
}


// ==========================================================
// RGB565 변환
// ==========================================================
uint16_t rgb565(uint8_t r, uint8_t g, uint8_t b)
{
  return (uint16_t)(((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3));
}


// ==========================================================
// 시리얼 명령 처리
// ==========================================================
void printHelp()
{
  Serial.println();
  Serial.println("---- commands ----");
  Serial.println("<text>      : 화면에 한 줄 출력");
  Serial.println("/help       : 도움말");
  Serial.println("/demo       : 데모 화면 순환 on/off");
  Serial.println("/clear      : 화면 지우기");
  Serial.println("/size N     : 글자 크기 1-8");
  Serial.println("/rot N      : 회전 0-3 (0=세로 320x960, 1/3=가로 960x320)");
  Serial.println("/fg RRGGBB  : 글자색 (예: /fg 00FF00)");
  Serial.println("/bg RRGGBB  : 배경색");
  Serial.println("/inv        : 글자색 <-> 배경색 교환");
  Serial.println("/big <text> : 큰 글씨 한 줄 가운데 정렬");
  Serial.println("/info       : 상태 출력");
  Serial.println("--- 진단 ---");
  Serial.println("/t N        : 테스트 패턴 0-7 (1 = 전체 흰색, 핵심)");
  Serial.println("/trace      : ISR 이 받는 pos_px / len_bytes 실측");
  Serial.println("/posmode N  : 0=pos_px그대로(기본) 1=자체카운터 2=pos_px/2");
  Serial.println("/init N     : 패널 재초기화 0=최소 1=A 2=B 3=C(기본, 320x960 bar)");
  Serial.println("/pclk N     : 픽셀클럭 N MHz (6-32, 기본 16)");
  Serial.println("/lines N    : LNESET 라인 수 바꿔 재초기화 (기본 960, 시험용 480)");
  Serial.println("/porch H V  : RGB 백포치 조절+패널 재생성 (기본 HBP=30 VBP=14)");
  Serial.println("/edge N     : PCLK edge 0=상승 1=하강 후 RGB 재생성 (기본 1)");
  Serial.println("/view N     : 0/1=320x960@col80 기본 / '/view W H PX0' 직접 지정");
  Serial.println("------------------");
}


void printInfo()
{
  Serial.printf("rotation   : %u (%d x %d)\n", gfx_rotation, gfxWidth(), gfxHeight());
  Serial.printf("view       : %d x %d @col%d (전체 %d x %d)\n",
                view_w, view_h, view_px0, LCD_WIDTH, LCD_HEIGHT);
  Serial.printf("text size  : %d (%d cols x %d rows)\n",
                console_size, consoleCols(), consoleRows());
  Serial.printf("fg / bg    : 0x%04X / 0x%04X\n", fg_color, bg_color);
  Serial.printf("demo mode  : %s\n", demo_mode ? "on" : "off");
  Serial.printf("bounce isr : %lu (~%lu fps)\n",
                (unsigned long)bounce_count, (unsigned long)demo_fps);
  Serial.printf("free heap  : %u bytes\n", ESP.getFreeHeap());
  Serial.printf("canvas     : %s (%d bytes)\n",
                canvas ? "ok" : "FAILED", CANVAS_BYTES);
  Serial.printf("pos_mode   : %d\n", pos_mode);
  Serial.printf("panel init : %d (%s)\n", panel_init_variant,
                initVariantName(panel_init_variant));
  Serial.printf("pclk       : %lu Hz (~%.1f fps), edge=%u (%s)\n",
                (unsigned long)pclk_hz_current, fpsNow(), cfg_pneg,
                cfg_pneg ? "falling" : "rising");
  Serial.printf("porch      : HBP %lu / HFP %lu / VBP %lu / VFP %lu\n",
                (unsigned long)cfg_hbp, (unsigned long)cfg_hfp,
                (unsigned long)cfg_vbp, (unsigned long)cfg_vfp);
  Serial.printf("lneset     : %u lines\n", lneset_lines);
  Serial.printf("max pos_px : %lu (frame = %d px)\n",
                (unsigned long)isr_max_pos, CANVAS_PIXELS);
  Serial.printf("ISR cycles : last=%lu max=%lu\n",
                (unsigned long)isr_cycles_last,
                (unsigned long)isr_cycles_max);
}


void handleCommand(char *line)
{
  // "/명령 인자" 분리
  char *arg = strchr(line, ' ');

  if (arg) {
    *arg = '\0';
    arg++;
  }

  if (strcmp(line, "/help") == 0) {
    printHelp();
  }
  else if (strcmp(line, "/info") == 0) {
    printInfo();
  }
  else if (strcmp(line, "/demo") == 0) {
    demo_mode = !demo_mode;

    if (demo_mode) {
      demo_last_ms = 0;
    } else {
      consoleClear();
    }

    Serial.printf("demo mode %s\n", demo_mode ? "on" : "off");
  }
  else if (strcmp(line, "/clear") == 0) {
    demo_mode = false;
    consoleClear();
    Serial.println("cleared");
  }
  else if (strcmp(line, "/size") == 0 && arg) {
    int s = atoi(arg);

    if (s >= 1 && s <= 8) {
      console_size = s;
      demo_mode = false;
      consoleRedraw();
      Serial.printf("size %d (%d cols x %d rows)\n",
                    s, consoleCols(), consoleRows());
    } else {
      Serial.println("size 1-8");
    }
  }
  else if (strcmp(line, "/rot") == 0 && arg) {
    gfxSetRotation((uint8_t)atoi(arg));
    demo_mode = false;
    consoleRedraw();
    Serial.printf("rotation %u (%d x %d)\n",
                  gfx_rotation, gfxWidth(), gfxHeight());
  }
  else if ((strcmp(line, "/fg") == 0 || strcmp(line, "/bg") == 0) && arg) {
    const uint32_t v = strtoul(arg, nullptr, 16);

    const uint16_t c = rgb565((uint8_t)(v >> 16),
                              (uint8_t)(v >> 8),
                              (uint8_t)v);

    if (line[1] == 'f') {
      fg_color = c;
    } else {
      bg_color = c;
    }

    Serial.printf("%s = 0x%04X\n", line, c);
  }
  else if (strcmp(line, "/inv") == 0) {
    const uint16_t t = fg_color;
    fg_color = bg_color;
    bg_color = t;

    Serial.printf("fg 0x%04X / bg 0x%04X\n", fg_color, bg_color);
  }
  else if (strcmp(line, "/t") == 0 && arg) {
    testPattern(atoi(arg));
  }
  else if (strcmp(line, "/trace") == 0) {
    printTrace();
  }
  else if (strcmp(line, "/posmode") == 0 && arg) {
    const int m = atoi(arg);

    if (m >= 0 && m <= 2) {
      pos_mode = m;
      Serial.printf("pos_mode = %d (%s)\n", m,
                    m == 0 ? "pos_px 그대로"
                  : m == 1 ? "자체 카운터"
                           : "pos_px / 2");
    } else {
      Serial.println("posmode 0-2");
    }
  }
  else if (strcmp(line, "/init") == 0 && arg) {
    const int v = atoi(arg);

    if (v >= 0 && v <= 3) {
      if (!applyPanelSetup((uint8_t)v)) {
        Serial.println("RGB re-init failed!");
      }
    } else {
      Serial.println("init 0(minimal) 1(A) 2(B) 3(C=bar 실덤프)");
    }
  }
  else if (strcmp(line, "/pclk") == 0 && arg) {
    const int mhz = atoi(arg);

    if (mhz >= 6 && mhz <= 32) {
      const esp_err_t r =
        esp_lcd_rgb_panel_set_pclk(panel_handle, (uint32_t)mhz * 1000000u);

      if (r == ESP_OK) {
        pclk_hz_current = (uint32_t)mhz * 1000000u;
        Serial.printf("pclk = %d MHz (~%.1f fps)\n", mhz, fpsNow());
      } else {
        Serial.printf("set_pclk failed: %s\n", esp_err_to_name(r));
      }
    } else {
      Serial.println("pclk 6-32 (MHz)");
    }
  }
  else if (strcmp(line, "/edge") == 0 && arg) {
    const int e = atoi(arg);
    if (e == 0 || e == 1) {
      cfg_pneg = (uint8_t)e;
      Serial.printf("PCLK edge = %d (%s)\n", e, e ? "falling" : "rising");
      if (!applyPanelSetup(panel_init_variant)) {
        Serial.println("RGB re-init failed!");
      }
    } else {
      Serial.println("edge 0-1");
    }
  }
  else if (strcmp(line, "/view") == 0 && arg) {
    int a = 0, b = 0, c = 0;
    const int n = sscanf(arg, "%d %d %d", &a, &b, &c);

    if (n == 1 && (a == 0 || a == 1)) {   // D450C2505V0 기본 visible 영역
      view_px0 = LCD_VISIBLE_X0;
      view_w   = LCD_VISIBLE_WIDTH;
      view_h   = LCD_HEIGHT;
    } else if (n == 3 &&
               a >= 32 && c >= 0 && a + c <= LCD_WIDTH &&
               b >= 32 && b <= LCD_HEIGHT) {   // /view W H PX0 : 직접 지정
      view_w   = a;
      view_h   = b;
      view_px0 = c;
    } else {
      Serial.println("usage: /view 0 | /view 1 | /view W H PX0 (기본: 320 960 80)");
      return;
    }

    demo_mode = false;
    consoleClear();
    Serial.printf("view = %d x %d @col%d (그리기 영역 %d x %d)\n",
                  view_w, view_h, view_px0, gfxWidth(), gfxHeight());
  }
  else if (strcmp(line, "/porch") == 0 && arg) {
    int h = 0, v = 0;

    if (sscanf(arg, "%d %d", &h, &v) == 2 &&
        h >= 1 && h <= 200 && v >= 1 && v <= 100) {
      cfg_hbp = (uint32_t)h;
      cfg_vbp = (uint32_t)v;

      if (applyPanelSetup(panel_init_variant)) {
        Serial.printf("porch HBP=%lu VBP=%lu (~%.1f fps)\n",
                      (unsigned long)cfg_hbp, (unsigned long)cfg_vbp, fpsNow());
      } else {
        Serial.println("RGB re-init failed! /porch 로 다른 값 시도");
      }
    } else {
      Serial.println("usage: /porch HBP VBP  (예: /porch 40 7)");
    }
  }
  else if (strcmp(line, "/lines") == 0 && arg) {
    const int n = atoi(arg);

    if (n >= 64 && n <= 2048 && (n % 8) == 0) {
      lneset_lines = (uint16_t)n;
      applyPanelSetup(panel_init_variant);
    } else {
      Serial.println("lines: 64-2048, 8의 배수 (예: 960, 480, 854)");
    }
  }
  else if (strcmp(line, "/big") == 0 && arg) {
    demo_mode = false;
    gfxClear(false);
    gfxTextCenter(gfxHeight() / 2 - GLYPH_H * 5 / 2, arg, 5, true);
    Serial.printf("big: %s\n", arg);
  }
  else {
    Serial.printf("unknown command: %s (try /help)\n", line);
  }
}


void handleSerial()
{
  static char buf[128];
  static int  len = 0;

  while (Serial.available()) {
    const char c = (char)Serial.read();

    if (c == '\r') continue;

    if (c == '\n') {
      buf[len] = '\0';

      if (len > 0) {
        if (buf[0] == '/') {
          handleCommand(buf);
        } else {
          if (demo_mode) {
            demo_mode = false;
            consoleClear();
          }

          consolePush(buf);
          Serial.printf("> %s\n", buf);
        }
      }

      len = 0;
      continue;
    }

    if (len < (int)sizeof(buf) - 1) {
      buf[len++] = c;
    }
  }
}


// ==========================================================
// RGB 패널 해제 (포치 변경 시 재생성용)
// ==========================================================
void deinitRGBPanel()
{
  if (panel_handle != nullptr) {
    esp_lcd_panel_del(panel_handle);
    panel_handle = nullptr;
  }
}


// ==========================================================
// 패널 전체 재설정 — 부팅과 동일한 순서를 보장한다:
//   RGB 정지 → HW 리셋 + SPI 초기화 → RGB 재시작
//
// RGB 가 도는 중간에 SPI 초기화만 다시 하면 게이트 동기가 임의 위상으로
// 잡혀서 실행할 때마다 화면 위치가 달라진다 (실측: §9.10). 반드시 이 순서.
// ==========================================================
bool applyPanelSetup(uint8_t variant)
{
  deinitRGBPanel();
  runPanelInit(variant);
  return initializeRGBPanel();
}


// ==========================================================
// RGB 패널 초기화
// ==========================================================
bool initializeRGBPanel()
{
  esp_lcd_rgb_panel_config_t config = {};

  config.clk_src = LCD_CLK_SRC_DEFAULT;

  // 픽셀 클럭 (기본 10MHz; /pclk 명령으로 런타임 변경)
  config.timings.pclk_hz = pclk_hz_current;

  config.timings.h_res = LCD_WIDTH;
  config.timings.v_res = LCD_HEIGHT;

  // 임시 RGB 타이밍
  config.timings.hsync_pulse_width  = 10;
  config.timings.hsync_back_porch   = cfg_hbp;
  config.timings.hsync_front_porch  = cfg_hfp;

  config.timings.vsync_pulse_width  = 10; // vendor-tested panel timing
  config.timings.vsync_back_porch   = cfg_vbp;
  config.timings.vsync_front_porch  = cfg_vfp;

  config.timings.flags.hsync_idle_low  = 0;
  config.timings.flags.vsync_idle_low  = 0;
  config.timings.flags.de_idle_high    = 0;
  config.timings.flags.pclk_active_neg = cfg_pneg;
  config.timings.flags.pclk_idle_high  = 0;

  // ESP32-S3에서 RGB565, 16비트 출력
  config.data_width = 16;

  config.hsync_gpio_num = LCD_HSYNC;
  config.vsync_gpio_num = LCD_VSYNC;
  config.de_gpio_num    = LCD_DE;
  config.pclk_gpio_num  = LCD_PCLK;
  config.disp_gpio_num  = -1;

  /*
    ESP32 RGB565 데이터 순서

    D0~D4   = Blue
    D5~D10  = Green
    D11~D15 = Red
  */

  // Blue: LCD B1~B5
  config.data_gpio_nums[0] = 5;
  config.data_gpio_nums[1] = 45;
  config.data_gpio_nums[2] = 48;
  config.data_gpio_nums[3] = 47;
  config.data_gpio_nums[4] = 21;

  // Green: LCD G0~G5
  config.data_gpio_nums[5]  = 14;
  config.data_gpio_nums[6]  = 13;
  config.data_gpio_nums[7]  = 12;
  config.data_gpio_nums[8]  = 11;
  config.data_gpio_nums[9]  = 10;
  config.data_gpio_nums[10] = 9;

  // Red: LCD R1~R5
  config.data_gpio_nums[11] = 46;
  config.data_gpio_nums[12] = 3;
  config.data_gpio_nums[13] = 8;
  config.data_gpio_nums[14] = 18;
  config.data_gpio_nums[15] = 17;

  // PSRAM과 전체 프레임버퍼를 사용하지 않음
  config.flags.no_fb       = 1;
  config.flags.fb_in_psram = 0;
  config.flags.double_fb   = 0;

  config.bounce_buffer_size_px = BOUNCE_BUFFER_PIXELS;
  config.dma_burst_size = 64;

  Serial.printf(
    "Free heap before RGB panel: %u bytes\n",
    ESP.getFreeHeap()
  );

  esp_err_t result = esp_lcd_new_rgb_panel(
    &config,
    &panel_handle
  );

  if (result != ESP_OK) {
    Serial.printf(
      "esp_lcd_new_rgb_panel failed: %s\n",
      esp_err_to_name(result)
    );
    return false;
  }

  Serial.println("RGB panel object created");

  esp_lcd_rgb_panel_event_callbacks_t callbacks = {};

  callbacks.on_bounce_empty = fillBounceBuffer;

  result = esp_lcd_rgb_panel_register_event_callbacks(
    panel_handle,
    &callbacks,
    nullptr
  );

  if (result != ESP_OK) {
    Serial.printf(
      "register callbacks failed: %s\n",
      esp_err_to_name(result)
    );
    return false;
  }

  Serial.println("Bounce callback registered");

  result = esp_lcd_panel_reset(panel_handle);

  if (result != ESP_OK) {
    Serial.printf(
      "panel reset failed: %s\n",
      esp_err_to_name(result)
    );
    return false;
  }

  result = esp_lcd_panel_init(panel_handle);

  if (result != ESP_OK) {
    Serial.printf(
      "panel init failed: %s\n",
      esp_err_to_name(result)
    );
    return false;
  }

  Serial.println("RGB panel started");
  // Vendor panel stays inverted/dark without this delayed command on some boards.
  // Schedule after RGB DMA has been running for >=2 seconds.
  inv_fix_at = (panel_init_variant == 5 || panel_init_variant == 8) ? millis() + 2000 : 0;

  return true;
}


// ==========================================================
// 캔버스 할당
//
// ISR 에서 접근하므로 반드시 내부 SRAM(MALLOC_CAP_INTERNAL)이어야 한다.
// ==========================================================
bool allocateCanvas()
{
  Serial.printf(
    "Largest internal block before canvases: %u bytes\n",
    heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)
  );

  canvas = (uint8_t *)heap_caps_malloc(
    CANVAS_BYTES,
    MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT
  );

  canvas_front = (uint8_t *)heap_caps_malloc(
    CANVAS_BYTES,
    MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT
  );

  // Vendor display_text.ino succeeds with one 48KB internal canvas.
  // Keep existing double-buffer mode when memory permits; fall back to single
  // instead of preventing boot on a no-PSRAM PCB. Single mode may briefly tear.
  if (canvas == nullptr) {
    Serial.printf("[LCD] canvas alloc FAILED (%d bytes)\n", CANVAS_BYTES);
    if (canvas_front != nullptr) { heap_caps_free(canvas_front); canvas_front = nullptr; }
    return false;
  }
  if (canvas_front == nullptr) {
    canvas_front = canvas;
    canvas_single_buffer = true;
    Serial.println("[LCD] using SINGLE canvas (limited RAM): potential redraw tearing");
  } else {
    canvas_single_buffer = false;
    Serial.println("[LCD] using DOUBLE canvas frame-swap");
  }

  memset(canvas, 0x00, CANVAS_BYTES);
  if (!canvas_single_buffer) memset(canvas_front, 0x00, CANVAS_BYTES);
  Serial.printf("[LCD] canvas ready back=%p front=%p bytes=%d\n", canvas, canvas_front, CANVAS_BYTES);

  return true;
}



// ==========================================================
// Rack Shelf Label application layer
// - Raspberry Pi rack label GUI -> ESP32-S3 LCD port
// - MQTT label/heartbeat topics are compatible with the supplied PC controller
// - Rotary encoder: rotate = focus next/previous button, press = click
// ==========================================================

// ---------------- Network / MQTT ----------------
// Configure Wi-Fi for the installation; avoid fixed IP conflicts across 12 cells.
#define ERACK_WIFI_USE_DHCP 1  // 1 DHCP (recommended); 0 use fixed address below
static const char *WIFI_SSID     = "";
static const char *WIFI_PASSWORD = "";
// NVS overrides these legacy fallback credentials after successful on-device JOIN.
// Never display passwords in serial logs or on screen unless SHOW is selected.
static String rackWifiSavedSsid;
static String rackWifiSavedPass;
static String rackWifiTargetSsid;
static String rackWifiTargetPass;
static void rackLoadWiFiCredentials() {
  Preferences p;
  if (p.begin("erackwifi", true)) {
    rackWifiSavedSsid=p.getString("ssid", "");
    rackWifiSavedPass=p.getString("pass", "");
    p.end();
  }
  rackWifiTargetSsid=rackWifiSavedSsid.length()?rackWifiSavedSsid:String(WIFI_SSID);
  rackWifiTargetPass=rackWifiSavedSsid.length()?rackWifiSavedPass:String(WIFI_PASSWORD);
}
static bool rackSaveWiFiCredentials(const String &ssid, const String &pass) {
  Preferences p;
  if (!p.begin("erackwifi", false)) return false;
  bool a=p.putString("ssid",ssid)==ssid.length();
  bool b=p.putString("pass",pass)==pass.length();
  p.end();
  return a && b;
}

// Last attempted passwords are separate from the active/recovery credentials.
// Six bounded NVS slots; a failed JOIN must never overwrite erackwifi/ssid or pass.
// Record layout: 33 bytes SSID + 64 bytes password (both NUL terminated).
static const uint8_t RACK_WIFI_HISTORY_SLOTS=6;
static bool rackWifiHistoryRead(const String &ssid, String &pass) {
  Preferences p;
  if(p.begin("wifiattempt",true)) {
    for(uint8_t i=0;i<RACK_WIFI_HISTORY_SLOTS;i++) {
      char key[]={'a','p',static_cast<char>('0'+i),0};
      char record[97]={0};
      if(p.getBytesLength(key)!=sizeof(record) || p.getBytes(key,record,sizeof(record))!=sizeof(record)) continue;
      if(record[32]!=0 || record[96]!=0) continue;
      if(ssid==record && record[33]!=0) {pass=record+33;p.end();return true;}
    }
    p.end();
  }
  // Existing successful or provisioned network also offers USE SAVED.
  if(ssid.length() && ssid==rackWifiTargetSsid && rackWifiTargetPass.length()) {
    pass=rackWifiTargetPass;return true;
  }
  return false;
}
static bool rackWifiHistorySave(const String &ssid,const String &pass) {
  if(!ssid.length() || ssid.length()>32 || !pass.length() || pass.length()>63) return false;
  Preferences p;
  if(!p.begin("wifiattempt",false)) return false;
  int slot=-1, empty=-1;
  for(uint8_t i=0;i<RACK_WIFI_HISTORY_SLOTS;i++) {
    char key[]={'a','p',static_cast<char>('0'+i),0};
    char record[97]={0};
    if(p.getBytesLength(key)!=sizeof(record) || p.getBytes(key,record,sizeof(record))!=sizeof(record) || record[32]!=0 || record[96]!=0) {
      if(empty<0) empty=i;
      continue;
    }
    if(ssid==record) {
      if(pass==record+33) {p.end();return true;} // no extra flash write on retry
      slot=i;break;
    }
  }
  bool evict=false;
  if(slot<0) {
    slot=empty;
    if(slot<0) {slot=p.getUChar("next",0)%RACK_WIFI_HISTORY_SLOTS;evict=true;}
  }
  char key[]={'a','p',static_cast<char>('0'+slot),0};
  char record[97]={0};
  memcpy(record,ssid.c_str(),ssid.length());
  memcpy(record+33,pass.c_str(),pass.length());
  bool ok=p.putBytes(key,record,sizeof(record))==sizeof(record);
  if(ok && evict) p.putUChar("next",(slot+1)%RACK_WIFI_HISTORY_SLOTS);
  p.end();return ok;
}

// Fixed ESP32 address. Gateway/subnet assume the rack network is 192.168.2.0/24
// with router/gateway at 192.168.2.1. If that gateway differs, change only WIFI_GATEWAY.
static IPAddress WIFI_LOCAL_IP(192, 168, 2, 200);
static IPAddress WIFI_GATEWAY (192, 168, 2, 1);
static IPAddress WIFI_SUBNET  (255, 255, 255, 0);
static IPAddress WIFI_DNS1    (192, 168, 2, 1);

static const char *MQTT_BROKER = "192.168.2.136";
static const uint16_t MQTT_PORT = 1883;

// MQTT topics follow the locally configured shelf ID (for example A01/B12).
// They are rebuilt whenever SHELF ID is saved in Settings.
static String rackTopicLabel     = "rack/A01/label";
static String rackTopicHeartbeat = "rack/A01/heartbeat";
static String rackTopicConfig    = "rack/A01/config";

WiFiClient rackWifiClient;
PubSubClient rackMqtt(rackWifiClient);

// ---------------- Rotary encoder ----------------
// Exact GPIO numbers copied from the supplied ENCODER.ino.
// Keep these pin numbers unchanged for the current custom board.
#define CLK_PIN 37
#define DT_PIN  36
#define SW_PIN  35

// Laser reflection sensor inputs from the supplied board schematic.
// P2 / P3 are isolated through PC817 and arrive at ESP32-S3 IO19 / IO20.
// The optocoupler output is read with internal pull-down so OFF is a defined 0.
#define SENSOR1_PIN 19
#define SENSOR2_PIN 20

// Capacitive touch lines from the LCD connector / board schematic.
// P5: TP_INT -> IO16, TP_SDA -> IO15, TP_SCL -> IO7, TP_RESET -> IO6.
// P5 LCD connector: #35 TP-INT = IO16, #36 TP-SDA = IO15,
// #37 TP-SCL = IO7, #38 TP-RST = IO6, #39 TP-VCC = physical 3.3V.
// TP-VCC is externally powered: NEVER drive a GPIO as a substitute.
#define TOUCH_INT_PIN   16
#define TOUCH_SDA_PIN   15
#define TOUCH_SCL_PIN    7
#define TOUCH_RESET_PIN  6

// This FPC board may have only the ESP32-S3's weak internal I2C pull-ups.
// Match supplied touch test at 100kHz first; fall back to 50/20kHz.
// Keep TP_RST high and INT input to avoid resetting the LCD.
static const uint32_t TOUCH_I2C_HZ = 100000;
static const uint32_t TOUCH_I2C_FALLBACK_HZ = 50000;
static const uint32_t TOUCH_I2C_SAFE_HZ = 20000;
static const uint32_t TOUCH_POLL_MS = 30;
static const uint32_t TOUCH_RELEASE_STABLE_MS = 70;
static const uint32_t TOUCH_TAP_GUARD_MS = 120;

static const uint32_t SENSOR_POLL_MS = 10;
static const uint32_t SENSOR_STABLE_MS = 80;

// ENCODER.ino uses INPUT_PULLUP and detects rotation on the falling edge of CLK.
// Button is active LOW. The original 200 ms debounce interval is kept, but
// implemented without delay() so MQTT/LCD servicing keeps running.
static const uint32_t ENCODER_BUTTON_DEBOUNCE_MS = 200;
static int rackLastCLK = HIGH;

// ---------------- Label state ----------------

// RackLabelState moved to ErackSketchTypes.h


static RackLabelState labelState = {
  "A01",
  "WAITING",
  -1,
  "EA",
  false,
  0
};

static bool rackMqttOnline = false;
static bool rackHeartbeatPhase = false;
static bool rackHeartbeatDirty = false;
static uint32_t rackLastHeartbeatMs = 0;
static uint32_t rackLastHeartbeatBlinkMs = 0;
// The on-screen HB indicator is the LOCAL ESP32 alive animation (500 ms),
// independent of the MQTT broker and remote heartbeat packets.
// The rx count/age are kept separately for hbstatus diagnostics.
static constexpr uint32_t RACK_LOCAL_HB_TOGGLE_MS = 500;
static bool rackHeartbeatSelfTest = false;
static uint32_t rackHeartbeatSelfTestEndMs = 0;
static uint32_t rackHeartbeatRxCount = 0;
static uint32_t rackLastWifiAttemptMs = 0;
static uint32_t rackLastMqttAttemptMs = 0;
// v29 (N-07): one in-flight Wi-Fi association at a time. Avoid restarting
// an association every 5 seconds while an AP is still negotiating DHCP/WPA.
static bool rackWifiAttemptInProgress = false;
static uint32_t rackWifiAttemptStartedMs = 0;
static constexpr uint32_t RACK_WIFI_ASSOCIATION_TIMEOUT_MS = 18000;
static constexpr uint32_t RACK_WIFI_RETRY_DELAY_MS = 5000;

// MQTT TCP connect can block for seconds when the broker is offline.
// Keep that blocking operation off the Arduino loop task so SENSOR MODE,
// touch, encoder and LCD rendering continue at full speed even with no broker.
static volatile bool rackMqttConnectInProgress = false;
static volatile bool rackMqttConnectFinished = false;
static volatile bool rackMqttConnectSucceeded = false;
static volatile int rackMqttConnectState = 0;
static volatile bool rackMqttReconnectRequested = false;
static TaskHandle_t rackMqttConnectTaskHandle = nullptr;

static bool rackScreenDirty = true;
static uint32_t rackLcdDiagUntil = 0;
static uint32_t rackLcdDiagStart = 0;
static uint8_t rackLcdDiagMode = 0; // 0 idle, 1 six-color sweep, 2 fixed color, 3 QTY palette sweep
static uint8_t rackLcdDiagPattern = 0;


// ---------------- UI state ----------------

// RackScreen moved to ErackSketchTypes.h


static RackScreen rackScreen = RACK_SCREEN_MAIN;
static uint8_t rackSettingsPage = 0;
static uint32_t rackUiLastActivityMs = 0;
static const uint32_t RACK_SETTINGS_IDLE_MS = 30000; // factory default
static uint32_t rackSettingsIdleMs=RACK_SETTINGS_IDLE_MS, rackDraftSettingsIdleMs=RACK_SETTINGS_IDLE_MS;
static bool rackAutoCalActive=false, rackAutoCalOffered=false;
static uint8_t rackTouchMisses = 0;
static int rackFocusIndex = 0;
// Calibration is independent of the rack/WCS settings draft and is committed only by TOUCH SAVE.
static ErackCalTransform rackCalSaved{}, rackCalDraft{};
static bool rackCalSavedValid=false, rackCalDraftValid=false, rackCalChanged=false;
static bool rackCalVerifiedV2=false;
static uint8_t rackCalSavedIC=0, rackCalSavedAddr=0, rackCalDraftIC=0, rackCalDraftAddr=0;
static int rackCalSavedW=0,rackCalSavedH=0,rackCalSavedX=0,rackCalSavedY=0;
static int rackCalDraftW=0,rackCalDraftH=0,rackCalDraftX=0,rackCalDraftY=0;
static ErackCalPoint rackCalRaw[5],rackCalTarget[5];
static uint8_t rackCalIndex=0, rackCalRotation=0;
static uint32_t rackCalStarted=0,rackTouchTestLastDraw=0;
static int rackCalStartW=0,rackCalStartH=0,rackCalStartX=0,rackCalStartY=0;
static uint8_t rackCalStartIC=0,rackCalStartAddr=0;
static int rackTestX=-1,rackTestY=-1;
static uint16_t rackTestRawX=0,rackTestRawY=0;
static String rackCalMessage="TAP GRID TO TEST";
static void rackTouchToolsPress(int idx);
static void rackTouchCalCancel();
static void rackTouchCalLoad();
static void rackTouchCalSample(uint16_t rawX,uint16_t rawY);
static bool rackTouchCalMatches();
static bool rackSettingsEditing = false;
// On-device Wi-Fi provisioning UI: async scan, paginated SSID list and masked keyboard.
static const int RACK_WIFI_APS_PER_PAGE = 8;
static const int RACK_WIFI_KEY_COUNT = 39; // 30 character keys + 9 action buttons
static bool rackWifiScanRequested=false, rackWifiScanning=false;
static int rackWifiApCount=0, rackWifiApPage=0;
static bool rackWifiJoinRequested=false, rackWifiJoining=false;
static uint32_t rackWifiJoinStartMs=0;
static String rackWifiSelectedSsid, rackWifiTypedPass, rackWifiJoinMessage="SELECT WIFI";
static bool rackWifiSelectedOpen=false, rackWifiPassVisible=false;
static uint32_t rackWifiShowSince=0;
static bool rackWifiChoosingSaved=false;
static bool rackWifiAttemptRemembered=false;
static uint8_t rackWifiKeyMode=0; // 0 lower, 1 upper, 2 digits, 3 symbols
static const uint32_t RACK_WIFI_JOIN_TIMEOUT_MS=20000;

static uint8_t rackSettingsEditPos = 0;

// Three UI modes in one firmware. Fresh NVS defaults to WCS; previously
// saved QTY/SENSOR/WCS selections are respected on boot.
// QTY: quantity screen. SENSOR: two laser inputs control the screen color.

// RackUiMode moved to ErackSketchTypes.h


static RackUiMode rackUiMode = RACK_UI_WCS;
static RackUiMode rackDraftUiMode = RACK_UI_WCS;

// WCS mode is display-only: the WCS makes all 3-second decisions and reads RFID.
// Only sensor edges/sync snapshots originate on the board.
static String rackWcsBroker = "192.168.2.189";
static uint16_t rackWcsPort = 11883;
static String rackWcsERackId = "ERX001";
static String rackWcsLocation = "R001-F1-C1";
static bool rackWcsTestInputs = false;
static uint8_t rackWcsTestBits = 0;
static String rackDraftWcsBroker = rackWcsBroker;
static uint16_t rackDraftWcsPort = 11883;
static String rackDraftWcsERackId = rackWcsERackId;
static String rackDraftWcsLocation = rackWcsLocation;
static bool rackDraftWcsTestInputs = false;
static uint8_t rackDraftWcsTestBits = 0;
static String rackWcsTopicStatus, rackWcsTopicSensor, rackWcsTopicDisplay, rackWcsTopicSync;
// Optional retained metadata is outside the WCS status/sensor/display contract.
static String rackWcsTopicInfo;
static bool rackWcsInfoSent = false;
// Set after a successful MQTT CONNECT, used by the optional /info diagnostic.
static String rackWcsConnectedClientId = "";
static String rackProvisionMac(); // forward declaration; same eFuse MAC used for USB commissioning
static String rackWcsState = "DISABLED", rackWcsRfid = "";
static bool rackWcsDisplayValid = false, rackWcsBlink = false, rackWcsBlinkBlack = false;
static uint32_t rackWcsBlinkSince = 0, rackWcsSeq = 0;
static uint8_t rackWcsLastReportedBits = 0;
static bool rackWcsReportInitialized = false;
static bool rackConnectWorkerUsesWcs = false;
ErackMqtt311 rackWcsMqtt;
static int rackWcsIpOctetEdit = 0;
static String rackWcsKeyBuffer;
static bool rackWcsKeyForPort = false;


// Stable laser states after a short anti-chatter filter.
static uint8_t rackSensorRawBits = 0;
static uint8_t rackSensorStableBits = 0;
static uint32_t rackSensorRawChangedMs[2] = {0, 0};
static uint32_t rackLastSensorPollMs = 0;

// Touch works in parallel with the rotary encoder. The driver probes the
// common controllers used on capacitive LCD assemblies so the encoder remains
// usable even if the exact CTP IC revision differs.
static RackTouchController rackTouchController = RACK_TOUCH_NONE;
static uint8_t rackTouchAddress = 0;
static ErackTapGate rackTapGate;
static uint16_t rackTouchActivityX = 0, rackTouchActivityY = 0;
static int rackLastGuiX=-1,rackLastGuiY=-1;
static uint32_t rackTouchAckFailures=0;

static uint32_t rackLastTouchPollMs = 0;
static uint32_t rackLastTouchTapMs = 0;
// Auto-retry a few times if the touch IC was not ready when the LCD booted.
// Do not reset a responding controller in the normal UI loop.
static uint32_t rackTouchLastInitMs = 0;
static uint8_t rackTouchReprobeAttempts = 0;
static const uint8_t RACK_TOUCH_MAX_AUTO_REPROBES = 3;
static const uint32_t RACK_TOUCH_REPROBE_MS = 10000;
static bool rackTouchWireStarted = false;
// Confirmed P5 connection from supplied board pin map.
// Always use SDA=15, SCL=7; swapping pins is NOT part of normal recovery.
static int rackTouchActiveSdaPin = TOUCH_SDA_PIN;
static int rackTouchActiveSclPin = TOUCH_SCL_PIN;
static uint32_t rackTouchActiveI2cHz = TOUCH_I2C_HZ;
static uint8_t rackTouchUnrecognizedAddress = 0;
static uint8_t rackTouchConsecutiveReadErrors = 0;
static uint32_t rackTouchLastRecoveryMs = 0;
static const char *rackTouchControllerName();
static bool rackTouchDebug = false;
static uint32_t rackTouchDebugLastMs = 0;
static uint32_t rackTouchDetectedFrames = 0;
static uint32_t rackTouchTapCount = 0;
static uint32_t rackTouchReadFailures = 0;


// GT911 firmware/layout details discovered at runtime.
// GT911 touch status is at 0x814E and point #1 starts at 0x814F.
static uint16_t rackGt911Firmware = 0;
static uint16_t rackGt911Point1Reg = 0x814F;
static uint8_t rackGt911VendorId = 0;
static uint32_t rackGt911LastDiagMs = 0;
static uint8_t rackGt911LastStatus = 0xFF;
static int rackGt911LastInt = -1;

// Persistent display / LOT preferences.
// Every visible MAIN-screen text group has its own configurable size.
// Values are committed only by SAVE; Settings/Text Sizes operate on draft copies.
static uint8_t rackShelfTextSize          = 4;
static uint8_t rackLotLabelTextSize       = 3;
static uint8_t rackLotTextSize            = 7;
static uint8_t rackQtyLabelTextSize       = 3;
static uint8_t rackQtyTextSize            = 10;
static uint8_t rackUnitTextSize           = 2;
static uint8_t rackSensorStateTextSize    = 6;
static uint8_t rackSensorInfoTextSize     = 3;
static uint8_t rackMqttTextSize           = 2;
static uint8_t rackHbTextSize             = 2;
static uint8_t rackSettingsButtonTextSize = 3;
static uint8_t rackMenuTextSize           = 2;
// AUTO sizes all QTY/SENSOR/WCS main-screen text to its allocated rectangle.
// MANUAL uses stored per-text sizes, still fitting the 240-pixel-height LCD.
static bool rackAutoFit = true;
static bool rackDraftAutoFit = true;
static uint8_t rackWcsRfidTextSize = 10;
static uint8_t rackDraftWcsRfidTextSize = 10;
static bool rackShowSensorInfo = false;  // SENSOR mode: show/hide S1/S2 values on LCD.
static bool rackShowStatus = true;  // MQTT ONLINE + HB are always shown on the main page.

// Editable rack/shelf ID. Letter is A-Z; numeric part is 1..999.
// Display formatting uses a minimum width of two digits only:
//   1 -> 01, 9 -> 09, 99 -> 99, 100 -> 100, 999 -> 999.
// Therefore values are shown as A01..A99, then A100..A999 (never A001).
// The committed value also determines MQTT topics rack/<ID>/...
static char rackShelfLetter = 'A';
static uint16_t rackShelfNumber = 1;
static char rackDraftShelfLetter = 'A';
static uint16_t rackDraftShelfNumber = 1;

// Editable LOT ID components. Default example:
// S250-F-S-9-15-001
//   VER / REV / YEAR CODE / MONTH CODE / DAY / SEQUENCE
static char rackLotVersion[5] = "S250";
static char rackLotRevision = 'F';
static uint16_t rackLotYearFull = 2026;  // User edits the real year; LOT code is derived automatically.
static uint8_t rackLotMonth = 9;
static uint8_t rackLotDay = 15;
static uint16_t rackLotSequence = 1;

// Draft values are used only while an item is being edited.
// Encoder rotation changes these values immediately in PREVIEW, but does NOT
// change the committed MAIN-screen LOT ID / text sizes until SAVE is pressed.
static char rackDraftLotVersion[5] = "S250";
static char rackDraftLotRevision = 'F';
static uint16_t rackDraftLotYearFull = 2026;
static uint8_t rackDraftLotMonth = 9;
static uint8_t rackDraftLotDay = 15;
static uint16_t rackDraftLotSequence = 1;
static uint8_t rackDraftShelfTextSize          = 4;
static uint8_t rackDraftLotLabelTextSize       = 3;
static uint8_t rackDraftLotTextSize            = 7;
static uint8_t rackDraftQtyLabelTextSize       = 3;
static uint8_t rackDraftQtyTextSize            = 10;
static uint8_t rackDraftUnitTextSize           = 2;
static uint8_t rackDraftSensorStateTextSize    = 6;
static uint8_t rackDraftSensorInfoTextSize     = 3;
static uint8_t rackDraftMqttTextSize           = 2;
static uint8_t rackDraftHbTextSize             = 2;
static uint8_t rackDraftSettingsButtonTextSize = 3;
static uint8_t rackDraftMenuTextSize           = 2;
static bool rackDraftShowSensorInfo = false;
// Settings rotation is relative to the vendor-tested landscape rotation 3.
// 180 degree flip is rotation 1. Draft only changes on SAVE.
static bool rackRotate180 = true;  // v24: correct upside-down panel at first boot
static bool rackDraftRotate180 = true;

// Year-code rule from the supplied LOT example.
// 2011=A, 2012=B ... with I/O/Q/Z skipped, therefore 2026=S.
// This table covers 2011..2032.
static const char *LOT_YEAR_CODES = "ABCDEFGHJKLMNPRSTUVWXY";
static const uint16_t LOT_YEAR_FIRST = 2011;
static const uint16_t LOT_YEAR_LAST  = 2032;
static const char *LOT_EDIT_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";

// Main page follows the Raspberry Pi layout: one SETTINGS button.
static const UiButton MAIN_BUTTONS[] = {
  // Main screen SETTINGS button: bottom-right.
  {795, 268, 150, 40, "SETTINGS"}
};
static const int MAIN_BUTTON_COUNT = sizeof(MAIN_BUTTONS) / sizeof(MAIN_BUTTONS[0]);

// Settings: two pages with large buttons, preview only in edit mode.
// The first two rows edit DRAFT values only. SAVE commits all draft values to
// MAIN/NVS/MQTT; CANCEL discards every unsaved change and returns to MAIN.
static const UiButton SETTINGS_BUTTONS[] = {
  {15, 42, 225, 80, "SHELF ID"},
  {250, 42, 225, 80, "VERSION"},
  {485, 42, 225, 80, "REV"},
  {720, 42, 225, 80, "YEAR"},
  {15, 130, 225, 80, "MONTH"},
  {250, 130, 225, 80, "DAY"},
  {485, 130, 225, 80, "SEQ"},
  {15, 42, 225, 80, "UI MODE"},
  {250, 42, 225, 80, "SENSOR INFO"},
  {485, 42, 225, 80, "AUTO FIT"},
  {720, 42, 225, 80, "ALL TEXT SIZE"},
  {15, 130, 225, 80, "WCS CONFIG"},
  {250, 130, 225, 80, "WIFI CONFIG"},
  {485, 130, 225, 80, "ROTATE 180"},
  {330, 224, 300, 82, "SAVE"},
  {645, 224, 300, 82, "CANCEL"},
  {720, 130, 225, 80, "TOUCH TOOLS"},
  {15, 224, 300, 82, "MORE / BACK"},
  {720, 130, 225, 80, "AUTO EXIT"},
};
static const int SETTINGS_BUTTON_COUNT = sizeof(SETTINGS_BUTTONS) / sizeof(SETTINGS_BUTTONS[0]);
static bool rackSettingsButtonVisible(int i) {
  if (i==14 || i==15 || i==17) return true;
  return rackSettingsPage==0 ? (i>=7 && i<=13) || i==16 : (i>=0 && i<=6) || i==18;
}
static void rackSettingsSelectPageForFocus() {
  if((rackFocusIndex>=0 && rackFocusIndex<=6)||rackFocusIndex==18) rackSettingsPage=1;
  else if((rackFocusIndex>=7 && rackFocusIndex<=13)||rackFocusIndex==16) rackSettingsPage=0;
}
static const UiButton EDIT_BUTTONS[] = {
  {15,196,300,110,"-"}, {330,196,300,110,"OK"}, {645,196,300,110,"+"}
};

// Dedicated ALL-text-size page. Every visible text group can be adjusted independently.
// All values remain draft values until the parent
// Settings screen SAVE is pressed. BACK keeps the staged values.
// Dedicated WCS page: settings are staged until parent SETTINGS > SAVE.
static const UiButton WCS_SETTINGS_BUTTONS[] = {
 {15,132,225,80,"BROKER IP"}, {250,132,225,80,"PORT"},
 {485,132,225,80,"ERACK ID"}, {720,132,225,80,"LOCATION"},
 {15,222,225,84,"INPUT SOURCE"}, {250,222,225,84,"TEST SENSOR 1"},
 {485,222,225,84,"TEST SENSOR 2"}, {720,222,225,84,"BACK"}
};
static const int WCS_SETTINGS_BUTTON_COUNT=sizeof(WCS_SETTINGS_BUTTONS)/sizeof(WCS_SETTINGS_BUTTONS[0]);
static const UiButton WCS_KEY_BUTTONS[] = {
 {15,54,225,53,"1"},{250,54,225,53,"2"},{485,54,225,53,"3"},{720,54,225,53,"DEL"},
 {15,112,225,53,"4"},{250,112,225,53,"5"},{485,112,225,53,"6"},{720,112,225,53,"CLEAR"},
 {15,170,225,53,"7"},{250,170,225,53,"8"},{485,170,225,53,"9"},{720,170,225,53,"CANCEL"},
 {15,228,225,75,"0"},{250,228,695,75,"OK"}
};
static const int WCS_KEY_BUTTON_COUNT=sizeof(WCS_KEY_BUTTONS)/sizeof(WCS_KEY_BUTTONS[0]);

static const UiButton TEXT_SIZE_BUTTONS[] = {
  {15, 34, 225, 62, "SHELF"},
  {250, 34, 225, 62, "LOT LABEL"},
  {485, 34, 225, 62, "LOT VALUE"},
  {720, 34, 225, 62, "QTY LABEL"},
  {15, 102, 225, 62, "QTY VALUE"},
  {250, 102, 225, 62, "UNIT"},
  {485, 102, 225, 62, "SENSOR STATE"},
  {720, 102, 225, 62, "SENSOR INFO"},
  {15, 170, 225, 62, "MQTT"},
  {250, 170, 225, 62, "HB"},
  {485, 170, 225, 62, "SETTINGS BTN"},
  {720, 170, 225, 62, "MENU"},
  {15, 240, 460, 66, "WCS RFID"},
  {485, 240, 460, 66, "BACK"},
};
static const int TEXT_SIZE_BUTTON_COUNT = sizeof(TEXT_SIZE_BUTTONS) / sizeof(TEXT_SIZE_BUTTONS[0]);

// ---------------- LOT compose / staging helpers ----------------
static char rackYearCodeFromFull(uint16_t year)
{
  if (year < LOT_YEAR_FIRST || year > LOT_YEAR_LAST) return '?';
  return LOT_YEAR_CODES[year - LOT_YEAR_FIRST];
}

static uint16_t rackYearFromCode(char code)
{
  const char *p = strchr(LOT_YEAR_CODES, code);
  if (!p) return 2026;
  return LOT_YEAR_FIRST + (uint16_t)(p - LOT_YEAR_CODES);
}

static String rackMonthCodeValue(uint8_t month)
{
  if (month <= 9) return String(month);
  if (month == 10) return "X";
  if (month == 11) return "Y";
  return "Z";
}

static String rackComposeLotId(const char *version, char revision, uint16_t fullYear,
                               uint8_t month, uint8_t day, uint16_t sequence)
{
  char buf[48];
  String monthCode = rackMonthCodeValue(month);
  const char yearCode = rackYearCodeFromFull(fullYear);
  snprintf(buf, sizeof(buf), "%s-%c-%c-%s-%02u-%03u",
           version, revision, yearCode, monthCode.c_str(),
           (unsigned)day, (unsigned)sequence);
  return String(buf);
}

static String rackMonthCode()
{
  return rackMonthCodeValue(rackLotMonth);
}

static String rackCurrentLotId()
{
  return rackComposeLotId(rackLotVersion, rackLotRevision, rackLotYearFull,
                          rackLotMonth, rackLotDay, rackLotSequence);
}

static String rackPreviewLotId()
{
  // SETTINGS is a staged edit session: PREVIEW always reflects the draft.
  return rackComposeLotId(rackDraftLotVersion, rackDraftLotRevision, rackDraftLotYearFull,
                          rackDraftLotMonth, rackDraftLotDay, rackDraftLotSequence);
}

static String rackFormatShelfId(char letter, uint16_t number)
{
  if (letter < 'A' || letter > 'Z') letter = 'A';
  if (number < 1) number = 1;
  if (number > 999) number = 999;

  char buf[8];
  // %02u is a MINIMUM width, not a fixed width:
  // 1 -> 01, 99 -> 99, 100 -> 100.
  snprintf(buf, sizeof(buf), "%c%02u", letter, (unsigned)number);
  return String(buf);
}

static String rackCurrentShelfId()
{
  return rackFormatShelfId(rackShelfLetter, rackShelfNumber);
}

static String rackPreviewShelfId()
{
  return rackFormatShelfId(rackDraftShelfLetter, rackDraftShelfNumber);
}

static void rackUpdateWcsTopics()
{
  const String base="erack/board/" + rackWcsERackId + "/" + rackWcsLocation;
  rackWcsTopicStatus=base+"/status";
  rackWcsTopicInfo=base+"/info";
  rackWcsTopicSensor=base+"/sensor";
  rackWcsTopicDisplay=base+"/display";
  rackWcsTopicSync=base+"/sync";
}

static bool rackWcsValidId(const String &v)
{
  if (v.length()<1 || v.length()>64) return false;
  for (unsigned i=0;i<v.length();++i) {
    char c=v[i];
    if (!((c>='A' && c<='Z') || (c>='0' && c<='9') || c=='-' || c=='_')) return false;
  }
  return true;
}

static bool rackWcsValidIPv4(const String &s)
{
  IPAddress ip;
  return ip.fromString(s);
}

static int rackWcsGetOctet(const String &ip, int index)
{
  int start=0;
  for (int i=0;i<index;++i) {start=ip.indexOf('.',start);if(start<0)return 0;++start;}
  int end=ip.indexOf('.',start);if(end<0)end=ip.length();
  return constrain(ip.substring(start,end).toInt(),0,255);
}

static String rackWcsSetOctet(const String &ip, int index, int v)
{
  String result;
  for (int i=0;i<4;++i) {
    if(i)result+='.';
    result+=String(i==index ? constrain(v,0,255) : rackWcsGetOctet(ip,i));
  }
  return result;
}

static void rackUpdateMqttTopics()
{
  String base = "rack/" + rackCurrentShelfId();
  rackTopicLabel = base + "/label";
  rackTopicHeartbeat = base + "/heartbeat";
  rackTopicConfig = base + "/config";
  labelState.shelf_id = rackCurrentShelfId();
}

static char rackCycleShelfLetter(char c, int delta)
{
  if (c < 'A' || c > 'Z') c = 'A';
  int v = (c - 'A' + delta) % 26;
  if (v < 0) v += 26;
  return (char)('A' + v);
}

static uint8_t rackPreviewLotSize()
{
  return rackDraftLotTextSize;
}

static uint8_t rackPreviewQtySize()
{
  return rackDraftQtyTextSize;
}

static uint8_t rackClampTextSize(int v, int lo=1, int hi=12)
{
  return (uint8_t)constrain(v, lo, hi);
}

static void rackCopyCommittedToDraft()
{
  rackDraftSettingsIdleMs=rackSettingsIdleMs;
  rackDraftShelfLetter = rackShelfLetter;
  rackDraftShelfNumber = rackShelfNumber;
  memcpy(rackDraftLotVersion, rackLotVersion, sizeof(rackLotVersion));
  rackDraftLotRevision = rackLotRevision;
  rackDraftLotYearFull = rackLotYearFull;
  rackDraftLotMonth = rackLotMonth;
  rackDraftLotDay = rackLotDay;
  rackDraftLotSequence = rackLotSequence;

  rackDraftShelfTextSize          = rackShelfTextSize;
  rackDraftLotLabelTextSize       = rackLotLabelTextSize;
  rackDraftLotTextSize            = rackLotTextSize;
  rackDraftQtyLabelTextSize       = rackQtyLabelTextSize;
  rackDraftQtyTextSize            = rackQtyTextSize;
  rackDraftUnitTextSize           = rackUnitTextSize;
  rackDraftSensorStateTextSize    = rackSensorStateTextSize;
  rackDraftSensorInfoTextSize     = rackSensorInfoTextSize;
  rackDraftMqttTextSize           = rackMqttTextSize;
  rackDraftHbTextSize             = rackHbTextSize;
  rackDraftSettingsButtonTextSize = rackSettingsButtonTextSize;
  rackDraftMenuTextSize           = rackMenuTextSize;
  rackDraftAutoFit                = rackAutoFit;
  rackDraftWcsRfidTextSize        = rackWcsRfidTextSize;
  rackDraftShowSensorInfo = rackShowSensorInfo;
  rackDraftRotate180 = rackRotate180;
  rackDraftUiMode = rackUiMode;
  rackDraftWcsBroker = rackWcsBroker;
  rackDraftWcsPort = rackWcsPort;
  rackDraftWcsERackId = rackWcsERackId;
  rackDraftWcsLocation = rackWcsLocation;
  rackDraftWcsTestInputs = rackWcsTestInputs;
  rackDraftWcsTestBits = rackWcsTestBits;
}

static bool rackSettingsHasUnsavedChanges()
{
  return rackDraftSettingsIdleMs!=rackSettingsIdleMs || rackDraftShelfLetter != rackShelfLetter ||
         rackDraftShelfNumber != rackShelfNumber ||
         memcmp(rackDraftLotVersion, rackLotVersion, sizeof(rackLotVersion)) != 0 ||
         rackDraftLotRevision != rackLotRevision ||
         rackDraftLotYearFull != rackLotYearFull ||
         rackDraftLotMonth != rackLotMonth ||
         rackDraftLotDay != rackLotDay ||
         rackDraftLotSequence != rackLotSequence ||
         rackDraftShelfTextSize != rackShelfTextSize ||
         rackDraftLotLabelTextSize != rackLotLabelTextSize ||
         rackDraftLotTextSize != rackLotTextSize ||
         rackDraftQtyLabelTextSize != rackQtyLabelTextSize ||
         rackDraftQtyTextSize != rackQtyTextSize ||
         rackDraftUnitTextSize != rackUnitTextSize ||
         rackDraftSensorStateTextSize != rackSensorStateTextSize ||
         rackDraftSensorInfoTextSize != rackSensorInfoTextSize ||
         rackDraftMqttTextSize != rackMqttTextSize ||
         rackDraftHbTextSize != rackHbTextSize ||
         rackDraftSettingsButtonTextSize != rackSettingsButtonTextSize ||
         rackDraftMenuTextSize != rackMenuTextSize ||
         rackDraftAutoFit != rackAutoFit ||
         rackDraftWcsRfidTextSize != rackWcsRfidTextSize ||
         rackDraftShowSensorInfo != rackShowSensorInfo ||
         rackDraftRotate180 != rackRotate180 ||
         rackDraftUiMode != rackUiMode ||
         rackDraftWcsBroker != rackWcsBroker ||
         rackDraftWcsPort != rackWcsPort ||
         rackDraftWcsERackId != rackWcsERackId ||
         rackDraftWcsLocation != rackWcsLocation ||
         rackDraftWcsTestInputs != rackWcsTestInputs ||
         rackDraftWcsTestBits != rackWcsTestBits;
}

// ---------------- Persistent UI preferences ----------------
static void rackLoadPreferences()
{
  Preferences prefs;
  if (!prefs.begin("rackui", true)) return;

  rackSettingsIdleMs=prefs.getUInt("idleMs",RACK_SETTINGS_IDLE_MS);
  if(!erackIdleValid(rackSettingsIdleMs)) rackSettingsIdleMs=RACK_SETTINGS_IDLE_MS;
  rackShelfTextSize          = prefs.getUChar("shelfSz", 4);
  rackLotLabelTextSize       = prefs.getUChar("lotLblSz", 3);
  rackLotTextSize            = prefs.getUChar("lotSize", 7);
  rackQtyLabelTextSize       = prefs.getUChar("qtyLblSz", 3);
  rackQtyTextSize            = prefs.getUChar("qtySize", 10);
  rackUnitTextSize           = prefs.getUChar("unitSz", 2);
  rackSensorStateTextSize    = prefs.getUChar("snsStSz", 6);
  rackSensorInfoTextSize     = prefs.getUChar("snsInfoSz", 3);
  rackMqttTextSize           = prefs.getUChar("mqttSz", 2);
  rackHbTextSize             = prefs.getUChar("hbSz", 2);
  rackSettingsButtonTextSize = prefs.getUChar("setBtnSz", 3);
  rackMenuTextSize           = prefs.getUChar("menuSz", 2);
  rackAutoFit = prefs.getBool("autoFit", true);
  rackWcsRfidTextSize = prefs.getUChar("wcsRfidSz", 10);

  String ver = prefs.getString("lotVer", "S250");
  String rev = prefs.getString("lotRev", "F");
  rackLotYearFull = prefs.getUShort("lotYearN", 0);
  // Migration from v6: older firmware stored only the LOT year letter.
  String oldYearCode = prefs.getString("lotYear", "S");
  rackLotMonth = prefs.getUChar("lotMon", 9);
  rackLotDay = prefs.getUChar("lotDay", 15);
  rackLotSequence = prefs.getUShort("lotSeq", 1);
  // Do not overwrite a valid user-selected mode stored in NVS. Only missing
  // or invalid values use the new factory default WCS.
  uint8_t savedUiMode = prefs.getUChar("uiMode", (uint8_t)RACK_UI_WCS);
  rackShowSensorInfo = prefs.getBool("snsInfoVis", false);
  // v24 orientation migration: previous firmware stored ROTATE 180 OFF
  // in NVS; OTA does not erase NVS, so merely changing getBool's default
  // would leave updated boards upside-down. Force ON once per installed
  // settings namespace, then respect user-chosen OFF/ON on later boots.
  const bool rotateDefaultV24Done = prefs.getBool("rot180v24", false);
  rackRotate180 = rotateDefaultV24Done ? prefs.getBool("rotate180", true) : true;
  String savedShelfId = prefs.getString("shelfId", "A01");
  rackWcsBroker = prefs.getString("wcsBroker", "192.168.2.189");
  rackWcsPort = prefs.getUShort("wcsPort", 11883);
  rackWcsERackId = prefs.getString("wcsRack", "ERX001");
  rackWcsLocation = prefs.getString("wcsLoc", "R001-F1-C1");
  rackWcsTestInputs = prefs.getBool("wcsTest", false);
  rackWcsTestBits = prefs.getUChar("wcsBits", 0) & 0x03;
  prefs.end();

  // Preserve the orientation preference in flash for future reboots.
  // Only this first v24 boot overrides the old default; Settings > SAVE
  // remains authoritative after the marker has been written.
  if (!rotateDefaultV24Done) {
    Preferences rotatePrefs;
    if (rotatePrefs.begin("rackui", false)) {
      rotatePrefs.putBool("rotate180", true);
      rotatePrefs.putBool("rot180v24", true); // NVS key <= 15 chars
      rotatePrefs.end();
      Serial.println("[LCD] v24 default rotation migrated: 180 ON");
    } else {
      Serial.println("[LCD] WARNING: unable to persist v24 rotation migration");
    }
  }

  if (!rackWcsValidIPv4(rackWcsBroker)) rackWcsBroker = "192.168.2.189";
  if (!rackWcsPort) rackWcsPort = 11883;
  if (!rackWcsValidId(rackWcsERackId)) Serial.println("[WCS] Invalid saved E-Rack ID; edit WCS CONFIG before connecting");
  if (!ErackOTA::validLocation(rackWcsLocation)) Serial.println("[WCS] Invalid saved Location Code; edit WCS CONFIG before connecting");
  rackUiMode = (savedUiMode <= (uint8_t)RACK_UI_WCS) ? (RackUiMode)savedUiMode : RACK_UI_WCS;

  rackShelfTextSize          = rackClampTextSize(rackShelfTextSize, 1, 10);
  rackLotLabelTextSize       = rackClampTextSize(rackLotLabelTextSize, 1, 8);
  rackLotTextSize            = rackClampTextSize(rackLotTextSize, 2, 12);
  rackQtyLabelTextSize       = rackClampTextSize(rackQtyLabelTextSize, 1, 8);
  rackQtyTextSize            = rackClampTextSize(rackQtyTextSize, 2, 14);
  rackUnitTextSize           = rackClampTextSize(rackUnitTextSize, 1, 8);
  rackSensorStateTextSize    = rackClampTextSize(rackSensorStateTextSize, 1, 10);
  rackSensorInfoTextSize     = rackClampTextSize(rackSensorInfoTextSize, 1, 8);
  rackMqttTextSize           = rackClampTextSize(rackMqttTextSize, 1, 6);
  rackHbTextSize             = rackClampTextSize(rackHbTextSize, 1, 6);
  rackSettingsButtonTextSize = rackClampTextSize(rackSettingsButtonTextSize, 1, 6);
  rackMenuTextSize           = rackClampTextSize(rackMenuTextSize, 1, 4);
  rackWcsRfidTextSize = rackClampTextSize(rackWcsRfidTextSize, 1, 32);

  if (ver.length() == 4) {
    for (int i = 0; i < 4; i++) rackLotVersion[i] = ver[i];
    rackLotVersion[4] = '\0';
  }
  if (rev.length() >= 1) rackLotRevision = rev[0];
  if (rackLotYearFull < LOT_YEAR_FIRST || rackLotYearFull > LOT_YEAR_LAST) {
    rackLotYearFull = (oldYearCode.length() >= 1) ? rackYearFromCode(oldYearCode[0]) : 2026;
  }
  if (rackLotMonth < 1 || rackLotMonth > 12) rackLotMonth = 9;
  if (rackLotDay < 1 || rackLotDay > 31) rackLotDay = 15;
  if (rackLotSequence < 1 || rackLotSequence > 999) rackLotSequence = 1;

  // Accept both the old fixed two-digit IDs (A01..Z99) and the new
  // variable numeric width IDs (A100..Z999). Numeric values must be 1..999.
  bool shelfIdValid = savedShelfId.length() >= 2 && savedShelfId.length() <= 4 &&
                      savedShelfId[0] >= 'A' && savedShelfId[0] <= 'Z';
  uint16_t parsedShelfNumber = 0;
  if (shelfIdValid) {
    for (int i = 1; i < (int)savedShelfId.length(); i++) {
      char c = savedShelfId[i];
      if (c < '0' || c > '9') {
        shelfIdValid = false;
        break;
      }
      parsedShelfNumber = (uint16_t)(parsedShelfNumber * 10u + (uint16_t)(c - '0'));
    }
  }
  if (shelfIdValid && parsedShelfNumber >= 1 && parsedShelfNumber <= 999) {
    rackShelfLetter = savedShelfId[0];
    rackShelfNumber = parsedShelfNumber;
  } else {
    rackShelfLetter = 'A';
    rackShelfNumber = 1;
  }

  rackShowStatus = true;
  rackUpdateMqttTopics();
  rackUpdateWcsTopics();
  rackCopyCommittedToDraft();
}

static void rackSavePreferences()
{
  Preferences prefs;
  if (!prefs.begin("rackui", false)) return;
  prefs.putUInt("idleMs",rackSettingsIdleMs);
  prefs.putUChar("shelfSz", rackShelfTextSize);
  prefs.putUChar("lotLblSz", rackLotLabelTextSize);
  prefs.putUChar("lotSize", rackLotTextSize);
  prefs.putUChar("qtyLblSz", rackQtyLabelTextSize);
  prefs.putUChar("qtySize", rackQtyTextSize);
  prefs.putUChar("unitSz", rackUnitTextSize);
  prefs.putUChar("snsStSz", rackSensorStateTextSize);
  prefs.putUChar("snsInfoSz", rackSensorInfoTextSize);
  prefs.putUChar("mqttSz", rackMqttTextSize);
  prefs.putUChar("hbSz", rackHbTextSize);
  prefs.putUChar("setBtnSz", rackSettingsButtonTextSize);
  prefs.putUChar("menuSz", rackMenuTextSize);
  prefs.putBool("autoFit", rackAutoFit);
  prefs.putUChar("wcsRfidSz", rackWcsRfidTextSize);
  prefs.putString("lotVer", rackLotVersion);
  prefs.putString("lotRev", String(rackLotRevision));
  prefs.putUShort("lotYearN", rackLotYearFull);
  // Keep the legacy letter too, so downgrading firmware still shows the same LOT year.
  prefs.putString("lotYear", String(rackYearCodeFromFull(rackLotYearFull)));
  prefs.putUChar("lotMon", rackLotMonth);
  prefs.putUChar("lotDay", rackLotDay);
  prefs.putUShort("lotSeq", rackLotSequence);
  prefs.putUChar("uiMode", (uint8_t)rackUiMode);
  prefs.putBool("snsInfoVis", rackShowSensorInfo);
  prefs.putBool("rotate180", rackRotate180);
  prefs.putString("shelfId", rackCurrentShelfId());
  prefs.putString("wcsBroker", rackWcsBroker);
  prefs.putUShort("wcsPort", rackWcsPort);
  prefs.putString("wcsRack", rackWcsERackId);
  prefs.putString("wcsLoc", rackWcsLocation);
  prefs.putBool("wcsTest", rackWcsTestInputs);
  prefs.putUChar("wcsBits", rackWcsTestBits);
  prefs.end();
}

// ---------------- Small JSON helpers ----------------
// Payload shape from supplied controller:
// {"shelf_id":"A01","lot_id":"LOT-...","quantity":8,"unit":"EA",...}
static bool jsonReadString(const String &json, const char *key, String &out)
{
  return ErackJson::readString(json,key,out);
}
static bool jsonReadInt(const String &json, const char *key, int &out)
{
  return ErackJson::Object(json.c_str(),json.length()).signedInt(key,out);
}

static int hexNibble(char c)
{
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static bool parseHexColor565(const String &s, uint16_t &out)
{
  String t = s;
  t.trim();
  if (t.startsWith("#")) t.remove(0, 1);
  if (t.length() != 6) return false;

  int n[6];
  for (int i = 0; i < 6; i++) {
    n[i] = hexNibble(t[i]);
    if (n[i] < 0) return false;
  }

  uint8_t r = (uint8_t)((n[0] << 4) | n[1]);
  uint8_t g = (uint8_t)((n[2] << 4) | n[3]);
  uint8_t b = (uint8_t)((n[4] << 4) | n[5]);
  out = rgb565(r, g, b);
  return true;
}

// ---------------- Theme ----------------
// QTY palette: use the SAME pure RGB565 values verified by lcd 0/1/5.
// The previous v4 used dark/mixed web colors and some LCDs rendered them oddly.
// Orange uses full-red + half-green: 0xFC00 (approx #FF8200 on RGB565).
static constexpr uint16_t RACK_QTY_GREEN  = 0x07E0; // lcd 1
static constexpr uint16_t RACK_QTY_RED    = 0xF800; // lcd 0
static constexpr uint16_t RACK_QTY_ORANGE = 0xFC00; // lcd 6 (added in v5)
static constexpr uint16_t RACK_QTY_YELLOW = 0xFFE0; // lcd 5

static uint16_t rackThemeForQuantity(int qty)
{
  if (qty < 0)   return RACK_QTY_GREEN;  // initial/no data
  if (qty == 0)  return RACK_QTY_RED;
  if (qty <= 5)  return RACK_QTY_ORANGE;
  if (qty <= 10) return RACK_QTY_YELLOW;
  return RACK_QTY_GREEN;
}

static uint16_t rackSensorBackground()
{
  // Match the pure RGB565 colors independently verified via "lcd 0/1/5".
  // 11 = both detected -> pure GREEN; 00 = neither -> pure RED;
  // 01 or 10 = one detected -> pure YELLOW.
  // QTY palette is also pure RGB565 as of v5; WCS is unchanged.
  if (rackSensorStableBits == 0x03) return 0x07E0; // GREEN, same as lcd 1
  if (rackSensorStableBits == 0x00) return 0xF800; // RED, same as lcd 0
  return 0xFFE0;                                  // YELLOW, same as lcd 5
}

static const char *rackSensorStatusText()
{
  if (rackSensorStableBits == 0x03) return "OCCUPIED";
  if (rackSensorStableBits == 0x00) return "EMPTY";
  return "CHECK";
}

// WCS state color is independent of blink phase. A blink pulse must NOT
// substitute EMPTY (white) or erase the saved RFID/state. The OFF half-cycle
// is black; the ON half-cycle is this exact state color + INBOUND RFID.
static uint16_t rackWcsStateBackground()
{
  if (rackWcsState=="EMPTY") return 0xFFFF;       // WHITE (contract)
  if (rackWcsState=="DISABLED") return 0x0000;    // BLACK
  if (rackWcsState=="INBOUNDING") return 0x001F; // BLUE
  if (rackWcsState=="INBOUND") return 0x07E0;    // GREEN
  if (rackWcsState=="ERROR") return 0xF800;      // RED
  if (rackWcsState=="RESERVED") return 0xFFE0;   // YELLOW
  return 0x0000;                                // unknown state: BLACK
}

static bool rackWcsShowsBlack()
{
  return !rackMqttOnline || !rackWcsDisplayValid ||
         rackWcsState=="DISABLED" || rackWcsBlinkBlack;
}

static uint16_t rackCurrentBackground()
{
  if (rackUiMode==RACK_UI_WCS) {
    // ON: current WCS state RGB565, OFF: BLACK. Never force EMPTY/white.
    return rackWcsShowsBlack() ? 0x0000 : rackWcsStateBackground();
  }
  // SENSOR mode always follows the physical laser inputs; MQTT background
  // overrides are intentionally ignored in this mode.
  if (rackUiMode == RACK_UI_SENSOR) return rackSensorBackground();
  // Explicit "background" in rack/{id}/label still intentionally takes priority;
  // use qtystatus to see whether a manual MQTT color is overriding the palette.
  if (labelState.has_background_override) return labelState.background_override;
  return rackThemeForQuantity(labelState.quantity);
}

static uint16_t rackCurrentForeground()
{
  // Keep all main-screen text black in both UI modes.
  // SENSOR mode therefore uses black text on green / yellow / red backgrounds.
  return 0x0000;
}

// ---------------- Drawing helpers ----------------
static int rackTextSizeToFit(const String &text, int preferred, int maxWidth)
{
  int s = preferred;
  if (s < 1) s = 1;

  while (s > 1 && gfxTextWidth(text.c_str(), s) > maxWidth) s--;
  return s;
}

// LOT ID can now be enlarged up to size 10. At size 10 we remove the
// normal one-column inter-character gap so the full 17-character LOT ID
// still fits on the 960 px landscape screen without shrinking back to 9.

// Measure the actual black-pixel bounds of ordinary 5x7 text.
// gfxTextWidth() measures full character cells, so strings such as "QTY",
// "20" and "EA" can look slightly off-center because their first/last
// glyphs contain different blank side columns.  Using ink bounds makes every
// row share the same physical screen center line.
static void rackTextInkBounds(const String &text, int size,
                              int &inkLeft, int &inkRight, int &advanceWidth)
{
  if (size < 1) size = 1;

  const int advance = GLYPH_W * size;
  int cursor = 0;
  int minX = 0x3fffffff;
  int maxX = -1;

  for (size_t i = 0; i < text.length(); ++i) {
    char c = text[i];
    uint8_t idx;
    if (c < 0x20 || c > 0x7E) idx = (uint8_t)('?' - 0x20);
    else idx = (uint8_t)(c - 0x20);

    const uint8_t *glyph = FONT5X7[idx];
    for (int col = 0; col < 5; ++col) {
      if (glyph[col] == 0x00) continue;
      const int x0 = cursor + col * size;
      const int x1 = x0 + size - 1;
      if (x0 < minX) minX = x0;
      if (x1 > maxX) maxX = x1;
    }
    cursor += advance;
  }

  advanceWidth = cursor;
  if (maxX < 0) {
    inkLeft = 0;
    inkRight = (cursor > 0) ? cursor - 1 : 0;
  } else {
    inkLeft = minX;
    inkRight = maxX;
  }
}

static int rackTextCenteredX(const String &text, int size)
{
  int left, right, advance;
  rackTextInkBounds(text, size, left, right, advance);
  const int inkWidth = (right >= left) ? (right - left + 1) : advance;
  return (gfxWidth() - inkWidth) / 2 - left;
}

static int rackLotAdvancePx(int size)
{
  return (size >= 10) ? (5 * size) : (GLYPH_W * size);
}

// Measure only the pixels that are actually visible, not the blank side
// bearings of the 5x7 font.  This makes a long LOT ID look optically
// centered even when the first/last glyph (for example S ... 1) has
// asymmetric blank columns.
static void rackLotInkBounds(const String &text, int size,
                             int &inkLeft, int &inkRight, int &advanceWidth)
{
  if (size < 1) size = 1;

  const int advance = rackLotAdvancePx(size);
  int cursor = 0;
  int minX = 0x3fffffff;
  int maxX = -1;

  for (size_t i = 0; i < text.length(); ++i) {
    char c = text[i];
    uint8_t idx;
    if (c < 0x20 || c > 0x7E) idx = (uint8_t)('?' - 0x20);
    else idx = (uint8_t)(c - 0x20);

    const uint8_t *glyph = FONT5X7[idx];
    for (int col = 0; col < 5; ++col) {
      if (glyph[col] == 0x00) continue;
      const int x0 = cursor + col * size;
      const int x1 = x0 + size - 1;
      if (x0 < minX) minX = x0;
      if (x1 > maxX) maxX = x1;
    }
    cursor += advance;
  }

  advanceWidth = cursor;
  if (maxX < 0) {
    inkLeft = 0;
    inkRight = (cursor > 0) ? cursor - 1 : 0;
  } else {
    inkLeft = minX;
    inkRight = maxX;
  }
}

static int rackLotTextWidth(const String &text, int size)
{
  int left, right, advance;
  rackLotInkBounds(text, size, left, right, advance);
  return (right >= left) ? (right - left + 1) : advance;
}

static int rackLotTextSizeToFit(const String &text, int preferred, int maxWidth)
{
  int s = preferred;
  if (s < 1) s = 1;
  while (s > 1 && rackLotTextWidth(text, s) > maxWidth) s--;
  return s;
}

static int rackLotCenteredX(const String &text, int size)
{
  int left, right, advance;
  rackLotInkBounds(text, size, left, right, advance);
  const int inkWidth = (right >= left) ? (right - left + 1) : advance;
  // Center the visible strokes, then compensate for the glyph's left bearing.
  return (gfxWidth() - inkWidth) / 2 - left;
}

static void rackDrawLotText(int x, int y, const String &text, int size, bool on)
{
  if (size < 10) {
    gfxText(x, y, text.c_str(), size, on, true);
    return;
  }

  // Compact rendering: the 6th 5x7 glyph column is blank, so advancing by
  // 5*size instead of 6*size removes only spacing, not visible strokes.
  int cx = x;
  for (size_t i = 0; i < text.length(); i++) {
    gfxChar(cx, y, text[i], size, on, true);
    cx += 5 * size;
  }
}

// ---------- Resolution-aware layout, shared by both 320x960 and 240x960 ----------

// Menu geometry is authored once at logical 960x320. Only the vertical
// coordinate is remapped; both physical panels rotate to 960px landscape width.
static int rackUiY(int y) { return (y * gfxHeight() + 160) / 320; }
static int rackUiH(int h) { return max(1, (h * gfxHeight() + 160) / 320); }
static UiButton rackScaledButton(const UiButton &b)
{
  UiButton a = b;
  a.x = b.x * gfxWidth() / 960;
  a.w = max(1, b.w * gfxWidth() / 960);
  a.y = rackUiY(b.y);
  a.h = max(17, rackUiH(b.h));
  if (a.y + a.h > gfxHeight()) a.h = max(1, gfxHeight()-a.y);
  return a;
}

static int rackFitBoxFont(const String &s, RackBox box, int maxSize, bool compactLot=false)
{
  if (s.length()==0 || box.w < 6 || box.h < GLYPH_H) return 1;
  int size = min(48, max(1, maxSize));
  while (size > 1 &&
         (GLYPH_H * size > box.h - 2 ||
          (compactLot ? rackLotTextWidth(s,size) : gfxTextWidth(s.c_str(),size)) > box.w - 6)) --size;
  return size;
}

static void rackDrawTextBox(const String &s, RackBox box, int manualSize,
                            bool autoSize, bool compactLot=false)
{
  if (!s.length() || box.w <= 0 || box.h <= 0) return;
  int size = rackFitBoxFont(s,box,autoSize ? 48 : manualSize,compactLot);
  int left,right,advance;
  if (compactLot) rackLotInkBounds(s,size,left,right,advance);
  else rackTextInkBounds(s,size,left,right,advance);
  int inkW = max(1,right-left+1);
  int x = box.x + (box.w-inkW)/2 - left;
  int y = box.y + max(0,(box.h-GLYPH_H*size)/2);
  if (compactLot) rackDrawLotText(x,y,s,size,true);
  else gfxText(x,y,s.c_str(),size,true,true);
}

// RFID can be longer than one line. Choose up to three lines only when doing
// so actually increases readable font size. No extra text on a WCS state LCD.
static void rackDrawRfidAuto(const String &s, RackBox box)
{
  if (!s.length()) return;
  int bestLines = 1;
  int bestSize = 1;
  for (int lines=1; lines<=3 && lines<=(int)s.length(); ++lines) {
    int maxLineLength = ((int)s.length() + lines - 1)/lines;
    String test = s.substring(0,maxLineLength);
    RackBox line = box;
    line.h = box.h/lines;
    int size = rackFitBoxFont(test,line,48,false);
    // Require meaningful improvement before splitting machine-readable IDs.
    if (size > bestSize + (lines > 1 ? 2 : 0)) {bestSize=size;bestLines=lines;}
  }
  int lines = bestLines;
  int stride = (int)s.length()/lines;
  int rem = (int)s.length()%lines;
  int cur=0;
  for (int i=0;i<lines;++i) {
    int n=stride+(i<rem?1:0);
    RackBox line={box.x,box.y+box.h*i/lines,box.w,
                  box.y+box.h*(i+1)/lines-(box.y+box.h*i/lines)};
    rackDrawTextBox(s.substring(cur,cur+n),line,bestSize,false);
    cur+=n;
  }
}

static void rackDrawButton(const UiButton &b, bool focused);
static String rackMqttStatusText();
static String rackHeartbeatText();
static void rackRenderMainResponsive()
{
  const int W=gfxWidth(), H=gfxHeight();
  const int pad=6;
  const int header=max(28,H/8);
  const int footer=max(32,H/9);
  const int bodyY=header+2;
  const int bodyH=max(25,H-bodyY-footer-3);
  // Preserve a visible gap between SHELF and the two status labels.
  rackDrawTextBox(labelState.shelf_id,{pad,2,W/3-2*pad,header-4},
                  rackShelfTextSize,rackAutoFit);
  if (rackShowStatus) {
    rackDrawTextBox(rackMqttStatusText(),{W*2/3,1,W/3-pad,header/2-1},
                    rackMqttTextSize,rackAutoFit);
    rackDrawTextBox(rackHeartbeatText(),{W*2/3,header/2,W/3-pad,header/2-1},
                    rackHbTextSize,rackAutoFit);
  }
  String lot=rackCurrentLotId();
  if (rackUiMode == RACK_UI_QTY) {
    int heights[5]={bodyH*12/100,bodyH*34/100,bodyH*12/100,bodyH*30/100,0};
    heights[4]=bodyH-heights[0]-heights[1]-heights[2]-heights[3];
    int y=bodyY;
    rackDrawTextBox("LOT ID",{pad,y,W-2*pad,heights[0]},rackLotLabelTextSize,rackAutoFit);
    y+=heights[0];
    rackDrawTextBox(lot,{pad,y,W-2*pad,heights[1]},rackLotTextSize,rackAutoFit,true);
    y+=heights[1];
    rackDrawTextBox("QTY",{pad,y,W-2*pad,heights[2]},rackQtyLabelTextSize,rackAutoFit);
    y+=heights[2];
    String q=labelState.quantity < 0 ? "-" : String(labelState.quantity);
    rackDrawTextBox(q,{pad,y,W-2*pad,heights[3]},rackQtyTextSize,rackAutoFit);
    y+=heights[3];
    rackDrawTextBox(labelState.unit,{pad,y,W-2*pad,heights[4]},rackUnitTextSize,rackAutoFit);
  } else {
    int lotTitleH=bodyH*12/100;
    int lotH=bodyH*34/100;
    int restH=bodyH-lotTitleH-lotH;
    rackDrawTextBox("LOT ID",{pad,bodyY,W-2*pad,lotTitleH},rackLotLabelTextSize,rackAutoFit);
    rackDrawTextBox(lot,{pad,bodyY+lotTitleH,W-2*pad,lotH},rackLotTextSize,rackAutoFit,true);
    const int sensorH=rackShowSensorInfo ? restH*70/100 : restH;
    String status=rackSensorStatusText();
    rackDrawTextBox(status,{pad,bodyY+lotTitleH+lotH,W-2*pad,sensorH},
                    rackSensorStateTextSize,rackAutoFit);
    if (rackShowSensorInfo) {
      String info="S1 "+String((rackSensorStableBits&1)?1:0)+"   S2 "+String((rackSensorStableBits&2)?1:0);
      rackDrawTextBox(info,{pad,bodyY+lotTitleH+lotH+sensorH,W-2*pad,restH-sensorH},
                      rackSensorInfoTextSize,rackAutoFit);
    }
  }
  for(int i=0;i<MAIN_BUTTON_COUNT;++i) rackDrawButton(MAIN_BUTTONS[i],i==rackFocusIndex);
}

static void rackDrawButton(const UiButton &b, bool focused)
{
  const UiButton box = rackScaledButton(b);
  const int border = focused ? min(4,box.h/5) : 2;

  if (focused) {
    // true canvas pixel = fg_color (black); false = current bg color.
    gfxFillRect(box.x, box.y, box.w, box.h, true);
    int size = rackTextSizeToFit(String(b.label), rackSettingsButtonTextSize, box.w - 14);
    while (size > 1 && GLYPH_H*size > box.h-6) --size;
    int tx = box.x + (box.w - gfxTextWidth(b.label, size)) / 2;
    int ty = box.y + (box.h - GLYPH_H * size) / 2;
    // Draw label with background color over the black focused button.
    gfxText(tx, ty, b.label, size, false, true);
  } else {
    gfxRect(box.x, box.y, box.w, box.h, border, true);
    int size = rackTextSizeToFit(String(b.label), rackSettingsButtonTextSize, box.w - 14);
    while (size > 1 && GLYPH_H*size > box.h-6) --size;
    int tx = box.x + (box.w - gfxTextWidth(b.label, size)) / 2;
    int ty = box.y + (box.h - GLYPH_H * size) / 2;
    gfxText(tx, ty, b.label, size, true, true);
  }
}

static void rackDrawButtonText(const UiButton &b, bool focused, const String &label)
{
  const UiButton box = rackScaledButton(b);
  const int border = focused ? min(4,box.h/5) : 2;
  const char *s = label.c_str();

  if (focused) {
    gfxFillRect(box.x, box.y, box.w, box.h, true);
    int size = rackTextSizeToFit(label, max(4,(int)rackDraftMenuTextSize + 1), box.w - 14);
    while (size > 1 && GLYPH_H*size > box.h-6) --size;
    int tx = box.x + (box.w - gfxTextWidth(s, size)) / 2;
    int ty = box.y + (box.h - GLYPH_H * size) / 2;
    gfxText(tx, ty, s, size, false, true);
  } else {
    gfxRect(box.x, box.y, box.w, box.h, border, true);
    int size = rackTextSizeToFit(label, max(4,(int)rackDraftMenuTextSize + 1), box.w - 14);
    while (size > 1 && GLYPH_H*size > box.h-6) --size;
    int tx = box.x + (box.w - gfxTextWidth(s, size)) / 2;
    int ty = box.y + (box.h - GLYPH_H * size) / 2;
    gfxText(tx, ty, s, size, true, true);
  }
}

static String rackMqttStatusText()
{
  if (WiFi.status() != WL_CONNECTED) return "WIFI OFFLINE";
  return rackMqttOnline ? "MQTT ONLINE" : "MQTT OFFLINE";
}

static String rackHeartbeatText()
{
  // LOCAL firmware heartbeat: always animate on QTY/SENSOR main pages,
  // regardless of Wi-Fi, MQTT or remote rack/.../heartbeat packets.
  // Network health is shown separately by MQTT ONLINE / OFFLINE.
  if (rackHeartbeatSelfTest) return rackHeartbeatPhase ? "HB T*" : "HB T.";
  return rackHeartbeatPhase ? "HB *" : "HB .";
}

static void rackDrawMainTopRightStatus()
{
  if (!rackShowStatus) return;

  const int rightX = 945;

  String mqttStatus = rackMqttStatusText();
  int mqttSize = rackTextSizeToFit(mqttStatus, rackMqttTextSize, 300);
  int mqttX = rightX - gfxTextWidth(mqttStatus.c_str(), mqttSize);
  gfxText(mqttX, 6, mqttStatus.c_str(), mqttSize, true, true);

  String hb = rackHeartbeatText();
  int hbSize = rackTextSizeToFit(hb, rackHbTextSize, 240);
  int hbX = rightX - gfxTextWidth(hb.c_str(), hbSize);
  int hbY = 8 + GLYPH_H * mqttSize + 2;
  gfxText(hbX, hbY, hb.c_str(), hbSize, true, true);
}

static void rackRenderMain()
{
  fg_color = rackCurrentForeground();
  bg_color = rackCurrentBackground();
  gfxClear(false);

  if (rackUiMode == RACK_UI_WCS) {
    // WCS contract: full-cell color, and ONLY the RFID for INBOUND.
    // SETTINGS remains accessible by touching anywhere or encoder press.
    if (!rackWcsShowsBlack() && rackWcsState=="INBOUND" && rackWcsRfid.length()) {
      String rfid = rackWcsRfid;
      RackBox full={12,8,gfxWidth()-24,gfxHeight()-16};
      if (rackAutoFit) rackDrawRfidAuto(rfid,full);
      else rackDrawTextBox(rfid,full,rackWcsRfidTextSize,false);
    }
    return;
  }

  // Responsive main layout is also used for MANUAL on 240px-height panels,
  // preventing old 320px hard-coded coordinates from clipping the footer.
  if (rackAutoFit || gfxHeight()!=320) {
    rackRenderMainResponsive();
    return;
  }

  // Top row is common to both UI versions.
  gfxText(15, 10, labelState.shelf_id.c_str(), rackShelfTextSize, true, true);
  rackDrawMainTopRightStatus();

  // Give the LOT label its own row and calculate the value row from the
  // actual label height. This prevents large LOT LABEL / LOT SIZE settings
  // from visually touching or overlapping each other.
  const int lotLabelY = 34;
  const String lotLabel = "LOT ID";
  const int lotLabelX = rackTextCenteredX(lotLabel, rackLotLabelTextSize);
  gfxText(lotLabelX, lotLabelY, lotLabel.c_str(), rackLotLabelTextSize, true, true);

  String lotDisplay = rackCurrentLotId();
  // Keep a real 18 px visible margin on each side and center by the actual
  // black pixels of the first/last glyph rather than by character cells.
  int lotSize = rackLotTextSizeToFit(lotDisplay, rackLotTextSize, gfxWidth() - 36);

  // Extra vertical air below the LOT ID label.  Besides improving readability,
  // this keeps the top stroke of large digits safely away from the previous
  // text row when LOT text is enlarged.
  int lotY = lotLabelY + GLYPH_H * rackLotLabelTextSize + 16;
  // Exact physical horizontal center of the 960-pixel logical landscape
  // screen. rackLotCenteredX() centers the visible glyph strokes on this axis.
  const int screenCenterX = gfxWidth() / 2;
  (void)screenCenterX;
  int lotX = rackLotCenteredX(lotDisplay, lotSize);

  // Safety clamp: ink-bound centering should already fit, but never allow a
  // pathological custom string to start outside the logical 960 px view.
  if (lotX < 4) lotX = 4;
  rackDrawLotText(lotX, lotY, lotDisplay, lotSize, true);

  if (rackUiMode == RACK_UI_QTY) {
    // Bottom-anchor the whole QTY block. The order stays QTY -> number -> EA,
    // but unused space is placed between the LOT block and the QTY block.
    // This keeps the quantity visually close to the bottom edge as requested.
    String qtyText = labelState.quantity < 0 ? "-" : String(labelState.quantity);
    int qtySize = rackTextSizeToFit(qtyText, rackQtyTextSize, 520);
    int unitSize = rackTextSizeToFit(labelState.unit, rackUnitTextSize, 220);

    const int contentBottom = 310;
    const int lotBottom = lotY + GLYPH_H * lotSize;
    int unitY = contentBottom - GLYPH_H * unitSize;
    int qtyY = unitY - 4 - GLYPH_H * qtySize;
    int qtyLabelY = qtyY - 6 - GLYPH_H * rackQtyLabelTextSize;

    // If extreme text-size settings would collide with LOT ID, shrink only
    // the numeric QTY text until a clear gap remains.
    while (qtySize > 1 && qtyLabelY < lotBottom + 12) {
      qtySize--;
      qtyY = unitY - 4 - GLYPH_H * qtySize;
      qtyLabelY = qtyY - 6 - GLYPH_H * rackQtyLabelTextSize;
    }
    if (qtyLabelY < lotBottom + 8) qtyLabelY = lotBottom + 8;

    const String qtyLabel = "QTY";
    const int qtyLabelX = rackTextCenteredX(qtyLabel, rackQtyLabelTextSize);
    gfxText(qtyLabelX, qtyLabelY, qtyLabel.c_str(), rackQtyLabelTextSize, true, true);

    // Center the visible strokes of QTY value and unit on the exact same
    // x = gfxWidth()/2 axis used by LOT ID.
    int qtyX = rackTextCenteredX(qtyText, qtySize);
    gfxText(qtyX, qtyY, qtyText.c_str(), qtySize, true, true);

    int unitX = rackTextCenteredX(labelState.unit, unitSize);
    gfxText(unitX, unitY, labelState.unit.c_str(), unitSize, true, true);
  } else {
    // SENSOR VERSION: no QTY. Whole-screen background gives the inventory state.
    // 11=green/OCCUPIED, 01 or 10=yellow/CHECK, 00=red/EMPTY.
    String status = rackSensorStatusText();
    int statusSize = rackTextSizeToFit(status, rackSensorStateTextSize, 700);
    int statusX = (gfxWidth() - gfxTextWidth(status.c_str(), statusSize)) / 2;
    gfxText(statusX, 176, status.c_str(), statusSize, true, true);

    if (rackShowSensorInfo) {
      String sensorLine = "S1 " + String((rackSensorStableBits & 0x01) ? 1 : 0) +
                          "   S2 " + String((rackSensorStableBits & 0x02) ? 1 : 0);
      int sensorSize = rackTextSizeToFit(sensorLine, rackSensorInfoTextSize, 700);
      int sensorX = (gfxWidth() - gfxTextWidth(sensorLine.c_str(), sensorSize)) / 2;
      gfxText(sensorX, 236, sensorLine.c_str(), sensorSize, true, true);
    }
  }

  for (int i = 0; i < MAIN_BUTTON_COUNT; i++) {
    rackDrawButton(MAIN_BUTTONS[i], i == rackFocusIndex);
  }
}

static String rackSeqTextValue(uint16_t seq)
{
  char buf[8];
  snprintf(buf, sizeof(buf), "%03u", (unsigned)seq);
  return String(buf);
}

static String rackSeqText()
{
  return rackSeqTextValue(rackLotSequence);
}

static void rackDrawSettingsPreview()
{
  // Full-size preview. LOT text always previews the staged LOT SIZE.
  const int boxX = 8;
  const int boxW = 944;

  const int lotY0 = rackUiY(22);
  const int lotH = rackUiH(63);
  gfxRect(boxX, lotY0, boxW, lotH, 2, true);
  String lot = rackPreviewLotId();
  int lotSize = rackLotTextSizeToFit(lot, rackDraftAutoFit ? 48 : rackPreviewLotSize(), boxW - 12);
  while (lotSize > 1 && GLYPH_H * lotSize > lotH - 2) lotSize--;
  int lotWidth = rackLotTextWidth(lot, lotSize);
  int lotX = boxX + (boxW - lotWidth) / 2;
  int lotY = lotY0 + (lotH - GLYPH_H * lotSize) / 2;
  rackDrawLotText(lotX, lotY, lot, lotSize, true);

  const int secondY0 = rackUiY(87);
  const int secondH = rackUiH(77);
  gfxRect(boxX, secondY0, boxW, secondH, 2, true);

  if (rackDraftUiMode == RACK_UI_WCS) {
    String w = "WCS: " + rackWcsState + "  " + rackDraftWcsLocation;
    int sz=rackFitBoxFont(w,{boxX,secondY0,boxW,rackUiH(42)},4);
    gfxText(boxX+(boxW-gfxTextWidth(w.c_str(),sz))/2,secondY0+rackUiH(20),w.c_str(),sz,true,true);
    const String h="3 SEC DEBOUNCE AND RFID: WINDOWS WCS";
    int hs=rackFitBoxFont(h,{boxX,secondY0,boxW,rackUiH(28)},3);
    gfxText(boxX+(boxW-gfxTextWidth(h.c_str(),hs))/2,secondY0+rackUiH(48),h.c_str(),hs,true,true);
  } else if (rackDraftUiMode == RACK_UI_QTY) {
    String qtyText = labelState.quantity < 0 ? "-" : String(labelState.quantity);
    int qtySize = rackTextSizeToFit(qtyText, rackDraftAutoFit ? 48 : rackPreviewQtySize(), boxW - 20);
    while (qtySize > 1 && GLYPH_H * qtySize > secondH - 2) qtySize--;
    int qtyX = boxX + (boxW - gfxTextWidth(qtyText.c_str(), qtySize)) / 2;
    int qtyY = secondY0 + (secondH - GLYPH_H * qtySize) / 2;
    gfxText(qtyX, qtyY, qtyText.c_str(), qtySize, true, true);
  } else {
    // Settings uses a white background, so preview the SENSOR mode logically
    // with current input bits and the resulting color name/status.
    String s1 = String((rackSensorStableBits & 0x01) ? 1 : 0);
    String s2 = String((rackSensorStableBits & 0x02) ? 1 : 0);
    String state = rackSensorStableBits == 0x03 ? "GREEN / OCCUPIED"
                   : (rackSensorStableBits == 0x00 ? "RED / EMPTY"
                                                   : "YELLOW / CHECK");
    String line1 = rackDraftShowSensorInfo
                     ? ("SENSOR MODE   S1 " + s1 + "   S2 " + s2)
                     : "SENSOR MODE   SENSOR INFO HIDDEN";
    int line1Size = rackFitBoxFont(line1,{boxX,secondY0,boxW,rackUiH(31)},3);
    int line1X = boxX + (boxW - gfxTextWidth(line1.c_str(), line1Size)) / 2;
    gfxText(line1X, secondY0 + rackUiH(18), line1.c_str(), line1Size, true, true);
    int stateSize = rackFitBoxFont(state,{boxX,secondY0,boxW,rackUiH(30)},4);
    int stateX = boxX + (boxW - gfxTextWidth(state.c_str(), stateSize)) / 2;
    gfxText(stateX, secondY0 + rackUiH(44), state.c_str(), stateSize, true, true);
  }
}

static void rackDrawLargeEditButtons() {
  rackDrawButtonText(EDIT_BUTTONS[0],false,"- DECREASE");
  rackDrawButtonText(EDIT_BUTTONS[1],false,"OK / NEXT");
  rackDrawButtonText(EDIT_BUTTONS[2],false,"+ INCREASE");
}

static void rackRenderSettings()
{
  fg_color = 0x0000;
  bg_color = 0xFFFF;
  gfxClear(false);

  rackSettingsSelectPageForFocus();
  {
    String hdr = rackSettingsEditing ? String("EDIT SETTING") : (rackSettingsPage==0 ? String("SETTINGS 1/2") : String("SETTINGS 2/2 - LOT / ID"));
    // v27: A99 was just inside 350 px at the common menu size, while A100
    // crossed the limit and dropped an entire font step. Reserve enough width for
    // the longer SENSOR/QTY header through A999, keeping the same visual size.
    int hs = rackTextSizeToFit(hdr, rackDraftMenuTextSize, 350);
    gfxText(15, rackUiY(2), hdr.c_str(), min(hs,max(1,rackUiH(18)/GLYPH_H)), true, true);
  }
  // Show the touch-controller health *on the LCD*, because GPIO19/20 are
  // also the ESP32-S3 native USB pins and Serial CDC may be unavailable.
  // Accessible using the physical encoder even if CTP itself is not working.
  String touchLabel = "CTP ";
  if (rackTouchController != RACK_TOUCH_NONE) {
    touchLabel += rackTouchControllerName();
    char address[8];
    snprintf(address, sizeof(address), "@%02X", (unsigned)rackTouchAddress);
    touchLabel += address;
    touchLabel += " T";
    touchLabel += String((unsigned long)rackTouchTapCount);
  } else if (rackTouchUnrecognizedAddress) {
    char address[14];
    snprintf(address, sizeof(address), "UNKNOWN@%02X", (unsigned)rackTouchUnrecognizedAddress);
    touchLabel += address;
  } else {
    touchLabel += "NOT FOUND";
  }
  String state = rackSettingsEditing ? "USE - / OK / + BUTTONS"
                                      : (rackSettingsHasUnsavedChanges() ? "UNSAVED - SAVE OR CANCEL" : "SAVED");
  if (!rackSettingsEditing) state = touchLabel + " " + (rackTouchCalMatches() ? state : String("3 MISSES=CAL")) + (rackSettingsIdleMs ? " / "+String(rackSettingsIdleMs/1000)+"S EXIT" : String(" / NO EXIT"));
  int stateSize = rackTextSizeToFit(state, rackDraftMenuTextSize, 560);
  stateSize=min(stateSize,max(1,rackUiH(18)/GLYPH_H));
  int stateX = 945 - gfxTextWidth(state.c_str(), stateSize);
  gfxText(stateX, rackUiY(2), state.c_str(), stateSize, true, true);
  if(!rackSettingsEditing) {
    String diag="TOUCH #"+String(rackTouchTapCount)+" RAW "+String(rackTouchActivityX)+","+String(rackTouchActivityY)+" GUI "+String(rackLastGuiX)+","+String(rackLastGuiY)+" ACK ERR "+String(rackTouchAckFailures);
    gfxText(15,rackUiY(22),diag.c_str(),rackFitBoxFont(diag,{15,0,gfxWidth()-30,rackUiH(18)},2),true,true);
  }

  rackSettingsSelectPageForFocus();

  String labels[SETTINGS_BUTTON_COUNT];
  labels[0] = "SHELF " + rackPreviewShelfId();
  if (rackSettingsEditing && rackFocusIndex == 0) {
    labels[0] += " [" + String(rackSettingsEditPos + 1) + "]";
  }
  labels[1] = "VER " + String(rackDraftLotVersion);
  if (rackSettingsEditing && rackFocusIndex == 1) {
    labels[1] += " [" + String(rackSettingsEditPos + 1) + "]";
  }
  labels[2] = "REV " + String(rackDraftLotRevision);

  uint16_t y = rackDraftLotYearFull;
  labels[3] = "YEAR " + String(y) + "(" + String(rackYearCodeFromFull(y)) + ")";

  labels[4] = "MONTH " + rackMonthCodeValue(rackDraftLotMonth);
  labels[5] = "DAY " + String(rackDraftLotDay);
  labels[6] = "SEQ " + rackSeqTextValue(rackDraftLotSequence);
  labels[7] = rackDraftUiMode == RACK_UI_QTY ? "MODE QTY" : (rackDraftUiMode == RACK_UI_SENSOR ? "MODE SENSOR" : "MODE WCS");
  labels[8] = rackDraftShowSensorInfo ? "SENSOR INFO SHOW" : "SENSOR INFO HIDE";
  labels[9] = rackDraftAutoFit ? "FIT AUTO" : "FIT MANUAL";
  labels[10] = "ALL TEXT SIZE";
  labels[11] = "WCS CONFIG";
  labels[12] = "WIFI CONFIG";
  labels[13] = rackDraftRotate180 ? "ROTATE 180 ON" : "ROTATE 180 OFF";
  labels[14] = "SAVE";
  labels[15] = "CANCEL";
  labels[16] = "TOUCH TOOLS";

  labels[17] = rackSettingsPage==0 ? "MORE / ID >" : "< MAIN MENU";
  labels[18] = rackDraftSettingsIdleMs ? "EXIT "+String(rackDraftSettingsIdleMs/1000)+"S" : String("EXIT OFF");
  if (rackSettingsEditing) {
    rackDrawSettingsPreview();
    rackDrawButtonText({15,169,930,24,"VALUE"},false,labels[rackFocusIndex]);
    rackDrawLargeEditButtons();
    return;
  }
  for (int i = 0; i < SETTINGS_BUTTON_COUNT; i++) {
    if(rackSettingsButtonVisible(i)) rackDrawButtonText(SETTINGS_BUTTONS[i], i == rackFocusIndex, labels[i]);
  }

}

static uint8_t rackDraftFontValue(int index)
{
  switch (index) {
    case 0: return rackDraftShelfTextSize;
    case 1: return rackDraftLotLabelTextSize;
    case 2: return rackDraftLotTextSize;
    case 3: return rackDraftQtyLabelTextSize;
    case 4: return rackDraftQtyTextSize;
    case 5: return rackDraftUnitTextSize;
    case 6: return rackDraftSensorStateTextSize;
    case 7: return rackDraftSensorInfoTextSize;
    case 8: return rackDraftMqttTextSize;
    case 9: return rackDraftHbTextSize;
    case 10: return rackDraftSettingsButtonTextSize;
    case 11: return rackDraftMenuTextSize;
    case 12: return rackDraftWcsRfidTextSize;
    default: return 2;
  }
}

static String rackFontPreviewText(int index)
{
  switch (index) {
    case 0: return labelState.shelf_id;
    case 1: return "LOT ID";
    case 2: return rackPreviewLotId();
    case 3: return "QTY";
    case 4: return labelState.quantity < 0 ? "-" : String(labelState.quantity);
    case 5: return labelState.unit;
    case 6: return rackSensorStatusText();
    case 7: return "S1 1   S2 1";
    case 8: return "MQTT ONLINE";
    case 9: return "HB *";
    case 10: return "SETTINGS";
    case 11: return "MENU TEXT";
    case 12: return rackWcsRfid.length() ? rackWcsRfid : "RFID123456";
    default: return "TEXT";
  }
}

static void rackRenderTextSizes()
{
  fg_color = 0x0000;
  bg_color = 0xFFFF;
  gfxClear(false);

  int previewIndex = constrain(rackFocusIndex, 0, 12);
  String preview = rackFontPreviewText(previewIndex);
  uint8_t requested = rackDraftFontValue(previewIndex);

  String title = "ALL TEXT SIZE  " + String(requested);
  int titleSize = rackTextSizeToFit(title, rackDraftMenuTextSize, 360);
  gfxText(15, rackUiY(2), title.c_str(), min(titleSize,max(1,rackUiH(23)/GLYPH_H)), true, true);

  String modeHint = rackSettingsEditing ? "ROTATE / TOUCH +/-   CLICK=OK"
                                        : "SELECT TEXT -> CLICK TO EDIT";
  int hintSize = rackTextSizeToFit(modeHint, rackDraftMenuTextSize, 520);
  hintSize=min(hintSize,max(1,rackUiH(23)/GLYPH_H));
  int hx = 945 - gfxTextWidth(modeHint.c_str(), hintSize);
  gfxText(hx, rackUiY(2), modeHint.c_str(), hintSize, true, true);

  if (rackSettingsEditing) {
  // Large preview area so even the biggest QTY setting can be judged before SAVE.
  const int boxY = rackUiY(30);
  const int boxH = rackUiH(108);
  gfxRect(8, boxY, 944, boxH, 2, true);

  int actual = rackTextSizeToFit(preview, requested, 920);
  while (actual > 1 && GLYPH_H * actual > boxH - 4) actual--;

  int px;
  if (previewIndex == 2) {
    // LOT value uses the same compact spacing rule as the main page.
    actual = rackLotTextSizeToFit(preview, requested, 920);
    int pw = rackLotTextWidth(preview, actual);
    px = (gfxWidth() - pw) / 2;
    int py = boxY + (boxH - GLYPH_H * actual) / 2;
    rackDrawLotText(px, py, preview, actual, true);
  } else {
    px = (gfxWidth() - gfxTextWidth(preview.c_str(), actual)) / 2;
    int py = boxY + (boxH - GLYPH_H * actual) / 2;
    gfxText(px, py, preview.c_str(), actual, true, true);
  }

  rackDrawLargeEditButtons();
  return;
  }
  String labels[TEXT_SIZE_BUTTON_COUNT];
  labels[0] = "SHELF " + String(rackDraftShelfTextSize);
  labels[1] = "LOT LABEL " + String(rackDraftLotLabelTextSize);
  labels[2] = "LOT VALUE " + String(rackDraftLotTextSize);
  labels[3] = "QTY LABEL " + String(rackDraftQtyLabelTextSize);
  labels[4] = "QTY VALUE " + String(rackDraftQtyTextSize);
  labels[5] = "EA/UNIT " + String(rackDraftUnitTextSize);
  labels[6] = "SENSOR STATE " + String(rackDraftSensorStateTextSize);
  labels[7] = "S1/S2 " + String(rackDraftSensorInfoTextSize);
  labels[8] = "MQTT " + String(rackDraftMqttTextSize);
  labels[9] = "HB " + String(rackDraftHbTextSize);
  labels[10] = "SETTINGS BTN " + String(rackDraftSettingsButtonTextSize);
  labels[11] = "MENU TEXT " + String(rackDraftMenuTextSize);
  labels[12] = "WCS RFID " + String(rackDraftWcsRfidTextSize);
  labels[13] = "BACK";

  for (int i = 0; i < TEXT_SIZE_BUTTON_COUNT; ++i) {
    rackDrawButtonText(TEXT_SIZE_BUTTONS[i], i == rackFocusIndex, labels[i]);
  }
}

static void rackRenderWcsSettings()
{
  fg_color=0;bg_color=0xFFFF;gfxClear(false);
  String title="WCS SETTINGS - CHANGES APPLY WITH PARENT SAVE";
  gfxText(15,rackUiY(4),title.c_str(),rackFitBoxFont(title,{15,0,925,rackUiH(35)},3),true,true);
  const String ip="BROKER " + rackDraftWcsBroker + ":" + String(rackDraftWcsPort);
  gfxText(15,rackUiY(32),ip.c_str(),rackFitBoxFont(ip,{15,0,920,rackUiH(28)},4),true,true);
  const String id="CELL " + rackDraftWcsERackId + " / " + rackDraftWcsLocation;
  gfxText(15,rackUiY(62),id.c_str(),rackFitBoxFont(id,{15,0,925,rackUiH(28)},4),true,true);
  String guide="INPUT ";guide+=rackDraftWcsTestInputs?"TEST":"GPIO";
  guide+="  S1 ";guide+=(rackDraftWcsTestBits&1)?"ON":"OFF";
  guide+="  S2 ";guide+=(rackDraftWcsTestBits&2)?"ON":"OFF";
  gfxText(15,rackUiY(92),guide.c_str(),rackFitBoxFont(guide,{15,0,925,rackUiH(28)},3),true,true);
  String help = rackSettingsEditing ? ("EDIT CHAR/OCTET " + String(rackSettingsEditPos+1) + "   LEFT -  CENTER NEXT  RIGHT +") : "SELECT: IP/PORT USE NUMERIC KEYPAD";
  if(rackSettingsEditing) {
    gfxText(15,rackUiY(140),help.c_str(),rackFitBoxFont(help,{15,0,925,rackUiH(38)},4),true,true);
    rackDrawLargeEditButtons();return;
  }
  String labels[WCS_SETTINGS_BUTTON_COUNT];
  labels[0]="IP " + rackDraftWcsBroker;
  labels[1]="PORT " + String(rackDraftWcsPort);
  labels[2]="ERACK " + rackDraftWcsERackId;
  labels[3]="LOC " + rackDraftWcsLocation;
  labels[4]=rackDraftWcsTestInputs?"INPUT TEST":"INPUT GPIO";
  labels[5]=(rackDraftWcsTestBits&1)?"TEST S1 ON":"TEST S1 OFF";
  labels[6]=(rackDraftWcsTestBits&2)?"TEST S2 ON":"TEST S2 OFF";
  labels[7]="BACK";
  for(int i=0;i<WCS_SETTINGS_BUTTON_COUNT;++i)
    rackDrawButtonText(WCS_SETTINGS_BUTTONS[i],i==rackFocusIndex,labels[i]);
}

static void rackRenderWcsKeypad()
{
  fg_color=0;bg_color=0xFFFF;gfxClear(false);
  String title=rackWcsKeyForPort ? "WCS BROKER PORT (1..65535)" : ("WCS IP OCTET " + String(rackWcsIpOctetEdit+1) + " (0..255)");
  gfxText(15,rackUiY(5),title.c_str(),rackFitBoxFont(title,{15,0,930,rackUiH(23)},3),true,true);
  String value="VALUE " + rackWcsKeyBuffer;
  gfxText(15,rackUiY(29),value.c_str(),rackFitBoxFont(value,{15,0,930,rackUiH(23)},3),true,true);
  for(int i=0;i<WCS_KEY_BUTTON_COUNT;++i)
    rackDrawButtonText(WCS_KEY_BUTTONS[i],i==rackFocusIndex,String(WCS_KEY_BUTTONS[i].label));
}

// SSID list / password keyboard use the existing canvas + touch/encoder paths.
// All coordinates are logical 960x320 and scale to the vendor 942x240 viewport.
static UiButton rackWifiListButton(int i) {
  if(i < 8) return UiButton{15+(i%4)*235,52+(i/4)*66,225,60,"AP"};
  return UiButton{15+(i-8)*235,228,225,72,"ACTION"};
}
static UiButton rackWifiKeyButton(int i) {
  if(i<30) return UiButton{8+(i%10)*95,66+(i/10)*57,89,53,"KEY"};
  return UiButton{8+(i-30)*105,238,99,73,"ACTION"};
}
static UiButton rackWifiChoiceButton(int i) {
  return UiButton{15+i*315,112,300,140,"CHOICE"};
}
static const char *rackWifiKeyAlphabet() {
  switch(rackWifiKeyMode) {
    case 1:return "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234";
    case 2:return "0123456789!@#$%^&*()-_=+[]{}";
    case 3:return "~`'\"\\|;:,./?<>+-_=()[]{}!@#$%";
    default:return "abcdefghijklmnopqrstuvwxyz1234";
  }
}
static const char *rackWifiKeyAction(int i) {
  static const char* a[]={"Aa","123","SYM","DEL","SPACE","SHOW","JOIN","BACK","CLEAR"};
  return a[i-30];
}
static void rackRenderWifiList() {
  fg_color=0; bg_color=0xFFFF; gfxClear(false);
  String title="WIFI NETWORKS / SCAN / SELECT (2.4GHz)";
  gfxText(15,rackUiY(4),title.c_str(),rackFitBoxFont(title,{15,0,920,rackUiH(26)},3),true,true);
  String status="CURRENT " + (WiFi.status()==WL_CONNECTED?WiFi.SSID():String("OFFLINE"));
  if(rackWifiScanning||rackWifiScanRequested) status+="   SCANNING...";
  else status+="   FOUND " + String(rackWifiApCount) + "  PAGE " + String(rackWifiApPage+1);
  gfxText(15,rackUiY(28),status.c_str(),rackFitBoxFont(status,{15,0,925,rackUiH(22)},3),true,true);
  for(int i=0;i<8;i++) {
    int idx=rackWifiApPage*8+i;
    String label="--";
    if(idx<rackWifiApCount) {
      String ssid=WiFi.SSID(idx);
      if(!ssid.length()) ssid="(HIDDEN)";
      label=String(idx+1)+" "+ssid+" "+String(WiFi.RSSI(idx))+"dBm";
      label+=WiFi.encryptionType(idx)==WIFI_AUTH_OPEN?" OPEN":" LOCK";
    }
    rackDrawButtonText(rackWifiListButton(i),i==rackFocusIndex,label);
  }
  static const char* actions[]={"PREV","NEXT","SCAN","BACK"};
  for(int i=8;i<12;i++) rackDrawButtonText(rackWifiListButton(i),i==rackFocusIndex,actions[i-8]);
}
static void rackRenderWifiPassword() {
  fg_color=0;bg_color=0xFFFF;gfxClear(false);
  String hdr="JOIN WIFI: " + rackWifiSelectedSsid;
  gfxText(10,rackUiY(1),hdr.c_str(),rackFitBoxFont(hdr,{10,0,930,rackUiH(21)},3),true,true);
  if(rackWifiChoosingSaved) {
    String msg="SAVED PASSWORD FOUND - CHOOSE CONNECTION METHOD";
    gfxText(10,rackUiY(40),msg.c_str(),rackFitBoxFont(msg,{10,0,930,rackUiH(27)},3),true,true);
    static const char *choices[]={"USE SAVED","NEW PASSWORD","BACK"};
    for(int i=0;i<3;i++) rackDrawButtonText(rackWifiChoiceButton(i),i==rackFocusIndex,choices[i]);
    return;
  }
  String masked;
  if(rackWifiPassVisible) masked=rackWifiTypedPass;
  else for(size_t i=0;i<rackWifiTypedPass.length();i++) masked+='*';
  String line="PASS (" + String(rackWifiTypedPass.length()) + "/63): " + masked;
  gfxText(10,rackUiY(23),line.c_str(),rackFitBoxFont(line,{10,0,930,rackUiH(23)},3),true,true);
  String msg=rackWifiJoinMessage;
  if(!rackWifiJoining && !rackWifiJoinRequested && msg.startsWith("CONNECTED") &&
     WiFi.status()==WL_CONNECTED && WiFi.SSID()==rackWifiSelectedSsid)
    msg += "  IP " + WiFi.localIP().toString();
  gfxText(10,rackUiY(45),msg.c_str(),rackFitBoxFont(msg,{10,0,930,rackUiH(20)},3),true,true);
  const char *alphabet=rackWifiKeyAlphabet();
  const int n=strlen(alphabet);
  for(int i=0;i<30;i++) {
    String lab = i<n ? String(alphabet[i]) : "";
    rackDrawButtonText(rackWifiKeyButton(i),i==rackFocusIndex,lab);
  }
  for(int i=30;i<RACK_WIFI_KEY_COUNT;i++) {
    String lab=rackWifiKeyAction(i);
    if(i==30) lab=rackWifiKeyMode==1?"abc":"ABC";
    if(i==35) lab=rackWifiPassVisible?"HIDE":"SHOW";
    rackDrawButtonText(rackWifiKeyButton(i),i==rackFocusIndex,lab);
  }
}

static const UiButton TOUCH_TOOL_BUTTONS[] = {
  {15,238,225,75,"CALIBRATE"},{250,238,225,75,"SAVE"},
  {485,238,225,75,"RESET"},{720,238,225,75,"BACK"}
};
static void rackTouchTarget(int index,int &x,int &y) {
  static const int xp[]={12,88,12,88,50},yp[]={19,19,78,78,50};
  x=(gfxWidth()-1)*xp[index]/100; y=(gfxHeight()-1)*yp[index]/100;
}
static void rackDrawCross(int x,int y,int r) {
  gfxRect(x-r,y-r,2*r+1,2*r+1,2,true);
  gfxFillRect(x-r-5,y,2*r+11,1,true);
  gfxFillRect(x,y-r-5,1,2*r+11,true);
}
static void rackRenderTouchTools() {
  fg_color=0; bg_color=0xFFFF; gfxClear(false);
  if(rackScreen==RACK_SCREEN_TOUCH_CAL) {
    String msg="CALIBRATION " + String(rackCalIndex+1) + "/5 - TAP CROSS ONCE, RELEASE";
    rackDrawTextBox(msg,{4,0,gfxWidth()-8,rackUiH(25)},3,true);
    rackDrawTextBox("ENCODER PRESS: CANCEL | 90S TOTAL",{4,rackUiY(289),gfxWidth()-8,rackUiH(28)},3,true);
    int x,y;rackTouchTarget(rackCalIndex,x,y);rackDrawCross(x,y,12);
    return;
  }
  String hdr=String("TOUCH TEST | ")+rackTouchControllerName()+" | "+(rackTouchCalMatches()?"CALIBRATED":"DEFAULT MAP");
  if(rackCalChanged) hdr+=" | UNSAVED";
  rackDrawTextBox(hdr,{5,0,gfxWidth()-10,rackUiH(25)},3,true);
  String status=(rackTestX<0 ? String("NO SAMPLE | ") : "RAW " + String(rackTestRawX)+","+String(rackTestRawY)+"  GUI "+String(rackTestX)+","+String(rackTestY)+" | ")+rackCalMessage;
  rackDrawTextBox(status,{5,rackUiY(28),gfxWidth()-10,rackUiH(24)},3,true);
  int top=rackUiY(60),bottom=rackUiY(231);
  gfxRect(8,top,gfxWidth()-16,bottom-top,1,true);
  for(int i=1;i<4;++i) gfxFillRect(gfxWidth()*i/4,top,1,bottom-top,true);
  for(int i=1;i<3;++i) gfxFillRect(8,top+(bottom-top)*i/3,gfxWidth()-16,1,true);
  if(rackTestX>=18 && rackTestX<gfxWidth()-18 && rackTestY>=top+10 && rackTestY<bottom-10) rackDrawCross(rackTestX,rackTestY,5);
  for(int i=0;i<4;++i) rackDrawButtonText(TOUCH_TOOL_BUTTONS[i],i==rackFocusIndex,String(TOUCH_TOOL_BUTTONS[i].label));
}
static void rackRender()
{
  if (canvas == nullptr || canvas_front == nullptr) return;

  if (rackLcdDiagUntil != 0) {
    // Serial-only short self-test; no MQTT display is generated locally.
    // Both raw LCD and QTY palette tests use this SAME RGB DMA render path.
    String title;
    if (rackLcdDiagMode == 3) {
      const int exampleQty[5] = {-1, 0, 3, 8, 20};
      const int qty = exampleQty[rackLcdDiagPattern % 5];
      bg_color = rackThemeForQuantity(qty);
      title = String("QTY COLOR  QTY=") + (qty < 0 ? String("NO DATA") : String(qty));
    } else {
      const uint16_t rawColor[] = {0xF800,0x07E0,0x001F,0xFFFF,0x0000,0xFFE0,RACK_QTY_ORANGE};
      bg_color = rawColor[rackLcdDiagPattern % 7];
      title = "ERACK LCD 240x960  PATTERN " + String(rackLcdDiagPattern % 7);
    }
    fg_color = (bg_color == 0xFFFF || bg_color == 0xFFE0 || bg_color == 0x07E0 || bg_color == RACK_QTY_ORANGE) ? 0x0000 : 0xFFFF;
    gfxClear(false);
    rackDrawTextBox(title,{12,10,gfxWidth()-24,gfxHeight()-20},8,true);
  } else if (rackScreen == RACK_SCREEN_MAIN) rackRenderMain();
  else if (rackScreen == RACK_SCREEN_SETTINGS) rackRenderSettings();
  else if (rackScreen == RACK_SCREEN_WCS_SETTINGS) rackRenderWcsSettings();
  else if (rackScreen == RACK_SCREEN_WCS_KEYPAD) rackRenderWcsKeypad();
  else if (rackScreen == RACK_SCREEN_WIFI_LIST) rackRenderWifiList();
  else if (rackScreen == RACK_SCREEN_WIFI_PASSWORD) rackRenderWifiPassword();
  else if (rackScreen == RACK_SCREEN_TOUCH_TEST || rackScreen == RACK_SCREEN_TOUCH_CAL) rackRenderTouchTools();
  else rackRenderTextSizes();

  // Do not expose a half-drawn canvas to RGB DMA. The ISR swaps buffers only
  // at the next frame boundary. Colors are committed together with the pixels.
  pending_fg_color = fg_color;
  pending_bg_color = bg_color;
  if (canvas_single_buffer) {
    scan_fg_color = pending_fg_color;
    scan_bg_color = pending_bg_color;
    canvas_swap_pending = false;
  } else canvas_swap_pending = true;
  rackScreenDirty = false;
  rackHeartbeatDirty = false;
}

// Heartbeat animation updates only the HB text itself.
// IMPORTANT: do not clear a large fixed upper-right rectangle here.  The LOT
// value can begin around y=74, so the old 620,2,330,76 clear box erased the
// top pixels of the right side of the LOT ID (for example 15-001).
// The current front buffer is copied to the back buffer, then only the exact
// HB row is cleared and redrawn before the frame-boundary buffer swap.
static void rackRenderHeartbeatOnly()
{
  if (rackScreen != RACK_SCREEN_MAIN || rackUiMode == RACK_UI_WCS || canvas == nullptr || canvas_front == nullptr) {
    rackHeartbeatDirty = false;
    return;
  }

  if (rackAutoFit || gfxHeight()!=320) {
    rackRender(); // Responsive header is part of the full content layout.
    return;
  }
  memcpy(canvas, canvas_front, CANVAS_BYTES);
  fg_color = rackCurrentForeground();
  bg_color = rackCurrentBackground();

  if (rackShowStatus) {
    const int rightX = 945;

    // Reproduce the exact status layout used by rackDrawMainTopRightStatus().
    String mqttStatus = rackMqttStatusText();
    int mqttSize = rackTextSizeToFit(mqttStatus, rackMqttTextSize, 300);

    String hb = rackHeartbeatText();
    int hbSize = rackTextSizeToFit(hb, rackHbTextSize, 240);
    int hbX = rightX - gfxTextWidth(hb.c_str(), hbSize);
    int hbY = 8 + GLYPH_H * mqttSize + 2;

    // Clear only the HB text cell, with a tiny safety margin.
    // This can never erase the LOT row below it.
    int clearX = hbX - 2;
    int clearY = hbY - 1;
    int clearW = gfxTextWidth(hb.c_str(), hbSize) + 4;
    int clearH = GLYPH_H * hbSize + 2;

    if (clearX < 0) clearX = 0;
    if (clearY < 0) clearY = 0;
    if (clearX + clearW > gfxWidth()) clearW = gfxWidth() - clearX;
    if (clearY + clearH > gfxHeight()) clearH = gfxHeight() - clearY;

    if (clearW > 0 && clearH > 0) {
      gfxFillRect(clearX, clearY, clearW, clearH, false);
    }

    // MQTT text is unchanged during a heartbeat-only refresh; redraw the whole
    // status pair so the layout remains exactly the same as a full render.
    rackDrawMainTopRightStatus();
  }

  pending_fg_color = fg_color;
  pending_bg_color = bg_color;
  if (canvas_single_buffer) {
    scan_fg_color = pending_fg_color;
    scan_bg_color = pending_bg_color;
    canvas_swap_pending = false;
  } else canvas_swap_pending = true;
  rackHeartbeatDirty = false;
}

// ---------------- MQTT ----------------
static void rackPublishDisplayConfig()
{
  // Never touch PubSubClient from the UI task while its connect() is running
  // on the network worker task. The latest config is published automatically
  // immediately after a successful reconnect.
  if (rackUiMode == RACK_UI_WCS || rackMqttConnectInProgress || !rackMqtt.connected()) return;

  // Config topic is already subscribed by the supplied Windows controller.
  // Keep existing display-config fields and add the committed LOT ID/settings.
  // retain=true means reconnecting clients can see the latest saved LOT configuration.
  String payload;
  payload.reserve(700);
  payload = "{\"type\":\"rack_label_display_config\",\"shelf_id\":\"";
  payload += labelState.shelf_id;
  payload += "\",\"lot_id\":\"";
  payload += rackCurrentLotId();
  payload += "\",\"lot_components\":{";
  payload += "\"version\":\"";
  payload += String(rackLotVersion);
  payload += "\",";
  payload += "\"revision\":\"";
  payload += String(rackLotRevision);
  payload += "\",";
  payload += "\"year\":";
  payload += String(rackLotYearFull);
  payload += ",";
  payload += "\"year_code\":\"";
  payload += String(rackYearCodeFromFull(rackLotYearFull));
  payload += "\",";
  payload += "\"month\":";
  payload += String(rackLotMonth);
  payload += ",";
  payload += "\"month_code\":\"";
  payload += rackMonthCode();
  payload += "\",";
  payload += "\"day\":";
  payload += String(rackLotDay);
  payload += ",";
  payload += "\"sequence\":";
  payload += String(rackLotSequence);
  payload += "},";
  payload += "\"esp_font_sizes\":{";
  payload += "\"shelf\":" + String(rackShelfTextSize) + ",";
  payload += "\"lot_label\":" + String(rackLotLabelTextSize) + ",";
  payload += "\"lot\":" + String(rackLotTextSize) + ",";
  payload += "\"qty_label\":" + String(rackQtyLabelTextSize) + ",";
  payload += "\"qty\":" + String(rackQtyTextSize) + ",";
  payload += "\"unit\":" + String(rackUnitTextSize) + ",";
  payload += "\"sensor_state\":" + String(rackSensorStateTextSize) + ",";
  payload += "\"sensor_info\":" + String(rackSensorInfoTextSize) + ",";
  payload += "\"mqtt\":" + String(rackMqttTextSize) + ",";
  payload += "\"hb\":" + String(rackHbTextSize) + ",";
  payload += "\"settings_button\":" + String(rackSettingsButtonTextSize) + ",";
  payload += "\"menu\":" + String(rackMenuTextSize);
  payload += "},";
  payload += "\"ui_mode\":\"";
  payload += (rackUiMode == RACK_UI_QTY ? "QTY" : (rackUiMode == RACK_UI_SENSOR ? "SENSOR" : "WCS"));
  payload += "\",";
  payload += "\"sensor_pins\":{\"s1\":";
  payload += String(SENSOR1_PIN);
  payload += ",\"s2\":";
  payload += String(SENSOR2_PIN);
  payload += "},";
  payload += "\"sensor_info_visible\":";
  payload += (rackShowSensorInfo ? "true" : "false");
  payload += ",";
  payload += "\"sensor_rule\":\"11=GREEN,10/01=YELLOW,00=RED\",";
  payload += "\"quantity_colors\":[";
  payload += "{\"min\":0,\"max\":0,\"background\":\"#FF0000\",\"foreground\":\"#000000\"},";
  payload += "{\"min\":1,\"max\":5,\"background\":\"#FF8000\",\"foreground\":\"#000000\"},";
  payload += "{\"min\":6,\"max\":10,\"background\":\"#FFFF00\",\"foreground\":\"#000000\"},";
  payload += "{\"min\":11,\"max\":null,\"background\":\"#00FF00\",\"foreground\":\"#000000\"}]}";

  bool ok = rackMqtt.publish(rackTopicConfig.c_str(), payload.c_str(), true);
  Serial.print("[MQTT] LOT/config publish ");
  Serial.print(ok ? "OK: " : "FAILED: ");
  Serial.println(rackCurrentLotId());
}

static uint8_t rackWcsReadBits()
{
  return rackWcsTestInputs ? rackWcsTestBits : rackSensorStableBits;
}

// Keep the documented /status payload EXACTLY as WCS expects.  The OTA PC
// may separately subscribe to the opt-in /info topic to learn factory MAC
// for boards discovered over MQTT (including ERX000, without a USB history).
// This contains no Wi-Fi password or other credentials.
static void rackWcsPublishInfoOnce()
{
  if (rackUiMode!=RACK_UI_WCS || rackWcsInfoSent || !rackMqttOnline ||
      !rackWcsMqtt.connected() || !rackWcsMqtt.onlineConfirmed()) return;
  const String mac = rackProvisionMac();
  if (mac=="ERROR") return;
  if (rackWcsConnectedClientId.isEmpty()) return;
  const String payload="{\"mac\":\"" + mac + "\",\"clientId\":\"" +
                       rackWcsConnectedClientId + "\",\"ip\":\"" + WiFi.localIP().toString() + "\"}";
  if (rackWcsMqtt.publish(rackWcsTopicInfo,payload,true)) {
    rackWcsInfoSent = true;
    Serial.println("[WCS INFO] factory MAC published to retained /info");
  }
}

static void rackWcsPublishSensor(int sensorId)
{
  if (!rackMqttOnline || !rackWcsMqtt.connected() || rackUiMode!=RACK_UI_WCS) return;
  const uint8_t bits=rackWcsReadBits();
  ++rackWcsSeq;
  String body="{\"seq\":"+String(rackWcsSeq)+",\"sensorId\":"+String(sensorId)+",\"state\":\""+
              ((bits & (1u<<(sensorId-1))) ? "ON" : "OFF") + "\"}";
  if (!rackWcsMqtt.publish(rackWcsTopicSensor,body,false)) {
    // Do not silently acknowledge a sync whose snapshot could not be queued.
    // Closing the session triggers LWT; WCS requests a fresh snapshot on ONLINE.
    Serial.println("[WCS] sensor publish failed; WCS will request sync after reconnect");
    rackWcsMqtt.stop();
    rackMqttOnline=false;
    return;
  }
  rackWcsLastReportedBits=bits;
}

// Optional Controller-only diagnostic, standard SYNC {} always returns just sensors.
static void rackWcsReplyInfo(const String &msg)
{
  String token;
  if (!jsonReadString(msg,"erackInfoRequest",token) || token.length()!=32 ||
      !rackMqttOnline || !rackWcsMqtt.connected() || rackWcsConnectedClientId.isEmpty()) return;
  for (unsigned i=0;i<token.length();++i) {
    const char c=token[i]; if (!((c>='0' && c<='9') || (c>='a' && c<='f'))) return;
  }
  const String mac=rackProvisionMac(); if(mac=="ERROR")return;
  const String payload="{\"mac\":\""+mac+"\",\"clientId\":\""+rackWcsConnectedClientId+
    "\",\"ip\":\""+WiFi.localIP().toString()+"\",\"fwVersion\":\""+FW_VERSION+
    "\",\"requestId\":\""+token+"\",\"capability\":\"erack-info-v1\",\"locationMove\":true}";
  rackWcsMqtt.publish(rackWcsTopicInfo,payload,false);
}

static void rackWcsMqttMessage(const String &topic, const String &msg)
{
  if (rackUiMode!=RACK_UI_WCS) return;
  if (ErackOTA::handleCommand(topic,msg)) return;
  if (topic==rackWcsTopicSync) {
    rackWcsPublishSensor(1);
    rackWcsPublishSensor(2);
    rackWcsReportInitialized=rackMqttOnline && rackWcsMqtt.connected();
    if (rackWcsReportInitialized) { Serial.println("[WCS] sync -> S1 and S2 snapshots"); rackWcsReplyInfo(msg); }
    return;
  }
  if (topic!=rackWcsTopicDisplay) return;
  String nextState,nextRfid;
  if (!jsonReadString(msg,"state",nextState)) return;
  const bool unknownState = nextState!="EMPTY" && nextState!="DISABLED" && nextState!="INBOUNDING" &&
      nextState!="INBOUND" && nextState!="ERROR" && nextState!="RESERVED";
  if (unknownState) {
    nextState="DISABLED"; // unknown state: black, do not infer any business state.
  }
  // Strict top-level JSON fields, optional blink defaults to false.
  ErackJson::Object displayJson(msg.c_str(),msg.length());
  bool blink=false;
  if (displayJson.has("blink") && !displayJson.boolean("blink",blink)) return;
  if (nextState=="INBOUND" && (!jsonReadString(msg,"rfid",nextRfid) || nextRfid.isEmpty())) return;
  if (!unknownState && nextState!="INBOUND" && displayJson.has("rfid")) {String ignored; if(!jsonReadString(msg,"rfid",ignored) || !ignored.isEmpty()) return;}
  // refSeq is diagnostics only, never an input to local business logic.
  uint32_t refSeq=0;
  displayJson.unsignedInt("refSeq",refSeq);
  // errorCode is for logs only; it must never be drawn on the LCD.
  String errorCode;
  if (nextState=="ERROR" && displayJson.has("errorCode") && !jsonReadString(msg,"errorCode",errorCode)) return;
  if (!unknownState && nextState!="ERROR" && displayJson.has("errorCode")) {String ignored; if(!jsonReadString(msg,"errorCode",ignored) || !ignored.isEmpty()) return;}
  errorCode.replace("\n"," ");errorCode.replace("\r"," ");
  if(errorCode.length()>96)errorCode.remove(96);
  rackWcsState=nextState;
  rackWcsRfid=nextRfid;
  rackWcsBlink=blink;
  rackWcsBlinkBlack=false;
  rackWcsBlinkSince=millis();
  rackWcsDisplayValid=true;
  rackScreenDirty=true;
  // No errorCode or refSeq appears on the LCD.
  Serial.printf("[WCS] display refSeq=%lu state=%s blink=%d errorCode=%s base=0x%04X flash=%s\n",
                (unsigned long)refSeq,rackWcsState.c_str(), blink?1:0,
                errorCode.c_str(),(unsigned)rackWcsStateBackground(),
                blink ? "STATE/BLACK" : "OFF");
}

static void rackMqttCallback(char *topic, byte *payload, unsigned int length)
{
  String msg;
  msg.reserve(length + 1);
  for (unsigned int i = 0; i < length; i++) msg += (char)payload[i];

  if (String(topic) == rackTopicHeartbeat) {
    // Remote heartbeat is only diagnostic. Do not interrupt or resynchronize
    // the independent LCD heartbeat animation when network packets arrive.
    rackLastHeartbeatMs = millis();
    ++rackHeartbeatRxCount;
    Serial.printf("[HB RX] topic=%s count=%lu\n", rackTopicHeartbeat.c_str(),
                  (unsigned long)rackHeartbeatRxCount);
    return;
  }

  if (String(topic) != rackTopicLabel) return;

  String tmp;
  int q;

  // SHELF ID is a local persistent setting and determines the MQTT topic;
  // incoming payload shelf_id is informational and does not overwrite it.
  if (jsonReadString(msg, "shelf_id", tmp) && tmp != labelState.shelf_id) {
    Serial.print("[MQTT] ignoring payload shelf_id=");
    Serial.print(tmp);
    Serial.print(" (local shelf=");
    Serial.print(labelState.shelf_id);
    Serial.println(")");
  }
  // LOT ID shown on the LCD is now composed locally from the editable
  // VERSION/REV/YEAR/MONTH/DAY/SEQ settings. Incoming MQTT lot_id is
  // intentionally not allowed to overwrite that local setting.
  if (jsonReadString(msg, "lot_id", tmp))   labelState.lot_id = tmp;
  if (jsonReadInt(msg, "quantity", q))      labelState.quantity = q;
  if (jsonReadString(msg, "unit", tmp))     labelState.unit = tmp;

  labelState.has_background_override = false;
  if (jsonReadString(msg, "background", tmp)) {
    uint16_t c;
    if (parseHexColor565(tmp, c)) {
      labelState.background_override = c;
      labelState.has_background_override = true;
    }
  }

  Serial.print("[LABEL] ");
  Serial.println(msg);
  Serial.printf("[QTY COLOR] qty=%d palette=0x%04X override=%d applied=0x%04X\n",
                labelState.quantity, (unsigned)rackThemeForQuantity(labelState.quantity),
                (int)labelState.has_background_override, (unsigned)rackCurrentBackground());
  rackScreenDirty = true;
}

static void rackStartWiFi()
{
  if (WiFi.status() == WL_CONNECTED || rackWifiJoining || rackWifiJoinRequested || rackWifiScanRequested || rackWifiScanning) return;
  const uint32_t now=millis();
  if (rackWifiAttemptInProgress) {
    if ((uint32_t)(now-rackWifiAttemptStartedMs)<RACK_WIFI_ASSOCIATION_TIMEOUT_MS) return;
    rackWifiAttemptInProgress=false;
    Serial.printf("[WiFi RECOVERY] association timeout after %lu ms; retry in %lu ms\n",
                  (unsigned long)RACK_WIFI_ASSOCIATION_TIMEOUT_MS,
                  (unsigned long)RACK_WIFI_RETRY_DELAY_MS);
    WiFi.disconnect(false,false); // keep credentials and STA mode
    rackLastWifiAttemptMs=now;
    return;
  }
  if (rackLastWifiAttemptMs && (uint32_t)(now-rackLastWifiAttemptMs)<RACK_WIFI_RETRY_DELAY_MS) return;
  rackLastWifiAttemptMs=now;
  if (!rackWifiTargetSsid.length()) {
    Serial.println("[WiFi RECOVERY] no SSID; configure Wi-Fi in Settings");
    return;
  }
  Serial.print("[WiFi RECOVERY] association start SSID=");
  Serial.println(rackWifiTargetSsid);

  WiFi.mode(WIFI_STA);
#if !ERACK_WIFI_USE_DHCP
  if (!WiFi.config(WIFI_LOCAL_IP, WIFI_GATEWAY, WIFI_SUBNET, WIFI_DNS1)) {
    Serial.println("[WiFi] static IP config failed");
  } else {
    Serial.print("[WiFi] requested static IP: ");
    Serial.println(WIFI_LOCAL_IP);
  }
#else
  Serial.println("[WiFi] DHCP enabled (per-cell IP assignment)");
#endif
  WiFi.begin(rackWifiTargetSsid.c_str(),rackWifiTargetPass.c_str());
  rackWifiAttemptInProgress=true;
  rackWifiAttemptStartedMs=millis();
  rackScreenDirty = true;
}

static void rackMqttConnectTask(void *parameter)
{
  (void)parameter;

  bool ok = false;
  int state = -1000;

  // Check once more inside the worker because Wi-Fi can disappear between
  // scheduling the task and actually running it.
  if (WiFi.status() == WL_CONNECTED) {
    String clientId = "rack-label-esp32-";
    clientId += rackCurrentShelfId();
    clientId += "-";
    clientId += String((uint32_t)(ESP.getEfuseMac() & 0xFFFFFFFF), HEX);

    Serial.print("[MQTT] async connecting as ");
    Serial.println(clientId);

    // This is the potentially blocking call. It intentionally runs in this
    // worker task instead of loop(), so local sensor/LCD operation never waits
    // for the broker TCP timeout.
    if (rackConnectWorkerUsesWcs) {
      // Operator-selected Client ID: {eRackId}-{locationCode}.
      // Rebuilt from saved identity on every MQTT connection. OTA and Settings
      // identity changes trigger a reboot/reconnect; physical MAC stays intact.
      // BOTH IDs must be unique as a pair per broker to prevent session takeover.
      String wcsClientId=rackWcsERackId + "-" + rackWcsLocation;
      Serial.printf("[WCS MQTT] clientId=%s topicId=%s/%s\n",wcsClientId.c_str(),
                    rackWcsERackId.c_str(),rackWcsLocation.c_str());
      ok=rackWcsMqtt.connect(rackWcsBroker,rackWcsPort,wcsClientId,
                             rackWcsTopicStatus,rackWcsTopicDisplay,rackWcsTopicSync,ErackOTA::commandTopic(),true);
      // Report only the Client ID from the MQTT CONNECT that succeeded.
      rackWcsConnectedClientId = ok ? wcsClientId : "";
      state=ok ? 0 : -2001;
    } else {
      ok = rackMqtt.connect(clientId.c_str());
      state = rackMqtt.state();
    }
  } else {
    state = -1001;
  }

  rackMqttConnectSucceeded = ok;
  rackMqttConnectState = state;
  rackMqttConnectFinished = true;
  rackMqttConnectTaskHandle = nullptr;
  vTaskDelete(nullptr);
}

static void rackStartMqttConnectAsync()
{
  if (WiFi.status() != WL_CONNECTED) return;
  if (rackUiMode==RACK_UI_WCS ? rackWcsMqtt.connected() : rackMqtt.connected()) return;
  if (rackMqttConnectInProgress || rackMqttConnectFinished) return;

  const uint32_t now = millis();
  // Retry gently in the background. This timer no longer affects local UI.
  if (rackLastMqttAttemptMs != 0 && now - rackLastMqttAttemptMs < 5000) return;
  rackLastMqttAttemptMs = now;
  if (rackUiMode==RACK_UI_WCS && (!rackWcsValidId(rackWcsERackId) || !ErackOTA::validLocation(rackWcsLocation))) {
    Serial.println("[WCS] Invalid WCS identity; MQTT blocked until WCS CONFIG SAVE");
    return;
  }

  rackMqttConnectSucceeded = false;
  rackMqttConnectState = 0;
  rackConnectWorkerUsesWcs=(rackUiMode==RACK_UI_WCS);
  rackMqttConnectInProgress = true;

  BaseType_t created = xTaskCreatePinnedToCore(
    rackMqttConnectTask,
    "rack_mqtt_connect",
    6144,
    nullptr,
    1,
    &rackMqttConnectTaskHandle,
    0
  );

  if (created != pdPASS) {
    rackMqttConnectTaskHandle = nullptr;
    rackMqttConnectInProgress = false;
    rackMqttConnectFinished = false;
    rackMqttConnectState = -1002;
    Serial.println("[MQTT] failed to create async connect task");
  } else {
    Serial.println("[MQTT] connect scheduled in background");
  }
}

static void rackFinishMqttConnectAsync()
{
  if (!rackMqttConnectFinished) return;

  const bool ok = rackMqttConnectSucceeded;
  const int state = rackMqttConnectState;

  // The worker has already exited when this flag is observed. From here on,
  // PubSubClient is owned by the Arduino loop task again.
  rackMqttConnectFinished = false;
  rackMqttConnectInProgress = false;

  // RECONNECT may have been pressed while the worker was waiting on TCP.
  // Honor it now without ever blocking the local sensor loop.
  if (rackMqttReconnectRequested || rackConnectWorkerUsesWcs != (rackUiMode==RACK_UI_WCS)) {
    rackMqttReconnectRequested = false;
    if (rackMqtt.connected()) rackMqtt.disconnect();
    rackWcsMqtt.disconnectGracefully();
    rackMqttOnline = false;
    rackLastMqttAttemptMs = 0;
    rackScreenDirty = true;
    Serial.println("[MQTT] reconnect requested - scheduling a fresh attempt");
    return;
  }

  if (ok && (rackConnectWorkerUsesWcs ? rackWcsMqtt.connected() : rackMqtt.connected()) && WiFi.status() == WL_CONNECTED) {
    rackMqttOnline = true;
    if (rackConnectWorkerUsesWcs) {
      rackWcsInfoSent=false; // announce the factory MAC once per successful MQTT reconnect
      rackWcsDisplayValid=false; // black until a fresh WCS display command
      rackWcsBlink=false;rackWcsBlinkBlack=false;
      rackWcsReportInitialized=false; // respond to WCS sync, not an offline replay
      // All early DISPLAY/SYNC/OTA commands run here, after the new-session
      // state is initialized and the socket has returned to the loop task.
      Serial.println("[WCS] connected / subscriptions and online QoS1 retain sent");
      rackWcsMqtt.resumeCallbacks();
      rackMqttOnline=rackWcsMqtt.connected();
      ErackOTA::confirmIfWcsConnected(rackWcsMqtt);
    } else {
      rackMqtt.subscribe(rackTopicLabel.c_str(), 1);
      rackMqtt.subscribe(rackTopicHeartbeat.c_str(), 0);
      rackPublishDisplayConfig();
      Serial.println("[MQTT] connected/subscribed");
    }
  } else {
    if (rackMqtt.connected()) rackMqtt.disconnect();
    rackWcsMqtt.stop();
    rackMqttOnline = false;
    rackWcsConnectedClientId="";
    Serial.printf("[MQTT RECOVERY] connect failed state=%d reason=%s (retry in 5s)\n",
                  state,rackConnectWorkerUsesWcs?rackWcsMqtt.lastError().c_str():"legacy MQTT connect");
  }
  rackScreenDirty = true;
}

static void rackWifiUiService() {
  // Never start scanning or changing Wi-Fi while the MQTT worker owns a socket.
  if(rackWifiScanRequested && !rackMqttConnectInProgress) {
    rackWifiScanRequested=false;
    WiFi.scanDelete();
    rackWifiScanning=true;
    int r=WiFi.scanNetworks(true,false,false,150);
    if(r==WIFI_SCAN_FAILED) {rackWifiScanning=false;rackWifiApCount=0;}
    rackScreenDirty=true;
    Serial.println("[WiFi UI] async scan started");
  }
  if(rackWifiScanning) {
    int n=WiFi.scanComplete();
    if(n>=0) {
      rackWifiScanning=false;rackWifiApCount=n;rackWifiApPage=0;
      rackFocusIndex=0;rackScreenDirty=true;
      Serial.printf("[WiFi UI] scan results=%d\n",n);
    } else if(n==WIFI_SCAN_FAILED) {
      rackWifiScanning=false;rackWifiApCount=0;rackScreenDirty=true;
      Serial.println("[WiFi UI] scan failed; choose SCAN");
    }
  }
  if(rackWifiJoinRequested && !rackMqttConnectInProgress) {
    rackWifiJoinRequested=false;
    rackWifiJoining=true;
    rackWifiAttemptInProgress=false; // on-screen manual JOIN owns STA connection
    rackWifiJoinStartMs=millis();
    rackWifiJoinMessage="CONNECTING...";
    if(rackMqtt.connected()) rackMqtt.disconnect();
    rackWcsMqtt.disconnectGracefully();
    rackMqttOnline=false;
    rackWcsDisplayValid=false;
    rackLastMqttAttemptMs=millis();
    WiFi.disconnect(false,false);
    WiFi.mode(WIFI_STA);
    WiFi.begin(rackWifiSelectedSsid.c_str(),rackWifiTypedPass.c_str());
    Serial.print("[WiFi UI] trying SSID: ");Serial.println(rackWifiSelectedSsid);
    rackScreenDirty=true;
  }
  if(rackWifiJoining) {
    if(WiFi.status()==WL_CONNECTED && WiFi.SSID()==rackWifiSelectedSsid) {
      rackWifiJoining=false;
      rackWifiTargetSsid=rackWifiSelectedSsid;
      rackWifiTargetPass=rackWifiTypedPass;
      rackWifiSavedSsid=rackWifiTargetSsid;
      rackWifiSavedPass=rackWifiTargetPass;
      bool saved=rackSaveWiFiCredentials(rackWifiTargetSsid,rackWifiTargetPass);
      rackWifiJoinMessage=saved?"CONNECTED + SAVED":"CONNECTED (SAVE FAILED)";
      rackWifiTypedPass="";rackWifiPassVisible=false;
      rackLastMqttAttemptMs=0;
      rackScreenDirty=true;
      Serial.print("[WiFi UI] connected IP=");Serial.println(WiFi.localIP());
      if(!saved) Serial.println("[WiFi UI] WARNING: NVS credentials save failed");
    } else if(millis()-rackWifiJoinStartMs>=RACK_WIFI_JOIN_TIMEOUT_MS) {
      rackWifiJoining=false;
      rackWifiJoinMessage=rackWifiAttemptRemembered?"FAILED / PASSWORD REMEMBERED - RETRY OR BACK":"FAILED / TIMEOUT - RECHECK PASSWORD";
      rackWifiPassVisible=false;
      rackScreenDirty=true;
      Serial.println("[WiFi UI] connection timed out; reverting to saved network");
      WiFi.disconnect(false,false);
      rackLastWifiAttemptMs=0;
      if(rackWifiTargetSsid.length()) rackStartWiFi();
    }
  }
}

static void rackServiceNetwork()
{
  static wl_status_t previousWifi = WL_NO_SHIELD;
  static bool previousMqtt = false;

  wl_status_t nowWifi = WiFi.status();
  if (nowWifi == WL_CONNECTED && rackWifiAttemptInProgress) {
    rackWifiAttemptInProgress=false;
    Serial.printf("[WiFi RECOVERY] association OK SSID=%s IP=%s\n",
                  WiFi.SSID().c_str(),WiFi.localIP().toString().c_str());
  }
  if (nowWifi != previousWifi) {
    Serial.printf("[WiFi RECOVERY] status %d -> %d\n",(int)previousWifi,(int)nowWifi);
    previousWifi = nowWifi;
    rackScreenDirty = true;
    if (nowWifi == WL_CONNECTED) {
      Serial.print("[WiFi] IP: ");
      Serial.println(WiFi.localIP());
      // Allow an immediate broker attempt after Wi-Fi comes back.
      if (!rackMqttConnectInProgress) rackLastMqttAttemptMs = 0;
    }
  }

  // Consume the result of a background connect attempt first. This function
  // itself never calls PubSubClient::connect(), so it remains non-blocking.
  rackFinishMqttConnectAsync();
  rackWifiUiService();
  nowWifi = WiFi.status();
  // An explicit on-screen JOIN temporarily owns the Wi-Fi interface.
  if(rackWifiJoinRequested || rackWifiJoining) return;

  if (nowWifi != WL_CONNECTED) {
    rackMqttOnline = false;

    // Do not touch the client object while the worker owns connect(). If the
    // link vanished, that worker will fail/finish on its own.
    if (!rackMqttConnectInProgress && rackMqtt.connected()) rackMqtt.disconnect();
    if (!rackMqttConnectInProgress) rackWcsMqtt.stop();
    rackWcsDisplayValid=false;
    rackStartWiFi();
  } else {
    if (rackUiMode==RACK_UI_WCS) {
      if (!rackMqttConnectInProgress && rackWcsMqtt.connected()) {
        rackMqttOnline=true;
        rackWcsMqtt.loop();
        rackMqttOnline=rackWcsMqtt.connected();
      } else {
        rackMqttOnline=false;
        rackStartMqttConnectAsync();
      }
    } else if (!rackMqttConnectInProgress && rackMqtt.connected()) {
      rackMqtt.loop();
      rackMqttOnline = rackMqtt.connected();
    } else {
      rackMqttOnline=false;
      rackStartMqttConnectAsync();
    }
  }

  const bool nowMqtt = rackMqttOnline;
  if (nowMqtt != previousMqtt) {
    if (rackUiMode==RACK_UI_WCS)
      Serial.printf("[MQTT RECOVERY] %s broker=%s:%u clientId=%s\n",
                    nowMqtt?"ONLINE":"OFFLINE",rackWcsBroker.c_str(),(unsigned)rackWcsPort,
                    rackWcsConnectedClientId.c_str());
    if (!nowMqtt && rackUiMode==RACK_UI_WCS) {rackWcsDisplayValid=false;rackWcsBlink=false;rackWcsBlinkBlack=false;}
    previousMqtt = nowMqtt;
    rackScreenDirty = true;
  }
}

// ---------------- Laser sensors ----------------
static uint8_t rackReadSensorBits()
{
  uint8_t bits = 0;
  if (digitalRead(SENSOR1_PIN) == HIGH) bits |= 0x01;
  if (digitalRead(SENSOR2_PIN) == HIGH) bits |= 0x02;
  return bits;
}

static void rackInitSensors()
{
  pinMode(SENSOR1_PIN, INPUT_PULLDOWN);
  pinMode(SENSOR2_PIN, INPUT_PULLDOWN);

  rackSensorRawBits = rackReadSensorBits();
  rackSensorStableBits = rackSensorRawBits;
  rackSensorRawChangedMs[0] = millis();
  rackSensorRawChangedMs[1] = millis();
  rackLastSensorPollMs = millis();

  Serial.printf("[SENSOR] S1 GPIO%d=%d / S2 GPIO%d=%d\n",
                SENSOR1_PIN, (rackSensorStableBits & 0x01) ? 1 : 0,
                SENSOR2_PIN, (rackSensorStableBits & 0x02) ? 1 : 0);
}

static void rackServiceSensors()
{
  const uint32_t now = millis();
  if (now - rackLastSensorPollMs < SENSOR_POLL_MS) return;
  rackLastSensorPollMs = now;

  const uint8_t bits = rackReadSensorBits();
  const uint8_t previousBits = rackSensorStableBits;
  const uint32_t stableWindow = (rackUiMode==RACK_UI_WCS ? 50u : SENSOR_STABLE_MS);
  // Independent sensor clocks: chatter on one input must not delay the other.
  for (uint8_t sensor = 0; sensor < 2; ++sensor) {
    const uint8_t mask = (uint8_t)(1u << sensor);
    if ((bits ^ rackSensorRawBits) & mask) {
      rackSensorRawBits = (rackSensorRawBits & (uint8_t)~mask) | (bits & mask);
      rackSensorRawChangedMs[sensor] = now;
    }
    if (((rackSensorStableBits ^ rackSensorRawBits) & mask) &&
        now - rackSensorRawChangedMs[sensor] >= stableWindow) {
      rackSensorStableBits = (rackSensorStableBits & (uint8_t)~mask) | (rackSensorRawBits & mask);
    }
  }
  const uint8_t changed = previousBits ^ rackSensorStableBits;
  if (changed) {
    if (rackUiMode==RACK_UI_WCS && !rackWcsTestInputs && rackMqttOnline) {
      if (changed & 1) rackWcsPublishSensor(1);
      if (changed & 2) rackWcsPublishSensor(2);
    }
    Serial.printf("[SENSOR] stable S1=%d S2=%d -> %s\n",
                  (rackSensorStableBits & 0x01) ? 1 : 0,
                  (rackSensorStableBits & 0x02) ? 1 : 0,
                  rackSensorStatusText());
    if (rackScreen == RACK_SCREEN_MAIN && rackUiMode == RACK_UI_SENSOR) {
      rackScreenDirty = true;
    } else if (rackScreen == RACK_SCREEN_SETTINGS && rackDraftUiMode == RACK_UI_SENSOR) {
      rackScreenDirty = true;
    }
  }
}

// ---------------- Encoder ----------------
static void rackInitEncoder()
{
  // Same pin mode and initial CLK sampling as the supplied ENCODER.ino.
  pinMode(CLK_PIN, INPUT_PULLUP);
  pinMode(DT_PIN,  INPUT_PULLUP);
  pinMode(SW_PIN,  INPUT_PULLUP);

  rackLastCLK = digitalRead(CLK_PIN);
  Serial.printf("[ENC] CLK=%d DT=%d SW=%d\n", CLK_PIN, DT_PIN, SW_PIN);
}

static void rackWifiListPress(int idx) {
  if(idx>=0 && idx<8) {
    const int ap=rackWifiApPage*8+idx;
    if(ap>=rackWifiApCount || rackWifiScanning) return;
    rackWifiSelectedSsid=WiFi.SSID(ap);
    if(!rackWifiSelectedSsid.length()) {Serial.println("[WiFi UI] hidden SSID cannot be selected");return;}
    rackWifiSelectedOpen=WiFi.encryptionType(ap)==WIFI_AUTH_OPEN;
    rackWifiTypedPass="";
    rackWifiChoosingSaved=false;rackWifiAttemptRemembered=false;
    if(!rackWifiSelectedOpen) rackWifiChoosingSaved=rackWifiHistoryRead(rackWifiSelectedSsid,rackWifiTypedPass);
    rackWifiKeyMode=0;rackWifiPassVisible=false;
    rackWifiJoinMessage=rackWifiSelectedOpen?"OPEN NETWORK - PRESS JOIN":"TYPE PASSWORD THEN JOIN";
    rackScreen=RACK_SCREEN_WIFI_PASSWORD;
    rackFocusIndex=0;
  } else if(idx==8) {if(rackWifiApPage>0)rackWifiApPage--;rackFocusIndex=0;}
  else if(idx==9) {if((rackWifiApPage+1)*8<rackWifiApCount)rackWifiApPage++;rackFocusIndex=0;}
  else if(idx==10) {rackWifiScanRequested=true;rackWifiApCount=0;rackWifiApPage=0;rackFocusIndex=0;}
  else if(idx==11) {rackScreen=RACK_SCREEN_SETTINGS;rackFocusIndex=12;}
  rackScreenDirty=true;
}
// Save on an explicit connection attempt, even if local validation or Wi-Fi fails.
static void rackWifiRequestJoin() {
  if(rackWifiJoining || rackWifiJoinRequested) return;
  rackWifiPassVisible=false;
  rackWifiAttemptRemembered=false;
  if(!rackWifiSelectedOpen && rackWifiTypedPass.length()) {
    rackWifiAttemptRemembered=rackWifiHistorySave(rackWifiSelectedSsid,rackWifiTypedPass);
    if(!rackWifiAttemptRemembered) Serial.println("[WiFi UI] password history save failed; active settings unchanged");
  }
  if(!rackWifiSelectedOpen && rackWifiTypedPass.length()<8) {
    rackWifiJoinMessage="PASSWORD MUST BE AT LEAST 8 CHARS";
  } else if(rackWifiTypedPass.length()<=63) {
    rackWifiJoinRequested=true;rackWifiJoinMessage="WAITING TO CONNECT...";
  }
}
static void rackWifiPasswordPress(int idx) {
  if(rackWifiJoining || rackWifiJoinRequested) return; // freeze credentials during JOIN
  if(rackWifiChoosingSaved) {
    if(idx==0) {
      rackWifiChoosingSaved=false;rackFocusIndex=36;
      rackWifiRequestJoin();
    } else if(idx==1) {
      rackWifiChoosingSaved=false;rackWifiTypedPass="";rackFocusIndex=0;
      rackWifiJoinMessage="TYPE NEW PASSWORD THEN JOIN";
    } else if(idx==2) {
      rackWifiChoosingSaved=false;rackWifiTypedPass="";rackScreen=RACK_SCREEN_WIFI_LIST;rackFocusIndex=0;
    }
    rackWifiPassVisible=false;rackScreenDirty=true;return;
  }
  if(idx>=0 && idx<30) {
    const char *alphabet=rackWifiKeyAlphabet();
    if(idx<(int)strlen(alphabet) && rackWifiTypedPass.length()<63 && !rackWifiJoining && !rackWifiJoinRequested)
      rackWifiTypedPass+=alphabet[idx];
  } else if(idx==30) rackWifiKeyMode=(rackWifiKeyMode==1?0:1);
  else if(idx==31) rackWifiKeyMode=2;
  else if(idx==32) rackWifiKeyMode=3;
  else if(idx==33) {if(rackWifiTypedPass.length() && !rackWifiJoining) rackWifiTypedPass.remove(rackWifiTypedPass.length()-1);}
  else if(idx==34) {if(rackWifiTypedPass.length()<63 && !rackWifiJoining)rackWifiTypedPass+=' ';}
  else if(idx==35) {rackWifiPassVisible=!rackWifiPassVisible;rackWifiShowSince=millis();}
  else if(idx==38) {rackWifiTypedPass="";rackWifiPassVisible=false;}
  else if(idx==36 && !rackWifiJoining && !rackWifiJoinRequested) {
    rackWifiRequestJoin();
  } else if(idx==37) {
    if(rackWifiJoining || rackWifiJoinRequested) {rackWifiJoinMessage="CONNECTING - PLEASE WAIT";}
    else {rackWifiTypedPass="";rackWifiPassVisible=false;rackScreen=RACK_SCREEN_WIFI_LIST;rackFocusIndex=0;}
  }
  rackScreenDirty=true;
}

static int rackCurrentButtonCount()
{
  if (rackScreen == RACK_SCREEN_MAIN) return MAIN_BUTTON_COUNT;
  if (rackScreen == RACK_SCREEN_SETTINGS) return SETTINGS_BUTTON_COUNT;
  if (rackScreen == RACK_SCREEN_WCS_SETTINGS) return WCS_SETTINGS_BUTTON_COUNT;
  if (rackScreen == RACK_SCREEN_WCS_KEYPAD) return WCS_KEY_BUTTON_COUNT;
  if (rackScreen == RACK_SCREEN_WIFI_LIST) return 12;
  if (rackScreen == RACK_SCREEN_WIFI_PASSWORD) return rackWifiChoosingSaved?3:RACK_WIFI_KEY_COUNT;
  if (rackScreen == RACK_SCREEN_TOUCH_TEST) return 4;
  if (rackScreen == RACK_SCREEN_TOUCH_CAL) return 1;
  return TEXT_SIZE_BUTTON_COUNT;
}

static char rackCycleChar(char current, int delta, const char *alphabet)
{
  const char *p = strchr(alphabet, current);
  int count = strlen(alphabet);
  int idx = p ? (int)(p - alphabet) : 0;
  idx = (idx + delta) % count;
  if (idx < 0) idx += count;
  return alphabet[idx];
}

static void rackAdjustTextSizeSetting(int delta)
{
  if (rackScreen != RACK_SCREEN_TEXT_SIZES || !rackSettingsEditing) return;

  switch (rackFocusIndex) {
    case 0: rackDraftShelfTextSize          = rackClampTextSize((int)rackDraftShelfTextSize + delta, 1, 10); break;
    case 1: rackDraftLotLabelTextSize       = rackClampTextSize((int)rackDraftLotLabelTextSize + delta, 1, 8); break;
    case 2: rackDraftLotTextSize            = rackClampTextSize((int)rackDraftLotTextSize + delta, 2, 12); break;
    case 3: rackDraftQtyLabelTextSize       = rackClampTextSize((int)rackDraftQtyLabelTextSize + delta, 1, 8); break;
    case 4: rackDraftQtyTextSize            = rackClampTextSize((int)rackDraftQtyTextSize + delta, 2, 14); break;
    case 5: rackDraftUnitTextSize           = rackClampTextSize((int)rackDraftUnitTextSize + delta, 1, 8); break;
    case 6: rackDraftSensorStateTextSize    = rackClampTextSize((int)rackDraftSensorStateTextSize + delta, 1, 10); break;
    case 7: rackDraftSensorInfoTextSize     = rackClampTextSize((int)rackDraftSensorInfoTextSize + delta, 1, 8); break;
    case 8: rackDraftMqttTextSize           = rackClampTextSize((int)rackDraftMqttTextSize + delta, 1, 6); break;
    case 9: rackDraftHbTextSize             = rackClampTextSize((int)rackDraftHbTextSize + delta, 1, 6); break;
    case 10: rackDraftSettingsButtonTextSize = rackClampTextSize((int)rackDraftSettingsButtonTextSize + delta, 1, 6); break;
    case 11: rackDraftMenuTextSize           = rackClampTextSize((int)rackDraftMenuTextSize + delta, 1, 4); break;
    case 12: rackDraftWcsRfidTextSize        = rackClampTextSize((int)rackDraftWcsRfidTextSize + delta, 1, 32); break;
    default: return;
  }
  rackScreenDirty = true;
}

static void rackAdjustWcsSetting(int delta)
{
  if (rackScreen!=RACK_SCREEN_WCS_SETTINGS || !rackSettingsEditing) return;
  switch (rackFocusIndex) {
    case 0: {
      int n=rackWcsGetOctet(rackDraftWcsBroker,rackSettingsEditPos);
      rackDraftWcsBroker=rackWcsSetOctet(rackDraftWcsBroker,rackSettingsEditPos,constrain(n+delta,0,255));
      break;
    }
    case 1: rackDraftWcsPort=(uint16_t)constrain((int)rackDraftWcsPort+delta,1,65535);break;
    case 2:
    case 3: {
      String *v=(rackFocusIndex==2 ? &rackDraftWcsERackId : &rackDraftWcsLocation);
      if (rackSettingsEditPos<v->length()) {
        const char *alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_";
        v->setCharAt(rackSettingsEditPos,rackCycleChar((*v)[rackSettingsEditPos],delta,alphabet));
      }
      break;
    }
    case 4: rackDraftWcsTestInputs=!rackDraftWcsTestInputs;break;
    case 5: rackDraftWcsTestBits^=1;break;
    case 6: rackDraftWcsTestBits^=2;break;
  }
  rackScreenDirty=true;
}

static void rackAdjustSetting(int delta)
{
  if (rackScreen != RACK_SCREEN_SETTINGS || !rackSettingsEditing) return;

  switch (rackFocusIndex) {
    case 0: // SHELF ID: edit letter, then numeric value 1..999 as one field.
      if (rackSettingsEditPos == 0) {
        rackDraftShelfLetter = rackCycleShelfLetter(rackDraftShelfLetter, delta);
      } else {
        int v = (int)rackDraftShelfNumber + delta;
        if (v < 1) v = 999;
        if (v > 999) v = 1;
        rackDraftShelfNumber = (uint16_t)v;
      }
      break;
    case 1: // VERSION: draft only, one of 4 alphanumeric chars.
      rackDraftLotVersion[rackSettingsEditPos] = rackCycleChar(
        rackDraftLotVersion[rackSettingsEditPos], delta, LOT_EDIT_CHARS);
      break;
    case 2: // REV draft
      rackDraftLotRevision = rackCycleChar(rackDraftLotRevision, delta, LOT_EDIT_CHARS);
      break;
    case 3: { // Real calendar year; displayed LOT code is derived automatically.
      int v = (int)rackDraftLotYearFull + delta;
      if (v < LOT_YEAR_FIRST) v = LOT_YEAR_LAST;
      if (v > LOT_YEAR_LAST) v = LOT_YEAR_FIRST;
      rackDraftLotYearFull = (uint16_t)v;
      break;
    }
    case 4: { // MONTH 1..12 -> display 1..9, X, Y, Z.
      int v = (int)rackDraftLotMonth + delta;
      while (v < 1) v += 12;
      while (v > 12) v -= 12;
      rackDraftLotMonth = (uint8_t)v;
      break;
    }
    case 5: { // DAY 1..31
      int v = (int)rackDraftLotDay + delta;
      while (v < 1) v += 31;
      while (v > 31) v -= 31;
      rackDraftLotDay = (uint8_t)v;
      break;
    }
    case 6: { // SEQUENCE 001..999
      int v = (int)rackDraftLotSequence + delta;
      if (v < 1) v = 999;
      if (v > 999) v = 1;
      rackDraftLotSequence = (uint16_t)v;
      break;
    }
    case 7: // QTY -> SENSOR -> WCS -> QTY, committed only on SAVE.
      rackDraftUiMode = (RackUiMode)(((int)rackDraftUiMode + 1) % 3);
      break;
    case 8: // SENSOR INFO display: SHOW <-> HIDE, staged until SAVE.
      rackDraftShowSensorInfo = !rackDraftShowSensorInfo;
      break;
    case 9: // AUTO / MANUAL, changed in draft then committed with SAVE.
      rackDraftAutoFit = !rackDraftAutoFit;
      break;
    default:
      return;
  }
  if(rackScreen==RACK_SCREEN_SETTINGS) rackSettingsSelectPageForFocus();
  rackScreenDirty = true;
}

static void rackReconnectNow();

static void rackSaveSettingsDraft()
{
  // SAVE is the only path that changes MAIN/NVS/MQTT. Until this function
  // runs, all encoder changes exist only in the Settings PREVIEW draft.
  const bool shelfChanged = rackDraftShelfLetter != rackShelfLetter ||
                            rackDraftShelfNumber != rackShelfNumber;
  // Shelf is a legacy topic key, not part of the WCS identity.
  const bool connectionChanged = (shelfChanged && (rackUiMode!=RACK_UI_WCS || rackDraftUiMode!=RACK_UI_WCS)) || rackDraftUiMode != rackUiMode ||
       rackDraftWcsBroker!=rackWcsBroker || rackDraftWcsPort!=rackWcsPort ||
       rackDraftWcsERackId!=rackWcsERackId || rackDraftWcsLocation!=rackWcsLocation ||
       rackDraftWcsTestInputs!=rackWcsTestInputs;
  if (!rackWcsValidIPv4(rackDraftWcsBroker) || !rackWcsValidId(rackDraftWcsERackId) ||
      !ErackOTA::validLocation(rackDraftWcsLocation) || !rackDraftWcsPort) {
    Serial.println("[WCS] Invalid broker/ID values; refusing SAVE");
    return;
  }
  rackSettingsIdleMs=rackDraftSettingsIdleMs;
  rackShelfLetter = rackDraftShelfLetter;
  rackShelfNumber = rackDraftShelfNumber;
  rackUpdateMqttTopics();
  memcpy(rackLotVersion, rackDraftLotVersion, sizeof(rackLotVersion));
  rackLotRevision = rackDraftLotRevision;
  rackLotYearFull = rackDraftLotYearFull;
  rackLotMonth = rackDraftLotMonth;
  rackLotDay = rackDraftLotDay;
  rackLotSequence = rackDraftLotSequence;
  rackShelfTextSize          = rackDraftShelfTextSize;
  rackLotLabelTextSize       = rackDraftLotLabelTextSize;
  rackLotTextSize            = rackDraftLotTextSize;
  rackQtyLabelTextSize       = rackDraftQtyLabelTextSize;
  rackQtyTextSize            = rackDraftQtyTextSize;
  rackUnitTextSize           = rackDraftUnitTextSize;
  rackSensorStateTextSize    = rackDraftSensorStateTextSize;
  rackSensorInfoTextSize     = rackDraftSensorInfoTextSize;
  rackMqttTextSize           = rackDraftMqttTextSize;
  rackHbTextSize             = rackDraftHbTextSize;
  rackSettingsButtonTextSize = rackDraftSettingsButtonTextSize;
  rackMenuTextSize           = rackDraftMenuTextSize;
  rackAutoFit                 = rackDraftAutoFit;
  rackWcsRfidTextSize         = rackDraftWcsRfidTextSize;
  rackShowSensorInfo         = rackDraftShowSensorInfo;
  const bool orientationChanged = (rackRotate180 != rackDraftRotate180);
  rackRotate180 = rackDraftRotate180;
  // Rotation 1 is exactly 180 degrees from the vendor-tested rotation 3.
  // Applying it here also switches the existing touch-coordinate transform.
  gfxSetRotation(rackRotate180 ? 1 : 3);
  rackUiMode = rackDraftUiMode;
  rackWcsBroker=rackDraftWcsBroker;
  rackWcsPort=rackDraftWcsPort;
  rackWcsERackId=rackDraftWcsERackId;
  rackWcsLocation=rackDraftWcsLocation;
  rackWcsTestInputs=rackDraftWcsTestInputs;
  const uint8_t changedTestBits=rackWcsTestBits ^ rackDraftWcsTestBits;
  rackWcsTestBits=rackDraftWcsTestBits;
  rackUpdateWcsTopics();
  ErackOTA::setIdentity(rackWcsERackId,rackWcsLocation);
  // Cosmetic saves must preserve the last WCS state, RFID and blink phase.
  // A real identity/network/mode change still starts black and reconnects.
  if (connectionChanged && rackUiMode==RACK_UI_WCS) {
    rackWcsDisplayValid=false;rackWcsBlink=false;rackWcsBlinkBlack=false;
  }

  rackSavePreferences();
  if (orientationChanged) {
    Serial.printf("[LCD] ROTATE 180 %s, gfx rotation=%u (saved to NVS)\n",
                  rackRotate180 ? "ON" : "OFF", (unsigned)gfx_rotation);
  }
  rackPublishDisplayConfig();
  Serial.print("[SHELF] saved: ");
  Serial.println(rackCurrentShelfId());
  Serial.print("[LOT] saved: ");
  Serial.println(rackCurrentLotId());

  // Changing the shelf changes the MQTT topic namespace. Reconnect in the
  // background so the client unsubscribes from the old rack/<ID>/... topics
  // and subscribes to the newly saved shelf without blocking SENSOR MODE.
  if (connectionChanged) rackReconnectNow();
  // Changing only the TEST S1/S2 fields sends instantaneous current values.
  if (rackUiMode==RACK_UI_WCS && rackWcsTestInputs && !connectionChanged) {
    if (changedTestBits & 1) rackWcsPublishSensor(1);
    if (changedTestBits & 2) rackWcsPublishSensor(2);
  }
}

static void rackCancelSettingsDraft()
{
  // Throw away every staged edit. No NVS write and no MQTT publish occurs.
  rackCopyCommittedToDraft();
  rackSettingsEditing = false;
  rackSettingsEditPos = 0;
  Serial.println("[SETTINGS] cancelled - draft discarded");
}

static void rackMoveFocus(int delta)
{
  rackUiLastActivityMs=millis();
  if (rackSettingsEditing) {
    if (rackScreen == RACK_SCREEN_SETTINGS) rackAdjustSetting(delta);
    else if (rackScreen == RACK_SCREEN_TEXT_SIZES) rackAdjustTextSizeSetting(delta);
    else if (rackScreen == RACK_SCREEN_WCS_SETTINGS) rackAdjustWcsSetting(delta);
    return;
  }

  int count = rackCurrentButtonCount();
  if (count <= 0) return;

  rackFocusIndex = (rackFocusIndex + delta) % count;
  if (rackFocusIndex < 0) rackFocusIndex += count;
  rackScreenDirty = true;
}

static void rackReconnectNow()
{
  // If connect() is currently blocked in the background worker, do not race
  // PubSubClient from this task. The request is applied as soon as it returns.
  if (rackMqttConnectInProgress) {
    rackMqttReconnectRequested = true;
    rackMqttOnline = false;
    rackScreenDirty = true;
    Serial.println("[MQTT] reconnect queued while background connect is active");
    return;
  }

  if (rackMqtt.connected()) rackMqtt.disconnect();
  rackWcsMqtt.disconnectGracefully();
  rackMqttOnline = false;
  rackWcsDisplayValid=false;
  rackLastMqttAttemptMs = 0;
  rackScreenDirty = true;
}

static void rackStartWcsKeypad(bool port)
{
  rackWcsKeyForPort=port;
  rackWcsKeyBuffer=port ? String(rackDraftWcsPort) : String(rackWcsGetOctet(rackDraftWcsBroker,rackWcsIpOctetEdit));
  rackScreen=RACK_SCREEN_WCS_KEYPAD;rackFocusIndex=0;rackSettingsEditing=false;rackScreenDirty=true;
}

static void rackWcsKeypadPress(int index)
{
  static const char *digit[WCS_KEY_BUTTON_COUNT]={"1","2","3","DEL","4","5","6","CLEAR","7","8","9","CANCEL","0","OK"};
  const String b=digit[index];
  if (b=="DEL") {if (rackWcsKeyBuffer.length())rackWcsKeyBuffer.remove(rackWcsKeyBuffer.length()-1);}
  else if(b=="CLEAR") rackWcsKeyBuffer="";
  else if(b=="CANCEL") {
    rackScreen=RACK_SCREEN_WCS_SETTINGS;rackFocusIndex=rackWcsKeyForPort?1:0;
  } else if(b=="OK") {
    long v=rackWcsKeyBuffer.toInt();
    if (rackWcsKeyBuffer.length()==0 || (rackWcsKeyForPort ? (v<1 || v>65535) : (v<0 || v>255))) {
      Serial.println("[WCS] Keypad number outside allowed range");
      return;
    }
    if (rackWcsKeyForPort) {
      rackDraftWcsPort=(uint16_t)v;
      rackScreen=RACK_SCREEN_WCS_SETTINGS;rackFocusIndex=1;
    } else {
      rackDraftWcsBroker=rackWcsSetOctet(rackDraftWcsBroker,rackWcsIpOctetEdit,(int)v);
      if (rackWcsIpOctetEdit<3) {++rackWcsIpOctetEdit;rackWcsKeyBuffer=String(rackWcsGetOctet(rackDraftWcsBroker,rackWcsIpOctetEdit));}
      else {rackWcsIpOctetEdit=0;rackScreen=RACK_SCREEN_WCS_SETTINGS;rackFocusIndex=0;}
    }
  } else if (rackWcsKeyBuffer.length()<5) {
    if (rackWcsKeyBuffer=="0")rackWcsKeyBuffer="";
    rackWcsKeyBuffer+=b;
  }
  rackScreenDirty=true;
}

static void rackClickFocusedButton()
{
  rackUiLastActivityMs = millis();
  if (rackScreen == RACK_SCREEN_MAIN) {
    rackScreen = RACK_SCREEN_SETTINGS;
    rackSettingsPage = 0;
    rackFocusIndex = 7;
    rackTouchMisses = 0;
    rackSettingsEditing = false;
    rackSettingsEditPos = 0;
    rackCopyCommittedToDraft();
    rackScreenDirty = true;
    return;
  }

  if (rackScreen == RACK_SCREEN_WCS_KEYPAD) {
    rackWcsKeypadPress(rackFocusIndex);return;
  }
  if (rackScreen == RACK_SCREEN_WIFI_LIST) {rackWifiListPress(rackFocusIndex);return;}
  if (rackScreen == RACK_SCREEN_WIFI_PASSWORD) {rackWifiPasswordPress(rackFocusIndex);return;}
  if (rackScreen == RACK_SCREEN_TOUCH_TEST) {rackTouchToolsPress(rackFocusIndex);return;}
  if (rackScreen == RACK_SCREEN_TOUCH_CAL) {rackTouchCalCancel();return;}

  if (rackScreen == RACK_SCREEN_WCS_SETTINGS) {
    if (rackSettingsEditing) {
      if ((rackFocusIndex==0 && rackSettingsEditPos<3) ||
          (rackFocusIndex==2 && rackSettingsEditPos+1<rackDraftWcsERackId.length()) ||
          (rackFocusIndex==3 && rackSettingsEditPos+1<rackDraftWcsLocation.length())) {
        ++rackSettingsEditPos;
      } else {rackSettingsEditing=false;rackSettingsEditPos=0;}
      rackScreenDirty=true;return;
    }
    switch (rackFocusIndex) {
      case 0: rackWcsIpOctetEdit=0;rackStartWcsKeypad(false);break;
      case 1: rackStartWcsKeypad(true);break;
      case 2:case 3: rackSettingsEditing=true;rackSettingsEditPos=0;break;
      case 4: rackDraftWcsTestInputs=!rackDraftWcsTestInputs;break;
      case 5: rackDraftWcsTestBits^=1;break;
      case 6: rackDraftWcsTestBits^=2;break;
      case 7: rackScreen=RACK_SCREEN_SETTINGS;rackFocusIndex=11;break;
    }
    rackScreenDirty=true;return;
  }

  if (rackScreen == RACK_SCREEN_TEXT_SIZES) {
    if (rackSettingsEditing) {
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
      rackScreenDirty = true;
      return;
    }

    if (rackFocusIndex >= 0 && rackFocusIndex <= 12) {
      rackSettingsEditing = true;
      rackSettingsEditPos = 0;
    } else { // BACK - keep staged font values, do not commit yet.
      rackScreen = RACK_SCREEN_SETTINGS;
      rackFocusIndex = 10; // TEXT SIZES
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
    }
    rackScreenDirty = true;
    return;
  }

  // SETTINGS page while editing SHELF/LOT fields.
  if (rackSettingsEditing) {
    if (rackFocusIndex == 0 && rackSettingsEditPos < 1) { // SHELF letter / whole number
      rackSettingsEditPos++;
      rackScreenDirty = true;
      return;
    }
    if (rackFocusIndex == 1 && rackSettingsEditPos < 3) { // VERSION 4 chars
      rackSettingsEditPos++;
      rackScreenDirty = true;
      return;
    }
    rackSettingsEditing = false;
    rackSettingsEditPos = 0;
    rackScreenDirty = true;
    return;
  }

  switch (rackFocusIndex) {
    case 0: // SHELF ID
    case 1: // VERSION
    case 2: // REV
    case 3: // YEAR
    case 4: // MONTH
    case 5: // DAY
    case 6: // SEQUENCE
    case 7: // UI MODE (must be editable even when currently WCS)
    case 8: // SENSOR INFO
    case 9: // AUTO FIT toggle
      rackSettingsEditing = true;
      rackSettingsEditPos = 0;
      break;

    case 10: // TEXT SIZES submenu
      rackScreen = RACK_SCREEN_TEXT_SIZES;
      rackFocusIndex = 0;
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
      break;

    case 11: // WCS CONFIG submenu
      rackScreen = RACK_SCREEN_WCS_SETTINGS;
      rackFocusIndex = 0;
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
      break;

    case 12: // WIFI CONFIG: immediate Wi-Fi configuration, independent of parent SAVE.
      rackScreen=RACK_SCREEN_WIFI_LIST;
      rackFocusIndex=0;
      rackSettingsEditing=false;
      rackWifiScanRequested=true;
      rackWifiApPage=0;
      rackWifiApCount=0;
      break;

    case 13: // ROTATE 180: stage only; SAVE commits orientation/NVS.
      rackDraftRotate180 = !rackDraftRotate180;
      break;

    case 18: // cycle auto-exit setting, commit only with SAVE
      rackDraftSettingsIdleMs=erackIdleNext(rackDraftSettingsIdleMs);
      break;

    case 17: // switch SETTINGS page
      rackSettingsPage = 1-rackSettingsPage;
      rackFocusIndex = rackSettingsPage ? 0 : 7;
      break;

    case 14: // SAVE
      if (rackMqttConnectInProgress || rackMqttConnectFinished) {
        Serial.println("[SETTINGS] MQTT connecting; SAVE not applied, retry after connection attempt");
        rackScreenDirty=true;
        break; // keep the draft and screen, never mutate worker-owned settings
      }
      rackSaveSettingsDraft();
      rackScreen = RACK_SCREEN_MAIN;
      rackFocusIndex = 0;
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
      rackCopyCommittedToDraft();
      break;

    case 16: // TOUCH TOOLS (separate calibration draft)
      rackCalDraft=rackCalSaved; rackCalDraftValid=rackCalSavedValid; rackCalChanged=false;
      rackCalDraftIC=rackCalSavedIC; rackCalDraftAddr=rackCalSavedAddr;
      rackCalDraftW=rackCalSavedW; rackCalDraftH=rackCalSavedH;
      rackCalDraftX=rackCalSavedX; rackCalDraftY=rackCalSavedY;
      rackTestX=-1; rackTestY=-1; rackCalMessage="TAP GRID TO TEST";
      rackScreen=RACK_SCREEN_TOUCH_TEST; rackFocusIndex=0; rackSettingsEditing=false;
      break;

    case 15: // CANCEL
      rackCancelSettingsDraft();
      rackScreen = RACK_SCREEN_MAIN;
      rackFocusIndex = 0;
      break;
  }

  rackScreenDirty = true;
}

// ---------------- Capacitive touch ----------------
// Supported automatically: FT6x36-family (0x38), GT911-family (0x5D/0x14),
// and CST816-family (0x15). If a different CTP revision is fitted, the
// encoder continues to work and the serial log prints any detected I2C address.
static bool rackTouchI2CProbe(uint8_t addr)
{
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

static bool rackTouchRead8(uint8_t addr, uint8_t reg, uint8_t *buf, size_t len)
{
  Wire.beginTransmission(addr);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  size_t got = Wire.requestFrom((uint8_t)addr, (size_t)len, true);
  if (got != len) {
    while (Wire.available()) Wire.read();
    return false;
  }
  for (size_t i = 0; i < len; ++i) buf[i] = (uint8_t)Wire.read();
  return true;
}

static bool rackTouchRead16(uint8_t addr, uint16_t reg, uint8_t *buf, size_t len)
{
  // GT911 config is 186 bytes. Arduino Wire RX buffers are not guaranteed
  // to accept that in one request; split reads into small register windows.
  size_t off = 0;
  while (off < len) {
    const size_t chunk = min((size_t)24, len - off);
    const uint16_t at = (uint16_t)(reg + off);
    Wire.beginTransmission(addr);
    Wire.write((uint8_t)(at >> 8));
    Wire.write((uint8_t)(at & 0xFF));
    if (Wire.endTransmission(false) != 0) return false;
    size_t got = Wire.requestFrom((uint8_t)addr, chunk);
    if (got != chunk) {
      while (Wire.available()) Wire.read();
      return false;
    }
    for (size_t i = 0; i < chunk; ++i) buf[off + i] = (uint8_t)Wire.read();
    off += chunk;
  }
  return true;
}

static bool rackTouchWrite16Byte(uint8_t addr, uint16_t reg, uint8_t value)
{
  Wire.beginTransmission(addr);
  Wire.write((uint8_t)(reg >> 8));
  Wire.write((uint8_t)(reg & 0xFF));
  Wire.write(value);
  return Wire.endTransmission() == 0;
}


static bool rackTouchWrite16Block(uint8_t addr, uint16_t reg,
                                  const uint8_t *data, size_t len)
{
  // Keep transfers well below the Arduino Wire buffer limit.
  const size_t CHUNK = 24;
  size_t off = 0;
  while (off < len) {
    size_t n = len - off;
    if (n > CHUNK) n = CHUNK;
    Wire.beginTransmission(addr);
    Wire.write((uint8_t)((reg + off) >> 8));
    Wire.write((uint8_t)((reg + off) & 0xFF));
    Wire.write(data + off, n);
    if (Wire.endTransmission() != 0) return false;
    off += n;
    delay(2);
  }
  return true;
}

// Read GT911 configuration for diagnostics only. Never program guessed values.
static bool rackGt911ConfigLooksBlank(uint8_t addr)
{
  uint8_t cfg[186] = {0};
  if (!rackTouchRead16(addr, 0x8047, cfg, sizeof(cfg))) return false;
  unsigned nonzero = 0;
  unsigned nonff = 0;
  for (size_t i = 0; i < sizeof(cfg); ++i) {
    if (cfg[i] != 0x00) ++nonzero;
    if (cfg[i] != 0xFF) ++nonff;
  }
  uint16_t x = (uint16_t)cfg[1] | ((uint16_t)cfg[2] << 8);
  uint16_t y = (uint16_t)cfg[3] | ((uint16_t)cfg[4] << 8);
  uint8_t touches = cfg[5] & 0x0F;
  Serial.printf("[TOUCH] GT911 full-config diag nonzero=%u/186 x=%u y=%u touches=%u checksum=0x%02X fresh=0x%02X\n",
                nonzero, (unsigned)x, (unsigned)y, (unsigned)touches,
                cfg[184], cfg[185]);
  return (nonzero < 8) || (x == 0 && y == 0 && touches == 0) || (nonff < 8);
}

static const char *rackTouchControllerName()
{
  switch (rackTouchController) {
    case RACK_TOUCH_FT6X36: return "FT6X36";
    case RACK_TOUCH_GT911:  return "GT911";
    case RACK_TOUCH_CST816: return "CST816";
    case RACK_TOUCH_CST226: return "CST226/328";
    default:                return "NONE";
  }
}

static void rackTouchEnableBusPullups()
{
  // The supplied PCBA schematic routes TP_SDA/TP_SCL directly to GPIO15/GPIO7
  // and does not show discrete I2C pull-up resistors. Enable the ESP32-S3's
  // internal pull-ups so the short LCD FPC bus can idle HIGH.
  gpio_pullup_en((gpio_num_t)rackTouchActiveSdaPin);
  gpio_pullup_en((gpio_num_t)rackTouchActiveSclPin);
}

static void rackTouchRecoverI2CBus()
{
  // If the controller powered up while the MCU was resetting it can leave SDA
  // low. Clock SCL manually up to 9 times, then generate a STOP condition.
  pinMode(rackTouchActiveSdaPin, INPUT_PULLUP);
  pinMode(rackTouchActiveSclPin, INPUT_PULLUP);
  delayMicroseconds(10);
  if (digitalRead(rackTouchActiveSdaPin) == LOW) {
    pinMode(rackTouchActiveSclPin, OUTPUT_OPEN_DRAIN);
    digitalWrite(rackTouchActiveSclPin, HIGH);
    for (int i = 0; i < 9 && digitalRead(rackTouchActiveSdaPin) == LOW; ++i) {
      digitalWrite(rackTouchActiveSclPin, LOW);
      delayMicroseconds(10);
      digitalWrite(rackTouchActiveSclPin, HIGH);
      delayMicroseconds(10);
    }
  }
  pinMode(rackTouchActiveSdaPin, OUTPUT_OPEN_DRAIN);
  digitalWrite(rackTouchActiveSdaPin, LOW);
  delayMicroseconds(10);
  pinMode(rackTouchActiveSclPin, INPUT_PULLUP);
  delayMicroseconds(10);
  pinMode(rackTouchActiveSdaPin, INPUT_PULLUP);
  delayMicroseconds(10);
}

// Supplied display_touch_test: TP reset may be shared with LCD reset.
// Never pulse it low or drive INT as an output after panel initialization.
static void rackTouchHoldResetHigh()
{
  digitalWrite(TOUCH_RESET_PIN, HIGH);
  pinMode(TOUCH_RESET_PIN, OUTPUT);
  digitalWrite(TOUCH_RESET_PIN, HIGH);
  pinMode(TOUCH_INT_PIN, INPUT);
  delay(10);
}

static void rackTouchBeginBus(int sda, int scl, uint32_t hz)
{
  if (rackTouchWireStarted) {
    Wire.end();
    rackTouchWireStarted = false;
    delay(5);
  }
  rackTouchActiveSdaPin = sda;
  rackTouchActiveSclPin = scl;
  rackTouchActiveI2cHz = hz;
  // First match the supplied passive initialization. Only recover a stuck bus.
  pinMode(sda, INPUT_PULLUP);
  pinMode(scl, INPUT_PULLUP);
  if (digitalRead(sda) == LOW) rackTouchRecoverI2CBus();
  rackTouchEnableBusPullups();
  rackTouchWireStarted = Wire.begin(sda, scl, hz);
  if (!rackTouchWireStarted) return;
  Wire.setTimeOut(30);
  rackTouchEnableBusPullups();
  delay(12);
}

static void rackPrintI2CDevices()
{
  Serial.print("[TOUCH] I2C scan:");
  bool any = false;
  rackTouchUnrecognizedAddress = 0;
  for (uint8_t a = 0x08; a <= 0x77; ++a) {
    if (rackTouchI2CProbe(a)) {
      Serial.printf(" 0x%02X", a);
      if (!rackTouchUnrecognizedAddress && a != 0x38 && a != 0x15 &&
          a != 0x5D && a != 0x14 && a != 0x1A && a != 0x5A) rackTouchUnrecognizedAddress = a;
      any = true;
    }
  }
  if (!any) Serial.print(" none");
  Serial.println();
}

static uint16_t rackTouchCfgMaxX = LCD_VISIBLE_WIDTH;
static uint16_t rackTouchCfgMaxY = 960;

static void rackTouchPrintControllerInfo()
{
  uint8_t b[16] = {0};
  if (rackTouchController == RACK_TOUCH_FT6X36) {
    uint8_t chip = 0, vendor = 0, fw = 0;
    rackTouchRead8(rackTouchAddress, 0xA3, &chip, 1);
    rackTouchRead8(rackTouchAddress, 0xA8, &vendor, 1);
    rackTouchRead8(rackTouchAddress, 0xA6, &fw, 1);
    Serial.printf("[TOUCH] FocalTech info chip=0x%02X vendor=0x%02X fw=0x%02X\n", chip, vendor, fw);
  } else if (rackTouchController == RACK_TOUCH_CST816) {
    uint8_t chip = 0, project = 0, fw = 0;
    rackTouchRead8(rackTouchAddress, 0xA7, &chip, 1);
    rackTouchRead8(rackTouchAddress, 0xA8, &project, 1);
    rackTouchRead8(rackTouchAddress, 0xA9, &fw, 1);
    Serial.printf("[TOUCH] CST info chip=0x%02X project=0x%02X fw=0x%02X\n", chip, project, fw);
  } else if (rackTouchController == RACK_TOUCH_GT911) {
    // Coordinate-information block:
    // 0x8140..0x8143 Product ID
    // 0x8144..0x8145 Firmware
    // 0x8146..0x8147 X resolution
    // 0x8148..0x8149 Y resolution
    // 0x814A          Vendor ID
    if (rackTouchRead16(rackTouchAddress, 0x8140, b, 11)) {
      char id[5] = {(char)b[0], (char)b[1], (char)b[2], (char)b[3], 0};
      rackGt911Firmware = (uint16_t)b[4] | ((uint16_t)b[5] << 8);
      uint16_t resX = (uint16_t)b[6] | ((uint16_t)b[7] << 8);
      uint16_t resY = (uint16_t)b[8] | ((uint16_t)b[9] << 8);
      rackGt911VendorId = b[10];

      if (resX >= 100 && resX <= 4096) rackTouchCfgMaxX = resX;
      if (resY >= 100 && resY <= 4096) rackTouchCfgMaxY = resY;

      // GT911 coordinate map is fixed: status at 0x814E and point #1
      // starts at 0x814F (track-id byte, then X/Y/size).
      rackGt911Point1Reg = 0x814F;

      Serial.printf("[TOUCH] Goodix product id=%s fw=0x%04X res=%ux%u vendor=%u\n",
                    id, rackGt911Firmware,
                    (unsigned)resX, (unsigned)resY,
                    (unsigned)rackGt911VendorId);
      Serial.println("[TOUCH] GT911 coordinate map: status=0x814E point1=0x814F");
    } else {
      Serial.println("[TOUCH] Goodix product/resolution read FAILED");
    }

    // Configuration RAM is useful only as a secondary diagnostic. Some panels
    // report zeros here even though the coordinate-information block above is valid.
    uint8_t cfg[6] = {0};
    if (rackTouchRead16(rackTouchAddress, 0x8047, cfg, sizeof(cfg))) {
      uint16_t cfgX = (uint16_t)cfg[1] | ((uint16_t)cfg[2] << 8);
      uint16_t cfgY = (uint16_t)cfg[3] | ((uint16_t)cfg[4] << 8);
      Serial.printf("[TOUCH] GT911 config diag ver=0x%02X max=%ux%u touches=%u switch=0x%02X\n",
                    cfg[0], (unsigned)cfgX, (unsigned)cfgY,
                    (unsigned)(cfg[5] & 0x0F), cfg[5]);
    }

    // We do NOT know the vendor touch-IC configuration from the supplied
    // display-only demo. Never overwrite its config with guessed GT911 bytes
    // on every boot. This was unsafe in v1.10.3 and can break touch scanning.
    if (rackGt911ConfigLooksBlank(rackTouchAddress)) {
      Serial.println("[TOUCH] WARNING: GT911 config appears blank. Auto-writing guessed config is DISABLED.");
      Serial.println("[TOUCH] Need actual GT911 touch module/config data to initialise this safely.");
    }

    // No mode/config writes at startup; acknowledge only fresh coordinate frames.
  }
}

static bool rackTouchWrite8Byte(uint8_t addr, uint8_t reg, uint8_t value)
{
  Wire.beginTransmission(addr);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission() == 0;
}

static bool rackTouchDetectKnownController()
{
  if (!rackTouchWireStarted) return false;
  // Same addresses and register checks as supplied tpIdentify().
  const uint8_t addresses[] = {0x14, 0x15, 0x1A, 0x38, 0x5A, 0x5D};
  for (uint8_t a : addresses) {
    if (!rackTouchI2CProbe(a)) continue;
    uint8_t id[4] = {0};
    RackTouchController kind = RACK_TOUCH_NONE;
    if ((a == 0x5D || a == 0x14) && rackTouchRead16(a, 0x8140, id, 4)) {
      kind = RACK_TOUCH_GT911;
    } else if (a == 0x38 && rackTouchRead8(a, 0xA3, id, 1)) {
      kind = RACK_TOUCH_FT6X36;
    } else if ((a == 0x15 || a == 0x1A) && rackTouchRead8(a, 0xA7, id, 1)) {
      kind = RACK_TOUCH_CST816;
    } else if (a == 0x5A) {
      // Vendor diagnostic: temporary info mode, then ALWAYS restore normal mode.
      uint8_t check[4] = {0};
      bool entered = rackTouchWrite8Byte(a, 0xD1, 0x01);
      delay(10);
      bool ok1 = entered && rackTouchRead16(a, 0xD1FC, check, 4);
      bool ok2 = entered && rackTouchRead16(a, 0xD204, id, 4);
      uint8_t res[4]={};
      bool gotRes=entered && rackTouchRead16(a,0xD1F8,res,4);
      bool normal = rackTouchWrite8Byte(a, 0xD1, 0x09);
      delay(5);
      Serial.printf("[TOUCH] CST226/328 candidate 0x5A info=%d/%d normal=%d type=%02X%02X project=%02X%02X\n",
                    ok1, ok2, normal, id[3], id[2], id[1], id[0]);
      // The sample identifies 0x5A by ACK; require successful normal-mode return
      // and a readable packet before enabling UI input. Packet format checked on every poll.
      uint8_t packet[28] = {0};
      if (normal && (rackTouchRead16(a,0xD000,packet,7) || rackTouchRead8(a,0x00,packet,sizeof(packet)))) {
        kind=RACK_TOUCH_CST226;
        if(gotRes) {
          uint16_t rx=uint16_t(res[0]|(uint16_t(res[1])<<8)), ry=uint16_t(res[2]|(uint16_t(res[3])<<8));
          if(rx>=100 && rx<=4096 && ry>=100 && ry<=4096){rackTouchCfgMaxX=rx;rackTouchCfgMaxY=ry;}
        }
      }
    }
    if (kind != RACK_TOUCH_NONE) {
      rackTouchAddress = a;
      rackTouchController = kind;
      return true;
    }
  }
  return false;
}

static void rackInitTouch()
{
  rackTouchLastInitMs = millis();
  rackTapGate.reset();
  rackTouchConsecutiveReadErrors = 0;
  rackTouchController = RACK_TOUCH_NONE;
  rackTouchAddress = 0;
  rackTouchUnrecognizedAddress = 0;

  rackTouchCfgMaxX = LCD_VISIBLE_WIDTH;
  rackTouchCfgMaxY = LCD_HEIGHT;
  rackGt911LastStatus = 0xFF;
  rackGt911LastInt = -1;
  rackTouchHoldResetHigh();
  rackTouchBeginBus(TOUCH_SDA_PIN, TOUCH_SCL_PIN, TOUCH_I2C_HZ);
  bool found = rackTouchDetectKnownController();
  if (!found) {
    rackTouchBeginBus(TOUCH_SDA_PIN, TOUCH_SCL_PIN, TOUCH_I2C_FALLBACK_HZ);
    found = rackTouchDetectKnownController();
  }
  if (!found) {
    rackTouchBeginBus(TOUCH_SDA_PIN, TOUCH_SCL_PIN, TOUCH_I2C_SAFE_HZ);
    found = rackTouchDetectKnownController();
  }

  Serial.println("[TOUCH] P5 confirmed: 35=INT/IO16 36=SDA/IO15 37=SCL/IO7 38=RST/IO6 39=3.3V");
  Serial.printf("[TOUCH] configured pins SDA=%d SCL=%d, active SDA=%d SCL=%d INT=%d RST=%d at %lu Hz\n",
                TOUCH_SDA_PIN, TOUCH_SCL_PIN,
                rackTouchActiveSdaPin, rackTouchActiveSclPin,
                TOUCH_INT_PIN, TOUCH_RESET_PIN,
                (unsigned long)rackTouchActiveI2cHz);
  Serial.printf("[TOUCH] idle SDA=%d SCL=%d INT=%d\n",
                digitalRead(rackTouchActiveSdaPin), digitalRead(rackTouchActiveSclPin), digitalRead(TOUCH_INT_PIN));
  if (rackTouchWireStarted && digitalRead(TOUCH_SDA_PIN) == HIGH && digitalRead(TOUCH_SCL_PIN) == HIGH) rackPrintI2CDevices();

  if (rackTouchController == RACK_TOUCH_NONE) {
    Serial.println("[TOUCH] no supported controller. Check TP_VCI, pull-ups, CTP IC type and FPC orientation.");
    if (rackTouchUnrecognizedAddress)
      Serial.printf("[TOUCH] unknown I2C device at 0x%02X: request controller datasheet for driver.\n",
                    rackTouchUnrecognizedAddress);
    Serial.println("[TOUCH] Open SETTINGS by encoder to view CTP status on LCD (no serial needed).");
  } else {
    Serial.printf("[TOUCH] %s detected at 0x%02X (SDA=%d SCL=%d Hz=%lu)\n",
                  rackTouchControllerName(), rackTouchAddress,
                  rackTouchActiveSdaPin, rackTouchActiveSclPin,
                  (unsigned long)rackTouchActiveI2cHz);
    rackTouchPrintControllerInfo();
  }
  if (rackScreen == RACK_SCREEN_SETTINGS) rackScreenDirty = true;
}

// The LCD may power its touch controller later than the ESP32; retry only a
// bounded number of times so a missing TP_VCL/pull-up cannot stall forever.
static void rackTouchRetryWhenMissing()
{
  if (rackTouchController != RACK_TOUCH_NONE) return;
  const uint32_t now = millis();
  if (rackTouchReprobeAttempts >= RACK_TOUCH_MAX_AUTO_REPROBES) return;
  if (now - rackTouchLastInitMs < RACK_TOUCH_REPROBE_MS) return;
  ++rackTouchReprobeAttempts;
  Serial.printf("[TOUCH] re-probe %u/%u (no controller at boot)\n",
                (unsigned)rackTouchReprobeAttempts,
                (unsigned)RACK_TOUCH_MAX_AUTO_REPROBES);
  rackInitTouch();
  if (rackTouchController == RACK_TOUCH_NONE &&
      rackTouchReprobeAttempts == RACK_TOUCH_MAX_AUTO_REPROBES) {
    Serial.println("[TOUCH] no IC found: verify FPC pins 35-39, TP-VCL 3.3V, GPIO15/7, I2C pull-ups and touch IC model");
    Serial.println("[TOUCH] serial 'touchscan' rechecks the bus on demand");
  }
}

static ErackTouchSample rackTouchReadRaw(uint16_t &rawX, uint16_t &rawY)
{
  rawX = rawY = 0;
  if (rackTouchController == RACK_TOUCH_NONE) return ERACK_TOUCH_NO_FRAME;
  if (rackTouchController == RACK_TOUCH_FT6X36 || rackTouchController == RACK_TOUCH_CST816) {
    uint8_t b[5] = {0};
    if (!rackTouchRead8(rackTouchAddress, 0x02, b, sizeof(b))) {
      ++rackTouchReadFailures; return ERACK_TOUCH_NO_FRAME;
    }
    return erackDecodeFtCst(b, rawX, rawY);
  }
  if (rackTouchController == RACK_TOUCH_CST226) {
    // Prefer documented D000 register, retain the vendor's 0x00 read fallback.
    uint8_t r[28] = {0};
    bool ok=rackTouchRead16(rackTouchAddress,0xD000,r,7);
    bool legacyRead=!ok || r[6]!=0xAB;
    if (legacyRead) {
      ok=rackTouchRead8(rackTouchAddress, 0x00, r, sizeof(r));
    }
    if(!ok){++rackTouchReadFailures;return ERACK_TOUCH_NO_FRAME;}
    ErackTouchSample sample = erackDecodeCst226(r, rawX, rawY);
    if(r[6]==0xAB && r[0]!=0xAB && ((r[5]&0x7F)!=0 || (sample==ERACK_TOUCH_UP && rackTapGate.held))) {
      // Clear consumed count and acknowledge report; otherwise some ICs
      // keep presenting the same contact and never deliver the next tap.
      bool cleared=rackTouchWrite16Byte(rackTouchAddress,0xD005,0);
      bool ack=rackTouchWrite16Byte(rackTouchAddress,0xD000,0xAB);
      // Do not invent writes to unverified 8-bit register aliases.
      // Either documented cleanup path can consume the report. If both fail,
      // preserve the valid vendor-read sample and expose the ACK fault.
      if(!cleared && !ack) {
        ++rackTouchAckFailures;
        if(rackTouchAckFailures==1 || rackTouchAckFailures%100==0)
          Serial.println("[TOUCH] CST report ACK failed; vendor read fallback, check IC protocol");
      }
    }
    if (rackTouchDebug && sample == ERACK_TOUCH_NO_FRAME) {
      static uint8_t last[8] = {0};
      if (memcmp(r, last, 8) != 0) {
        Serial.printf("[TOUCH] CST raw %02X %02X %02X %02X %02X %02X %02X %02X\n",
                      r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]);
        memcpy(last, r, 8);
      }
    }
    return sample;
  }
  if (rackTouchController == RACK_TOUCH_GT911) {
    uint8_t status = 0;
    if (!rackTouchRead16(rackTouchAddress, 0x814E, &status, 1)) {
      ++rackTouchReadFailures; return ERACK_TOUCH_NO_FRAME;
    }
    if (!(status & 0x80)) return ERACK_TOUCH_NO_FRAME;
    uint8_t b[4] = {0};
    const uint8_t n = status & 0x0F;
    bool ok = n == 0 || n > 10 || rackTouchRead16(rackTouchAddress, 0x8150, b, sizeof(b));
    bool ack = rackTouchWrite16Byte(rackTouchAddress, 0x814E, 0x00);
    if (!ok || !ack) { ++rackTouchReadFailures; return ERACK_TOUCH_NO_FRAME; }
    return erackDecodeGt(status, b, rawX, rawY);
  }
  return ERACK_TOUCH_NO_FRAME;
}

// Vendor raw coordinates cover the portrait glass (240x960). Map them to
// the visible 240x942 viewport, then invert gfxPixel's rotation. The 120
// column transport offset is NOT a touch-coordinate offset.

static bool rackTouchTransformLocked = false;
static bool rackTouchSwapXY = false;
static bool rackTouchInvertX = false;
static bool rackTouchInvertY = false;

static bool rackPointInButton(int x, int y, const UiButton &b, int margin)
{
  UiButton scaled = rackScaledButton(b);
  return x >= scaled.x - margin && x < scaled.x + scaled.w + margin &&
         y >= scaled.y - margin && y < scaled.y + scaled.h + margin;
}

static void rackTouchTransformCandidate(uint16_t rawX, uint16_t rawY,
                                        bool swapXY, bool invertX, bool invertY,
                                        int &x, int &y)
{
  erackMapTouch(rawX, rawY, rackTouchCfgMaxX, rackTouchCfgMaxY,
                LCD_VISIBLE_WIDTH, LCD_HEIGHT, view_w, view_h, view_py0,
                gfx_rotation, swapXY, invertX, invertY, x, y);
}

static bool rackTouchCalMatches() {
  bool draft=rackScreen==RACK_SCREEN_TOUCH_TEST || rackScreen==RACK_SCREEN_TOUCH_CAL;
  return rackTouchController!=RACK_TOUCH_NONE &&
    (draft ? rackCalDraftValid : rackCalSavedValid) &&
    (draft ? rackCalDraftIC : rackCalSavedIC)==(uint8_t)rackTouchController &&
    (draft ? rackCalDraftAddr : rackCalSavedAddr)==rackTouchAddress &&
    (draft ? rackCalDraftW : rackCalSavedW)==view_w &&
    (draft ? rackCalDraftH : rackCalSavedH)==view_h &&
    (draft ? rackCalDraftX : rackCalSavedX)==view_px0 &&
    (draft ? rackCalDraftY : rackCalSavedY)==view_py0;
}
static void rackTouchCalLoad() {
  Preferences p;
  if(!p.begin("erack_touch",true)) return;
  rackCalVerifiedV2=p.getBool("mapV2",false);
  // One blob: transform, controller identity, viewport and schema version.
  int32_t meta[7]={};
  uint8_t blob[sizeof(meta)+sizeof(ErackCalTransform)]={};
  if(p.getBytesLength("cal") == sizeof(blob) && p.getBytes("cal",blob,sizeof(blob))==sizeof(blob)) {
    memcpy(meta,blob,sizeof(meta));memcpy(&rackCalSaved,blob+sizeof(meta),sizeof(rackCalSaved));
    if(meta[0]==1 && meta[1]>0 && meta[1]<=RACK_TOUCH_CST226 && meta[2]>0 && meta[2]<128 && meta[3]>1 && meta[4]>1 && erackCalValid(rackCalSaved)) {
      rackCalSavedIC=meta[1];rackCalSavedAddr=meta[2];rackCalSavedW=meta[3];rackCalSavedH=meta[4];rackCalSavedX=meta[5];rackCalSavedY=meta[6];rackCalSavedValid=true;
    }
  }
  p.end();
}
static void rackTouchCalCancel() {
  rackAutoCalActive=false;
  rackScreen=RACK_SCREEN_TOUCH_TEST;rackFocusIndex=0;rackCalIndex=0;
  rackCalMessage="CAL CANCELLED - PREVIOUS MAP KEPT";rackScreenDirty=true;
}
static void rackTouchToolsPress(int idx) {
  if(idx==0) {
    if(rackTouchController==RACK_TOUCH_NONE) {rackCalMessage="NO CTP - CHECK I2C";rackScreenDirty=true;return;}
    rackCalIndex=0;rackCalRotation=gfx_rotation;rackCalStarted=millis();
    rackCalStartW=view_w;rackCalStartH=view_h;rackCalStartX=view_px0;rackCalStartY=view_py0;
    rackCalStartIC=(uint8_t)rackTouchController;rackCalStartAddr=rackTouchAddress;
    rackScreen=RACK_SCREEN_TOUCH_CAL;
  } else if(idx==1) {
    if(!rackCalChanged) {rackCalMessage="NO CHANGES TO SAVE";rackScreenDirty=true;return;}
    if(rackCalDraftValid && !rackTouchCalMatches()) {rackCalMessage="CTP / VIEW CHANGED - RECALIBRATE";rackScreenDirty=true;return;}
    Preferences p;bool ok=false;
    if(p.begin("erack_touch",false)) {
      if(rackCalDraftValid) {
        int32_t meta[7]={1,rackCalDraftIC,rackCalDraftAddr,rackCalDraftW,rackCalDraftH,rackCalDraftX,rackCalDraftY};
        uint8_t blob[sizeof(meta)+sizeof(ErackCalTransform)];memcpy(blob,meta,sizeof(meta));memcpy(blob+sizeof(meta),&rackCalDraft,sizeof(rackCalDraft));
        ok=p.putBytes("cal",blob,sizeof(blob))==sizeof(blob);
        if(ok) rackCalVerifiedV2=p.putBool("mapV2",true)==1;
      } else {ok=!p.isKey("cal") || p.remove("cal");if(ok){p.remove("mapV2");rackCalVerifiedV2=false;}}
      p.end();
    }
    if(ok) {
      rackCalSaved=rackCalDraft;rackCalSavedValid=rackCalDraftValid;rackCalChanged=false;
      rackCalSavedIC=rackCalDraftIC;rackCalSavedAddr=rackCalDraftAddr;rackCalSavedW=rackCalDraftW;rackCalSavedH=rackCalDraftH;rackCalSavedX=rackCalDraftX;rackCalSavedY=rackCalDraftY;
      rackCalMessage="SAVED TO NVS";
      Serial.printf("[TOUCH] calibration saved (active=%d)\n",(int)rackCalSavedValid);
    } else rackCalMessage="NVS SAVE FAILED - OLD MAP KEPT";
  } else if(idx==2) {
    rackCalDraftValid=false;rackCalChanged=true;rackCalMessage="DEFAULT MAP - SAVE TO KEEP";
  } else if(idx==3) {
    rackCalChanged=false;rackScreen=RACK_SCREEN_SETTINGS;rackFocusIndex=16;
  }
  rackTestX=-1;rackTestY=-1;rackScreenDirty=true;
}
static void rackTouchCalSample(uint16_t rawX,uint16_t rawY) {
  if(rackCalIndex>=5 || rackCalRotation!=gfx_rotation || rackCalStartW!=view_w || rackCalStartH!=view_h || rackCalStartX!=view_px0 || rackCalStartY!=view_py0 || rackCalStartIC!=(uint8_t)rackTouchController || rackCalStartAddr!=rackTouchAddress) {rackTouchCalCancel();return;}
  if(rawX>4095 || rawY>4095) return;
  int x,y;rackTouchTarget(rackCalIndex,x,y);
  rackCalRaw[rackCalIndex]={double(rawX),double(rawY)};
  rackCalTarget[rackCalIndex]=erackCalPhysical(x,y,view_w,view_h,gfx_rotation);
  ++rackCalIndex;
  if(rackCalIndex==5) {
    ErackCalTransform t;
    if(erackCalFit(rackCalRaw,rackCalTarget,t)) {
      rackCalDraft=t;rackCalDraftValid=true;rackCalChanged=true;
      rackCalDraftIC=(uint8_t)rackTouchController;rackCalDraftAddr=rackTouchAddress;rackCalDraftW=view_w;rackCalDraftH=view_h;rackCalDraftX=view_px0;rackCalDraftY=view_py0;
      rackCalMessage="FIT OK - TEST THEN SAVE";rackFocusIndex=1;
      Serial.println("[TOUCH] 5-point calibration fit passed; pending SAVE");
      if(rackAutoCalActive) {
        rackAutoCalActive=false;
        rackScreen=RACK_SCREEN_TOUCH_TEST;
        rackTouchToolsPress(1);
        if(!rackCalChanged) {rackScreen=RACK_SCREEN_SETTINGS;rackFocusIndex=7;rackSettingsPage=0;}
        rackCalIndex=0;rackScreenDirty=true;return;
      }
    } else {rackAutoCalActive=false;rackCalMessage="FIT FAILED - TRY AGAIN";rackFocusIndex=0;}
    rackScreen=RACK_SCREEN_TOUCH_TEST;rackCalIndex=0;
  }
  rackScreenDirty=true;
}
static void rackTouchMapPoint(uint16_t rawX, uint16_t rawY, int &x, int &y)
{
  if(rackTouchCalMatches()) {
    bool draft=rackScreen==RACK_SCREEN_TOUCH_TEST || rackScreen==RACK_SCREEN_TOUCH_CAL;
    erackCalGui(erackCalApply(draft?rackCalDraft:rackCalSaved,rawX,rawY),view_w,view_h,gfx_rotation,x,y);
    return;
  }
  // The physical panel is portrait. Rotate consistently with gfxPixel().
  // Main is fully tappable, independent of coordinate calibration. We do not
  // lock a guessed axis mapping based on the tiny SETTINGS button.
  rackTouchTransformCandidate(rawX, rawY,
                              (rackTouchSwapXY || rackTouchCfgMaxX>rackTouchCfgMaxY), rackTouchInvertX, rackTouchInvertY,
                              x, y);
}

static void rackHandleTouchTap(int x, int y)
{
  if (rackScreen == RACK_SCREEN_MAIN) {
    // All UI modes: the entire displayed MAIN surface is a SETTINGS hot zone.
    // No touch calibration is needed just to enter SETTINGS; coordinates are
    // still used to hit the individual Settings/Wi-Fi buttons afterwards.
    Serial.printf("[TOUCH] MAIN tap (%d,%d) -> SETTINGS\n", x, y);
    rackClickFocusedButton();
    if((!rackTouchCalMatches() || !rackCalVerifiedV2) && !rackAutoCalOffered) {
      // First touch entry: use RAW coordinates for five targets, rather than
      // requiring a correctly mapped button to reach calibration.
      rackAutoCalOffered=true;rackAutoCalActive=true;
      rackFocusIndex=16;rackClickFocusedButton();rackTouchToolsPress(0);
    }
    return;
  }

  // Wi-Fi pages have their own computed rectangular keys and touch hitboxes.
  if(rackScreen==RACK_SCREEN_TOUCH_TEST) {
    for(int i=0;i<4;++i) if(rackPointInButton(x,y,TOUCH_TOOL_BUTTONS[i],0)) {rackFocusIndex=i;rackTouchToolsPress(i);return;}
    rackTestX=x;rackTestY=y;rackScreenDirty=true;return;
  }
  if(rackScreen==RACK_SCREEN_TOUCH_CAL) return; // raw taps are handled before coordinate mapping
  if(rackScreen==RACK_SCREEN_WIFI_LIST || rackScreen==RACK_SCREEN_WIFI_PASSWORD) {
    const int count=rackCurrentButtonCount();
    for(int i=0;i<count;i++) {
      UiButton b=rackScreen==RACK_SCREEN_WIFI_LIST?rackWifiListButton(i):(rackWifiChoosingSaved?rackWifiChoiceButton(i):rackWifiKeyButton(i));
      if(rackPointInButton(x,y,b,0)) {rackFocusIndex=i;rackClickFocusedButton();return;}
    }
    return;
  }

  // Editing is a dedicated screen: only the three visible controls can act.
  if (rackSettingsEditing) {
    for(int i=0;i<3;i++) if(rackPointInButton(x,y,EDIT_BUTTONS[i],0)) {
      if(i==1) rackClickFocusedButton();
      else if(rackScreen==RACK_SCREEN_SETTINGS) rackAdjustSetting(i==0?-1:1);
      else if(rackScreen==RACK_SCREEN_WCS_SETTINGS) rackAdjustWcsSetting(i==0?-1:1);
      else if(rackScreen==RACK_SCREEN_TEXT_SIZES) rackAdjustTextSizeSetting(i==0?-1:1);
      return;
    }
    return;
  }

  const UiButton *buttons = rackScreen == RACK_SCREEN_SETTINGS ? SETTINGS_BUTTONS :
                            (rackScreen == RACK_SCREEN_WCS_SETTINGS ? WCS_SETTINGS_BUTTONS :
                             (rackScreen == RACK_SCREEN_WCS_KEYPAD ? WCS_KEY_BUTTONS : TEXT_SIZE_BUTTONS));
  int count = rackCurrentButtonCount();

  for (int i = 0; i < count; ++i) {
    if(rackScreen==RACK_SCREEN_SETTINGS && !rackSettingsButtonVisible(i)) continue;
    if (!rackPointInButton(x, y, buttons[i], 0)) continue;
    rackTouchMisses=0;

    if (rackSettingsEditing) {
      rackSettingsEditing = false;
      rackSettingsEditPos = 0;
    }
    rackFocusIndex = i;
    Serial.printf("[TOUCH] button=%s index=%d\n",buttons[i].label,i);
    rackClickFocusedButton();
    return;
  }
  Serial.printf("[TOUCH] no button at %d,%d screen=%u\n",x,y,(unsigned)rackScreen);
  // If the default coordinate mapping misses repeatedly, offer raw calibration
  // without requiring a correctly mapped touch on the small tools button.
  if(rackScreen==RACK_SCREEN_SETTINGS && !rackTouchCalMatches() && ++rackTouchMisses>=3) {
    rackTouchMisses=0; rackFocusIndex=16; rackClickFocusedButton();
    rackTouchToolsPress(0);
  }
}

// Non-invasive diagnostics: read-only I2C status once per second when enabled.
// It helps distinguish "no I2C device", "device with no touch frames",
// and "touch frames but UI not opening" without modifying touch IC config.
static void rackTouchDebugTick()
{
  if (!rackTouchDebug) return;
  uint32_t now = millis();
  if (now - rackTouchDebugLastMs < 1000) return;
  rackTouchDebugLastMs = now;
  Serial.printf("[TOUCH-DEBUG] IC=%s addr=0x%02X INT=%d SDA=%d SCL=%d frames=%lu taps=%lu i2cFailures=%lu\n",
                rackTouchControllerName(), (unsigned)rackTouchAddress,
                digitalRead(TOUCH_INT_PIN), digitalRead(TOUCH_SDA_PIN),
                digitalRead(TOUCH_SCL_PIN),
                (unsigned long)rackTouchDetectedFrames,
                (unsigned long)rackTouchTapCount,
                (unsigned long)rackTouchReadFailures);
  if (rackTouchController == RACK_TOUCH_GT911) {
    uint8_t b = 0;
    if (rackTouchRead16(rackTouchAddress, 0x814E, &b, 1)) {
      Serial.printf("[TOUCH-DEBUG] GT911 status=0x%02X ready=%u fingers=%u\n",
                    b, (unsigned)(b >> 7), (unsigned)(b & 0x0F));
    } else {
      Serial.println("[TOUCH-DEBUG] GT911 status register READ FAILED");
    }
  } else if (rackTouchController == RACK_TOUCH_FT6X36 ||
             rackTouchController == RACK_TOUCH_CST816) {
    uint8_t b = 0;
    if (rackTouchRead8(rackTouchAddress, 0x02, &b, 1)) {
      Serial.printf("[TOUCH-DEBUG] FT/CST finger count reg0x02=0x%02X\n", b);
    } else {
      Serial.println("[TOUCH-DEBUG] FT/CST count register READ FAILED");
    }
  }
}

static void rackServiceTouch()
{
  if(rackScreen==RACK_SCREEN_TOUCH_CAL && millis()-rackCalStarted>=90000) rackTouchCalCancel();
  rackTouchDebugTick();
  if (rackTouchController == RACK_TOUCH_NONE) {
    rackTouchRetryWhenMissing();
    return;
  }

  const uint32_t now = millis();
  if (now - rackLastTouchPollMs < TOUCH_POLL_MS) return;
  rackLastTouchPollMs = now;

  uint16_t rawX = 0, rawY = 0;
  uint32_t errorsBefore = rackTouchReadFailures;
  ErackTouchSample sample = rackTouchReadRaw(rawX, rawY);
  bool down = sample == ERACK_TOUCH_DOWN;
  if (down) ++rackTouchDetectedFrames;
  if (rackTouchReadFailures != errorsBefore) {
    if (rackTouchConsecutiveReadErrors < 255) ++rackTouchConsecutiveReadErrors;
    if (rackTouchConsecutiveReadErrors >= 8 &&
        now - rackTouchLastRecoveryMs >= 15000) {
      rackTouchLastRecoveryMs = now;
      Serial.println("[TOUCH] repeated read failures: resetting safe CTP I2C probe");
      if(rackScreen==RACK_SCREEN_TOUCH_CAL) rackTouchCalCancel();
      rackInitTouch();
      return;
    }
  } else {
    rackTouchConsecutiveReadErrors = 0;
  }

  const bool busOK=rackTouchReadFailures==errorsBefore;
  const bool eventDriven=rackTouchController==RACK_TOUCH_CST226 || rackTouchController==RACK_TOUCH_GT911 || rackTouchController==RACK_TOUCH_CST816;
  if(down && (!rackTapGate.held || abs((int)rawX-(int)rackTouchActivityX)>3 || abs((int)rawY-(int)rackTouchActivityY)>3)) {
    rackUiLastActivityMs=now; rackTouchActivityX=rawX; rackTouchActivityY=rawY;
  }
  if(down && rackTapGate.held && rackScreen==RACK_SCREEN_TOUCH_TEST && now-rackTouchTestLastDraw>=100) {
    int tx,ty;rackTouchMapPoint(rawX,rawY,tx,ty);
    if(ty>=rackUiY(60) && ty<rackUiY(231)) {rackTestX=tx;rackTestY=ty;rackTestRawX=rawX;rackTestRawY=rawY;rackScreenDirty=true;rackTouchTestLastDraw=now;}
  }
  if(!rackTapGate.feed(sample,busOK,eventDriven,rackScreen==RACK_SCREEN_MAIN,now,rawX,rawY)) return;
  rackLastTouchTapMs=now; ++rackTouchTapCount;
  if(rackScreen==RACK_SCREEN_TOUCH_CAL) {rackTouchCalSample(rawX,rawY);return;}
  int x=0,y=0;
  rackTouchMapPoint(rawX, rawY, x, y);
  rackLastGuiX=x;rackLastGuiY=y;rackScreenDirty=true;
  if(rackScreen==RACK_SCREEN_TOUCH_TEST){rackTestRawX=rawX;rackTestRawY=rawY;}
  Serial.printf("[TOUCH] raw=%u,%u gui=%d,%d screen=%u tap=%lu\n",(unsigned)rawX,(unsigned)rawY,x,y,(unsigned)rackScreen,(unsigned long)rackTouchTapCount);
  rackHandleTouchTap(x, y);
}

static void rackServiceSettingsIdle() {
  if(rackScreen==RACK_SCREEN_MAIN) return;
  const uint32_t now=millis();
  if(rackWifiJoining || rackWifiJoinRequested) {rackUiLastActivityMs=now;return;}
  if(rackScreen==RACK_SCREEN_TOUCH_CAL && now-rackCalStarted<90000) return;
  if(!erackTouchIdleExpired(now,rackUiLastActivityMs,rackSettingsIdleMs)) return;
  rackCancelSettingsDraft();
  rackWifiScanRequested=false;
  rackWifiTypedPass=""; rackWifiPassVisible=false; rackWifiChoosingSaved=false;
  rackWcsKeyBuffer="";
  rackCalChanged=false; rackCalDraft=rackCalSaved; rackCalDraftValid=rackCalSavedValid; rackCalIndex=0;
  rackScreen=RACK_SCREEN_MAIN; rackFocusIndex=0; rackSettingsPage=0;
  rackTapGate.onExit();rackAutoCalActive=false;
  rackTouchMisses=0; rackScreenDirty=true;
  Serial.println("[SETTINGS] idle timeout - unsaved edits discarded; MAIN restored");
}

static void rackServiceEncoder()
{
  // Same direction detection as ENCODER.ino:
  // when CLK changes to LOW, DT != CLK means Clockwise.
  const int currentCLK = digitalRead(CLK_PIN);

  if (currentCLK != rackLastCLK && currentCLK == LOW) {
    if (digitalRead(DT_PIN) != currentCLK) {
      Serial.println("[ENC] Clockwise");
      rackMoveFocus(+1);
    } else {
      Serial.println("[ENC] Counter Clockwise");
      rackMoveFocus(-1);
    }
  }

  rackLastCLK = currentCLK;

  // SW is active LOW. Trigger exactly one GUI click per press.
  static bool lastButtonRaw = HIGH;
  static uint32_t lastButtonEventMs = 0;
  const bool buttonRaw = digitalRead(SW_PIN);

  if (buttonRaw == LOW && lastButtonRaw == HIGH &&
      millis() - lastButtonEventMs >= ENCODER_BUTTON_DEBOUNCE_MS) {
    lastButtonEventMs = millis();
    Serial.println("[ENC] Button Press");
    rackClickFocusedButton();
  }

  lastButtonRaw = buttonRaw;
}

// QTY telemetry isolates palette selection, optional explicit MQTT override,
// and the color currently scanned by the RGB-DMA callback.
static void rackLogQtyColor()
{
  const uint16_t palette = rackThemeForQuantity(labelState.quantity);
  const uint16_t applied = labelState.has_background_override
                          ? labelState.background_override : palette;
  Serial.printf("[QTY COLOR] qty=%d palette=0x%04X override=%d overrideColor=0x%04X applied=0x%04X scanned=0x%04X main=%d ui=%d dirty=%d swap=%d\n",
                labelState.quantity,(unsigned)palette,(int)labelState.has_background_override,
                (unsigned)labelState.background_override,(unsigned)applied,
                (unsigned)scan_bg_color,(int)(rackScreen==RACK_SCREEN_MAIN),
                (int)rackUiMode,(int)rackScreenDirty,(int)canvas_swap_pending);
}

// Diagnose the actual WCS state, not just the selected Windows UI card.
// If it reports EMPTY the expected blinking palette is WHITE/BLACK.
static void rackLogWcsBlinkState()
{
  Serial.printf("[WCS STATUS] ui=%d mqtt=%d displayValid=%d state=%s rfidLen=%u blink=%d phase=%s stateRGB=0x%04X shownRGB=0x%04X scanRGB=0x%04X\n",
                (int)rackUiMode, (int)rackMqttOnline, (int)rackWcsDisplayValid,
                rackWcsState.c_str(), (unsigned)rackWcsRfid.length(),
                (int)rackWcsBlink, rackWcsShowsBlack() ? "BLACK" : "STATE",
                (unsigned)rackWcsStateBackground(), (unsigned)rackCurrentBackground(),
                (unsigned)scan_bg_color);
}

// ---------------- Factory USB commissioning ----------------
// Contract: @ERACK GET, @ERACK SET <eRackId> <locationCode>
// Identity is verified by the PC using the factory eFuse MAC. Commands do not
// expose Wi-Fi credentials. NVS keys are the SAME keys already used by the UI.
static uint32_t rackProvisionRestartAt = 0;

static String rackProvisionMac() {
  uint8_t b[6] = {0};
  if (esp_efuse_mac_get_default(b) != ESP_OK) return "ERROR";
  char s[18];
  snprintf(s, sizeof(s), "%02X:%02X:%02X:%02X:%02X:%02X",
           b[0], b[1], b[2], b[3], b[4], b[5]);
  return String(s);
}

static void rackProvisionCommand(const char *command) {
  if (!strcmp(command, "@ERACK GET")) {
    Preferences p;
    if (!p.begin("rackui", true)) {
      Serial.println("@ERACK ERR NVS_READ");
      return;
    }
    String rack = p.getString("wcsRack", "ERX001");
    String loc = p.getString("wcsLoc", "R001-F1-C1");
    unsigned mode = p.getUChar("uiMode", (uint8_t)RACK_UI_WCS);
    p.end();
    Serial.printf("@ERACK INFO MAC=%s ERACK=%s LOC=%s MODE=%u\n",
                  rackProvisionMac().c_str(), rack.c_str(), loc.c_str(), mode);
    return;
  }
  const char prefix[] = "@ERACK SET ";
  if (strncmp(command, prefix, sizeof(prefix)-1) != 0) {
    Serial.println("@ERACK ERR BAD_COMMAND");
    return;
  }
  String args(command + sizeof(prefix)-1);
  int space = args.indexOf(' ');
  if (space < 1 || args.indexOf(' ', space+1) >= 0) {
    Serial.println("@ERACK ERR BAD_ARGUMENTS");
    return;
  }
  String rack = args.substring(0, space);
  String loc = args.substring(space+1);
  if (!rackWcsValidId(rack) || !ErackOTA::validLocation(loc)) {
    Serial.println("@ERACK ERR INVALID_ID");
    return;
  }
  Preferences p;
  if (!p.begin("rackui", false)) {
    Serial.println("@ERACK ERR NVS_OPEN");
    return;
  }
  bool ok = p.putString("wcsRack", rack) == rack.length();
  ok = (p.putString("wcsLoc", loc) == loc.length()) && ok;
  ok = (p.putUChar("uiMode", (uint8_t)RACK_UI_WCS) == 1) && ok;
  p.end();
  if (ok && p.begin("rackui", true)) {
    ok = p.getString("wcsRack", "") == rack &&
         p.getString("wcsLoc", "") == loc &&
         p.getUChar("uiMode", 255) == (uint8_t)RACK_UI_WCS;
    p.end();
  } else {
    ok = false;
  }
  if (!ok) {
    Serial.println("@ERACK ERR NVS_VERIFY");
    return;
  }
  Serial.printf("@ERACK OK MAC=%s ERACK=%s LOC=%s MODE=2\n",
                rackProvisionMac().c_str(), rack.c_str(), loc.c_str());
  Serial.flush();
  // Reboot so Wi-Fi, WCS MQTT topics and LCD mode use the saved location.
  rackProvisionRestartAt = millis() + 1500;
}

// Serial monitor 115200: LCD self-test and hardware status independent of WCS.
static void rackSerialService()
{
  static char cmd[160] = {0};
  static uint8_t n = 0;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r' || c == '\n') {
      cmd[n] = 0;
      if (n) {
        if (!strncmp(cmd, "@ERACK ", 7)) {
          rackProvisionCommand(cmd);
        } else if (!strcmp(cmd, "lcdtest") || !strcmp(cmd, "t")) {
          rackLcdDiagPattern = 0;
          rackLcdDiagMode = 1;
          rackLcdDiagStart = millis();
          rackLcdDiagUntil = rackLcdDiagStart + 6000;
          rackScreenDirty = true;
          Serial.println("[LCD] self test: six colors, 1 second each");
        } else if (!strcmp(cmd, "lcdpos")) {
          // Physical RGB transport position, NOT the rotated GUI coordinates.
          Serial.printf("[LCD ALIGN] transport=%dx%d visible=%dx%d x0=%d y0=%d rotation=%u\n",
                        LCD_WIDTH, LCD_HEIGHT, view_w, view_h, view_px0, view_py0,
                        (unsigned)gfx_rotation);
          Serial.printf("[LCD ALIGN] porch hbp=%lu vbp=%lu posmode=%d\n",
                        (unsigned long)cfg_hbp, (unsigned long)cfg_vbp, (int)pos_mode);
          Serial.println("[LCD ALIGN] try: lcdalign 120 0 | lcdalign 120 9 | lcdalign 120 18");
          Serial.println("[LCD ALIGN] reset: lcdreset (changes are RAM-only)");
        } else if (!strncmp(cmd, "lcdalign ", 9)) {
          int x0=-1,y0=-1;
          char tail='\0';
          // Only 2 integer arguments; prevent accidental values or overflow.
          if (sscanf(cmd+9, "%d %d %c", &x0, &y0, &tail)==2 &&
              x0 >= 0 && x0 + view_w <= LCD_WIDTH &&
              y0 >= 0 && y0 + view_h <= LCD_HEIGHT) {
            view_px0=x0;
            view_py0=y0;
            rackScreenDirty=true;
            Serial.printf("[LCD ALIGN] set x0=%d y0=%d, GUI redraw scheduled (not saved)\n", x0, y0);
          } else {
            Serial.printf("[LCD ALIGN] usage: lcdalign X0 Y0; limits X0=0..%d Y0=0..%d\n",
                          LCD_WIDTH-view_w, LCD_HEIGHT-view_h);
          }
        } else if (!strcmp(cmd, "lcdreset")) {
          view_px0=LCD_VISIBLE_X0;
          view_py0=LCD_VISIBLE_Y0;
          rackScreenDirty=true;
          Serial.printf("[LCD ALIGN] reset x0=%d y0=%d (not saved)\n",view_px0,view_py0);
        } else if (!strncmp(cmd, "lcdporch ", 9)) {
          int h=-1,v=-1;
          char tail='\0';
          if (sscanf(cmd+9, "%d %d %c", &h, &v, &tail)==2 &&
              h>=1 && h<=200 && v>=1 && v<=100) {
            const uint32_t old_h=cfg_hbp,old_v=cfg_vbp;
            cfg_hbp=(uint32_t)h; cfg_vbp=(uint32_t)v;
            if (applyPanelSetup(panel_init_variant)) {
              rackScreenDirty=true;
              Serial.printf("[LCD ALIGN] porch HBP=%d VBP=%d\n",h,v);
            } else {
              cfg_hbp=old_h; cfg_vbp=old_v;
              applyPanelSetup(panel_init_variant);
              Serial.println("[LCD ALIGN] porch reinitialization failed; previous values restored");
            }
          } else {
            Serial.println("[LCD ALIGN] usage: lcdporch HBP VBP (for example: lcdporch 20 10)");
          }
        } else if (!strcmp(cmd, "qtytest")) {
          rackLcdDiagPattern = 0;
          rackLcdDiagMode = 3;
          rackLcdDiagStart = millis();
          rackLcdDiagUntil = rackLcdDiagStart + 5000;
          rackScreenDirty = true;
          Serial.println("[QTY TEST] NO DATA(GREEN) -> 0(RED) -> 3(ORANGE) -> 8(YELLOW) -> 20(GREEN), 1 s each");
          rackLogQtyColor();
        } else if (!strcmp(cmd, "qtystatus")) {
          rackLogQtyColor();
        } else if (!strcmp(cmd, "wcsstatus")) {
          rackLogWcsBlinkState();
        } else if (!strncmp(cmd, "lcd ", 4)) {
          const int v = atoi(cmd + 4);
          if (v >= 0 && v <= 6) {
            rackLcdDiagPattern = (uint8_t)v;
            rackLcdDiagMode = 2;
            rackLcdDiagStart = millis();
            rackLcdDiagUntil = rackLcdDiagStart + 15000;
            rackScreenDirty = true;
            Serial.printf("[LCD] pattern=%d 15s\n", v);
          }
        } else if (!strcmp(cmd, "touchdebug on")) {
          rackTouchDebug = true;
          rackTouchDebugLastMs = 0;
          Serial.println("[TOUCH] live diagnostics ON (1 second interval)");
        } else if (!strcmp(cmd, "touchdebug off")) {
          rackTouchDebug = false;
          Serial.println("[TOUCH] live diagnostics OFF");
        } else if (!strcmp(cmd, "touchtools")) {
          if(rackScreen==RACK_SCREEN_MAIN) rackClickFocusedButton();
          if(rackScreen==RACK_SCREEN_SETTINGS) {rackSettingsEditing=false;rackFocusIndex=16;rackClickFocusedButton();}
        } else if (!strcmp(cmd, "touchcal")) {
          if(rackScreen==RACK_SCREEN_MAIN) rackClickFocusedButton();
          if(rackScreen==RACK_SCREEN_SETTINGS) {rackSettingsEditing=false;rackFocusIndex=16;rackClickFocusedButton();}
          if(rackScreen==RACK_SCREEN_TOUCH_TEST) {rackUiLastActivityMs=millis();rackTouchToolsPress(0);}
        } else if (!strcmp(cmd, "touchtest")) {
          // Verify UI navigation independently of the I2C touch controller.
          if (rackScreen == RACK_SCREEN_MAIN) {
            Serial.println("[TOUCH] simulated MAIN tap -> SETTINGS (UI test only)");
            rackClickFocusedButton();
          } else {
            Serial.println("[TOUCH] touchtest: return to MAIN first using encoder/CANCEL");
          }
        } else if ((!strcmp(cmd, "touchscan") || !strcmp(cmd, "/i2c"))) {
          Serial.println("[TOUCH] manual I2C re-scan (no reset pulse)");
          rackTouchReprobeAttempts = 0;
          if(rackScreen==RACK_SCREEN_TOUCH_CAL) rackTouchCalCancel();
          rackInitTouch();
          Serial.printf("[TOUCH] active controller=%s address=0x%02X\n",
                        rackTouchControllerName(), rackTouchAddress);
        } else if ((!strcmp(cmd, "touchstatus") || !strcmp(cmd, "/touch"))) {
          Serial.printf("[TOUCH] controller=%s addr=0x%02X rawRes=%ux%u pins INT=%d SDA=%d SCL=%d RST=%d, rotate=%u, re-probes=%u/%u\n",
                        rackTouchControllerName(), rackTouchAddress,
                        (unsigned)rackTouchCfgMaxX, (unsigned)rackTouchCfgMaxY,
                        TOUCH_INT_PIN, TOUCH_SDA_PIN, TOUCH_SCL_PIN, TOUCH_RESET_PIN,
                        (unsigned)gfx_rotation,
                        (unsigned)rackTouchReprobeAttempts,
                        (unsigned)RACK_TOUCH_MAX_AUTO_REPROBES);
          Serial.printf("[TOUCH] active bus SDA=%d SCL=%d Hz=%lu, unknownI2C=0x%02X\n",
                        rackTouchActiveSdaPin, rackTouchActiveSclPin,
                        (unsigned long)rackTouchActiveI2cHz,
                        (unsigned)rackTouchUnrecognizedAddress);
          Serial.printf("[TOUCH] diagnostics frames=%lu taps=%lu i2cFailures=%lu (use: touchdebug on)\n",
                        (unsigned long)rackTouchDetectedFrames,
                        (unsigned long)rackTouchTapCount,
                        (unsigned long)rackTouchReadFailures);
          Serial.printf("[TOUCH] transform locked=%d swap=%d invertX=%d invertY=%d\n",
                        (int)rackTouchTransformLocked, (int)rackTouchSwapXY,
                        (int)rackTouchInvertX, (int)rackTouchInvertY);
        } else if (!strcmp(cmd, "status")) {
          Serial.printf("[STATUS] LCD=%dx%d transport, visible=%dx%d x0=%d y0=%d, init=mix%u, pclk=%lu\n",
                        LCD_WIDTH,LCD_HEIGHT,view_w,view_h,view_px0,view_py0,
                        (unsigned)mix_mask,(unsigned long)pclk_hz_current);
          Serial.print("[WiFi STATUS] ssid="); Serial.print(WiFi.status()==WL_CONNECTED?WiFi.SSID():rackWifiTargetSsid);
          Serial.print(" connected=");Serial.print(WiFi.status()==WL_CONNECTED);
          Serial.print(" IP=");Serial.println(WiFi.status()==WL_CONNECTED?WiFi.localIP().toString():String("-"));
          Serial.printf("[STATUS] S1=%d S2=%d encoder=CLK%d/DT%d/SW%d UI=%d AUTO=%d MQTT=%d singleCanvas=%d bounce=%lu\n",
                        (rackSensorStableBits&1)!=0,(rackSensorStableBits&2)!=0,
                        CLK_PIN,DT_PIN,SW_PIN,(int)rackUiMode,(int)rackAutoFit,(int)rackMqttOnline,
                        (int)canvas_single_buffer,(unsigned long)bounce_count);
          Serial.printf("[HB STATUS] LOCAL=500ms (QTY/SENSOR), remote-topic=%s online=%d rx=%lu lastAge=%ldms test=%d phase=%d\n",
                        rackTopicHeartbeat.c_str(), (int)rackMqttOnline,
                        (unsigned long)rackHeartbeatRxCount,
                        rackLastHeartbeatMs ? (long)(millis()-rackLastHeartbeatMs) : -1L,
                        (int)rackHeartbeatSelfTest, (int)rackHeartbeatPhase);
          if (rackUiMode == RACK_UI_SENSOR) {
            Serial.printf("[SENSOR COLOR] state=%s bits=0x%02X expected=0x%04X scanned=0x%04X screen=%d dirty=%d swap=%d\n",
                          rackSensorStatusText(),(unsigned)rackSensorStableBits,
                          (unsigned)rackSensorBackground(),(unsigned)scan_bg_color,
                          (int)rackScreen,(int)rackScreenDirty,(int)canvas_swap_pending);
          } else if (rackUiMode == RACK_UI_QTY) {
            rackLogQtyColor();
          } else if (rackUiMode == RACK_UI_WCS) {
            rackLogWcsBlinkState();
          }
        } else if (!strcmp(cmd, "hbtest")) {
          if (rackUiMode == RACK_UI_WCS) {
            Serial.println("[HB TEST] WCS display is RFID-only by protocol; HB is not drawn in WCS mode.");
          } else {
            rackHeartbeatSelfTest = true;
            rackHeartbeatSelfTestEndMs = millis() + 10000;
            rackHeartbeatPhase = true;
            rackLastHeartbeatBlinkMs = millis();
            rackHeartbeatDirty = true;
            Serial.println("[HB TEST] 10-second LOCAL LCD animation only; no MQTT packet is forged.");
          }
        } else if (!strcmp(cmd, "hbtestoff")) {
          rackHeartbeatSelfTest = false;
          rackHeartbeatDirty = true;
          Serial.println("[HB TEST] stopped; local HB still blinks");
        } else if (!strcmp(cmd, "hbstatus")) {
          Serial.printf("[HB STATUS] LOCAL=500ms (QTY/SENSOR), remote-topic=%s online=%d rx=%lu lastAge=%ldms test=%d phase=%d\n",
                        rackTopicHeartbeat.c_str(), (int)rackMqttOnline,
                        (unsigned long)rackHeartbeatRxCount,
                        rackLastHeartbeatMs ? (long)(millis()-rackLastHeartbeatMs) : -1L,
                        (int)rackHeartbeatSelfTest, (int)rackHeartbeatPhase);
        } else if (!strcmp(cmd, "help")) {
          Serial.println("[SERIAL] lcdtest | lcd 0..6 | lcdpos | lcdalign X Y | lcdreset | lcdporch H V | qtytest | status | touchscan | touchstatus | touchdebug on/off | touchtest | touchtools");
        }
      }
      n = 0;
    } else if (n < sizeof(cmd) - 1) cmd[n++] = c;
  }
  if (rackLcdDiagMode != 0) {
    if ((int32_t)(millis() - rackLcdDiagUntil) >= 0) {
      rackLcdDiagMode = 0;
      rackLcdDiagUntil = 0;
      rackScreenDirty = true;
      Serial.println("[LCD] self-test ended; normal E-Rack screen restored");
    } else if (rackLcdDiagMode == 1 || rackLcdDiagMode == 3) {
      uint8_t pat = (uint8_t)((millis() - rackLcdDiagStart) / 1000);
      const uint8_t lastPattern = rackLcdDiagMode == 3 ? 4 : 5;
      if (pat > lastPattern) pat = lastPattern;
      if (pat != rackLcdDiagPattern) {
        rackLcdDiagPattern = pat;
        rackScreenDirty = true;
      }
    }
  }
}

static void rackVendorLcdPostInitTick()
{
  if (inv_fix_at == 0 || (int32_t)(millis() - inv_fix_at) < 0) return;
  inv_fix_at = 0;
  lcdCommand(0xFF);
  lcdData(0x77); lcdData(0x01); lcdData(0x00); lcdData(0x00); lcdData(0x00);
  lcdCommand(0x11);
  delay(120);  // Exact vendor-tested deferred Sleep Out + inversion correction
  lcdCommand(0x20);
  lcdCommand(0xFF);
  lcdData(0x77); lcdData(0x01); lcdData(0x00); lcdData(0x00); lcdData(0x00);
  Serial.println("[LCD] vendor delayed 0x20 inversion fix sent");
}

// ==========================================================
// Arduino setup / loop for rack shelf label
// ==========================================================
// Remote OTA identity commit. NVS is only modified after a REBOOTING PUBACK.
// Does not change live topic names until the automatic reboot.
static bool rackCommitOtaIdentity(const String &newRack,const String &newLoc)
{
  if (!rackWcsValidId(newRack) || !rackWcsValidId(newLoc) ||
      !ErackOTA::validLocation(newLoc)) return false;
  Preferences prefs;
  if (!prefs.begin("rackui",false)) return false;
  const String oldRack=prefs.getString("wcsRack", "ERX001");
  const String oldLoc=prefs.getString("wcsLoc", "R001-F1-C1");
  const bool rackWritten=prefs.putString("wcsRack",newRack)==newRack.length();
  const bool locWritten=prefs.putString("wcsLoc",newLoc)==newLoc.length();
  if(!rackWritten || !locWritten) {
    // Best-effort rollback if an NVS write fails halfway through.
    prefs.putString("wcsRack",oldRack);
    prefs.putString("wcsLoc",oldLoc);
    prefs.end();
    return false;
  }
  prefs.end();
  if (!prefs.begin("rackui",true)) return false;
  const bool ok=prefs.getString("wcsRack","")==newRack &&
                prefs.getString("wcsLoc","")==newLoc;
  prefs.end();
  return ok;
}

// Broker migration uses a verified NVS recovery record. Changing several
// ESP32s is still one MQTT command per board, each with its own rollback.
static uint32_t rackBrokerMigrationStarted=0;
static bool rackCommitOtaBroker(const String &host,uint16_t port,
                                const String &newRack,const String &newLoc) {
  if(!ErackOTA::validBroker(host,port))return false;
  if((newRack.isEmpty()) != (newLoc.isEmpty()))return false;
  if(newRack.length() && (!rackWcsValidId(newRack) || !ErackOTA::validLocation(newLoc)))return false;
  Preferences p;
  if(!p.begin("rackui",false))return false;
  if(p.getBool("brPend",false)) {p.end();return false;} // no nested migration
  const String oldHost=p.getString("wcsBroker","192.168.2.189");
  const uint16_t oldPort=p.getUShort("wcsPort",11883);
  const String oldRack=p.getString("wcsRack","ERX001");
  const String oldLoc=p.getString("wcsLoc","R001-F1-C1");
  // Store the full recovery record BEFORE changing live settings.
  bool ok=p.putString("brOldHost",oldHost)==oldHost.length();
  ok=(p.putUShort("brOldPort",oldPort)==2)&&ok;
  ok=(p.putString("brOldRack",oldRack)==oldRack.length())&&ok;
  ok=(p.putString("brOldLoc",oldLoc)==oldLoc.length())&&ok;
  if(ok)ok=p.putBool("brPend",true)==1;
  if(ok)ok=p.putString("wcsBroker",host)==host.length();
  if(ok)ok=p.putUShort("wcsPort",port)==2;
  if(ok && newRack.length()) {
    ok=p.putString("wcsRack",newRack)==newRack.length();
    if(ok)ok=p.putString("wcsLoc",newLoc)==newLoc.length();
  }
  if(ok)ok=p.getBool("brPend",false) && p.getString("wcsBroker","")==host &&
      p.getUShort("wcsPort",0)==port &&
      (newRack.isEmpty() || (p.getString("wcsRack","")==newRack && p.getString("wcsLoc","")==newLoc));
  if(!ok) {
    p.putString("wcsBroker",oldHost);p.putUShort("wcsPort",oldPort);
    p.putString("wcsRack",oldRack);p.putString("wcsLoc",oldLoc);
    p.putBool("brPend",false);
  }
  p.end();
  return ok;
}
// Forward declaration for C++ compilers that do not auto-generate .ino prototypes.
static bool rackRestoreWiFiMigration(bool commit);
// Wi-Fi migration and optional Broker/ID changes share ONE 75s online/PUBACK
// validation window. Old Wi-Fi credentials are stored in NVS recovery keys.
static bool rackCommitOtaWiFi(const String &ssid,const String &password,
                              const String &broker,uint16_t port,
                              const String &newRack,const String &newLoc) {
  if(!ErackOTA::validWiFi(ssid,password))return false;
  Preferences wifi;
  if(!wifi.begin("erackwifi",false))return false;
  if(wifi.getBool("wfPend",false)){wifi.end();return false;}
  const String oldSsid=wifi.getString("ssid","");
  const String oldPass=wifi.getString("pass","");
  bool ok=wifi.putString("wfOldSsid",oldSsid)==oldSsid.length();
  ok=(wifi.putString("wfOldPass",oldPass)==oldPass.length())&&ok;
  if(ok)ok=wifi.putBool("wfPend",true)==1;
  if(ok)ok=wifi.putString("ssid",ssid)==ssid.length();
  if(ok)ok=wifi.putString("pass",password)==password.length();
  if(ok)ok=wifi.getBool("wfPend",false) && wifi.getString("ssid","")==ssid &&
            wifi.getString("pass","")==password;
  if(!ok) {
    wifi.putString("ssid",oldSsid);wifi.putString("pass",oldPass);
    wifi.putBool("wfPend",false);
    wifi.end();return false;
  }
  wifi.end();
  // Even when Broker does not change, stage its old settings so that the
  // reconnect verifier can undo a simultaneous eRackId / Location Code move.
  Preferences p;
  if(!p.begin("rackui",true)) {
    rackRestoreWiFiMigration(false);
    return false;
  }
  const String currentHost=p.getString("wcsBroker","192.168.2.189");
  const uint16_t currentPort=p.getUShort("wcsPort",11883);
  p.end();
  const bool staged=rackCommitOtaBroker(broker.isEmpty()?currentHost:broker,
                                       broker.isEmpty()?currentPort:port,newRack,newLoc);
  if(!staged) {
    if(wifi.begin("erackwifi",false)) {
      wifi.putString("ssid",oldSsid);wifi.putString("pass",oldPass);
      wifi.putBool("wfPend",false);wifi.end();
    }
    return false;
  }
  return true;
}
static bool rackRestoreWiFiMigration(bool commit) {
  Preferences wifi;
  if(!wifi.begin("erackwifi",false))return false;
  if(!wifi.getBool("wfPend",false)){wifi.end();return true;}
  bool ok=true;
  if(!commit) {
    const String ssid=wifi.getString("wfOldSsid","");
    const String pass=wifi.getString("wfOldPass","");
    ok=wifi.putString("ssid",ssid)==ssid.length();
    ok=(wifi.putString("pass",pass)==pass.length()) && ok;
  }
  if(ok)ok=wifi.putBool("wfPend",false)==1;
  if(ok) {
    wifi.remove("wfOldSsid");wifi.remove("wfOldPass");
  }
  wifi.end();return ok;
}
static void rackBrokerMigrationRecoveryTick() {
  if(!rackBrokerMigrationStarted || rackUiMode!=RACK_UI_WCS)return;
  if(rackWcsMqtt.connected() && rackWcsMqtt.onlineConfirmed()) {
    Preferences p;
    if(p.begin("rackui",false)) {
      const bool wifiOk=rackRestoreWiFiMigration(true);
      if(wifiOk)p.putBool("brPend",false);
      if(wifiOk && !p.getBool("brPend",true)) {
        p.remove("brOldHost");p.remove("brOldPort");
        p.remove("brOldRack");p.remove("brOldLoc");
        rackBrokerMigrationStarted=0;
        Serial.println("[WCS MQTT] new broker connected + online PUBACK; migration committed");
      }
      p.end();
    }
    return;
  }
  // A reachable MQTT broker is needed, not just Wi-Fi or an open TCP port.
  if(millis()-rackBrokerMigrationStarted<75000)return;
  Preferences p;
  if(!p.begin("rackui",false))return;
  if(!p.getBool("brPend",false)) {p.end();rackBrokerMigrationStarted=0;return;}
  const String oldHost=p.getString("brOldHost","");
  const uint16_t oldPort=p.getUShort("brOldPort",0);
  const String oldRack=p.getString("brOldRack","");
  const String oldLoc=p.getString("brOldLoc","");
  const bool valid=ErackOTA::validBroker(oldHost,oldPort) && rackWcsValidId(oldRack) && ErackOTA::validLocation(oldLoc);
  bool ok=false;
  if(valid) {
    ok=p.putString("wcsBroker",oldHost)==oldHost.length();
    ok=(p.putUShort("wcsPort",oldPort)==2)&&ok;
    ok=(p.putString("wcsRack",oldRack)==oldRack.length())&&ok;
    ok=(p.putString("wcsLoc",oldLoc)==oldLoc.length())&&ok;
    // First restore Wi-Fi, then clear the pending Broker/ID record.
    if(ok)ok=rackRestoreWiFiMigration(false);
    if(ok)ok=p.putBool("brPend",false)==1;
  }
  p.end();
  if(ok) {
    Serial.println("[WCS MQTT] network migration FAILED, reverting WiFi/Broker/ID and rebooting");
    rackWcsMqtt.stop(); ESP.restart();
  } else {
    Serial.println("[WCS MQTT] broker migration rollback could not persist, retrying");
  }
}

void setup()
{
  Serial.begin(115200);
  delay(1200);

  Serial.println();
  Serial.println("========================================");
  Serial.println("E-RACK / ESP32-S3 / HD371001C40 / 240x960");
  Serial.println("[LCD] Vendor board tested profile: RGB 400x960, visible 240x942 x120 y18, init MIX8");
  Serial.println("Rack GUI v27 + stable SHELF preview size + A01..A999 + dual UI + async MQTT + GT911");
  Serial.println("========================================");

  rackLoadPreferences();
  rackTouchCalLoad();
  {
    Preferences pending;
    if(pending.begin("rackui",true)) {
      if(pending.getBool("brPend",false))rackBrokerMigrationStarted=millis();
      pending.end();
    }
  }
  // If power failed while staging Wi-Fi but before broker backup was recorded,
  // restore credentials rather than boot into an unverified network.
  {
    Preferences checkWiFi,checkBroker;
    bool wiPending=false,brPending=false;
    if(checkWiFi.begin("erackwifi",true)) {wiPending=checkWiFi.getBool("wfPend",false);checkWiFi.end();}
    if(checkBroker.begin("rackui",true)) {brPending=checkBroker.getBool("brPend",false);checkBroker.end();}
    if(wiPending && !brPending) {
      if(!rackRestoreWiFiMigration(false))Serial.println("[WCS] orphaned Wi-Fi recovery FAILED; manual recovery required");
      else Serial.println("[WCS] recovered incomplete Wi-Fi migration");
    }
  }
  rackLoadWiFiCredentials();
  ErackOTA::setup(rackWcsERackId,rackWcsLocation);
  ErackOTA::setIdentityWriter(rackCommitOtaIdentity);
  ErackOTA::setBrokerWriter(rackCommitOtaBroker);
  ErackOTA::setWiFiWriter(rackCommitOtaWiFi);
  Serial.print("[WiFi] configured SSID: ");
  Serial.println(rackWifiTargetSsid);
  Serial.print("[SHELF] current: ");
  Serial.println(rackCurrentShelfId());
  Serial.print("[MQTT] topics: ");
  Serial.print(rackTopicLabel);
  Serial.print(" / ");
  Serial.println(rackTopicHeartbeat);
  Serial.print("[LOT] current: ");
  Serial.println(rackCurrentLotId());
  Serial.print("[UI] mode: ");
  Serial.println(rackUiMode == RACK_UI_QTY ? "QTY" : (rackUiMode == RACK_UI_SENSOR ? "SENSOR" : "WCS"));

  // Initialize laser inputs before the first frame so SENSOR mode boots with
  // the correct red/yellow/green background immediately.
  rackInitSensors();

  // LCD GPIO/RGB mapping retained exactly from vendor's verified display_text.ino.
  pinMode(LCD_RST, OUTPUT);
  pinMode(LCD_CS, OUTPUT);
  pinMode(LCD_SCK, OUTPUT);
  pinMode(LCD_SDA, OUTPUT);

  digitalWrite(LCD_RST, HIGH);
  digitalWrite(LCD_CS, HIGH);
  digitalWrite(LCD_SCK, LOW);
  digitalWrite(LCD_SDA, LOW);

  resetLCD();
  initializeLCDController();

  if (!allocateCanvas()) {
    Serial.println("Canvas allocation failed");
    while (true) delay(1000);
  }

  // Preserve vendor scan/panel timing; only rotate 1bpp logical drawing.
  // Rotation 1 = default corrected orientation, rotation 3 = original upside-down view.
  gfxSetRotation(rackRotate180 ? 1 : 3);
  Serial.printf("[LCD] ROTATE 180 %s (NVS), gfx rotation=%u\n",
                rackRotate180 ? "ON" : "OFF", (unsigned)gfx_rotation);

  fg_color = rackCurrentForeground();
  bg_color = rackCurrentBackground();
  rackRender();  // prepares back buffer; first RGB frame will swap it in atomically

  if (!initializeRGBPanel()) {
    Serial.println("RGB initialization failed");
    while (true) delay(1000);
  }

  rackInitEncoder();
  rackInitTouch();

  rackWcsMqtt.setCallback(rackWcsMqttMessage);
  Serial.printf("[WCS SPEC] MQTT 3.1.1 QoS1 fwVersion=%s broker=%s:%u erack=%s location=%s\n",
                FW_VERSION,rackWcsBroker.c_str(),(unsigned)rackWcsPort,
                rackWcsERackId.c_str(),rackWcsLocation.c_str());
  rackMqtt.setServer(MQTT_BROKER, MQTT_PORT);
  rackMqtt.setCallback(rackMqttCallback);
  rackMqtt.setBufferSize(1024);
  rackMqtt.setSocketTimeout(1);
  rackWifiClient.setTimeout(250);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);  // AP recovery without changing saved NVS settings
  rackStartWiFi();

  Serial.println("Setup complete");
  Serial.println("Input: encoder rotate/press + capacitive touch");
  Serial.println("Network: async MQTT reconnect; SENSOR MODE stays local/offline-capable");
  Serial.println("[SERIAL] lcdtest | lcd 0..6 | qtytest | qtystatus | wcsstatus | status | touchscan | touchstatus | touchdebug on/off | touchtest | hbstatus | hbtest | hbtestoff | help");
  Serial.println("[WiFi UI] MAIN > SETTINGS > WIFI CONFIG to scan, enter password and JOIN");
  Serial.println("[FACTORY] @ERACK GET | @ERACK SET ERX001 R001-F1-C1");
  Serial.println("[LCD ALIGN] lcdpos | lcdalign 120 0 / 120 9 / 120 18 | lcdreset | lcdporch 20 10");
  Serial.printf("[LCD] framebuffer %s, free heap %u bytes\n",
                canvas_single_buffer ? "single" : "double", (unsigned)ESP.getFreeHeap());
}

void loop()
{
  rackVendorLcdPostInitTick();
  rackSerialService();
  if (rackProvisionRestartAt && (int32_t)(millis()-rackProvisionRestartAt)>=0) {
    // Provisioning restart is deliberate; publish retained offline before
    // gracefully disconnecting (an MQTT LWT does not fire on DISCONNECT).
    rackWcsMqtt.disconnectGracefully();
    ESP.restart();
  }
  rackServiceEncoder();
  rackServiceTouch();
  rackServiceSettingsIdle();
  if(rackWifiPassVisible && millis()-rackWifiShowSince>=15000) {
    rackWifiPassVisible=false;
    if(rackScreen==RACK_SCREEN_WIFI_PASSWORD) rackScreenDirty=true;
  }
  // Refresh read-only CTP info while Settings is visible. Never alter the
  // official WCS MAIN display: state colour/RFID remain WCS-controlled.
  static uint32_t lastCtpUiRefreshMs = 0;
  if (rackScreen == RACK_SCREEN_SETTINGS && millis()-lastCtpUiRefreshMs >= 2000) {
    lastCtpUiRefreshMs = millis();
    rackScreenDirty = true;
  }
  rackServiceSensors();
  rackServiceNetwork();
  if (rackUiMode==RACK_UI_WCS && !rackMqttConnectInProgress && !rackMqttConnectFinished) {
    ErackOTA::poll(rackWcsMqtt);
    rackWcsPublishInfoOnce();
    rackBrokerMigrationRecoveryTick();
  }

  if (rackUiMode==RACK_UI_WCS && rackWcsBlink && rackWcsDisplayValid && rackMqttOnline &&
      millis()-rackWcsBlinkSince>=500) {
    rackWcsBlinkSince=millis();rackWcsBlinkBlack=!rackWcsBlinkBlack;
    if (rackScreen==RACK_SCREEN_MAIN) rackScreenDirty=true;
  }

  // Independent LOCAL firmware HB: alternate "HB *" and "HB ." every
  // 500 ms even with no Wi-Fi/MQTT traffic. Keep the WCS RFID-only display
  // contract unchanged (no heartbeat text is drawn in WCS mode).
  const uint32_t now = millis();
  if (rackHeartbeatSelfTest && (int32_t)(now - rackHeartbeatSelfTestEndMs) >= 0) {
    rackHeartbeatSelfTest = false;
    rackHeartbeatDirty = true;
    Serial.println("[HB TEST] complete, regular LOCAL heartbeat continues");
  }
  if (rackUiMode != RACK_UI_WCS &&
      (uint32_t)(now - rackLastHeartbeatBlinkMs) >= RACK_LOCAL_HB_TOGGLE_MS) {
    rackLastHeartbeatBlinkMs = now;
    rackHeartbeatPhase = !rackHeartbeatPhase;
    if (rackScreen == RACK_SCREEN_MAIN && rackShowStatus) rackHeartbeatDirty = true;
  }

  // A full GUI change has priority. Otherwise update only the heartbeat/status
  // box so LOT ID and QTY do not flicker when HB animates.
  if (!canvas_swap_pending) {
    if (rackScreenDirty) rackRender();
    else if (rackHeartbeatDirty) rackRenderHeartbeatOnly();
  }

  delay(2);
}
