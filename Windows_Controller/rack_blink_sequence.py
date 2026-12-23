# -*- coding: utf-8 -*-
"""Sequential, non-destructive location inspection using standard DISPLAY.
Broker echo is not an LCD acknowledgement; operator verdicts are separate.
"""
import time


class RackBlinkSequence:
    def __init__(self, scope, read, send, *, dwell=5, automatic=True, clock=time.monotonic):
        self.scope = scope
        self.keys = [(scope[0], f'{scope[1]}-F{f}-C{c}') for f in range(1,4) for c in range(1,5)]
        self.read, self.send, self.clock = read, send, clock
        self.dwell, self.automatic = dwell, automatic
        self.results = {k: '대기' for k in self.keys}
        self.index = -1
        self.phase = 'IDLE'
        self.detail = '시작 대기'
        self.stop_requested = False
        self.verdict = None
        self.mac = self.base = self.expected = None
        self.sent_at = self.deadline = 0

    @property
    def current(self):
        return self.keys[self.index] if 0 <= self.index < len(self.keys) else None

    @property
    def active(self):
        return self.phase in ('WAIT_ON','ON','WAIT_OFF')

    def _finish(self, phase, detail):
        self.phase, self.detail = phase, detail

    def _fail(self, detail):
        if self.current is not None:
            self.results[self.current] = '실패: '+detail
        self._finish('FAILED', detail+' / 추가 송신 중단; 실물 점멸 상태 확인 필요')

    def _publish(self, on):
        self.expected = {**self.base, 'refSeq':0, 'blink':on}
        self.sent_at = self.clock()
        self.deadline = self.sent_at + 10
        if not self.send(self.current, dict(self.expected)):
            self._fail('BLINK 송신 실패'); return
        self.phase = 'WAIT_ON' if on else 'WAIT_OFF'
        self.detail = ('BLINK ON' if on else 'BLINK OFF')+' Broker 수신 확인 대기'

    def start(self):
        if self.phase != 'IDLE':return
        self._next()

    def _next(self):
        if self.stop_requested:
            self._finish('STOPPED','검수 중지 / 마지막 BLINK OFF 확인'); return
        while self.index+1 < len(self.keys):
            self.index += 1
            try:
                mac, display, _, _ = self.read(self.current)
                if not display or display.get('state') not in ('EMPTY','INBOUNDING','INBOUND','ERROR','RESERVED'):
                    raise ValueError('DISPLAY 미수신 또는 검정 상태')
                if display.get('blink'):
                    raise ValueError('이미 점멸 중')
            except ValueError as exc:
                self.results[self.current] = '제외: '+str(exc)
                continue
            self.mac, self.base = mac, dict(display)
            self.verdict = None
            self.results[self.current] = '점멸 시작 확인 중'
            self._publish(True)
            return
        self._finish('DONE','순차 점멸 종료 / 실물 위치는 작업자 판정 기준')

    def mark(self, verdict='미판정'):
        if self.phase != 'ON' or verdict not in ('정상','불일치','미판정'):return
        self.verdict = verdict
        self._off_if_safe()

    def stop(self):
        if not self.active:return
        self.stop_requested = True
        if self.phase == 'ON':self.mark('미판정')
        else:self.detail = '중지 요청 / 현재 BLINK 응답 확인 중'

    def external(self, key, *, identity_changed=False):
        if not self.active:return
        if key == self.current:
            self._fail('현재 보드 '+('연결/주소 상태 변경' if identity_changed else '외부 DISPLAY 변경'))
        elif not identity_changed and key in self.keys:
            self.stop()

    def _checked(self):
        mac, display, stamp, own = self.read(self.current)
        if mac != self.mac:raise ValueError('MAC 변경')
        return display, stamp, own

    def _off_if_safe(self):
        try:
            display, stamp, own = self._checked()
            if display != self.expected or not own or stamp < self.sent_at:
                raise ValueError('점멸 상태가 변경되어 OFF 송신 금지')
        except ValueError as exc:
            self._fail(str(exc));return
        self._publish(False)

    def tick(self):
        if not self.active:return
        try:display, stamp, own = self._checked()
        except ValueError as exc:self._fail(str(exc));return
        now=self.clock()
        if self.phase in ('WAIT_ON','WAIT_OFF'):
            if stamp >= self.sent_at and display == self.expected and own:
                if self.phase == 'WAIT_ON':
                    self.phase='ON'; self.deadline=now+self.dwell
                    self.results[self.current]='점멸 중 / 실물 확인'
                    self.detail='실물 LCD 위치 확인 (Broker echo 확인, 실물 ACK 아님)'
                    if self.stop_requested:self.mark('미판정')
                else:
                    self.results[self.current]=self.verdict or '미판정'
                    self._next()
            elif now >= self.deadline:
                self._fail('BLINK 수신 확인 시간 초과')
        elif self.phase == 'ON':
            if display != self.expected or not own:
                self._fail('점멸 상태 변경');return
            if self.automatic and now >= self.deadline:self.mark('미판정')
