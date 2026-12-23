"""Per-job esptool timeouts and observable subprocess diagnostics.

No global environment mutation: parallel boards get independent child configs.
Output silence is NOT a measurement of UART acknowledgement latency.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import os
import queue
import re
import subprocess
import tempfile
import threading
import time

WRITE_CHOICES = (10, 20, 30, 60, 120)
FLASH_CHOICES = (3, 10, 20, 30, 60)
MAC_CHOICES = (25, 60, 90, 180, 300)
UPLOAD_CHOICES = (360, 600, 900, 1200, 1800)
NVS_CHOICES = (120, 300, 600, 900)

@dataclass(frozen=True)
class UsbTimeouts:
    serial_write: int = 30
    flash_response: int = 10
    mac: int = 90
    upload: int = 900
    nvs: int = 300

    def __post_init__(self):
        for v, options in zip((self.serial_write,self.flash_response,self.mac,self.upload,self.nvs),
                              (WRITE_CHOICES,FLASH_CHOICES,MAC_CHOICES,UPLOAD_CHOICES,NVS_CHOICES)):
            if v not in options:
                raise ValueError('지원하지 않는 USB Timeout 값입니다.')
        if min(self.mac, self.upload, self.nvs) <= self.serial_write:
            raise ValueError('작업 제한 시간은 Serial Write Timeout보다 길어야 합니다.')

    @property
    def max_flash(self):
        return max(240, min(600, self.upload))

    def config_text(self):
        return (f'[esptool]\nserial_write_timeout = {self.serial_write}\n'
                f'timeout = {self.flash_response}\nmax_timeout = {self.max_flash}\n')

    def summary(self):
        return (f'Serial Write={self.serial_write}s / Flash 응답={self.flash_response}s / '
                f'MAC={self.mac}s / 업로드={self.upload}s / NVS={self.nvs}s / 내부 max_timeout={self.max_flash}s')

_ACTIVE = ContextVar('usb_timeout_context', default=None)

def current():
    return _ACTIVE.get()

@contextmanager
def usb_job(settings, log, label='USB'):
    token = _ACTIVE.set((settings, log, label))
    try:
        yield
    finally:
        _ACTIVE.reset(token)

def stage_for(line, previous):
    low=line.lower()
    if 'uploading stub' in low: return 'Stub Flasher 전송'
    if 'running stub' in low: return 'Stub Flasher 실행'
    if 'stub running' in low or 'stub flasher running' in low or 'staying in flasher stub' in low: return 'Stub 준비/다음 명령'
    if 'changing baud' in low: return 'Baud 변경'
    if 'lost connection' in low or 'waiting for the chip to reconnect' in low: return '통신 끊김/재연결'
    if 'connecting' in low: return 'ROM 연결/재연결'
    if 'mac:' in low: return 'MAC 확인'
    if 'eras' in low and ('flash' in low or '0x' in low): return 'Flash 지우기/준비'
    if 'writing at' in low or 'writing to' in low or low.lstrip().startswith("writing '"): return 'Flash 데이터 쓰기'
    if 'verif' in low or 'hash of data' in low: return 'Flash 검증'
    if 'reset' in low and ('hard' in low or 'soft' in low): return 'RESET'
    return previous

def flash_percent(line):
    clean=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',line)
    if not re.search(r'writing (?:at|to)',clean,re.I): return None
    match=re.search(r'(\d+(?:\.\d+)?)\s*%',clean)
    if not match:return None
    value=float(match.group(1))
    return value if 0<=value<=100 else None


def run_monitored(args, timeout, opts, settings, log, label, failure_cls, *, heartbeat=10):
    """Read esptool stdout while enforcing a monotonic hard process deadline."""
    port=args[args.index('--port')+1] if '--port' in args else '?'
    operation='MAC 조회' if 'read-mac' in args else 'Flash 기록' if 'write-flash' in args else 'Flash 전체 검증' if 'verify-flash' in args else 'Flash ID 조회' if 'flash-id' in args else 'esptool'
    prefix=f'[{label}/{port}/{operation}]'
    started=time.monotonic(); last=started; stage='프로세스 시작'; lines=[]
    log(f'{prefix} 시작 · 명령 제한 {timeout}s · {settings.summary()}')
    with tempfile.TemporaryDirectory(prefix='erack_esptool_') as folder:
        cfg=Path(folder)/'esptool.cfg'; cfg.write_text(settings.config_text(),encoding='ascii')
        env=os.environ.copy(); env.update(ESPTOOL_CFGFILE=str(cfg), PYTHONUNBUFFERED='1')
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env=env, **opts) as proc:
            events=queue.Queue()
            def read():
                try:
                    pending=b''
                    def emit(raw):
                        try: line=raw.decode('utf-8')
                        except UnicodeDecodeError:
                            line=raw.decode('mbcs' if os.name=='nt' else 'cp949',errors='replace')
                        events.put((time.monotonic(),line))
                    # Read available bytes, preserving both LF and CR progress lines.
                    while True:
                        chunk=proc.stdout.read1(4096)
                        if not chunk: break
                        pending+=chunk
                        pieces=re.split(rb'([\r\n])',pending)
                        for i in range(0,len(pieces)-1,2):
                            emit(pieces[i]+pieces[i+1])
                        pending=pieces[-1]
                    if pending: emit(pending)
                finally:
                    events.put((time.monotonic(),None))
            reader=threading.Thread(target=read,daemon=True);reader.start()
            error_seen=False; progress_at=0.0; progress_pct=-1.0; progress_start=started; progress_first=None
            def accept(event):
                nonlocal stage,last,error_seen,progress_at,progress_pct,progress_start,progress_first
                stamp,line=event
                if line is None:return False
                lines.append(line)
                # Error messages themselves must not reset the pre-error silence.
                if any(x in line.lower() for x in ('error:', 'write timeout', 'read timeout','traceback')):
                    error_seen=True
                if line.strip() and not error_seen:
                    new=stage_for(line,stage)
                    if new!=stage:
                        stage=new;log(f'{prefix} +{stamp-started:.1f}s 단계: {stage}')
                    last=stamp
                    pct=flash_percent(line)
                    if pct is not None:
                        if progress_first is None or pct<progress_pct:
                            progress_start=stamp;progress_first=pct;progress_at=0;progress_pct=-1
                        if pct>=100 or stamp-progress_at>=.5 or pct-progress_pct>=10:
                            eta=''
                            if pct>progress_first and stamp>progress_start and pct<100:
                                eta=f' · 현재 파일 예상 {max(0,(100-pct)*(stamp-progress_start)/(pct-progress_first)):.0f}s'
                            log(f'{prefix} FLASH_PROGRESS {pct:.1f}% · 현재 전송 파일{eta} (검증 전)')
                            progress_at=stamp;progress_pct=pct
                    elif new=='Flash 지우기/준비' or line.lower().lstrip().startswith("writing '"):
                        progress_first=None;progress_pct=-1
                return True
            deadline=started+timeout; next_report=started+heartbeat; expired=False; eof=False
            try:
                while True:
                    now=time.monotonic()
                    if now>=deadline and proc.poll() is None:
                        expired=True;proc.kill();break
                    if eof and proc.poll() is not None:break
                    if now>=next_report:
                        log(f'{prefix} +{now-started:.1f}s · {stage} · 마지막 정상 출력 이후 {now-last:.1f}s (UART 응답시간 아님)')
                        next_report=now+heartbeat
                    try:
                        event=events.get(timeout=max(.01,min(.2,deadline-now)))
                        if not accept(event):eof=True
                    except queue.Empty:pass
                proc.wait()
                reader.join(timeout=2)
                while not events.empty():accept(events.get_nowait())
            finally:
                if proc.poll() is None:proc.kill();proc.wait()
                reader.join(timeout=2)
            output=''.join(lines); now=time.monotonic()
            # The full subprocess output is retained in the caller's USB log.
            result=('외부 명령 Timeout' if expired else 'Serial Write timeout' if 'write timeout' in output.lower() else '실패' if proc.returncode else '완료')
            log(f'{prefix} {result} · 마지막 단계 {stage} · 총 {now-started:.1f}s · 마지막 정상 출력 이후 {now-last:.1f}s · 설정 Write={settings.serial_write}s / 명령={timeout}s')
            if expired or proc.returncode:
                log(f'{prefix} esptool 원본 오류 출력:\n{output}')
            if expired:raise subprocess.TimeoutExpired(args,timeout,output=output)
            if proc.returncode:raise failure_cls(proc.returncode,output)
            return output
