# -*- coding: utf-8 -*-
"""Fixed physical E-Rack position map: TOP F3, MIDDLE F2, BOTTOM F1.

The mapping is based on locationCode, never MQTT arrival/registration order.
Empty/unregistered positions are kept visible; this module never fabricates a board.
"""
import re

SLOT_ROWS = (3, 2, 1)
SLOT_COLUMNS = (1, 2, 3, 4)
PLACEHOLDER_GROUP = 'ERX001 / R001'  # illustrative default, not a WCS assignment
_GROUP_PATTERN = re.compile(r'^([A-Za-z0-9_-]+) / ([A-Za-z0-9_-]+)$')
_LOCATION_PATTERN = re.compile(r'^([A-Za-z0-9_-]+)-F([1-3])-C([1-4])$')

def rack_group(number):
    """Example IDs; real IDs must match WCS's assignment."""
    try: n = int(str(number).strip())
    except (ValueError, TypeError): raise ValueError('랙 번호는 0~999 사이의 정수입니다.') from None
    if not 0 <= n <= 999: raise ValueError('랙 번호는 0~999 사이여야 합니다.')
    return f'ERX{n:03d} / R{n:03d}'

def group_parts(group):
    m = _GROUP_PATTERN.fullmatch(str(group or ''))
    return (m.group(1),m.group(2)) if m else None

def board_group(board):
    m = _LOCATION_PATTERN.fullmatch(board.location)
    return f'{board.erack_id} / {m.group(1)}' if m else None

def physical_slots(group, board_map):
    """Return 12 (locationCode, board-or-None) tuples in physical row order."""
    parts=group_parts(group)
    if not parts: return []
    erack_id, rack_prefix=parts
    return [(f'{rack_prefix}-F{floor}-C{column}',
             board_map.get((erack_id,f'{rack_prefix}-F{floor}-C{column}')))
            for floor in SLOT_ROWS for column in SLOT_COLUMNS]

def discover_groups(boards, keep=PLACEHOLDER_GROUP):
    values = {board_group(b) for b in boards}
    values.discard(None)
    if group_parts(keep): values.add(keep)
    from functools import cmp_to_key
    def key(s):
        return tuple((0,int(v)) if v.isdigit() else (1,v.casefold()) for v in re.split(r'(\d+)',s))
    return sorted(values, key=key)

def physical_items(selection, board_map, default=PLACEHOLDER_GROUP):
    """`전체` is paginated as complete racks; a specific group always has 12 tiles."""
    if selection == '전체':
        groups = discover_groups(board_map.values(), default)
        return [item for group in groups for item in physical_slots(group,board_map)]
    return physical_slots(selection, board_map)


def location_prefixes(source, board_map):
    """All discovered R prefixes within the source ERX (not other ERXs)."""
    prefixes = {m.group(1) for erx, loc in board_map
                if erx == source[0] and (m := _LOCATION_PATTERN.fullmatch(loc))}
    m = _LOCATION_PATTERN.fullmatch(source[1])
    if m: prefixes.add(m.group(1))
    return sorted(prefixes, key=lambda s: tuple((0,int(v)) if v.isdigit() else (1,v.casefold()) for v in re.split(r'(\d+)',s)))


def location_choices(source, board_map):
    """Full addresses, including unregistered cells in each discovered R."""
    return [f'{rack}-F{f}-C{c}' for rack in location_prefixes(source,board_map)
            for f in range(1,4) for c in SLOT_COLUMNS]
