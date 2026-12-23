"""UI-independent filter/sort rules for the E-Rack OTA physical-board list.

These functions operate on already de-duplicated records; filtering never
changes physical identity, MQTT subscriptions or the OTA transport itself.
"""
from __future__ import annotations
import re

SORTABLE_COLUMNS = ('mac', 'rack', 'loc', 'version', 'ip', 'state')


def _version_key(value):
    parts = re.split(r'(\d+)', str(value or '').casefold())
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts)


def filter_sort_records(records, *, query='', rack='전체', connection='전체',
                        version='전체', sort_column='rack', reverse=False,
                        labels=None):
    """Deterministic visible records, independent of Treeview and selection.

    labels maps MQTT identity to the *displayed* state (including OTA progress).
    """
    text = str(query or '').strip().casefold()
    labels = labels or {}
    rack = str(rack or '전체')
    connection = str(connection or '전체')
    version = str(version or '전체')
    visible=[]
    for rec in records:
        if rack != '전체' and rec['erack'] != rack:
            continue
        ver=rec.get('version') or '미확인'
        if version != '전체' and ver != version:
            continue
        state = str(labels.get(rec['key'], ''))
        online=rec.get('online')
        if connection == 'ONLINE' and online is not True:
            continue
        if connection == 'OFFLINE' and online is not False:
            continue
        if connection == '미확인' and online is not None:
            continue
        if connection == '연결 불안정' and '연결 불안정' not in state:
            continue
        if text and not any(text in str(v).casefold() for v in
            (rec.get('mac') or '미확인', rec['key'], rec['erack'],
             rec['location'], rec.get('ip',''), ver, state)):
            continue
        visible.append(rec)
    sort_column = sort_column if sort_column in SORTABLE_COLUMNS else 'rack'
    def sort_value(rec):
        key=rec['key']
        if sort_column == 'rack': value=rec['erack']
        elif sort_column == 'loc': value=rec['location']
        elif sort_column == 'mac': value=rec.get('mac') or '미확인'
        elif sort_column == 'ip': value=rec.get('ip','')
        elif sort_column == 'version': value=rec.get('version') or '미확인'
        else:value=labels.get(key,'')
        if sort_column in ('version','loc','ip'):
            return _version_key(value)
        return str(value).casefold()
    # Natural-order tie-breakers don't depend on discovery order.
    visible.sort(key=lambda rec:rec['key'])
    visible.sort(key=sort_value,reverse=bool(reverse))
    return visible
