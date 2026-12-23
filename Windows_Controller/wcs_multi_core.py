"""Multi-rack, multi-cell WCS state engine. No Tk or MQTT dependencies.

Each board has a separate CellWCS. The board reports only sensor values;
all business decisions and RFID state changes live on the WCS side.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple
from collections import deque
from erack_protocol import topics, validate_identity, valid_display_string
from wcs_logic import CellWCS

PREFIX = 'erack/board/'
SUFFIXES = {'status', 'sensor', 'display', 'sync', 'ota', 'ota-state'}
_GRID = re.compile(r'^(?P<rack>[A-Za-z0-9_-]+)-F(?P<floor>[1-3])-C(?P<column>[1-4])$')


def parse_topic(topic):
    if not isinstance(topic, str):
        return None
    parts = topic.split('/')
    if len(parts) != 5 or parts[:2] != ['erack', 'board'] or parts[4] not in SUFFIXES:
        return None
    try:
        validate_identity(parts[2], parts[3])
    except ValueError:
        return None
    return parts[2], parts[3], parts[4]


def rack_of(location):
    m = _GRID.fullmatch(location)
    return m.group('rack') if m else location


def grid_position(location):
    m = _GRID.fullmatch(location)
    if not m:
        return None
    return int(m.group('floor')), int(m.group('column'))


def lcd_visual(d, display_at, now):
    """Shared firmware palette / 500ms blink for all preview screens."""
    if d is None:
        return '#000000', ''
    state = d['state']
    palette = {'EMPTY':'#ffffff','DISABLED':'#000000','INBOUNDING':'#0000ff',
               'INBOUND':'#00ff00','ERROR':'#ff0000','RESERVED':'#ffff00'}
    if d['blink'] and int(max(0, now-display_at)/0.5)%2:
        return '#000000', ''
    rfid = ''.join(chr(b) if 32 <= b <= 126 else '?' for b in d['rfid'].encode('utf-8')) if state=='INBOUND' else ''
    return palette.get(state, '#000000'), rfid


@dataclass
class Cell:
    erack_id: str
    location: str
    logic: CellWCS = field(default_factory=CellWCS)
    sensor_logic: CellWCS = field(default_factory=CellWCS)
    online: Optional[bool] = None
    seen: bool = False
    last_seq: Optional[int] = None
    last_message: str = ''
    fw_version: str = ''  # last online status.fwVersion; may be unknown on older boards
    client_id_reported: str = ''  # board-reported ID via optional retained /info
    client_id_info_retained: bool = False
    wifi_ip: str = ''
    wifi_ip_at: str = ''
    wifi_ip_live: bool = False
    board_mac: str = ''  # diagnostic only; physical ID is unchanged
    ota_version: str = ''
    ota_state: str = ''
    ota_reason: str = ''
    ota_result: str = ''  # WCS inference, not an ota-state message
    ota_reboot_at: Optional[float] = None
    ota_target: Optional[Tuple[str,str]] = None
    ota_config_only: bool = False
    observed_display: Optional[dict] = None  # broker-received command, NOT physical LCD ACK
    display_at: float = 0.0
    observed_own: bool = False
    own_displays: deque = field(default_factory=lambda: deque(maxlen=64))

    def sensor_state(self, connected):
        if not connected or self.online is not True or None in self.sensor_logic.sensors.values():
            return "UNKNOWN"
        return self.sensor_logic.state or "WAIT 3s"

    def reset_sensor_observation(self):
        self.sensor_logic = CellWCS(self.logic.debounce, self.logic.clock)

    def clear_display_observation(self):
        self.observed_display = None
        self.observed_own = False
        self.own_displays.clear()

    def note_sent(self, data, now):
        self.own_displays.append((now, dict(data)))

    def accept_display(self, data, now, duplicate=False):
        while self.own_displays and now - self.own_displays[0][0] > 10:
            self.own_displays.popleft()
        own = duplicate and self.observed_own and self.observed_display == data
        for i, (_, sent) in enumerate(self.own_displays):
            if not own and sent == data:
                del self.own_displays[i]
                own = True
                break
        self.observed_display = dict(data)
        self.observed_own = own
        self.display_at = now
        # Do not reset the simulator's debounce/RFID timer on our own echo.
        if not own:
            state = data['state'] if data['state'] in self.logic.STATES else 'DISABLED'
            self.logic.state = state
            self.logic.rfid = data['rfid'] if state == 'INBOUND' else ''
            self.logic.error_code = data['errorCode'] if state == 'ERROR' else ''
            self.logic.blink = data['blink']
            self.logic._reset_candidate()
        return own

    def lcd_visual(self, connected, now):
        return lcd_visual(self.observed_display if connected and self.online is True else None, self.display_at, now)

    @property
    def key(self):
        return self.erack_id, self.location

    @property
    def group(self):
        return self.erack_id, rack_of(self.location)


class MultiRack:
    def __init__(self, debounce=3.0, clock=None):
        self.debounce = debounce
        self.clock = clock
        self.cells: Dict[Tuple[str, str], Cell] = {}

    def ensure(self, erack_id, location):
        validate_identity(erack_id, location)
        key = erack_id, location
        if key not in self.cells:
            self.cells[key] = Cell(erack_id, location, logic=CellWCS(self.debounce, self.clock),
                                   sensor_logic=CellWCS(self.debounce, self.clock))
        return self.cells[key]

    def reconnect(self):
        for cell in self.cells.values():
            cell.online = None
            cell.wifi_ip_live = False
            cell.logic.reset_sensors()
            cell.reset_sensor_observation()
            cell.clear_display_observation()

    def groups(self):
        return sorted({c.group for c in self.cells.values()})

    def in_group(self, group):
        return [c for c in self.cells.values() if c.group == group]

    def load_states(self, saved):
        if not isinstance(saved, dict):
            return
        for key, data in saved.items():
            if not isinstance(key, str) or not isinstance(data, dict) or '/' not in key:
                continue
            erack_id, location = key.split('/', 1)
            try:
                cell = self.ensure(erack_id, location)
                if data.get('state'):
                    cell.logic.set_display(data['state'], data.get('rfid', ''), data.get('errorCode', ''))
                    cell.logic.set_blink(bool(data.get('blink', False)))
            except (ValueError, TypeError, KeyError):
                continue

    def serialize(self):
        saved = {}
        for cell in self.cells.values():
            logic = cell.logic
            saved[f'{cell.erack_id}/{cell.location}'] = {
                'state': logic.state, 'rfid': logic.rfid,
                'errorCode': logic.error_code, 'blink': logic.blink,
            }
        return saved

    def ingest(self, topic, payload, qos, retain=False, duplicate=False):
        """Return (event, cell, payload_or_None). Never trusts a sensor for business state."""
        parsed = parse_topic(topic)
        if not parsed or parsed[2] not in ('status', 'sensor', 'display'):
            return 'ignored', None, None
        erack_id, location, suffix = parsed
        if qos != 1 or (suffix in ('sensor','display') and retain):
            return 'invalid', None, None
        if not isinstance(payload, dict):
            return 'invalid', None, None
        if suffix == 'display':
            required = {'refSeq','state','rfid','errorCode'}
            if (not required.issubset(payload) or set(payload)-required-{'blink'} or
                type(payload['refSeq']) is not int or payload['refSeq'] < 0 or
                not all(valid_display_string(payload[k]) for k in ('state','rfid','errorCode')) or
                type(payload.get('blink',False)) is not bool or
                (payload['state'] != 'INBOUND' and payload['rfid']) or
                (payload['state'] != 'ERROR' and payload['errorCode']) or
                (payload['state'] == 'INBOUND' and not payload['rfid'])):
                return 'invalid', None, None
            cell = self.ensure(erack_id, location)
            cell.seen = True
            data = {**payload, 'blink':payload.get('blink', False)}
            own = cell.accept_display(data, (self.clock or time.monotonic)(), duplicate)
            cell.last_message = 'display: '+data['state']
            return ('display-own' if own else 'display-external'), cell, data
        if suffix == 'status':
            if payload.get('status') not in ('online', 'offline'):
                return 'invalid', None, None
            cell = self.ensure(erack_id, location)
            cell.seen = True
            cell.fw_version = payload.get('fwVersion', '') if payload['status'] == 'online' else cell.fw_version
            # A migrated board reappears at NEW topic; correlate with old OTA request.
            if payload['status']=='online' and not retain:
                for old in self.cells.values():
                    if old is not cell and old.ota_target==(erack_id,location) and \
                       old.ota_state=='REBOOTING' and not old.ota_result:
                        old.ota_result=('MOVED / CONFIG ONLINE' if old.ota_config_only else
                                        'MOVED / VERSION CONFIRMED' if cell.fw_version==old.ota_version
                                        else 'MOVED / VERSION MISMATCH')
                        old.online=False
            if (payload['status'] == 'online' and not retain and cell.ota_state == 'REBOOTING'
                    and cell.ota_version and not cell.ota_result):
                cell.ota_result = ('CONFIG ONLINE' if cell.ota_config_only else
                                   'VERSION CONFIRMED' if cell.fw_version == cell.ota_version
                                   else 'VERSION NOT MATCHED')
            cell.last_message = ('status: '+payload['status'] +
                                 (' fwVersion='+cell.fw_version if payload['status'] == 'online' and cell.fw_version else ''))
            online = payload['status'] == 'online'
            if (not online and cell.ota_state in ('REQUEST OBSERVED','DOWNLOADING')
                    and not cell.ota_result):
                cell.ota_result = 'FAILED (board offline before REBOOTING)'
            # A retained online status is a hint, not a live heartbeat.
            # Always sync current sensor values instead of trusting cache.
            # A retained online may follow DISPLAY during subscription startup.
            # A new live online or any offline invalidates old LCD commands.
            if not online or (not retain and not (duplicate and cell.online is True)):
                cell.clear_display_observation()
                cell.wifi_ip_live = False
            if duplicate and cell.online is online:
                return 'status-duplicate', cell, None
            cell.online = online
            cell.logic.reset_sensors()
            cell.reset_sensor_observation()
            return ('online' if online else 'offline'), cell, None
        if type(payload.get('sensorId')) is not int or payload['sensorId'] not in (1, 2):
            return 'invalid', None, None
        if payload.get('state') not in ('ON', 'OFF'):
            return 'invalid', None, None
        seq = payload.get('seq')
        if seq is not None and (type(seq) is not int or seq < 0):
            return 'invalid', None, None
        cell = self.ensure(erack_id, location)
        cell.seen = True
        cell.last_seq = seq
        cell.last_message = f'S{payload["sensorId"]}: {payload["state"]}'
        cell.logic.receive_sensor(payload['sensorId'], payload['state'], seq)
        cell.sensor_logic.receive_sensor(payload['sensorId'], payload['state'], seq)
        return 'sensor', cell, None

    def due_displays(self):
        for cell in self.cells.values():
            if cell.online is True:
                command = cell.logic.tick()
                if command:
                    yield cell, command

    def display(self, cell, state, rfid='', error_code=''):
        return cell.logic.set_display(state, rfid, error_code)

    def blink(self, cell, on):
        return cell.logic.set_blink(on)

    def resend(self, cell):
        return cell.logic.display(0) if cell.logic.state else None

    def topic(self, cell, suffix):
        return topics(cell.erack_id, cell.location)[suffix]

    def observe_ota(self, topic, payload):
        """Record OTA traffic for one cell without inventing a successful update."""
        parsed = parse_topic(topic)
        if not parsed or parsed[2] not in ('ota', 'ota-state') or not isinstance(payload, dict):
            return None
        cell = self.ensure(parsed[0], parsed[1])
        cell.seen = True
        if (not isinstance(payload.get('version'), str) or not payload['version'] or
            (parsed[2] == 'ota' and not isinstance(payload.get('url'), str)
             and payload.get('configOnly') is not True) or
            (parsed[2] == 'ota-state' and payload.get('state') not in
             ('SKIPPED', 'DOWNLOADING', 'REBOOTING', 'FAILED'))):
            return None
        cell.ota_version = payload['version']
        if parsed[2] == 'ota':
            cell.ota_state = 'REQUEST OBSERVED'
            cell.ota_reason = ''
            cell.ota_result = ''
            cell.ota_reboot_at = None
            cell.ota_config_only = payload.get('configOnly') is True
            cell.ota_target=((payload['eRackId'],payload['locationCode'])
                             if isinstance(payload.get('eRackId'),str) and
                                isinstance(payload.get('locationCode'),str) else None)
        else:
            cell.ota_state = payload['state']
            cell.ota_reason = payload.get('reason', '')
            cell.ota_result = ('FAILED' if cell.ota_state == 'FAILED' else
                               'SKIPPED' if cell.ota_state == 'SKIPPED' else '')
            cell.ota_reboot_at = time.monotonic() if cell.ota_state == 'REBOOTING' else None
        cell.last_message = (f'OTA {cell.ota_state} version={cell.ota_version}' +
                             (f' reason={cell.ota_reason}' if cell.ota_reason else ''))
        return cell

    def poll_ota_timeouts(self, now=None):
        """Mark WCS-side OTA timeouts after 5 min; never fabricate ota-state packets."""
        clock = time.monotonic() if now is None else float(now)
        changed=[]
        for cell in self.cells.values():
            if (cell.ota_state == 'REBOOTING' and not cell.ota_result
                    and cell.ota_reboot_at is not None
                    and clock - cell.ota_reboot_at >= 300):
                cell.ota_result = 'TIMEOUT (5min without confirmed fwVersion)'
                changed.append(cell)
        return changed
