"""Optional WCS /info diagnostic: Client ID actually reported by ESP32.

MQTT 3.1.1 does not expose another client's CONNECT identity through a topic
subscription. This module never pretends to have independently queried the
Broker's session table: only an ESP32 /info report counts as observed.
"""
import ipaddress
import json
import re

_INFO = re.compile(r'^erack/board/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/info$')
_CLIENT_ID = re.compile(r'^[A-Za-z0-9_-]{1,129}$')
_MAC = re.compile(r'^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$')


def expected_client_id(erack_id, location_code):
    return f'{erack_id}-{location_code}'


def parse_client_info(topic, raw, qos=1):
    m = _INFO.fullmatch(str(topic))
    if not m or qos != 1:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    # Older firmware published MAC-only /info; do not misclassify those
    # reports as protocol errors or invent a Client ID for them.
    client_id = data.get('clientId', '')
    if not isinstance(client_id, str) or (client_id and not _CLIENT_ID.fullmatch(client_id)):
        return None
    mac = data.get('mac', '')
    if mac:
        if not isinstance(mac, str) or not _MAC.fullmatch(mac.upper()):
            return None
        mac = mac.upper()
    if not client_id and not mac:
        return None
    result = dict(erack=m.group(1), location=m.group(2), client_id=client_id, mac=mac)
    if isinstance(data.get("ip"), str):
        try:
            addr=ipaddress.IPv4Address(data["ip"])
            if not (addr.is_unspecified or addr.is_loopback or addr.is_multicast or int(addr)==0xffffffff):result["ip"]=str(addr)
        except ValueError:pass
    if isinstance(data.get('requestId'),str) and re.fullmatch(r'[0-9a-f]{32}',data['requestId']) and isinstance(data.get('fwVersion'),str) and data.get('capability')=='erack-info-v1':
        result.update(request_id=data['requestId'],fw_version=data['fwVersion'],capability=data['capability'])
        if data.get('locationMove') is True:result['location_move']=True
    return result


def identity_label(erack_id, location, observed, retained=False, online=False):
    expected = expected_client_id(erack_id, location)
    if not observed:
        return f'MQTT Client ID: 미확인 (예상: {expected})'
    tag = '보드 보고값 / 저장된 정보' if retained else '보드 보고값'
    if not online:
        tag += ' · 현재 연결 미확인'
    result = f'MQTT Client ID: {observed} ({tag})'
    if observed != expected:
        result += f'\n주의: 설정 예상값은 {expected}'
    return result
