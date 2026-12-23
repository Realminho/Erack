"""E-Rack MQTT 3.1.1 protocol. No inventory or sensor-business logic lives here.

Topic grammar and display mapping reflect the WCS-supplied interface contract.
"""
import json
import re
from datetime import datetime

STATES = {
    'EMPTY': '#FFFFFF',
    'DISABLED': '#000000',
    'INBOUNDING': '#0000FF',
    'INBOUND': '#00AA00',
    'ERROR': '#FF0000',
    'RESERVED': '#FFFF00',
}
_ALLOWED = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')


def validate_identity(erack_id, location_code):
    """Only allow topic-safe identifiers; do not invent a location identity."""
    for name, value in (('eRackId', erack_id), ('locationCode', location_code)):
        if not isinstance(value, str) or not _ALLOWED.fullmatch(value):
            raise ValueError(f'{name} missing/invalid: use letters, digits, underscore or hyphen')
    return erack_id, location_code


def topics(erack_id, location_code):
    validate_identity(erack_id, location_code)
    prefix = f'erack/board/{erack_id}/{location_code}'
    return {suffix: f'{prefix}/{suffix}' for suffix in ('status', 'sensor', 'display', 'sync', 'ota', 'ota-state')}


def strict_json_loads(data):
    """Reject ambiguous keys and non-JSON constants, matching firmware intent."""
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError('Duplicate JSON member: '+key)
            out[key] = value
        return out
    def bad_constant(value):
        raise ValueError('Invalid JSON constant: '+value)
    return json.loads(data, object_pairs_hook=pairs, parse_constant=bad_constant)


def valid_display_string(value):
    if type(value) is not str or '\x00' in value:
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def mqtt_json(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False)


def sensor_payload(sensor_id, state, seq=None, ts=None):
    if sensor_id not in (1, 2) or state not in ('ON', 'OFF'):
        raise ValueError('sensorId 1/2 and state ON/OFF required')
    payload = {'sensorId': sensor_id, 'state': state}
    if seq is not None:
        payload['seq'] = int(seq)
    if ts is not None:
        payload['ts'] = str(ts)
    return payload


def parse_display(payload):
    """Parse WCS payload. Unknown states intentionally render black.

    Missing/invalid state is not an application crash. A malformed JSON packet
    is ignored upstream; unknown state is displayed as black per WCS spec.
    """
    if not isinstance(payload, dict):
        raise ValueError('display must be a JSON object')
    state = payload.get('state', '')
    if not isinstance(state, str):
        state = ''
    rfid = payload.get('rfid', '')
    if not isinstance(rfid, str):
        rfid = ''
    return {
        'refSeq': payload.get('refSeq', 0),
        'state': state,
        'rfid': rfid if state == 'INBOUND' else '',
        'errorCode': payload.get('errorCode', ''),  # logging ONLY
    }


def display_visual(display, connected=True):
    """Return (background, only-visible-text), no local sensor inference."""
    if not connected or not display:
        return '#000000', ''
    state = display.get('state', '')
    return STATES.get(state, '#000000'), (display.get('rfid', '') if state == 'INBOUND' else '')


def timestamp_now():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


class SensorTransitions:
    """Publish independent sensor changes; startup values wait for WCS sync.

    PiInputs already performs a brief ~50ms raw-input stability filter. This
    tracker only de-duplicates stable changes and gives each sensor its own
    event/sequence; it does not perform WCS's 3-second inventory debounce.
    """
    def __init__(self):
        self.previous = None
        self.seq = 0

    def changes(self, bits):
        if bits is None:
            self.previous = None
            return []
        bits = int(bits) & 3
        if self.previous is None:
            self.previous = bits
            return []
        changed = self.previous ^ bits
        self.previous = bits
        return self._events(bits, (1 if changed & 1 else 0, 2 if changed & 2 else 0))

    def snapshot(self, bits):
        if bits is None:
            return []
        bits = int(bits) & 3
        self.previous = bits
        return self._events(bits, (1, 2))

    def _events(self, bits, sensors):
        result = []
        for sensor_id in sensors:
            if sensor_id:
                self.seq += 1
                state = 'ON' if bits & (1 << (sensor_id - 1)) else 'OFF'
                result.append(sensor_payload(sensor_id, state, self.seq, timestamp_now()))
        return result
