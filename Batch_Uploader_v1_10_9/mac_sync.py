"""Read-only nonce probes and atomic, permutation-aware registry reconciliation."""
import json
import uuid
from pathlib import Path
from collections import defaultdict
from ota_board_discovery import verified_mac, parse_board_info


def hint_directory():
    docs=Path.home()/'Documents'
    return (docs if docs.exists() else Path.home())/'ERackUploader_Results'/'controller_location_sync'


class MacProbe:
    def __init__(self, keys):
        self.keys=tuple(dict.fromkeys(keys)); self.tokens={}; self.replies=defaultdict(lambda: defaultdict(set)); self.versions={}
        self.failed=set(); self.observed=defaultdict(set); self.legacy_info=defaultdict(set); self.legacy_online=set(); self.legacy_offline=set()

    def commands(self, round_no):
        for key in self.keys:
            token=uuid.uuid4().hex; self.tokens[token]=(key,round_no)
            yield key, {'erackInfoRequest':token}

    def receive(self, topic, raw, retained):
        if retained:return False
        info=parse_board_info(topic,raw,False)
        if not info:return False
        key=info['key']; mac=info['mac']
        if key not in self.keys:return False
        data=json.loads(raw)
        token=data.get('requestId')
        match=self.tokens.get(token) if isinstance(token,str) else None
        # Unsolicited live factory info is conflicting evidence, never proof.
        if match is None:
            if not data.get('requestId'):
                self.observed[key].add(mac); self.legacy_info[key].add(mac)
            return False
        if match[0]!=key or data.get('capability')!='erack-info-v1':return False
        if data.get('clientId')!=key.replace('/','-',1):return False
        self.replies[key][match[1]].add(mac);self.observed[key].add(mac)
        version=data.get('fwVersion')
        if isinstance(version,str) and version:self.versions[key]=version
        return True

    def receive_status(self, rec):
        key=rec['key']
        if rec.get('retained') or key not in self.keys:return
        if rec['online']:
            self.legacy_online.add(key); self.legacy_offline.discard(key)
            if rec.get('version'):self.versions[key]=rec['version']
            if rec.get('mac'):
                self.legacy_info[key].add(rec['mac']); self.observed[key].add(rec['mac'])
        else:self.legacy_offline.add(key)

    def legacy_verified(self, known_macs, conflicts=()):
        good={}
        for key in self.keys:
            macs=self.legacy_info[key]
            if key in conflicts or key in self.legacy_offline or key not in self.legacy_online or len(macs)!=1 or len(self.observed[key])!=1:continue
            mac=next(iter(macs))
            if mac in known_macs and sum(mac in v for v in self.observed.values())==1:good[key]=mac
        return good

    def verified(self, conflicts=()):
        good={}; bad={}
        for key in self.keys:
            rounds=self.replies[key]; macs=self.observed[key]
            if key in conflicts or len(macs)>1:bad[key]='실제 MAC 충돌 또는 세션 내 중복 관측'
            elif key in self.failed or len(rounds.get(1,set()))!=1 or rounds.get(1)!=rounds.get(2):bad[key]='실시간 MAC 응답 미확인 (구형 FW/오프라인/통신 확인)'
            else:good[key]=next(iter(rounds[1]))
        reverse=defaultdict(list)
        for k,macs in self.observed.items():
            for m in macs:reverse[m].append(k)
        for keys in reverse.values():
            if len(keys)>1:
                for k in keys:good.pop(k,None);bad[k]='동일 MAC이 여러 MQTT ID에 응답'
        return good,bad


def reconcile_plan(records, verified):
    """Do not evict unverified owners. Resolve chains/cycles as a unit."""
    accepted=dict(verified); rejected={}
    if len(set(accepted.values()))!=len(accepted) or any(not verified_mac(m) or not isinstance(k,str) or k.count('/')!=1 for k,m in accepted.items()):
        raise ValueError('실시간 확인 결과 ID/MAC 중복 또는 형식 오류')
    owners=defaultdict(set)
    for rec in records:
        if rec.get('active') and verified_mac(rec.get('mac')):
            owners[f"{rec.get('erack')}/{rec.get('location')}"].add(verified_mac(rec['mac']))
    while True:
        moving=set(accepted.values())
        blocked=[k for k,m in accepted.items() if owners[k]-{m}-moving]
        if not blocked:break
        for k in blocked:accepted.pop(k);rejected[k]='기존 등록 MAC의 새 위치도 실시간 확인 필요'
    return accepted,rejected


def read_hints(directory, endpoint, seen):
    keys=set(); paths=[]; latest={}
    for path in sorted(Path(directory).glob('*.json')):
        try:
            obj=json.loads(path.read_text(encoding='utf-8'))
            if tuple(obj['endpoint'])!=tuple(endpoint):continue
            if path.name not in seen:
                keys.update(k for k in obj['keys'] if isinstance(k,str) and k.count('/')==1)
                paths.append(path.name)
            stamp=float(obj.get('completed_at',0))
            for k,m in obj.get('final',{}).items():
                if verified_mac(m) and stamp>latest.get(k,('',0))[1]:latest[k]=(m,stamp)
        except (OSError,ValueError,KeyError,TypeError):continue
    return keys,paths,latest
