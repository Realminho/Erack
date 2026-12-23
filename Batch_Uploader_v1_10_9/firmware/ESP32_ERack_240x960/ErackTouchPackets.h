#pragma once
#include <stdint.h>

// Pure packet parsing, based on display_touch_test/display_text.ino.
// No-frame is separate from an actual release to avoid unintended clicks.
enum ErackTouchSample : uint8_t { ERACK_TOUCH_NO_FRAME, ERACK_TOUCH_UP, ERACK_TOUCH_DOWN };

static inline ErackTouchSample erackDecodeFtCst(const uint8_t *b, uint16_t &x, uint16_t &y) {
  const unsigned n = b[0] & 0x0F;
  if (!n) return ERACK_TOUCH_UP;
  if (n > 10) return ERACK_TOUCH_NO_FRAME;
  if ((b[1] >> 6) == 1) return ERACK_TOUCH_UP;
  x = uint16_t(((b[1] & 0x0F) << 8) | b[2]);
  y = uint16_t(((b[3] & 0x0F) << 8) | b[4]);
  return ERACK_TOUCH_DOWN;
}
static inline ErackTouchSample erackDecodeGt(uint8_t status, const uint8_t *b, uint16_t &x, uint16_t &y) {
  if (!(status & 0x80)) return ERACK_TOUCH_NO_FRAME;
  unsigned n = status & 0x0F;
  if (!n) return ERACK_TOUCH_UP;
  if (n > 10) return ERACK_TOUCH_NO_FRAME;
  x = uint16_t(b[0] | (uint16_t(b[1]) << 8));
  y = uint16_t(b[2] | (uint16_t(b[3]) << 8));
  return (x <= 4095 && y <= 4095) ? ERACK_TOUCH_DOWN : ERACK_TOUCH_NO_FRAME;
}
static inline ErackTouchSample erackDecodeCst226(const uint8_t *r, uint16_t &x, uint16_t &y) {
  unsigned n = r[5] & 0x7F;
  if (r[6] != 0xAB) return ERACK_TOUCH_NO_FRAME;
  // The sample excludes 0x80 and zero points from touch reports.
  // Treat these framed zero-contact packets as release, not a press.
  if (n == 0) return (r[0] & 0x0F)==0 ? ERACK_TOUCH_UP : ERACK_TOUCH_NO_FRAME;
  if (r[0] == 0xAB || n > 5) return ERACK_TOUCH_NO_FRAME;
  // Hynitron D000 low nibble is contact state, independent of count.
  if ((r[0] & 0x0F) == 0) return ERACK_TOUCH_UP;
  if ((r[0] & 0x0F) != 6) return ERACK_TOUCH_NO_FRAME;
  x = uint16_t((r[1] << 4) | ((r[3] >> 4) & 0x0F));
  y = uint16_t((r[2] << 4) | (r[3] & 0x0F));
  return ERACK_TOUCH_DOWN;
}
static inline int erackTouchClamp(int x, int max) { return x < 0 ? 0 : (x > max ? max : x); }
static inline int erackTouchNormalize(uint16_t raw, uint16_t res, int max) {
  if (res < 2 || res > 4096) return erackTouchClamp(raw,max);
  return erackTouchClamp(int((uint32_t(raw)*uint32_t(max)+(res-1)/2)/(res-1)),max);
}
static inline void erackMapTouch(uint16_t rawX, uint16_t rawY, uint16_t resX, uint16_t resY,
                                int panelW, int panelH, int viewW, int viewH, int viewY0,
                                uint8_t rotation, bool swapXY, bool invertX, bool invertY,
                                int &x, int &y) {
  int px = erackTouchNormalize(swapXY ? rawY : rawX, swapXY ? resY : resX, panelW-1);
  int py = erackTouchNormalize(swapXY ? rawX : rawY, swapXY ? resX : resY, panelH-1);
  if (invertX) px = panelW-1-px;
  if (invertY) py = panelH-1-py;
  px = erackTouchClamp(px,viewW-1);
  py = erackTouchClamp(py-viewY0,viewH-1);
  switch (rotation & 3) {
    default: case 0: x=px; y=py; break;
    case 1: x=py; y=viewW-1-px; break;
    case 2: x=viewW-1-px; y=viewH-1-py; break;
    case 3: x=viewH-1-py; y=px; break;
  }
}

// Timing uses unsigned subtraction so it is safe across millis() rollover.
static inline bool erackTouchQuietElapsed(uint32_t now, uint32_t &since, uint32_t limit) {
  if(!since) since=now;
  return uint32_t(now-since)>=limit;
}
static inline bool erackTouchIdleExpired(uint32_t now,uint32_t last,uint32_t limit) {
  return limit != 0 && uint32_t(now-last)>=limit;
}

// One action per contact. Explicit UP is authoritative, even if just one frame.
// Quiet event-driven controllers rearm; failed bus reads never invent a touch.
struct ErackTapGate {
  bool held=false, seen=false, quiet=false, exitGuard=false;
  uint32_t last=0, quietAt=0;
  uint16_t lastX=0,lastY=0;
  void reset() {held=false;seen=false;quiet=false;exitGuard=false;}
  void onExit() {exitGuard=held; held=false; quiet=false;}
  bool feed(ErackTouchSample sample, bool busOK, bool eventDriven,
            bool mainScreen, uint32_t now, uint16_t x,uint16_t y) {
    if (!busOK) {quiet=false;return false;}
    if (sample==ERACK_TOUCH_UP) {held=false;exitGuard=false;quiet=false;return false;}
    if (sample==ERACK_TOUCH_NO_FRAME) {
      if(eventDriven) {
        if(!quiet){quiet=true;quietAt=now;}
        if(uint32_t(now-quietAt)>=90){held=false;exitGuard=false;}
      }
      return false;
    }
    quiet=false;
    // An old cached contact must not reopen MAIN on its own. A different
    // physical point may open MAIN after idle exit; never use this for keys.
    if(exitGuard) {
      int dx=int(x)-int(lastX),dy=int(y)-int(lastY);
      if(!mainScreen || (dx*dx+dy*dy)<400) return false;
      exitGuard=false;
    }
    if(held || (seen && uint32_t(now-last)<100)) return false;
    held=true;seen=true;last=now;lastX=x;lastY=y;return true;
  }
};
static inline uint32_t erackIdleNext(uint32_t current) {
  switch(current){case 10000:return 30000;case 30000:return 60000;case 60000:return 0;default:return 10000;}
}
static inline bool erackIdleValid(uint32_t n){return n==0||n==10000||n==30000||n==60000;}
