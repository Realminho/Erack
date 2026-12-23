"""Controller maintenance: explicit, sequential, verified identity moves.
No new MQTT fields; firmware configOnly extension, never a WCS display command.
The inventory is not an authoritative registry: operator must reserve destinations.
"""
from dataclasses import dataclass
import time
import uuid
from ota_contract_v11 import validate_identity_move, config_only_request
from client_identity import expected_client_id


def identity_target(data):
    """Explicit firmware identity pair; normal OTA has no target identity."""
    rack, loc = data.get("eRackId"), data.get("locationCode")
    return (rack, loc) if isinstance(rack, str) and isinstance(loc, str) else None


@dataclass(frozen=True)
class Move:
    source: tuple
    target: tuple
    mac: str
    firmware: str

class LocationMoves:
    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.live = set()
        self.macs = {}
        self.versions = {}
        self.conflicted = set()
        # Session-scoped evidence, never inferred from a freely assigned FW label.
        self.move_verified = set()
        # Session-local reports include broker-retained metadata for READ/BLINK only.
        self.reported = {}
        self.reported_status = {}
        self.steps = []
        self.index = 0
        self.vacated = set()
        self.phase = 'IDLE'
        self.detail = ''
        self.token = ''
        self.deadline = 0
        self.rebooting = self.offline = self.online = False
        self.new_mac = ''
        self.auto_execute = False
        self.auto_recover = False
        self.recovery_pending = False
        self.recovering = False
        self.original_steps = []
        self.recovery_reason = ''

    @property
    def active(self):
        return self.phase in ('READY','WAIT') or self.recovery_pending

    @property
    def current(self):
        return self.steps[self.index] if self.index < len(self.steps) else None

    def reset_link(self):
        was_active=self.active
        self.recovery_pending=False
        self.live.clear(); self.macs.clear();self.versions.clear();self.conflicted.clear();self.move_verified.clear()
        self.reported.clear(); self.reported_status.clear()
        if was_active:
            self.fail('Broker 연결 변경/종료: 추가 이동 중지. 현 위치를 확인하세요.')

    def fail(self, reason):
        self.recovery_pending=False
        self.phase = 'STOPPED'; self.detail = reason

    def cancel(self):
        if self.active or self.recovery_pending:
            self.fail('사용자 중지: 이미 전송된 명령은 취소되지 않습니다. 현 위치 확인 필요.')

    def duplicate_mac(self, key, mac):
        # Physical MAC remains unique across all racks, unlike Location Code.
        return any(k != key and self.reported_status.get(k) == 'online' and v.get('mac') == mac
                   for k, v in self.reported.items()) or any(
                       k != key and k in self.live and v == mac for k, v in self.macs.items())

    def _conflict_affects_plan(self, key, mac):
        return self.active and (key in self.reserved or mac in {step.mac for step in self.steps})

    def identify_mac(self, key, cells):
        """Lookup/identify by broker report, never promote retained into live evidence."""
        cell=cells.get(key); report=self.reported.get(key)
        if cell is None or cell.online is not True or self.reported_status.get(key)!='online' or not report or key in self.conflicted:
            raise ValueError(f'{key[1]}: 현재 Broker의 ONLINE 및 /info MAC 보고가 필요합니다. 저장된 /info도 위치 확인에 사용할 수 있습니다.')
        mac=report.get('mac'); cid=report.get('client_id')
        if not mac or cid!=expected_client_id(*key):
            raise ValueError('MAC / Client ID 보고가 없거나 주소와 일치하지 않습니다.')
        if self.duplicate_mac(key, mac):
            raise ValueError('동일 MAC의 복수 ONLINE 보고: 위치 확인 중단')
        if cell.ota_state in ('REQUEST OBSERVED','DOWNLOADING','REBOOTING') and not cell.ota_result:
            raise ValueError('보드에 진행 중인 OTA/설정 변경이 있습니다.')
        return mac

    def bootstrap_mac(self,key,cells):
        """Explicit legacy OTA only: saved MAC is NOT proof of live identity."""
        cell=cells.get(key);report=self.reported.get(key,{})
        if not cell or cell.online is not True or self.reported_status.get(key)!='online' or key in self.conflicted:
            raise ValueError('현재 Broker의 ONLINE 보고 필요')
        mac=report.get('mac');cid=report.get('client_id')
        if not mac or mac=='00:00:00:00:00:00' or (cid and cid!=expected_client_id(*key)):
            raise ValueError('저장 MAC / 주소 확인 필요')
        if self.duplicate_mac(key, mac):
            raise ValueError('다른 ONLINE 주소에서 동일 MAC 보고')
        if cell.ota_state in ('REQUEST OBSERVED','DOWNLOADING','REBOOTING') and not cell.ota_result:raise ValueError('이미 진행 중인 OTA')
        return mac

    def confirm_info(self,key,data,cells):
        """Caller must match a fresh, session-local nonce before invoking."""
        cell=cells.get(key)
        if not cell or cell.online is not True or self.reported_status.get(key)!='online' or key in self.conflicted:
            raise ValueError('ONLINE/주소 충돌 확인 필요')
        if data.get('capability')!='erack-info-v1' or cell.fw_version!=data.get('fw_version') or data.get('client_id')!=expected_client_id(*key):
            raise ValueError('실시간 FW / Client ID 불일치')
        mac=self.bootstrap_mac(key,cells)
        if mac!=data.get('mac'):raise ValueError('MAC 불일치')
        self.live.add(key);self.macs[key]=mac;self.versions[key]=cell.fw_version
        if data.get("location_move") is True:self.move_verified.add(key)
        return mac

    def source_mac(self, key, cells, require_supported=True):
        cell = cells.get(key)
        mac = self.macs.get(key)
        if cell is None or cell.online is not True or key not in self.live or not mac or key in self.conflicted:
            raise ValueError(f'{key[1]}: 실제 위치 변경/OTA에는 실시간 ONLINE 및 MAC 확인 필요 (위치 변경 창에서 실시간 기능 확인 또는 원격 재부팅)')
        if cell.fw_version != self.versions.get(key):
            raise ValueError("현재 FW 보고와 실시간 응답이 다릅니다. 기능 확인을 다시 실행하세요. (버전 목록 제한 아님)")
        if require_supported and key not in self.move_verified:
            raise ValueError("위치 변경 기능 미확인: 창에서 실시간 기능 확인 또는 동일 주소 원격 재부팅을 실행하세요. (표시 버전 제한 없음)")
        if self.duplicate_mac(key, mac):
            raise ValueError('동일 MAC의 복수 ONLINE 주소가 발견되었습니다.')
        if cell.ota_state in ('REQUEST OBSERVED','DOWNLOADING','REBOOTING') and not cell.ota_result:
            raise ValueError('보드에 진행 중인 OTA/설정 변경이 있습니다.')
        return mac

    def check_free(self, target, cells):
        known=target in cells or target in self.reported or target in self.reported_status
        if target in self.live or target in self.conflicted or self.reported_status.get(target)=='online':
            raise ValueError(f'{target[0]}/{target[1]} 등록 존재: ONLINE/충돌')
        if known and (target not in self.vacated or (target in cells and cells[target].online is not False) or self.reported_status.get(target)!='offline'):
            raise ValueError(f'{target[0]}/{target[1]} 등록 존재: 빈 위치로 확인할 수 없습니다.')

    def reusable_spares(self, cells, released):
        """Journal-proven vacancy plus current broker evidence; never delete retained records."""
        result=set()
        for k,mac in released.items():
            if k in self.live or k in self.conflicted or self.reported_status.get(k)=='online':continue
            if k in cells and cells[k].online is not False:continue
            if (k in cells or k in self.reported or k in self.reported_status) and self.reported_status.get(k)!='offline':continue
            if k in self.reported and self.reported[k].get('mac')!=mac:continue
            result.add(k)
        return result

    def suggest_spare(self, source, target, cells, historical=(), released=None, excluded=()):
        """Candidate only; WCS reservation approval still required."""
        reusable=self.reusable_spares(cells,released or {})
        used=(set(cells)|set(self.reported)|set(self.reported_status)|set(self.live)|set(self.conflicted)|set(historical))-reusable
        used|={source,target}|set(excluded)
        for rack in range(999,989,-1):
            for floor in range(1,4):
                for col in range(1,5):
                    key=(source[0],f'R{rack:03d}-F{floor}-C{col}')
                    if key not in used:return key
        raise ValueError('자동 임시 주소 후보 없음: WCS에서 예약한 별도 미등록 주소를 직접 지정하세요.')

    def plan(self, source, target, cells, spare=None, *, auto_execute=False, auto_recover=False, released=None):
        if self.active:
            raise ValueError('진행 중인 위치 변경이 있습니다.')
        validate_identity_move(*source); validate_identity_move(*target)
        if spare is not None and spare[0] != source[0]:
            raise ValueError('출발/임시 위치는 같은 ERX여야 합니다.')
        if source == target:
            raise ValueError('다른 Location Code를 선택하세요.')
        self.vacated.clear()
        if spare in self.reusable_spares(cells,released or {}):self.vacated.add(spare)
        a = self.source_mac(source,cells)
        if target in cells:
            b = self.source_mac(target,cells)
            if a == b: raise ValueError('두 보드의 MAC이 같습니다.')
            if spare is None: raise ValueError('교환에는 미등록 임시 Location Code가 필요합니다.')
            validate_identity_move(*spare)
            if spare in (source,target): raise ValueError('임시 위치는 별도 주소여야 합니다.')
            self.check_free(spare,cells)
            # Move B away, A into B, B back to A. Do not move physical boards.
            steps = [Move(target,spare,b,self.versions[target]),Move(source,target,a,self.versions[source]),Move(spare,source,b,self.versions[target])]
        else:
            self.check_free(target,cells)
            steps = [Move(source,target,a,self.versions[source])]
        self.auto_execute=bool(auto_execute);self.auto_recover=bool(auto_recover)
        self.recovery_pending=False;self.recovering=False;self.recovery_reason=''
        self.original_steps=list(steps)
        self.steps=steps; self.index=0; self.phase='READY'; self.detail='단계 실행 대기'
        self.token=''; self.rebooting=self.offline=self.online=False; self.new_mac=''
        self.expected={v.source:v.mac for v in steps if v.source in self.live}
        self.reserved={k for v in steps for k in (v.source,v.target)}
        return steps

    def plan_many(self, mapping, cells, spare=None, *, released=None):
        """Explicit multi-rack transaction, with full initial identity proof."""
        from multi_location import build_moves
        if self.active: raise ValueError('진행 중인 위치 변경이 있습니다.')
        pins={k:(self.source_mac(k,cells),self.versions[k]) for k in mapping}
        occupied=set(cells)|set(self.reported)|set(self.reported_status)|set(self.live)|set(self.conflicted)
        self.vacated.clear()
        if spare in self.reusable_spares(cells,released or {}):
            occupied.discard(spare);self.vacated.add(spare)
        steps=build_moves(mapping,occupied,pins,spare)
        self.auto_execute=False;self.auto_recover=False
        self.recovery_pending=False;self.recovering=False;self.recovery_reason=''
        self.original_steps=list(steps);self.steps=steps;self.index=0;self.phase='READY';self.detail='다중 위치 변경 대기'
        self.token='';self.rebooting=self.offline=self.online=False;self.new_mac=''
        self.expected={k:v[0] for k,v in pins.items()}
        self.reserved={k for s in steps for k in (s.source,s.target)}
        return steps

    def prepare_recovery(self, cells):
        """Reverse ONLY completed moves after a definitive pre-commit rejection.
        Any unknown topology, failure during rollback, or link loss is manual-only.
        Caller persists the recovery plan before publishing any rollback command.
        """
        if self.phase!='STOPPED' or not self.recovery_pending or self.recovering:
            raise ValueError('자동 복구 가능한 확정 실패가 아닙니다.')
        self.recovery_pending=False
        completed=self.steps[:self.index]
        if not completed:raise ValueError('복구할 완료 단계 없음')
        versions={s.mac:s.firmware for s in self.original_steps}
        for key,mac in self.expected.items():
            if self.source_mac(key,cells)!=mac or self.versions.get(key)!=versions[mac]:
                raise ValueError('복구 전 MAC/FW 확인 실패')
        for key in self.reserved-set(self.expected):self.check_free(key,cells)
        self.steps=[Move(s.target,s.source,s.mac,s.firmware) for s in reversed(completed)]
        self.index=0;self.phase='READY';self.recovering=True;self.auto_execute=True
        self.token='';self.rebooting=self.offline=self.online=False;self.new_mac=''
        self.detail='확정 실패: 기존 위치 자동 복구 대기 / '+self.recovery_reason
        return self.steps

    def begin(self, cells):
        if self.phase!='READY': raise ValueError('현재 실행 가능한 단계가 없습니다.')
        step=self.current
        if self.source_mac(step.source,cells)!=step.mac or self.versions[step.source]!=step.firmware: raise ValueError('출발 보드 MAC 변경 감지')
        self.check_free(step.target,cells)
        self.token='loc-'+uuid.uuid4().hex[:24]
        self.rebooting=self.offline=self.online=False; self.new_mac=''
        self.deadline=self.clock()+120; self.phase='WAIT'
        self.detail='REBOOTING → 이전 OFFLINE → 새 ONLINE / MAC 확인 대기'
        return config_only_request(self.token,*step.target)

    def event(self, key, suffix, data, retained=False, duplicate=False):
        # If topology changes after a terminal rejection, don't start a rollback.
        if self.recovery_pending:
            relevant=key in self.reserved
            if ((relevant and suffix in ('status','ota','display')) or
                (suffix=='ota' and identity_target(data) in self.reserved) or
                (suffix=='info' and ((relevant and data.get('mac')!=self.expected.get(key)) or
                  (key not in self.expected and data.get('mac') in self.expected.values())))):
                self.fail('실패 후 주소/통신 변경 감지: 자동 복구 중단. 실제 위치 확인 필요.')
        # Retained reports enable read-only inventory and explicit BLINK, not mutation.
        if suffix=='status' and data.get('status') in ('online','offline'):
            self.reported_status[key]=data['status']
            if not retained and data['status']=='online' and not duplicate:
                self.reported.pop(key,None)
        elif suffix=='info' and data.get('mac'):
            prior=self.reported.get(key)
            if prior and self.reported_status.get(key)=='online' and prior.get('mac')!=data['mac']:
                self.conflicted.add(key)
                if self._conflict_affects_plan(key, data['mac']) or self._conflict_affects_plan(key, prior.get('mac')):self.fail('현재 주소의 MAC 보고 변경 감지. 중지.')
            self.reported[key]=dict(data)
            if self.reported_status.get(key)=='online' and self.duplicate_mac(key,data['mac']) and self._conflict_affects_plan(key,data['mac']):
                self.fail('동일 MAC의 복수 ONLINE 보고. 중지.')
        # Track only live messages for changes (retained cannot prove identity).
        if retained: return
        if suffix=='status':
            if data.get('status')=='online':
                if not duplicate:
                    # A second fresh ONLINE while still live may be a client-ID takeover.
                    if key in self.live:self.conflicted.add(key)
                    else:self.conflicted.discard(key)
                    self.move_verified.discard(key)
                    self.live.add(key); self.macs.pop(key,None)
                    self.versions[key]=data.get('fwVersion','')
            elif data.get('status')=='offline':
                self.move_verified.discard(key)
                self.live.discard(key); self.macs.pop(key,None); self.versions.pop(key,None)
        elif suffix=='info' and data.get('mac') and key in self.live:
            old=self.macs.get(key)
            if (data.get('client_id','') not in ('',expected_client_id(*key)) or (old and old!=data['mac']) or
                    any(k!=key and k in self.live and v==data['mac'] for k,v in self.macs.items())):
                self.conflicted.add(key);self.macs.pop(key,None)
                if self._conflict_affects_plan(key,data['mac']):self.fail('MAC / Client ID 충돌 감지. 중지.')
                return
            if data.get('client_id')==expected_client_id(*key):self.macs[key]=data['mac']
        if not self.active or self.recovery_pending:return
        s=self.current
        # Future/other reserved positions must not be touched by another writer.
        relevant=key in self.reserved
        if suffix=='ota' and identity_target(data) in self.reserved and (key!=s.source or data.get('version')!=self.token):
            self.fail('예약 주소를 사용하는 다른 설정 명령 감지. 중지.');return
        if relevant and suffix=='display':
            self.fail('예약 위치 DISPLAY 송신 감지: WCS/다른 제어기 중지 확인 필요.');return
        if relevant and suffix=='ota' and (self.phase!='WAIT' or key!=s.source or data.get('version')!=self.token):
            self.fail('예약 위치에 다른 OTA 명령 감지. 중지.');return
        if relevant and (self.phase=='READY' or key not in (s.source,s.target)):
            if suffix=='status' and not duplicate:
                self.fail('대기/다른 예약 위치의 연결 변경 감지. 중지.');return
            if suffix=='info' and key in self.expected and data.get('mac')!=self.expected[key]:
                self.fail('예약 위치 MAC 불일치. 중지.');return
        if self.phase!='WAIT': return
        if suffix=='ota' and key in (s.source,s.target) and data.get('version')!=self.token:
            self.fail('다른 OTA 명령 감지. 중지.'); return
        if key==s.source:
            if suffix=='status' and data.get('status')=='online' and key in self.conflicted:
                self.fail('출발 주소 중복 ONLINE. 중지.');return
            if suffix=='ota-state' and data.get('version')==self.token:
                if data.get('state')=='REBOOTING': self.rebooting=True
                elif data.get('state') in ('FAILED','SKIPPED'):
                    reason=str(data.get('reason') or data.get('state'))
                    # These firmware errors are emitted at command validation, before
                    # REBOOTING and before any NVS write. Do not infer from generic FAILED.
                    safe_rejection=(data.get('state')=='FAILED' and reason in {
                        'INVALID_IDENTITY_FIELDS','INVALID_IDENTITY','IDENTITY_UNSUPPORTED',
                        'INVALID_CONFIG_ONLY','CONFIG_REQUIRES_UPDATE_OR_CONFIG_ONLY'}
                        and not (self.rebooting or self.offline or self.online or duplicate))
                    self.fail('보드 설정 변경 실패: '+reason)
                    if safe_rejection and self.auto_recover and not self.recovering and self.index>0:
                        self.recovery_pending=True;self.recovery_reason=reason
                        self.detail+=' / 완료 단계 역순 복구 검증 대기'
                    return
            if suffix=='status' and data.get('status')=='offline':
                if not self.rebooting: self.fail('REBOOTING 이전 연결 종료'); return
                self.offline=True
            if suffix=='status' and data.get('status')=='online' and self.offline and not duplicate:
                self.fail('이전 주소가 다시 ONLINE. 중지.'); return
            if suffix=='info' and data.get('mac') and data['mac']!=s.mac:
                self.fail('이전 주소 MAC 불일치'); return
        if key==s.target:
            if suffix=='status' and data.get('status')=='online':
                if not self.rebooting or not self.offline or self.versions.get(key)!=s.firmware or key in self.conflicted:
                    self.fail('이전 주소 해제 / 새 펌웨어 / 대상 세션 확인 실패. 중지.'); return
                self.online=True
            elif suffix=='status' and data.get('status')=='offline' and self.online:
                self.fail('새 주소가 다시 OFFLINE'); return
            elif suffix=='info' and data.get('mac'):
                if not self.online or data['mac']!=s.mac or self.macs.get(key)!=s.mac or key in self.conflicted:
                    self.fail('새 주소 MAC 불일치 또는 ONLINE 미확인'); return
                self.new_mac=data['mac']
        if self.rebooting and self.offline and self.online and self.new_mac==s.mac:
            self.move_verified.discard(s.source); self.move_verified.add(s.target)
            self.vacated.add(s.source); self.vacated.discard(s.target)
            self.expected.pop(s.source,None);self.expected[s.target]=s.mac
            self.index+=1
            self.phase=('ROLLED_BACK' if self.recovering else 'DONE') if self.index==len(self.steps) else 'READY'
            self.detail='동일 MAC 확인 완료. '+('원래 위치 복구 완료' if self.phase=='ROLLED_BACK' else '전체 완료' if self.phase=='DONE' else '다음 단계 실행 대기')

    def poll(self):
        if self.phase=='WAIT' and self.clock()>=self.deadline:
            self.fail('120초 확인 시간 초과: 재전송하지 않습니다. 이전/새 주소와 MAC을 확인하세요.')


