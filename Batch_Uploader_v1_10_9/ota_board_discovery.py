"""MQTT-discovered OTA board inventory (including test IDs such as ERX000).

Registry records document historical USB provisioning, not the complete set
of devices currently connected to the MQTT broker.  Live/retained MQTT status
messages are used to discover the current topic identities without USB access.
"""
from __future__ import annotations
import json
import ipaddress
import re

_STATUS_TOPIC = re.compile(r"^erack/board/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/status$")
_INFO_TOPIC = re.compile(r"^erack/board/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/info$")
_MAC_ADDRESS = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")


def verified_mac(value):
    """Never infer or display a fabricated MAC from a rack or location."""
    if not isinstance(value, str):
        return ''
    mac=value.strip().upper()
    return mac if _MAC_ADDRESS.fullmatch(mac) and mac != '00:00:00:00:00:00' else ''


def reported_ip(value):
    try:
        if not isinstance(value,str): return ''
        addr=ipaddress.IPv4Address(value)
        return str(addr) if not (addr.is_unspecified or addr.is_loopback or addr.is_multicast or int(addr)==0xffffffff) else ''
    except ValueError: return ''


def parse_board_info(topic, raw, retained=False):
    """Read optional factory-MAC metadata without changing WCS /status JSON."""
    match = _INFO_TOPIC.fullmatch(str(topic))
    if not match:
        return None
    try:
        data=json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    mac=verified_mac(data.get('mac'))
    if not mac:
        return None
    rack,location=match.groups()
    return {'key': f'{rack}/{location}', 'erack':rack, 'location':location,
            'mac':mac, 'retained':bool(retained), **({'ip':reported_ip(data.get('ip'))} if reported_ip(data.get('ip')) else {})}


def parse_board_status(topic, raw, retained=False):
    """Return a topic-identified device or None for non-status/invalid messages."""
    match = _STATUS_TOPIC.fullmatch(str(topic))
    if not match:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('status') not in ('online', 'offline'):
        return None
    rack, location = match.groups()
    version = data.get('fwVersion')
    return {
        'key': f'{rack}/{location}', 'erack': rack, 'location': location,
        'online': data['status'] == 'online',
        'version': version if isinstance(version, str) and data['status'] == 'online' else '',
        'mac': verified_mac(data.get('mac')),  # compatibility with optional status extension
        'retained': bool(retained),
    }


def merge_board_inventory(saved_records, discovered, device_info=None, ignored_keys=None):
    """One row per *verified factory MAC*, not per historical topic name.

    A board can move from ERX001/... to ERX000/..., while the old retained
    MQTT topic and USB provisioning record survive.  Prefer a live ONLINE
    observation, then an ONLINE retained report, then the registered ID.  If
    the MAC is unknown, do not guess that two topic IDs refer to one board.
    """
    saved_records = list(saved_records)
    merged = {}
    device_info = device_info or {}
    ignored_keys = set(ignored_keys or ())
    for rec in saved_records:
        rack = str(rec.get('erack', '')).strip()
        location = str(rec.get('location', '')).strip()
        if not rack or not location or '/' in rack or '/' in location:
            continue
        key = f'{rack}/{location}'
        if key in ignored_keys:continue
        merged[key] = {'key': key, 'erack': rack, 'location': location,
                       'mac': verified_mac(rec.get('mac', '')), 'version': '', 'online': None,
                       'retained': False, 'source': 'USB registry'}
    for key, msg in discovered.items():
        if key in ignored_keys or key != msg.get('key'):
            continue
        rec = merged.setdefault(key, {'key': key, 'erack': msg['erack'],
                'location': msg['location'], 'mac': ''})
        rec.update({'version': msg['version'], 'online': msg['online'],
                    'retained': msg['retained'], 'source': 'MQTT status'})
        status_mac=verified_mac(msg.get('mac'))
        if status_mac:rec['mac']=status_mac
    # A retained /info may arrive without the /status packet (broker restarted,
    # subscriptions delayed, or an ID changed outside this PC). Do not silently
    # drop such an MQTT-observed board: show it with UNKNOWN connectivity.
    # /info alone NEVER proves the board is online and cannot trigger OTA success.
    for key, info in device_info.items():
        if key in ignored_keys or key != info.get('key'):
            continue
        mac=verified_mac(info.get('mac'))
        if not mac:
            continue
        record=merged.setdefault(key, {'key':key, 'erack':info['erack'],
            'location':info['location'], 'version':'', 'online':None,
            'retained':bool(info.get('retained')), 'source':'MQTT info'})
        registered=next((verified_mac(r.get('mac')) for r in saved_records
                         if f"{r.get('erack','')}/{r.get('location','')}"==key), '')
        if registered and registered!=mac:
            record['mac_mismatch']=True
            # A retained packet from a replaced board must not merge away
            # the current USB owner's row. Show the discrepancy; don't infer
            # which physical board published /status (it contains no MAC).
            if info.get('retained'):
                mac=registered
        record['mac']=mac
        if info.get('mac')==mac and reported_ip(info.get('ip')):
            record['ip']=reported_ip(info['ip'])
            record['ip_live']=not info.get('retained') and record.get('online') is True and not record.get('retained')
        if record.get('source')=='USB registry':
            record.update(source='MQTT info',retained=bool(info.get('retained')))
    # Resolve duplicate MACs deterministically. An old offline/USB entry must
    # not remain beside the same ESP32's new ONLINE MQTT identity.
    def priority(rec):
        online=rec.get('online')
        if online is True and not rec.get('retained', False):return 6
        if online is True:return 5
        if rec.get('source')=='MQTT info':return 4
        if online is None and rec.get('source')=='USB registry':return 3
        if online is None:return 2
        if online is False and not rec.get('retained',False):return 1
        return 0
    candidates={}
    for key in sorted(merged):
        rec=merged[key]
        mac=verified_mac(rec.get('mac'))
        if not mac:
            candidates['ID:'+key]=rec
            continue
        group='MAC:'+mac
        current=candidates.get(group)
        if current is None or priority(rec)>priority(current):
            candidates[group]=rec
        # Equal priority preserves registry first, then lexical order.
    return sorted(candidates.values(),key=lambda rec:rec['key'])


