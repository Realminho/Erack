"""Pure address planning for cross-ERX and multi-cell moves. No MQTT side effects."""
from ota_contract_v11 import validate_identity_move
from location_move import Move


def build_moves(mapping, occupied, pins, spare=None):
    mapping = dict(mapping)
    if not mapping or any(a == b for a,b in mapping.items()):
        raise ValueError('변경할 서로 다른 위치를 선택하세요.')
    if len(set(mapping.values())) != len(mapping):
        raise ValueError('목적 주소 중복')
    for k in set(mapping)|set(mapping.values()):
        validate_identity_move(*k)
    if not set(mapping) <= set(occupied) or set(mapping) != set(pins):
        raise ValueError('출발 보드 등록/식별 정보 변경')
    if any(b in occupied and b not in mapping for b in mapping.values()):
        raise ValueError('대상에 이동 계획 없는 등록 보드가 있습니다 (OFFLINE 포함).')
    if len({v[0] for v in pins.values()}) != len(pins):
        raise ValueError('동일 MAC 중복')
    if spare is not None:
        validate_identity_move(*spare)
        if spare in occupied or spare in mapping or spare in mapping.values():
            raise ValueError('임시 주소 중복')
    pending = {a:(b,*pins[a]) for a,b in mapping.items()}
    used = set(occupied)
    steps=[]
    while pending:
        ready = next((a for a,(b,_,_) in pending.items() if b not in used),None)
        if ready is None:
            if spare is None or spare in used:
                raise ValueError('순환 교환에는 예약된 임시 주소 필요')
            a=next(iter(pending)); b,mac,fw=pending.pop(a)
            steps.append(Move(a,spare,mac,fw));used.remove(a);used.add(spare)
            pending[spare]=(b,mac,fw)
        else:
            b,mac,fw=pending.pop(ready)
            steps.append(Move(ready,b,mac,fw));used.remove(ready);used.add(b)
    return steps


def swap_slots(layout,a,b):
    if a==b:return
    if layout.get(a) is None:raise ValueError('출발 셀에 보드가 없습니다.')
    layout[a],layout[b]=layout.get(b),layout[a]


def changed_mapping(layout):
    return {origin:dest for dest,origin in layout.items() if origin is not None and origin!=dest}


def visible_groups(cells, hidden):
    from rack_layout import discover_groups
    return [g for g in discover_groups(cells.values(), None) if g not in hidden]
