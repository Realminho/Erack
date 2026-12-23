"""Pure WCS-side E-Rack cell state machine (no Raspberry Pi/ESP32 business logic).

A complete, unchanged sensor combination must remain stable for `debounce`
seconds. The mismatch error is latched until BOTH sensors are OFF for that
period. RFID is supplied by the WCS/operator; never fabricated from sensors.
"""
import time


class CellWCS:
    STATES = ('EMPTY', 'DISABLED', 'INBOUNDING', 'INBOUND', 'ERROR', 'RESERVED')

    def __init__(self, debounce=3.0, clock=None):
        self.debounce = float(debounce)
        self.clock = clock or time.monotonic
        self.sensors = {1: None, 2: None}
        self.state = None
        self.rfid = ''
        self.error_code = ''
        self.blink = False
        self.candidate = None
        self.candidate_since = None
        self.candidate_ref_seq = 0
        self.last_seq = None
        self.sensor_changed_at = None

    def reset_sensors(self):
        """The board must re-sync after a new connection; ignore stale values."""
        self.sensors = {1: None, 2: None}
        self.candidate = self.candidate_since = None
        self.candidate_ref_seq = 0
        self.last_seq = None
        self.sensor_changed_at = None

    def receive_sensor(self, sensor_id, state, seq=None):
        if type(sensor_id) is not int or sensor_id not in (1, 2) or state not in ('ON', 'OFF'):
            raise ValueError('invalid sensorId/state')
        # MQTT QoS1 duplicates represent the current value and must NOT restart
        # the 3-second timer, otherwise repeated delivery could postpone it.
        if self.sensors[sensor_id] == state:
            return
        self.sensors[sensor_id] = state
        self.sensor_changed_at = self.clock()
        self.last_seq = seq if type(seq) is int and seq >= 0 else None
        self._update_candidate()

    def _reset_candidate(self):
        self.candidate = self.candidate_since = None
        self.candidate_ref_seq = 0

    def _update_candidate(self):
        a, b = self.sensors[1], self.sensors[2]
        if self.state == 'DISABLED' or a is None or b is None:
            self._reset_candidate()
            return
        if self.state == 'ERROR' and self.error_code not in ('', 'SENSOR_MISMATCH'):
            # WCS-directed operational errors are cleared by WCS, not by GPIO.
            self._reset_candidate()
            return
        if self.state == 'ERROR' and self.error_code == 'SENSOR_MISMATCH' and not (a == b == 'OFF'):
            # Sticky mismatch: BOTH ON may not trigger another inbound attempt.
            self._reset_candidate()
            return
        candidate = 'INBOUNDING' if a == b == 'ON' else ('EMPTY' if a == b == 'OFF' else 'ERROR')
        # Called only for changed input or explicit state edits, never QoS1 dupes.
        self.candidate = candidate
        self.candidate_since = self.clock()
        self.candidate_ref_seq = self.last_seq if self.last_seq is not None else 0

    def tick(self):
        """Return a display payload on a stable state change, else None."""
        if self.candidate is None or self.candidate_since is None:
            return None
        if self.clock() - self.candidate_since < self.debounce:
            return None
        desired, ref_seq = self.candidate, self.candidate_ref_seq
        self._reset_candidate()
        if desired == 'INBOUNDING' and self.state in ('INBOUNDING', 'INBOUND'):
            return None
        if desired == 'EMPTY' and self.state == 'EMPTY':
            return None
        if desired == 'ERROR' and self.state == 'ERROR' and self.error_code == 'SENSOR_MISMATCH':
            return None
        self.state = desired
        self.rfid = ''
        self.error_code = 'SENSOR_MISMATCH' if desired == 'ERROR' else ''
        return self.display(ref_seq)

    def set_display(self, state, rfid='', error_code=''):
        """Manual/operational WCS command, not a sensor-driven GPIO decision."""
        if state not in self.STATES:
            raise ValueError('unknown WCS state')
        if state == 'INBOUND' and not str(rfid).strip():
            raise ValueError('INBOUND requires RFID obtained by WCS')
        previous_state = self.state
        self.state = state
        self.rfid = str(rfid) if state == 'INBOUND' else ''
        self.error_code = str(error_code) if state == 'ERROR' else ''
        # A manual display is an explicit WCS instruction. Do not silently
        # replace it with EMPTY/INBOUNDING after 3 seconds just because the
        # last-known sensor combination has not changed. This previously made
        # BLINK ON show WHITE when an operator had selected INBOUND/ERROR but
        # the cached sensors were both OFF: tick() changed the state to EMPTY.
        # A *new* sensor edge will restart the debounce and may change state.
        # When leaving DISABLED, however, evaluate the current sensor snapshot
        # so the cell can resume normal automated operation without waiting
        # for a physical edge.
        self._reset_candidate()
        if previous_state == 'DISABLED' and state != 'DISABLED':
            self._update_candidate()
        return self.display(0)

    def set_blink(self, enabled):
        if self.state is None:
            raise ValueError('Set a display state before using blink')
        self.blink = bool(enabled)
        return self.display(0)

    def display(self, ref_seq=0):
        return {'refSeq': ref_seq if type(ref_seq) is int and ref_seq >= 0 else 0,
                'state': self.state,
                'rfid': self.rfid if self.state == 'INBOUND' else '',
                'errorCode': self.error_code if self.state == 'ERROR' else '',
                'blink': self.blink}