def ip_label(record):
    ip=record.get('ip','')
    return ip + (' (실시간)' if record.get('ip_live') else ' (미확인)') if ip else '미보고'


def inventory_row(record):
    online = record['online']
    if online is True:
        state = 'ONLINE (retained, 미확인)' if record['retained'] else 'ONLINE (live)'
    elif online is False:
        state = 'OFFLINE'
    elif record.get('source') == 'MQTT info':
        state = 'MQTT info 수신 · status 미수신 (ONLINE 미확인)'
    else:
        state = 'USB 등록 이력 · MQTT 상태 미확인'
    return ('☐', verified_mac(record.get('mac', '')) or '미확인', record['erack'], record['location'],
            record.get('version') or '미확인', state)


def location_conflicts(records, source_key, dest_key, source_mac=''):
    """Find other ONLINE physical boards using target Location Code.

    Across eRack IDs Location Code is WCS-global; old firmware also uses
    Location Code as MQTT Client ID. Verified MAC equality excludes the
    same physical board's historic alias. Unknown MAC fails safely.
    """
    if '/' not in dest_key:
        raise ValueError('Invalid destination MQTT identity')
    location=dest_key.split('/',1)[1]
    source_mac=verified_mac(source_mac)
    result=[]
    for rec in records:
        if rec.get('online') is not True or rec.get('location')!=location:
            continue
        if rec.get('key')==source_key:
            continue
        mac=verified_mac(rec.get('mac',''))
        if source_mac and mac and source_mac==mac:
            continue
        result.append(rec['key'])
    return sorted(set(result))


def board_visibility_diagnostics(saved_records, status_by_key, info_by_key, prefs,
                                 merged_records, visible_keys):
    """Explain missing boards without silently resurrecting manually hidden IDs.

    No Broker-client/session introspection is claimed here: it compares data
    actually received by this Windows process, current UI filters, and local
    persisted hide/move settings. The results are safe for UI/test diagnostics.
    """
    hidden=set(getattr(prefs,'hidden',()))
    moved=dict(getattr(prefs,'moved',{}))
    merged={r['key']:r for r in merged_records}
    visible=set(visible_keys)
    keys=set(status_by_key).union(info_by_key)
    registry={}
    for rec in saved_records:
        rack=str(rec.get('erack','')).strip();loc=str(rec.get('location','')).strip()
        if rack and loc:registry[f'{rack}/{loc}']=rec
    keys.update(registry)
    result=[]
    for key in sorted(keys):
        status=status_by_key.get(key,{})
        info=info_by_key.get(key,{})
        mac=verified_mac(info.get('mac') or status.get('mac') or registry.get(key,{}).get('mac'))
        online=status.get('online')
        observed=('LIVE' if not status.get('retained',True) else 'retained') if status else 'status 없음'
        connection=('ONLINE' if online is True else 'OFFLINE' if online is False else '미확인')+' / '+observed
        if key in hidden:
            reason='수동 제거됨 · [제거한 보드 복원]에서 복구'
        elif key in moved:
            reason='이전 ID로 보류 → '+moved[key].get('to','')+' · [발견 상태 진단]에서 확인'
        elif key not in merged:
            matched=[r['key'] for r in merged_records if mac and verified_mac(r.get('mac'))==mac]
            reason=('동일 MAC 통합 → '+matched[0]) if matched else '원본 메시지 수신 · 목록 병합 확인 필요'
        elif key not in visible:
            reason='필터/검색 조건 때문에 표시되지 않음'
        elif not status and info:
            reason='보임 · /info만 수신, /status 재구독 필요'
        else:
            reason='목록에 표시 중'
        result.append({'key':key,'mac':mac or '미확인',
                       'connection':connection,'reason':reason})
    return result
