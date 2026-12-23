# -*- coding: utf-8 -*-
"""Passive E-Rack MQTT observer. NO decisions, MQTT publications, or ACK assumptions.

A display packet means a command was observed on the broker, NOT that a board
received it or drew the requested pixels.
"""
import json
import ipaddress
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Optional, Tuple

TOPICS = (
    ('erack/board/+/+/status', 1),
    ('erack/board/+/+/sensor', 1),
    ('erack/board/+/+/display', 1),
    ('erack/board/+/+/sync', 1),
    ('erack/board/+/+/ota', 1),
    ('erack/board/+/+/ota-state', 1),
)
DISPLAY_STATES = ('EMPTY', 'DISABLED', 'INBOUNDING', 'INBOUND', 'ERROR', 'RESERVED')
NAME_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
TOPIC_TYPES = ('status', 'sensor', 'display', 'sync', 'ota', 'ota-state')


def parse_topic(topic):
    if not isinstance(topic, str):
        return None
    parts = topic.split('/')
    if (len(parts) != 5 or parts[:2] != ['erack', 'board'] or
        parts[4] not in TOPIC_TYPES or not NAME_PATTERN.fullmatch(parts[2]) or
        not NAME_PATTERN.fullmatch(parts[3])):
        return None
    return parts[2], parts[3], parts[4]


