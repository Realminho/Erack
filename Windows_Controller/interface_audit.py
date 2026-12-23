"""Strict E-Rack wire-interface check for MQTT logs (no speculative ACKs).

A receiver sees the MQTT retain flag only for broker-replayed retained data,
not live retained publishes. Consequently live status RX retain=False is not an
error. TX includes a requested retain value and can be checked conclusively.
"""
import json
import re
import ipaddress
from datetime import datetime
from erack_protocol import topics, strict_json_loads, valid_display_string


def audit_message(direction, topic, raw, qos, retain, cell_topics):
    """Return (PASS|FAIL|INFO, details) for the transmitted wire payload."""
    if direction not in ('TX', 'RX'):
        return 'INFO','Local event, not a wire packet'
    if not isinstance(raw,(bytes,str)):
        return 'FAIL','Payload must be bytes or str'
    try:
        data=raw.decode('utf-8') if isinstance(raw,bytes) else raw
    except UnicodeDecodeError:
        return 'FAIL','Payload is not UTF-8'
    if qos!=1:
        return 'FAIL',f'Expected QoS 1, got {qos}'
    if not isinstance(cell_topics,dict):
        return 'FAIL','No selected eRackId/locationCode'
    kind=next((k for k,v in cell_topics.items() if v==topic),None)
    if kind is None:
        return 'FAIL','Topic does not match selected cell'
    expected_direction={'status':'RX','sensor':'RX','display':'TX','sync':'TX','ota':'TX','ota-state':'RX'}[kind]
    if expected_direction!=direction and not (kind in ('ota','display') and direction=='RX'):
        return 'FAIL',f'{kind} must be {expected_direction} from Windows WCS'
    if retain and kind!='status':
        return 'FAIL',f'{kind} must NOT be retained'
    if direction=='TX' and kind=='status' and not retain:
        return 'FAIL','status TX must request retain=True'
    if not data.strip() and kind=='sync':
        return 'PASS','Empty sync payload accepted (topic triggers snapshot)'
    try:
        obj=strict_json_loads(data)
    except ValueError:
        return 'FAIL','Payload is not valid JSON UTF-8'
    if not isinstance(obj,dict):
        return 'FAIL','JSON top level must be an object'
    def exact(keys):
        return set(obj)==set(keys)
    if kind=='sync':
        return ('PASS','sync {} request') if exact(()) else ('FAIL','sync payload should be {} or empty')
    if kind=='status':
        if obj.get('status') == 'offline' and exact(('status',)):
            return 'PASS', 'Board offline (LWT/status)'
        if obj.get('status') == 'online' and set(obj) in ({'status'}, {'status','fwVersion'}):
            version = obj.get('fwVersion')
            if version is None or (isinstance(version,str) and 0 < len(version) <= 32):
                return 'PASS', 'Board online' + (f' fwVersion={version}' if version else ' fwVersion unknown')
        return 'FAIL', 'status expects offline or online with optional fwVersion' 
    if kind=='sensor':
        sid=obj.get('sensorId')
        if type(sid) is not int or sid not in (1,2) or obj.get('state') not in ('ON','OFF'):
            return 'FAIL','sensorId must be integer 1/2 and state must be ON/OFF'
        if set(obj)-{'sensorId','state','seq','ts'}:
            return 'FAIL','Unknown sensor payload field(s)'
        if 'seq' in obj and (type(obj['seq']) is not int or obj['seq']<0):
            return 'FAIL','seq must be a non-negative integer when present'
        if 'ts' in obj:
            try:
                s=obj['ts'];dt=datetime.fromisoformat(s)
                if not isinstance(s,str) or dt.tzinfo is None:
                    raise ValueError()
            except (ValueError,TypeError):
                return 'FAIL','ts must be timezone-aware ISO 8601'
        return 'PASS',f'S{sid} {obj["state"]} sensor packet'
    if kind=='ota':
        from ota_contract_v11 import (validate_https_ota_request, validate_identity_move,
                                       validate_broker_change, validate_wifi_change)
        try:
            if set(obj)=={'version','url','sha256'}:
                from urllib.parse import urlsplit
                url=obj['url']
                if not all(isinstance(obj[k],str) for k in ('version','url','sha256')):raise ValueError('invalid local OTA field type')
                parts=urlsplit(url);host=ipaddress.IPv4Address(parts.hostname)
                if (parts.scheme=='http' and any(host in ipaddress.IPv4Network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')) and
                    parts.port and 1024<=parts.port<=65535 and not parts.username and not parts.password and not parts.query and not parts.fragment and
                    re.fullmatch(r'/api/file/[0-9a-f]{40}',parts.path) and re.fullmatch(r'[0-9a-f]{64}',obj['sha256']) and re.fullmatch(r'[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}',obj['version'])):
                    return 'PASS','Opt-in private LAN PC OTA extension (SHA256)'
                raise ValueError('invalid local PC OTA request')
            conf=obj.get('configOnly') is True
            moving='eRackId' in obj or 'locationCode' in obj
            switching='brokerHost' in obj or 'brokerPort' in obj
            wifi='wifiSsid' in obj or 'wifiPassword' in obj
            fields={'version'}
            if conf:
                fields.add('configOnly')
                if not moving and not switching and not wifi:raise ValueError('empty configOnly request')
            else: fields.add('url')
            if moving:
                fields|={'eRackId','locationCode'}
                validate_identity_move(obj['eRackId'],obj['locationCode'])
            if switching:
                fields|={'brokerHost','brokerPort'}
                if type(obj.get('brokerPort')) is not int:raise ValueError('brokerPort must be JSON integer')
                validate_broker_change(obj['brokerHost'],obj['brokerPort'])
            if wifi:
                fields|={'wifiSsid','wifiPassword'}
                validate_wifi_change(obj['wifiSsid'],obj['wifiPassword'])
            if set(obj)!=fields:raise ValueError('Unexpected OTA/config fields')
            if not conf:validate_https_ota_request(obj['version'],obj['url'])
            elif not isinstance(obj.get('version'),str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',obj['version']):
                raise ValueError('invalid configOnly version')
            if switching:return 'PASS','Local Broker migration extension; verify online on NEW broker'
            if wifi:return 'PASS','Local Wi-Fi settings migration; verify NEW live MQTT online'
            if conf:return 'PASS','Local identity settings change; monitor NEW status after reboot'
            return 'PASS','2026-11-24 WCS HTTPS OTA request' + (' + LOCAL identity move' if moving else '')
        except (ValueError, KeyError, TypeError) as exc:
            return 'FAIL', f'Invalid OTA/config extension: {exc}'
    if kind=='ota-state':
        states={'DOWNLOADING','REBOOTING','FAILED','SKIPPED'}
        if (not {'version','state'}.issubset(obj) or set(obj)-{'version','state','reason'} or
            not isinstance(obj['version'],str) or not obj['version'] or
            obj['state'] not in states or
            'reason' in obj and not isinstance(obj['reason'],str)):
            return 'FAIL','ota-state version/state/reason invalid'
        return 'PASS',f'OTA {obj["state"]} version={obj["version"]} reason={obj.get("reason", "")}'
    if kind=='display':
        # `blink` was added by the WCS/ESP32 contract. Older four-field
        # commands are accepted for backward compatibility (blink defaults
        # to false on the device), but our controller always sends it.
        required={'refSeq','state','rfid','errorCode'}
        present=set(obj)
        if not required.issubset(present) or present-required-{'blink'}:
            return 'FAIL','display requires refSeq,state,rfid,errorCode; blink is optional'
        if (type(obj['refSeq']) is not int or obj['refSeq']<0 or
                not all(valid_display_string(obj[k]) for k in ('state','rfid','errorCode'))):
            return 'FAIL','display field type mismatch'
        if 'blink' in obj and type(obj['blink']) is not bool:
            return 'FAIL','blink must be boolean'
        state=obj['state']
        if state!='INBOUND' and obj['rfid']:
            return 'FAIL','rfid must be empty unless state=INBOUND'
        if state!='ERROR' and obj['errorCode']:
            return 'FAIL','errorCode must be empty unless state=ERROR'
        if state=='INBOUND' and not obj['rfid']:
            return 'FAIL','INBOUND requires rfid'
        return 'PASS','display command including optional blink (unknown states display black)'
    return 'FAIL','Unsupported topic'
