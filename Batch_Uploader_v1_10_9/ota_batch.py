"""Bounded-concurrency OTA command dispatcher and per-board result tracker.

Thread-free state machine: UI calls tick()/on_*() from Tk's event loop.
MQTT callback threads must enqueue events, not call this object directly.
"""
from __future__ import annotations
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import csv
import time
from pathlib import Path

_TERMINAL={'성공','FAILED','SKIPPED','버전 불일치','요청 실패','MQTT ACK 시간 초과',
           '다운로드 시간 초과','재부팅 확인 시간 초과','취소(미전송)',
           '보드 응답 시간 초과','OTA 전체 시간 초과','MQTT 연결 시간 초과'}

@dataclass
class OTAJob:
    identity: str
    version: str
    status: str='대기'
    started: float=0.0
    changed: float=0.0
    mqtt_mid: int|None=None
    acked: bool=False
    rebooting: bool=False
    offline_seen: bool=False
    applied_version: str=''
    verification: str='미확인'
    reason: str=''
    completed_at: str=''
    def done(self)->bool:return self.status in _TERMINAL

class OTABatch:
    def __init__(self,identities: list[str],version: str,*,concurrency: int=20,
                 download_timeout: float=180, reboot_timeout: float=300,
                 ack_timeout: float=30, response_timeout: float=60,
                 overall_timeout: float=480, broker_timeout: float=90,
                 now=None, destinations: dict[str,str]|None=None, broker_transfer: bool=False,
                 config_only: bool=False, target_versions: dict[str,str]|None=None):
        if not identities or len(identities)>200 or len(set(identities))!=len(identities):
            raise ValueError('대상 보드는 1~200개의 고유한 셀이어야 합니다.')
        if not 1<=concurrency<=200:raise ValueError('동시 OTA 수는 1~200으로 설정하세요.')
        self.broker_transfer=broker_transfer
        self.config_only=config_only
        self.version=version
        self.concurrency=concurrency
        self.download_timeout=download_timeout
        self.reboot_timeout=reboot_timeout
        self.ack_timeout=ack_timeout
        self.response_timeout=response_timeout
        self.overall_timeout=overall_timeout
        self.broker_timeout=broker_timeout
        for name, value in [('MQTT ACK', ack_timeout), ('보드 응답', response_timeout),
                            ('다운로드', download_timeout), ('재부팅', reboot_timeout),
                            ('전체 OTA', overall_timeout), ('Broker 재연결', broker_timeout)]:
            if not isinstance(value, (int, float)) or not 1 <= value <= 3600:
                raise ValueError(f'{name} 제한 시간은 1~3600초여야 합니다.')
        self.now=now or time.monotonic
        self.target_versions=dict(target_versions or {}) if config_only else {}
        if any(k not in identities for k in self.target_versions):
            raise ValueError('목록 밖의 보드 버전이 지정되었습니다.')
        self.jobs={k:OTAJob(k,self.target_versions.get(k,version)) for k in identities}
        self.destinations=dict(destinations or {})
        if any(k not in self.jobs for k in self.destinations):
            raise ValueError('ID 변경 대상이 OTA 작업 목록에 없습니다.')
        if len(set(self.destinations.values()))!=len(self.destinations):
            raise ValueError('변경 후 ID 중복')
        self.origin_for_destination={v:k for k,v in self.destinations.items()}
        self.pending=deque(identities)
        self.mid_map={}
        self.stopped=False
        self.paused=False
        self.disconnected_since=None

    def active_count(self):return sum(j.status not in _TERMINAL and j.status!='대기' for j in self.jobs.values())
    def finished_count(self):return sum(j.done() for j in self.jobs.values())
    def success_count(self):return sum(j.status=='성공' for j in self.jobs.values())
    def cancelled_count(self):return sum(j.status=='취소(미전송)' for j in self.jobs.values())
    def all_done(self):return all(j.done() for j in self.jobs.values())

    def _set(self,j:OTAJob,status:str,reason:str=''):
        j.status=status;j.changed=self.now();j.reason=reason
        if j.done():
            j.completed_at=datetime.now().astimezone().isoformat(timespec='seconds')
            if j.mqtt_mid is not None and self.mid_map.get(j.mqtt_mid)==j.identity:
                self.mid_map.pop(j.mqtt_mid, None)

    def dispatch(self,publish,payload:str,*,limit:int=5)->list[OTAJob]:
        """Publish QoS1 OTA to at most limit waiting targets, respecting capacity.
        publish(identity,payload) -> (rc,mid); ack tracked separately.
        """
        started=[]
        if self.stopped or self.paused:return started
        while self.pending and len(started)<limit and self.active_count()<self.concurrency:
            key=self.pending.popleft();j=self.jobs[key]
            if j.done():continue
            j.started=self.now()
            try:
                rc,mid=publish(key,payload)
                if rc!=0:raise RuntimeError(f'MQTT publish rc={rc}')
                j.mqtt_mid=mid
                self.mid_map[mid]=key
                self._set(j,'MQTT 발행 / ACK 대기')
            except Exception as e:self._set(j,'요청 실패',str(e))
            started.append(j)
        return started

    def ack(self,mid:int):
        key=self.mid_map.pop(mid,None)
        if key is None:return None
        j=self.jobs[key]
        if j.done():return None
        j.acked=True
        if j.status=='MQTT 발행 / ACK 대기':self._set(j,'보드 응답 대기',f'최대 {self.response_timeout:g}초')
        return j

    def on_state(self,key:str,version:str,state:str,reason:str=''):
        j=self.jobs.get(key)
        if not j or j.done() or j.status=='대기' or version!=j.version:return None
        if state=='DOWNLOADING':
            if not j.rebooting and j.status!='DOWNLOADING':self._set(j,'DOWNLOADING')
        elif state=='REBOOTING':
            if not j.rebooting:
                j.rebooting=True
                self._set(j,'REBOOTING / MQTT 재접속 대기' if self.config_only else 'REBOOTING / 새 버전 재접속 대기')
        elif state=='FAILED':self._set(j,'FAILED',reason or '보드에서 업데이트 실패 보고')
        elif state=='SKIPPED':
            if self.config_only:
                self._set(j,'FAILED','설정 변경 대신 SKIPPED 수신: 기존 펌웨어가 configOnly 확장을 지원하지 않을 수 있습니다')
            else:self._set(j,'SKIPPED','이미 같은 버전이라고 보드가 보고')
        else:return None
        return j

    def on_status(self,key:str,status:str,version:str,*,retained:bool=False,source_broker:bool=True):
        new_topic=(key in self.origin_for_destination)
        original=self.origin_for_destination.get(key,key)
        j=self.jobs.get(original)
        if not j or j.done() or j.status=='대기':return None
        # Retained state can predate this request; never verify an OTA from it.
        if retained:return j
        if self.broker_transfer and not source_broker:
            # A target connection is the ONLY evidence of a successful move.
            if status=='online' and j.rebooting:
                j.applied_version=version
                if self.config_only or version==j.version:
                    j.verification='새 Broker에서 live online 확인' if self.config_only else '새 Broker에서 MQTT online/fwVersion 확인'
                    self._set(j,'성공','새 Broker에서 실제 online 확인')
            return j
        if self.broker_transfer and source_broker and status=='online' and j.rebooting and j.offline_seen:
            # The firmware rolled back to the former Broker after 75 s.
            self._set(j,'FAILED','새 Broker에 접속하지 못해 기존 Broker로 복귀한 것으로 추정')
            return j
        if status=='offline':
            if new_topic:return j
            if j.rebooting:
                j.offline_seen=True
            else:
                self._set(j,'FAILED','board offline (REBOOTING 이전 연결 끊김)')
            return j
        if self.broker_transfer:return j
        if status!='online' or not j.rebooting:return j
        # A migration must be confirmed from NEW topic, not the old identity.
        if j.identity in self.destinations and not new_topic:return j
        j.applied_version=version
        if self.config_only or version==j.version:
            j.verification=('설정 변경 후 live MQTT online 확인' if self.config_only else '재부팅 후 online/fwVersion 일치') + (f' / 새 ID {key}' if new_topic else '')
            self._set(j,'성공',('재부팅 후 MQTT live online' if self.config_only else '재부팅 후 MQTT online / fwVersion 일치') + (f' / 새 ID {key}' if new_topic else ''))
        elif j.offline_seen:
            j.verification='버전 불일치'
            self._set(j,'버전 불일치',f'요청 {j.version}, 재부팅 후 보고 {version or "미확인"}')
        # No offline observed: retained/stale status can arrive after REBOOTING.
        # Defer mismatches until timeout rather than claiming a false rollback.
        return j

    def tick(self, mqtt_ready: bool = True):
        """Expire every *active* request using monotonic deadlines.

        Each stage can advance a deadline once, but duplicated DOWNLOADING or
        REBOOTING events do not extend it.  A total hard limit prevents infinite
        waits even if a board keeps emitting changing/duplicate OTA states.
        When the broker is gone and dispatch is not intentionally paused,
        unissued requests fail after the bounded reconnection window too.
        """
        changed=[]
        t=self.now()
        if mqtt_ready or self.paused or self.stopped or not self.pending:
            self.disconnected_since=None
        else:
            if self.disconnected_since is None:
                self.disconnected_since=t
            if t-self.disconnected_since>=self.broker_timeout:
                while self.pending:
                    j=self.jobs[self.pending.popleft()]
                    self._set(j,'MQTT 연결 시간 초과',
                              f'Broker 연결이 {self.broker_timeout:g}초 동안 복구되지 않아 OTA 요청 미전송')
                    changed.append(j)
                self.disconnected_since=None

        for j in self.jobs.values():
            if j.done() or j.status=='대기':continue
            age=t-j.changed
            elapsed=t-j.started
            if elapsed>=self.overall_timeout:
                self._set(j,'OTA 전체 시간 초과',f'요청 후 {self.overall_timeout:g}초 이내 완료 검증 실패; 마지막 상태: {j.status}')
            elif j.rebooting and age>=self.reboot_timeout:
                if self.config_only:
                    reason=('새 Broker ONLINE 미확인: 목적지 Broker·Wi-Fi·네트워크 경로 또는 복구 상태 확인' if self.broker_transfer else
                            '설정 변경 후 기존 Broker ONLINE 미확인: 새 Wi-Fi에서 Broker 접근 가능 여부·자동 복구 확인')
                    self._set(j,'재부팅 확인 시간 초과',f'{self.reboot_timeout:g}초 대기 / '+reason)
                else:
                    self._set(j,'재부팅 확인 시간 초과',f'REBOOTING 이후 {self.reboot_timeout:g}초 내 새 버전 MQTT online 미확인')
            elif j.status=='MQTT 발행 / ACK 대기' and age>=self.ack_timeout:
                self._set(j,'MQTT ACK 시간 초과',f'{self.ack_timeout:g}초 동안 브로커 QoS1 ACK 미수신')
            elif j.status=='보드 응답 대기' and age>=self.response_timeout:
                step='REBOOTING/FAILED' if self.config_only else 'DOWNLOADING/REBOOTING/FAILED'
                self._set(j,'보드 응답 시간 초과',
                          f'MQTT Broker ACK 후 {self.response_timeout:g}초 동안 보드 {step} 응답 없음; 보드 FW의 configOnly 지원·WCS 모드·토픽·연결 확인')
            elif j.status=='DOWNLOADING' and age>=self.download_timeout:
                self._set(j,'다운로드 시간 초과',f'DOWNLOADING 이후 {self.download_timeout:g}초 동안 REBOOTING/FAILED 미수신')
            else:continue
            changed.append(j)
        return changed

    def pause(self)->bool:
        """Temporarily block *new* MQTT OTA requests; active downloads continue."""
        if self.stopped or self.all_done() or self.paused:
            return False
        self.paused=True
        self.disconnected_since=None
        return True

    def resume(self)->bool:
        """Resume dispatch after pause. A permanently stopped queue cannot resume."""
        if self.stopped or not self.paused:
            return False
        self.paused=False
        self.disconnected_since=None
        return True

    def stop_pending(self):
        """Permanently cancel only requests not yet published to MQTT.

        No on-device cancellation exists in MQTT-SPEC. Previously dispatched
        targets remain active and their OTA state still must be monitored.
        """
        self.stopped=True
        self.paused=False
        self.disconnected_since=None
        changed=[]
        while self.pending:
            j=self.jobs[self.pending.popleft()]
            self._set(j,'취소(미전송)','사용자가 배포 중단 / MQTT OTA 요청 미전송')
            changed.append(j)
        return changed

    def export_csv(self,path:Path,metadata:dict|None=None):
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        meta=metadata or {}
        fields=['timestamp','erack_id','location_code','mac','requested_version','status',
                'reason','mqtt_ack','download_bin','bin_sha256','broker','reported_fw_version','verification',
                'new_identity','new_broker']
        with path.open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
            for key,j in self.jobs.items():
                rack,loc=key.split('/',1)
                w.writerow({'timestamp':j.completed_at or datetime.now().astimezone().isoformat(timespec='seconds'),
                    'erack_id':rack,'location_code':loc,'mac':meta.get('mac',{}).get(key,''),
                    'requested_version':j.version,'status':j.status,'reason':j.reason,
                    'mqtt_ack':str(j.acked),'download_bin':meta.get('bin',''),
                    'bin_sha256':meta.get('sha256',''),'broker':meta.get('broker',''),
                    'reported_fw_version':j.applied_version,'verification':j.verification,
                    'new_identity':self.destinations.get(key,''),
                    'new_broker':meta.get('new_broker','')})
        return path