def validate_payload(suffix, payload, qos, retain):
    """Validate the spec *without* rejecting inbound WCS->board commands."""
    if qos != 1:
        return 'QoS must be 1'
    if retain and suffix != 'status':
        return f'{suffix} must not be retained'
    if suffix == 'sync' and payload in (b'', ''):
        return None
    try:
        data = json.loads(payload.decode('utf-8') if isinstance(payload, bytes) else payload)
    except (UnicodeDecodeError, ValueError, TypeError):
        return 'not JSON UTF-8'
    if not isinstance(data, dict):
        return 'JSON root must be object'
    if suffix == 'status':
        if data.get('status') == 'offline' and set(data) == {'status'}:
            return None
        if data.get('status') == 'online' and set(data) in ({'status'},{'status','fwVersion'}):
            version=data.get('fwVersion')
            if version is None or (type(version) is str and 0<len(version)<=32):
                return None
        return 'status requires offline or online with optional fwVersion' 
    if suffix == 'sensor':
        if (type(data.get('sensorId')) is not int or data['sensorId'] not in (1, 2) or
            data.get('state') not in ('ON','OFF')):
            return 'sensor requires sensorId=1/2 and state=ON/OFF'
        if set(data) - {'sensorId','state','seq','ts'}:
            return 'unexpected sensor fields'
        if 'seq' in data and (type(data['seq']) is not int or data['seq'] < 0):
            return 'seq must be nonnegative integer'
        if 'ts' in data:
            try:
                dt = datetime.fromisoformat(data['ts'])
                if dt.tzinfo is None: raise ValueError
            except (TypeError, ValueError):
                return 'ts requires timezone aware ISO8601'
        return None
    if suffix == 'sync':
        return None if data == {} else 'sync must be empty or {}'
    if suffix == 'ota':
        from urllib.parse import urlsplit
        is_config_only=data.get('configOnly') is True
        is_moving='eRackId' in data or 'locationCode' in data
        is_broker='brokerHost' in data or 'brokerPort' in data
        is_wifi='wifiSsid' in data or 'wifiPassword' in data
        fields={'version'}
        if is_config_only:
            fields.add('configOnly')
            if not is_moving and not is_broker and not is_wifi:return 'configOnly missing change'
        else:fields.add('url')
        if is_moving:fields.update({'eRackId','locationCode'})
        if is_broker:fields.update({'brokerHost','brokerPort'})
        if is_wifi:fields.update({'wifiSsid','wifiPassword'})
        if set(data)!=fields or type(data.get('version')) is not str or not data['version']:
            return ('invalid OTA/config extension fields' if is_moving or is_broker or is_wifi else
                    'ota requires only version and HTTPS absolute url')
        if is_moving:
            if (not isinstance(data.get('eRackId'),str) or
                not re.fullmatch(r'[A-Z0-9_-]{1,64}',data['eRackId']) or
                not isinstance(data.get('locationCode'),str) or
                not re.fullmatch(r'[A-Z0-9_-]+-F[1-3]-C[1-4]',data['locationCode'])):
                return 'invalid destination identity'
        if is_broker:
            host=data.get('brokerHost');port=data.get('brokerPort')
            try:
                addr=ipaddress.IPv4Address(host)
                valid_port=type(port) is int and 1<=port<=65535
                if (str(addr)!=host or addr.is_multicast or addr.is_loopback or
                    addr.is_unspecified or addr.packed[3]==255 or not valid_port):
                    raise ValueError('invalid IP or port')
            except (ValueError,TypeError):return 'invalid destination Broker IPv4/port'
        if is_wifi:
            ssid=data.get('wifiSsid');passwd=data.get('wifiPassword')
            if (not isinstance(ssid,str) or not 1<=len(ssid.encode('utf-8'))<=32 or
                not isinstance(passwd,str) or not (len(passwd.encode('utf-8'))==0 or
                 8<=len(passwd.encode('utf-8'))<=63 or
                 len(passwd)==64 and re.fullmatch(r'[0-9a-fA-F]{64}',passwd))):
                return 'invalid Wi-Fi settings'
        if is_config_only:return None
        url=data.get('url')
        if type(url) is not str or not url or len(url)>2048 or url.strip()!=url:
            return 'ota url invalid'
        try:
            parsed_url=urlsplit(url)
            port=parsed_url.port
        except ValueError:return 'ota HTTPS URL parse failed'
        if (parsed_url.scheme.lower()!='https' or not parsed_url.hostname or
            not parsed_url.path.startswith('/') or parsed_url.fragment or
            parsed_url.username is not None or parsed_url.password is not None or
            any(c.isspace() for c in url) or
            (port is not None and not (1<=port<=65535))):
            return 'ota HTTPS URL invalid'
        return None
    if suffix == 'ota-state':
        if (not {'version','state'}.issubset(data) or set(data)-{'version','state','reason'} or
            type(data['version']) is not str or not data['version'] or
            data['state'] not in ('DOWNLOADING','REBOOTING','FAILED','SKIPPED') or
            'reason' in data and type(data['reason']) is not str):
            return 'ota-state requires version,state,reason'
        return None
    if suffix == 'display':
        required = {'refSeq','state','rfid','errorCode'}
        if not required.issubset(data) or set(data) - required - {'blink'}:
            return 'display requires refSeq,state,rfid,errorCode,optional blink'
        if (type(data['refSeq']) is not int or data['refSeq'] < 0 or
            type(data['state']) is not str or type(data['rfid']) is not str or
            type(data['errorCode']) is not str or
            ('blink' in data and type(data['blink']) is not bool)):
            return 'display field type mismatch'
        if data['state'] != 'INBOUND' and data['rfid']:
            return 'non-INBOUND display must have empty RFID'
        if data['state'] != 'ERROR' and data['errorCode']:
            return 'non-ERROR display must have empty errorCode'
        return None
    return 'unknown suffix'


