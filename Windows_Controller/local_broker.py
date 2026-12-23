"""Launch the bundled *scripts* for a locally installed Mosquitto service.

Never start a new local broker for a remote host.  This module does not
terminate any broker when the GUI closes because ESP32 boards may depend on it.
"""
import ipaddress
import os
from pathlib import Path
import socket
import subprocess

SCRIPTS = Path(__file__).resolve().parent / 'broker_scripts'
V10_SCRIPTS = Path(__file__).resolve().parent / 'broker_scripts_v10'


def is_local_broker_host(host):
    host = str(host or '').strip().strip('[]')
    if not host:
        return False
    if host.lower() in {'localhost', '.', os.environ.get('COMPUTERNAME', '').lower(), socket.gethostname().lower()}:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # unknown DNS name: do not inadvertently spawn a local broker
    if ip.is_loopback or host == '0.0.0.0':
        return True
    try:
        known_ips = set(socket.gethostbyname_ex(socket.gethostname())[2])
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            known_ips.add(item[4][0])
        # Also account for a Windows LAN interface chosen for the default route.
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            udp.connect(('192.0.2.1', 9))  # local route lookup, no packet transmitted
            known_ips.add(udp.getsockname()[0])
        finally:
            udp.close()
        return host in known_ips
    except OSError:
        return False


def ensure_local_broker(host, port, *, auto_install=True, run=None, validate_via_windows=False, listen_all=False):
    """Return (success, human-readable detail).  Must run OFF the Tk thread."""
    try:
        port = int(port)
    except (ValueError, TypeError):
        return False, 'Broker 포트는 1~65535 숫자여야 합니다.'
    if not 1 <= port <= 65535:
        return False, 'Broker 포트는 1~65535 범위여야 합니다.'
    if not is_local_broker_host(host) and not (validate_via_windows and os.name == 'nt'):
        return False, '원격 Broker로 설정되어 있어 로컬 Mosquitto 자동 실행을 건너뜁니다.'
    if os.name != 'nt':
        return False, 'Mosquitto 자동 실행은 Windows에서 지원합니다.'
    # When v10 compatible, do not reinterpret the LAN IP as a binding address.
    # Run the original, byte-for-byte v10 broker starter (127.0.0.1:11883 local,
    # listener 0.0.0.0:11883 for ESP32 on the LAN).
    legacy = bool(listen_all and port == 11883)
    script = (V10_SCRIPTS if legacy else SCRIPTS) / 'ensure_erack_broker.ps1'
    if not script.is_file():
        return False, f'Broker 실행 스크립트가 없습니다: {script}'
    if legacy:
        args = ['powershell.exe', '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(script)]
        if auto_install:
            args.append('-AutoInstall')
    else:
        args = ['powershell.exe', '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(script), '-Port', str(port), '-BindHost', str(host)]
        if auto_install:
            args.append('-AutoInstall')
        if listen_all:
            args.append('-ListenAll')
    execute = run if run is not None else subprocess.run
    try:
        result = execute(args, capture_output=True, text=True, errors='replace', timeout=240,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f'Mosquitto 자동 실행 오류: {exc}'
    output = '\n'.join(x.strip() for x in (result.stdout, result.stderr) if x and x.strip())
    output = output[-1800:] or ('성공' if result.returncode == 0 else f'PowerShell exit={result.returncode}')
    return result.returncode == 0, output


def stop_local_broker(host, port, *, run=None, validate_via_windows=False, listen_all=False):
    """Stop only the matching E-Rack-owned Mosquitto process; leave services alone."""
    try:
        port = int(port)
    except (ValueError, TypeError):
        return False, 'Broker 포트는 1~65535의 숫자여야 합니다.'
    if not 1 <= port <= 65535:
        return False, 'Broker 포트는 1~65535 범위여야 합니다.'
    if not is_local_broker_host(host) and not (validate_via_windows and os.name == 'nt'):
        return False, '이 PC에 없는 IP의 Broker는 중지할 수 없습니다.'
    if os.name != 'nt':
        return False, 'Broker 중지는 Windows에서만 지원합니다.'
    legacy = bool(listen_all and port == 11883)
    script = (V10_SCRIPTS / 'stop_v10_owned_broker.ps1' if legacy
              else SCRIPTS / 'stop_erack_broker.ps1')
    if legacy:
        args = ['powershell.exe', '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(script)]
    else:
        args = ['powershell.exe', '-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(script), '-Port', str(port), '-BindHost', str(host)]
        if listen_all:
            args.append('-ListenAll')
    execute = run if run is not None else subprocess.run
    try:
        result = execute(args, capture_output=True, text=True, errors='replace', timeout=45,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f'Mosquitto 중지 오류: {exc}'
    output = '\n'.join(x.strip() for x in (result.stdout, result.stderr) if x and x.strip())
    return result.returncode == 0, output[-1800:] or f'PowerShell exit={result.returncode}'
