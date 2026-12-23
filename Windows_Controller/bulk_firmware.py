"""Sequential standard WCS OTA, no config fields and no automatic retries."""
import re
import time
from dataclasses import dataclass
from ota_contract_v11 import validate_https_ota_request
from location_move import identity_target
# Historical HTTP extension builds; unknown labels still use standard HTTPS OTA.
KNOWN_HTTP_OTA_FW = frozenset([f"1.12.{n}" for n in range(2, 10)] + ["1.13.0", "1.13.1", "1.13.2", "1.13.3"])


def version_tuple(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}',value):
        raise ValueError('숫자 버전 x.y.z 필요')
    return tuple(map(int,value.split('.')))

@dataclass(frozen=True)
class Board:
    key: tuple
    mac: str
    firmware: str
    bootstrap: bool = False
    standard_only: bool = False

class BulkFirmware:
    def __init__(self,clock=None):
        self.clock=clock or time.monotonic
        self.phase='IDLE';self.detail='';self.items=[];self.index=0;self.command={}
        self.results={};self.failed_keys=set();self.local_image=None;self.deadline=0;self.rebooting=False;self.offline=False;self.online=False
        self.durations=[];self.step_started=None;self.job_started=None;self.job_finished=None;self.transfer_base=None
    @property
    def active(self):return self.phase in ('READY','CHECK','VERIFIED','WAIT')
    @property
    def current(self):return self.items[self.index] if self.index<len(self.items) else None
    def candidate(self,cell,moves,target,cells,allow_bootstrap=False,allow_any_version=False):
        if cell.fw_version==target:raise ValueError('동일 표시 버전: 다른 목표 버전을 지정하세요.')
        if not allow_any_version and version_tuple(cell.fw_version)>=version_tuple(target):raise ValueError('같은 버전 또는 다운그레이드 불가')
        try:
            mac=moves.source_mac(cell.key,cells,require_supported=False)
            return Board(cell.key,mac,cell.fw_version,False,cell.fw_version not in KNOWN_HTTP_OTA_FW)
        except ValueError:
            if not allow_bootstrap:raise
        # Legacy standard OTA is separate from configOnly / location moves.
        # FW label may be freely set by Batch Uploader; do not infer OTA capability from label.
        mac=moves.bootstrap_mac(cell.key,cells)
        return Board(cell.key,mac,cell.fw_version,True,True)
    def eligible(self,cell,moves,target,cells,allow_bootstrap=False,allow_any_version=False):
        try:return bool(self.candidate(cell,moves,target,cells,allow_bootstrap,allow_any_version))
        except ValueError:return False
    def plan(self,keys,version,url,cells,moves,local_image=None,allow_bootstrap=False,allow_any_version=False):
        if self.active or moves.active:raise ValueError('다른 유지보수 진행 중')
        if allow_any_version:validate_https_ota_request(version,"https://localhost/preview")
        else:version_tuple(version)
        if local_image is None:command=validate_https_ota_request(version,url)
        else:
            from controller_local_ota import LocalImage
            if not isinstance(local_image,LocalImage) or url!=local_image.url:raise ValueError("검증된 로컬 BIN 서버 필요")
            command=local_image.request(version)
        items=[]
        for key in dict.fromkeys(keys):
            c=cells.get(key)
            if c is None:raise ValueError(f'{key}: 보드 미등록')
            try:items.append(self.candidate(c,moves,version,cells,allow_bootstrap,allow_any_version))
            except ValueError as exc:raise ValueError(f'{key}: {exc}') from exc
        if any(b.standard_only for b in items) and not command['url'].startswith('https://'):
            raise ValueError('저장 MAC 또는 미검증 표시 버전 보드는 표준 HTTPS OTA만 허용')
        if not items:raise ValueError('업데이트할 보드 선택 필요')
        self.local_image=local_image;self.command=command;self.items=items;self.index=0;self.results={x.key:'대기' for x in items}
        self.failed_keys=set();self.phase='READY';self.detail='순차 업데이트 대기'
        self.durations=[];self.step_started=None;self.job_started=self.clock();self.job_finished=None;self.transfer_base=None
    def begin(self,cells,moves):
        if self.phase not in ('READY','VERIFIED'):raise ValueError('실행 가능한 단계 없음')
        b=self.current
        if moves.active or cells[b.key].fw_version!=b.firmware:raise ValueError('대상 FW 변경 또는 다른 유지보수')
        mac=moves.bootstrap_mac(b.key,cells) if b.bootstrap else moves.source_mac(b.key,cells,require_supported=False)
        if mac!=b.mac:raise ValueError('대상 MAC 변경')
        if self.phase=='READY':self.step_started=self.clock()
        if b.bootstrap and self.phase=='READY':
            self.phase='CHECK';self.sensors=set();self.deadline=self.clock()+12
            self.results[b.key]='SYNC 센서 응답 대기 (저장 MAC)';self.detail='구형/미확인 보드의 현재 주소 응답 확인 중'
            return None
        if self.local_image:
            self.local_image.probe()
            self.transfer_base=self.local_image.server.transfer_snapshot()
        else:self.transfer_base=None
        self.phase='WAIT';self.detail='DOWNLOADING / REBOOTING / 새 ONLINE 및 MAC 대기';self.results[b.key]='요청 전송 대기'
        self.rebooting=self.offline=self.online=False;self.deadline=self.clock()+480
        return dict(self.command)
    def stop(self,reason):
        if not self.active:return
        if self.current:
            self.results[self.current.key]='중지/확인 필요: '+str(reason)
            # READY means no request for this board has started yet.
            if self.phase in ('CHECK','VERIFIED','WAIT'):self.failed_keys.add(self.current.key)
        self.phase='STOPPED';self.detail=str(reason);self.job_finished=self.clock()
    def event(self,key,suffix,data,moves,retain=False,duplicate=False):
        if not self.active or retain:return
        b=self.current
        reserved={x.key for x in self.items}
        if suffix=='ota' and identity_target(data) in reserved:
            self.stop('예약 위치를 대상으로 하는 외부 ID 변경 명령');return
        if key not in reserved:
            if suffix=='info' and moves.reported_status.get(key)=='online' and any(data.get('mac')==x.mac for x in self.items):
                self.stop('다른 ONLINE 주소에서 대상 MAC 보고')
            return
        if key in moves.conflicted:
            self.stop('중복 MAC/Client ID 또는 중복 세션 감지');return
        if suffix=='display':self.stop('WCS DISPLAY 감지: 유지보수 상태 확인');return
        if suffix=='ota' and (self.phase!='WAIT' or key!=b.key or data!=self.command):
            self.stop('다른 OTA/설정 명령 감지');return
        if self.phase=='CHECK' and key==b.key and suffix=='sensor' and not duplicate:
            if type(data.get('sensorId')) is int and data['sensorId'] in (1,2) and data.get('state') in ('ON','OFF'):
                self.sensors.add(data['sensorId'])
                if self.sensors=={1,2}:
                    self.phase='VERIFIED';self.results[key]='주소 응답 확인 / OTA 대기';self.detail='센서 응답 확인 (MAC은 저장값)'
            return
        if key!=b.key or self.phase!='WAIT':
            if suffix=='status' and not duplicate:self.stop('다른 예약 보드의 연결 변경');
            return
        if suffix=='ota-state':
            if data.get('version')!=self.command['version']:self.stop('OTA 응답 버전 불일치');return
            state=data.get('state')
            if state in ('FAILED','SKIPPED'):self.stop(state+': '+str(data.get('reason','')));return
            if state=='DOWNLOADING' and not self.rebooting:self.results[key]='DOWNLOADING'
            if state=='REBOOTING':self.rebooting=True;self.results[key]='REBOOTING'
        elif suffix=='status':
            if duplicate:return
            if data.get('status')=='offline':
                if not self.rebooting or self.online:self.stop('예상하지 않은 OFFLINE');return
                self.offline=True;self.results[key]='OFFLINE / 재접속 대기'
            elif data.get('status')=='online':
                if not self.rebooting or not self.offline or data.get('fwVersion')!=self.command['version'] or key in moves.conflicted:
                    self.stop('재부팅 순서 또는 FW 버전 불일치');return
                self.online=True;self.results[key]='새 FW ONLINE / MAC 대기'
        elif suffix=='info' and self.online:
            if data.get('mac')!=b.mac or moves.macs.get(key)!=b.mac or key in moves.conflicted:
                self.stop('재접속 MAC / Client ID 불일치');return
            if self.step_started is not None:self.durations.append(max(0,self.clock()-self.step_started))
            self.results[key]='완료 (FW + MAC 확인)';self.index+=1
            self.step_started=None;self.transfer_base=None
            self.phase='DONE' if self.index==len(self.items) else 'READY';self.detail='완료' if self.phase=='DONE' else '다음 보드 대기'
            if self.phase=='DONE':self.job_finished=self.clock()
    def retry_candidates(self,cells,moves):
        """Stopped attempt only, still same MAC and source FW, no completed/queued boards."""
        if self.phase!='STOPPED':return [],{}
        candidates=[];blocked={}
        for b in self.items:
            if b.key not in self.failed_keys:continue
            try:
                cell=cells.get(b.key)
                if cell is None or cell.fw_version!=b.firmware:raise ValueError('기존 FW 변경 또는 미등록 (성공 여부 먼저 확인)')
                check=self.candidate(cell,moves,self.command['version'],cells,allow_bootstrap=True,allow_any_version=True)
                if check.mac!=b.mac:raise ValueError('MAC 변경')
                candidates.append(b.key)
            except ValueError as exc:blocked[b.key]=str(exc)
        return candidates,blocked

    def progress(self):
        """Verified-board completion and a measured PC transfer, never fake device progress."""
        total=len(self.items);remaining=max(0,total-self.index)
        now=self.job_finished if self.job_finished is not None else self.clock();elapsed=max(0,now-self.job_started) if self.job_started is not None else 0
        estimate=None
        if self.phase=='DONE':estimate=0
        elif self.active and self.durations:
            avg=sum(self.durations)/len(self.durations)
            spent=max(0,now-self.step_started) if self.step_started is not None else 0
            estimate=max(0,avg-spent)+avg*(remaining-1) if remaining else 0
            if spent>=avg:estimate=None # unusually slow current board: no misleading zero ETA
        pct=None;note='외부 URL: 단계만 확인'
        if self.local_image is not None and self.local_image.server is not None and self.transfer_base is not None and self.phase=='WAIT':
            gets,sent,completed,active=self.local_image.server.transfer_snapshot()
            base_get,base_sent,base_done,base_active=self.transfer_base
            count=gets-base_get;size=self.local_image.size
            if base_active:note='이전 GET 동시 진행: 개별 전송률 확인 불가'
            elif count==0:note='PC GET 대기'
            elif count==1 and sent>=base_sent and completed-base_done<=1 and active<=1:
                pct=min(100,100*(sent-base_sent)/size)
                note=f'PC 소켓 전송 {min(size,sent-base_sent):,}/{size:,} B ({pct:.1f}%) · Flash 검증 아님'
            else:note='복수 GET / 재시도 감지: 개별 전송률 확인 불가'
        elif self.local_image is not None:note='PC 전송 대기' if self.active else 'PC 전송 종료'
        return dict(total=total,done=self.index,elapsed=elapsed,eta=estimate,percent=pct,note=note)

    def poll(self):
        if self.phase=='CHECK' and self.clock()>=self.deadline:self.stop('SYNC 응답 시간 초과: OTA 전송 안 함')
        if self.phase=='WAIT' and self.clock()>=self.deadline:self.stop('480초 시간 초과: 재전송하지 않음')