@dataclass
class Board:
    erack_id: str
    location: str
    online: Optional[bool] = None
    online_retained: bool = False
    sensors: Dict[int, Optional[str]] = field(default_factory=lambda: {1: None, 2: None})
    state: Optional[str] = None
    rfid: str = ''
    error_code: str = ''
    blink: Optional[bool] = None
    ref_seq: Optional[int] = None
    last_sensor_seq: Optional[int] = None
    fw_version: str = ''
    ota_version: str = ''
    ota_state: str = ''
    ota_reason: str = ''
    ota_result: str = ''  # inferred from later retained online fwVersion
    ota_target: Optional[Tuple[str,str]] = None
    ota_config_only: bool = False
    ota_requested_at: str = ''
    ota_updated_at: str = ''
    last_event: str = ''
    last_display_at: str = ''
    last_seen: str = ''
    display_count: int = 0
    sensor_count: int = 0
    # True only after a DISPLAY is observed while ONLINE since the most recent
    # online transition. Old commands remain in history but aren't a live preview.
    display_observed_this_session: bool = False

    @property
    def monitor_state(self):
        """UI-only projection; never changes the actual observed WCS state.

        OFFLINE -> black DISABLED appearance, NOT a WCS DISABLED command.
        ONLINE with no fresh DISPLAY -> black while waiting for WCS.
        UNKNOWN connectivity -> gray / unknown.
        """
        if self.online is False:
            return 'DISABLED'
        if self.online is None:
            return None
        if not self.display_observed_this_session:
            return 'DISABLED'
        return self.state if self.state in DISPLAY_STATES else 'DISABLED'

    @property
    def monitor_label(self):
        if self.online is False:
            return 'OFFLINE / DISABLED(표시)'
        if self.online is None:
            return 'CONNECTION UNKNOWN'
        if not self.display_observed_this_session:
            return 'ONLINE / DISPLAY 대기(검정)'
        if self.state not in DISPLAY_STATES:
            return 'UNKNOWN STATE / BLACK'
        return self.state + (' · BLINK' if self.blink else '')

    @property
    def key(self):
        return self.erack_id, self.location

    @property
    def group(self):
        m = re.fullmatch(r'(.+)-F([1-3])-C([1-4])', self.location)
        return self.erack_id, m.group(1) if m else self.location


