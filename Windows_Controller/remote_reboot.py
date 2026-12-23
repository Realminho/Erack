"""Explicit same-address configOnly restart, independent of the reported build label.
Retained data is a candidate, not a live identity proof. Verify fresh reports
only after a correlated REBOOTING and OFFLINE. Never retry automatically.
"""
import time
import uuid
from client_identity import expected_client_id
from location_move import identity_target
from ota_contract_v11 import config_only_request

class RemoteReboot:
    def __init__(self, clock=None):
        self.clock=clock or time.monotonic
        self.phase='IDLE';self.detail='원격 재부팅 대기';self.key=None
        self.mac='';self.fw='';self.token='';self.deadline=0
        self.rebooting=False;self.offline=False;self.online=False
        self.command=None

    @property
    def active(self):return self.phase=='WAIT'

    def candidate(self,key,cells,moves):
        if self.active:raise ValueError('이미 재부팅 진행 중입니다.')
        mac=moves.bootstrap_mac(key,cells)
        fw=cells[key].fw_version
        return mac,fw

    def begin(self,key,cells,moves,expected):
        mac,fw=self.candidate(key,cells,moves)
        if (mac,fw)!=expected:raise ValueError('승인 이후 보드 정보 변경')
        self.key=key;self.mac=mac;self.fw=fw;self.token='rst-'+uuid.uuid4().hex[:24]
        self.command=config_only_request(self.token,*key)
        self.rebooting=self.offline=self.online=False
        self.deadline=self.clock()+120;self.phase='WAIT';self.detail='REBOOTING → OFFLINE → ONLINE → 동일 MAC / FW 대기'
        return dict(self.command)

    def stop(self,reason):
        if self.active:self.phase='STOPPED';self.detail=reason

    def poll(self):
        if self.active and self.clock()>=self.deadline:self.stop('재부팅 확인 시간 초과: 자동 재전송하지 않음. 현 보드 상태 확인 필요')

    def event(self,key,suffix,data,moves,retained=False,duplicate=False):
        if not self.active or retained:return
        if key!=self.key:
            if suffix=='ota' and identity_target(data)==self.key:self.stop('동일 위치를 대상으로 한 외부 설정 명령')
            if suffix=='info' and data.get('mac')==self.mac and moves.reported_status.get(key)=='online':self.stop('다른 주소에서 동일 MAC 보고')
            return
        if suffix=='ota':
            if data!=self.command:self.stop('다른 OTA/설정 명령 감지')
        elif suffix=='display':self.stop('WCS DISPLAY 감지: 유지보수 상태 확인 필요')
        elif suffix=='ota-state':
            if data.get('version')!=self.token:self.stop('다른 OTA 상태 감지')
            elif data.get('state')=='REBOOTING':self.rebooting=True
            elif data.get('state') in ('FAILED','SKIPPED'):self.stop('재부팅 실패: '+str(data.get('reason') or data.get('state')))
        elif suffix=='status':
            if duplicate:return
            if data.get('status')=='offline':
                if not self.rebooting or self.online:self.stop('예상하지 않은 OFFLINE')
                else:self.offline=True
            elif data.get('status')=='online':
                if not self.rebooting or not self.offline or self.online or data.get('fwVersion','')!=self.fw or key in moves.conflicted:self.stop('재접속 순서 / FW / 주소 충돌 확인 실패')
                else:self.online=True
        elif suffix=='info':
            if data.get('mac')!=self.mac or key in moves.conflicted:self.stop('MAC 불일치 / 충돌')
            elif self.online and self.rebooting and self.offline and moves.versions.get(key)==self.fw:
                cid=data.get('client_id','')
                if cid==expected_client_id(*key) and moves.macs.get(key)==self.mac:
                    moves.move_verified.add(key)
                    self.phase='DONE';self.detail='재부팅 확인 완료: 동일 Location / MAC / FW의 실시간 재접속'
                elif not cid:
                    self.phase='DONE';self.detail='재부팅 확인 완료: 동일 MAC / FW (Client ID 미보고, 위치 교환은 미검증)'
                else:self.stop('Client ID 불일치')
