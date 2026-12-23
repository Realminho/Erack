"""Windows CP210x diagnostics and narrowly scoped device recovery.
No elevation, driver installation, hub reset or PC reboot is performed.
"""
from __future__ import annotations
from dataclasses import dataclass
import ctypes
import json
import os
import re
import subprocess
import sys
import time

PORT = re.compile(r'\((COM\d+)\)\s*$', re.I)
# Read-only query; do not interpolate user input into PowerShell.
QUERY = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$devices = @(Get-PnpDevice -PresentOnly -Class Ports)
$drivers = @{}
$driverError = ''
try { Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass='PORTS'" | ForEach-Object { $drivers[$_.DeviceID] = $_ } } catch { $driverError = $_.Exception.Message }
$rows = @($devices | ForEach-Object {
    $d = $_; $s = $drivers[$d.InstanceId]
    [PSCustomObject]@{name=$d.FriendlyName; id=$d.InstanceId; status=[string]$d.Status; problem=[string]$d.Problem; driver=[string]$s.DriverVersion; provider=[string]$s.DriverProviderName; date=[string]$s.DriverDate}
})
[PSCustomObject]@{devices=$rows; driverError=$driverError} | ConvertTo-Json -Depth 4 -Compress
'''

@dataclass(frozen=True)
class Device:
    port: str
    name: str
    instance: str
    status: str = ''
    problem: str = ''
    driver: str = ''
    provider: str = ''
    date: str = ''

    @property
    def cp210x(self):
        return self.instance.upper().startswith('USB\\VID_') and bool(re.search(r'\bCP210\w*\b', self.name, re.I))

    def describe(self):
        return (f'{self.port or "포트 없음"} | {self.name} | 상태={self.status or "미확인"}, PnP 문제={self.problem or "미확인"} | '
                f'드라이버={self.driver or "미확인"} / {self.provider or "미확인"} / {self.date or "미확인"} | {self.instance}')


def _windows():
    if sys.platform != 'win32':
        raise RuntimeError('Windows에서만 PnP 진단/재시작을 지원합니다.')


def _system_exe(relative):
    # Use the Windows system binary, not a PATH entry from a project directory.
    return os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', relative)


def _run(args, timeout):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0), check=False)


def decode_windows(raw):
    if isinstance(raw,str): return raw
    for enc in ('utf-8-sig', 'mbcs' if sys.platform=='win32' else 'cp949', 'cp949'):
        try: return raw.decode(enc)
        except (UnicodeError, LookupError): pass
    return raw.decode('utf-8','replace')


def inventory():
    _windows()
    proc = _run([_system_exe(r'WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile','-NonInteractive','-Command',QUERY], 35)
    output=decode_windows(proc.stdout)
    if proc.returncode: raise RuntimeError('Windows PnP 조회 실패: '+output.strip())
    obj=json.loads(output)
    rows=[]
    for d in obj.get('devices') or []:
        name=str(d.get('name') or ''); match=PORT.search(name)
        rows.append(Device(match.group(1).upper() if match else '', name, str(d.get('id') or ''),
                           *(str(d.get(k) or '') for k in ('status','problem','driver','provider','date'))))
    return rows, str(obj.get('driverError') or '')


def unique_port(rows, port):
    hits=[d for d in rows if d.port.upper()==port.upper()]
    return hits[0] if len(hits)==1 else None


def unique_instance(rows, instance):
    hits=[d for d in rows if d.instance.upper()==instance.upper()]
    return hits[0] if len(hits)==1 else None


def is_admin():
    if sys.platform!='win32': return False
    try: return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError,OSError): return False


def classify(exc):
    text=str(getattr(exc,'output','') or exc).lower()
    if re.search(r'(?:permissionerror|oserror)\([^\n]*,\s*31\s*\)',text) or 'winerror 31' in text or 'error_gen_failure' in text:
        return 'Windows 오류 31 (ERROR_GEN_FAILURE)'
    if 'write timeout' in text: return 'Serial Write timeout'
    if 'cannot configure port' in text: return '시리얼 포트 설정 실패'
    if 'filenotfounderror' in text or 'could not open' in text: return '포트 열기 실패/미존재/점유'
    return ''


def restart_device(target, log, *, pause=time.sleep):
    """Caller must obtain consent. Recheck the exact present instance, never use /deviceid or /force."""
    _windows()
    if not target.cp210x or not target.port: raise RuntimeError('확인된 CP210x 포트만 재시작할 수 있습니다.')
    if not is_admin(): raise RuntimeError('관리자 권한이 없습니다. Batch Uploader를 관리자 권한으로 실행하거나 USB를 직접 재연결하세요.')
    rows,_=inventory(); live=unique_instance(rows,target.instance)
    if not live or not live.cp210x or not live.port or unique_port(rows,live.port)!=live:
        raise RuntimeError('대상 PnP 장치가 사라졌거나 식별이 모호합니다. USB를 직접 재연결하세요.')
    log(f'CP210x 재시작 요청: {live.port} / {live.instance}')
    p=_run([_system_exe('pnputil.exe'),'/restart-device',live.instance],45)
    log(f'PnPUtil 종료 코드 {p.returncode}: {decode_windows(p.stdout).strip()}')
    if p.returncode: raise RuntimeError('PnPUtil 재시작 실패. 장치 직접 재연결 필요 (자동 재시도 중단).')
    # Require the same instance to reappear with a unique port and OK status.
    for _ in range(5):
        pause(2)
        rows,_=inventory(); ready=unique_instance(rows,target.instance)
        if ready and ready.cp210x and ready.port and unique_port(rows,ready.port)==ready and ready.status.upper()=='OK' and ready.problem.lower() in ('','0','cm_prob_none'):
            log('PnP 재인식 확인 (ESP32 MAC/통신은 아직 미검증): '+ready.describe())
            return ready
    raise RuntimeError('재시작 후 동일 CP210x 장치의 정상 재인식을 확인하지 못했습니다.')


class Recovery:
    """Per-board, at most one automatic restart after a confirmed MAC.
    Only pre-authorized jobs can restart. A failed recovery terminates this board.
    """
    def __init__(self, enabled, log):
        self.enabled=enabled; self.log=log; self.target=None; self.used=False
        self.was_verified=False

    def bind_verified(self, port):
        self.was_verified=True
        if not self.enabled or sys.platform!='win32': return
        try:
            rows,_=inventory(); d=unique_port(rows,port)
            if d and d.cp210x:
                if self.target and self.target.instance.upper()!=d.instance.upper():
                    # Do not silently expand the approved restart target.
                    self.log('CP210x 인스턴스 변경: 자동 장치 재시작 제한'); self.target=None; self.used=True
                else:
                    self.target=d
                    self.log('MAC 검증된 CP210x: '+d.describe())
            else: self.target=None
        except Exception as exc:
            self.target=None; self.log(f'CP210x 식별 실패 (자동 재시작 불가): {exc}')

    def on_error(self, port, exc):
        kind=classify(exc)
        if not kind or sys.platform!='win32': return None
        self.log(f'{port}: 장치 진단 분류 = {kind}')
        try:
            rows,warning=inventory(); d=unique_port(rows,port)
            self.log(d.describe() if d else f'{port}: Windows 현재 연결 장치 목록에서 미확인/중복')
            if warning:self.log('드라이버 정보 일부 조회 실패: '+warning)
        except Exception as err: self.log(f'Windows 장치 진단 실패: {err}')
        severe=kind.startswith('Windows 오류 31') or kind=='시리얼 포트 설정 실패'
        eligible=severe or kind=='Serial Write timeout'
        if not eligible:return None
        if self.used:
            raise RuntimeError(f'{kind}: 장치 복구 후 오류 재발. 반복 재시작/쓰기를 중단합니다. USB 직접 재연결 후 재검색하세요.') from exc
        if not self.enabled or not self.target or not self.was_verified or self.target.port.upper()!=port.upper():
            if severe: raise RuntimeError(f'{kind}: 자동 복구 미승인 또는 MAC과 PnP 장치 연결 미확인. USB 직접 재연결 또는 USB 진단에서 장치 재시작 후 재검색하세요.') from exc
            return None
        self.used=True
        try: return restart_device(self.target,self.log)
        except Exception as err:
            raise RuntimeError(f'{kind}: CP210x 복구 실패 — {err}') from exc