class PassiveMonitor:
    def __init__(self):
        self.boards: Dict[Tuple[str, str], Board] = {}
        self.received = 0
        self.invalid = 0
        self.display_events = 0
        self.blink_on_events = 0
        self.blink_off_events = 0

    def disconnected(self):
        for board in self.boards.values():
            board.online = None
            board.online_retained = False
            board.sensors = {1: None, 2: None}
            # display command history remains visible with timestamp, NOT verified LCD state
            board.display_observed_this_session = False

    def receive(self, topic, raw, qos=1, retain=False, at=None):
        """Return (event_name, board or None, details). No outbound side effects."""
        parsed = parse_topic(topic)
        if parsed is None:
            self.invalid += 1
            return 'INVALID', None, 'unknown topic / identity'
        rack, location, suffix = parsed
        self.received += 1
        reason = validate_payload(suffix, raw, qos, retain)
        if reason:
            self.invalid += 1
            return 'INVALID', None, reason
        data = {} if suffix == 'sync' and raw in (b'', '') else json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
        key = rack, location
        if key not in self.boards:
            self.boards[key] = Board(rack, location)
        b = self.boards[key]
        b.last_seen = at or datetime.now().astimezone().isoformat(timespec='seconds')
        if suffix == 'status':
            previous_online = b.online
            b.online = data['status'] == 'online'
            if b.online:
                b.fw_version = data.get('fwVersion', '')
                # Correlate the new topic with an OTA that relocated the board.
                for old in self.boards.values():
                    if old is not b and old.ota_target==key and old.ota_state=='REBOOTING' and not old.ota_result:
                        old.ota_result=('MOVED / CONFIG ONLINE' if old.ota_config_only else
                                        'MOVED / VERSION CONFIRMED' if b.fw_version==old.ota_version
                                        else 'MOVED / VERSION MISMATCH')
                        old.online=False
                if b.ota_state == 'REBOOTING' and b.ota_version:
                    b.ota_result = ('CONFIG ONLINE' if b.ota_config_only else
                                    'VERSION CONFIRMED' if b.fw_version == b.ota_version
                                    else 'VERSION NOT MATCHED')
            b.online_retained = bool(retain)
            if not b.online:
                # A broker LWT is only a connectivity indication. Do not send
                # DISABLED, and do not corrupt the last WCS DISPLAY history.
                b.display_observed_this_session = False
                b.sensors = {1: None, 2: None}
                presentation = 'monitor BLACK / DISABLED look; no MQTT TX'
            elif previous_online is not True:
                # After an OFFLINE -> ONLINE transition, the board's own
                # protocol starts black until the WCS sends a fresh DISPLAY.
                b.display_observed_this_session = False
                presentation = 'monitor BLACK while waiting for new DISPLAY'
            else:
                presentation = f'monitor={b.monitor_label}'
            b.last_event = (f'STATUS {data["status"].upper()}' +
                            (f' fwVersion={b.fw_version}' if b.online and b.fw_version else '') +
                            (' (retained)' if retain else '') +
                            f' | {presentation}')
            return 'STATUS', b, b.last_event
        if suffix == 'sensor':
            b.sensors[data['sensorId']] = data['state']
            b.last_sensor_seq = data.get('seq')
            b.sensor_count += 1
            b.last_event = f'SENSOR S{data["sensorId"]}={data["state"]} seq={data.get("seq", "-")}'
            return 'SENSOR', b, b.last_event
        if suffix == 'sync':
            b.last_event = 'SYNC REQUEST received (external WCS -> board)'
            return 'SYNC', b, b.last_event
        if suffix == 'ota':
            b.ota_version = data['version']
            b.ota_config_only = data.get('configOnly') is True
            b.ota_state = 'REQUEST OBSERVED'
            b.ota_reason = ''
            b.ota_result = ''
            b.ota_requested_at = b.last_seen
            b.ota_target=(data['eRackId'],data['locationCode']) if 'eRackId' in data else None
            description=('CONFIG-ONLY settings change' if data.get('configOnly') else
                         f'url={data["url"]} WCS HTTPS OTA')
            if 'wifiSsid' in data:description+=' Wi-Fi SSID='+data['wifiSsid']+' (password REDACTED)'
            b.last_event = (f'OTA REQUEST observed version={b.ota_version} {description}' +
                            (f' target={b.ota_target[0]}/{b.ota_target[1]}' if b.ota_target else ''))
            return 'OTA', b, b.last_event
        if suffix == 'ota-state':
            b.ota_version = data['version']
            b.ota_state = data['state']
            b.ota_reason = data.get('reason', '')
            b.ota_result = ('FAILED' if b.ota_state == 'FAILED' else
                            'SKIPPED' if b.ota_state == 'SKIPPED' else '')
            b.ota_updated_at = b.last_seen
            b.last_event = f'OTA STATE {b.ota_state} version={b.ota_version}' + (f' reason={b.ota_reason}' if b.ota_reason else '')
            return 'OTA-STATE', b, b.last_event
        previous_blink = b.blink
        b.state = data['state']
        b.rfid = data['rfid']
        b.error_code = data['errorCode']
        b.blink = data.get('blink', False)
        b.ref_seq = data['refSeq']
        b.display_count += 1
        # DISPLAY may be published while a device is OFFLINE. We record the
        # observed command but NEVER pretend it reached the disconnected LCD.
        b.display_observed_this_session = b.online is True
        b.last_display_at = b.last_seen
        self.display_events += 1
        if b.blink:
            self.blink_on_events += 1
        else:
            self.blink_off_events += 1
        changed = ' (changed)' if previous_blink is not None and previous_blink != b.blink else ''
        b.last_event = (f'DISPLAY state={b.state} BLINK={"ON" if b.blink else "OFF"}{changed} '
                        f'RFID={b.rfid or "-"} errorCode={b.error_code or "-"} refSeq={b.ref_seq}' +
                        (' | monitor BLACK (board not confirmed ONLINE)' if b.online is not True else ''))
        return 'DISPLAY', b, b.last_event