class MoveJournal:
    """Append-only local audit. A crashed/interrupted transaction never resumes itself."""
    def __init__(self, path):
        from pathlib import Path
        self.path = Path(path)

    def append(self, action, moves, endpoint):
        import json, os
        from datetime import datetime
        from dataclasses import asdict
        record = dict(time=datetime.now().astimezone().isoformat(timespec='milliseconds'),
                      action=action, endpoint=endpoint, phase=moves.phase,
                      step=moves.index, token=moves.token, detail=moves.detail,
                      steps=[asdict(s) for s in moves.steps],
                      original_steps=[asdict(s) for s in moves.original_steps],
                      recovering=moves.recovering, recovery_reason=moves.recovery_reason,
                      last_verified_locations=[dict(address=k,mac=v) for k,v in sorted(getattr(moves,'expected',{}).items())],
                      verified_vacated=sorted(moves.vacated),
                      evidence=dict(rebooting=moves.rebooting,offline=moves.offline,
                                    online=moves.online,mac=moves.new_mac))
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.path.open('a',encoding='utf-8') as f:
            f.write(json.dumps(record,ensure_ascii=False)+'\n')
            f.flush();os.fsync(f.fileno())

    def used_addresses(self):
        """Conservative: keep previously used/planned addresses out of auto selection.
        Older journal entries have only steps; newer ones also preserve original_steps.
        """
        import json
        used=set()
        try:
            with self.path.open(encoding='utf-8') as f:
                for line in f:
                    if not line.strip():continue
                    record=json.loads(line)
                    for step in record.get('steps',[])+record.get('original_steps',[]):
                        used.update((tuple(step['source']),tuple(step['target'])))
        except FileNotFoundError:return used
        except (ValueError,UnicodeError,KeyError,TypeError) as exc:
            raise OSError('위치 변경 이력 손상: 수동 확인 필요') from exc
        return used

    def released_spares(self, endpoint):
        """Only verified intermediate addresses from completed transactions on this broker.
        Any later plan mentioning one invalidates the old release until completed again.
        """
        import json,re
        released={}
        try:
            with self.path.open(encoding='utf-8') as f:
                for line in f:
                    if not line.strip():continue
                    record=json.loads(line)
                    original=record.get('original_steps') or record.get('steps',[])
                    actual=record.get('steps',[])
                    touched={tuple(v[k]) for v in original+actual for k in ('source','target')}
                    for key in touched:released.pop(key,None)
                    if record.get('endpoint')!=json.loads(json.dumps(endpoint)) or record.get('action') not in ('DONE','ROLLED_BACK') or record.get('phase')!=record.get('action'):continue
                    if not actual or record.get('step')!=len(actual):continue
                    first={};last={};departed={}
                    for v in original:
                        first.setdefault(v['mac'],tuple(v['source']));last[v['mac']]=tuple(v['target'])
                    for v in actual:departed[tuple(v['source'])]=v['mac']
                    final={tuple(v['address']) for v in record.get('last_verified_locations',[])}
                    if final!=set((first if record['action']=='ROLLED_BACK' else last).values()):continue
                    for key in map(tuple,record.get('verified_vacated',[])):
                        if key in departed and key not in first.values() and key not in last.values() and key not in final and re.fullmatch(r'R99[0-9]-F[1-3]-C[1-4]',key[1]):
                            released[key]=departed[key]
        except FileNotFoundError:return released
        except (ValueError,UnicodeError,KeyError,TypeError,IndexError) as exc:
            raise OSError('위치 변경 이력 손상: 수동 확인 필요') from exc
        return released

    def unfinished(self):
        import json
        try:
            with self.path.open(encoding='utf-8') as f:
                last=None
                for line in f:
                    if line.strip():last=json.loads(line)
        except FileNotFoundError:
            return False
        except (ValueError,UnicodeError) as exc:
            raise OSError('위치 변경 이력 손상: 수동 확인 필요') from exc
        return bool(last and last.get('action') not in ('DONE','ROLLED_BACK','OPERATOR_REVIEW'))
