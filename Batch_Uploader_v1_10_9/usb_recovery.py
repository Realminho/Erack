"""Bounded USB discovery and MAC-checked flash retries (no background MQTT changes)."""
from __future__ import annotations
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Callable
import erack_core as core
import usb_timeout
import usb_advanced as advanced
import tempfile

_LOCKS: dict[str, threading.Lock] = {}
_LOCK_GUARD = threading.Lock()


def port_lock(port):
    with _LOCK_GUARD:
        return _LOCKS.setdefault(port.upper(), threading.Lock())


def is_candidate(info):
    text = ' '.join(str(getattr(info, key, '') or '') for key in
                    ('description', 'hwid', 'manufacturer', 'product', 'interface')).lower()
    # Keep unknown USB/UART devices; some vendor bridges omit VID/PID.
    return not any(x in text for x in ('bluetooth', 'bthenum', 'bthmodem', '블루투스'))


def ports_now():
    return [p for p in core.list_serial_devices() if is_candidate(p)]


def scan_identity(info):
    return (info.device.upper(), getattr(info, 'location', None) or '',
            getattr(info, 'serial_number', None) or '')


def error_text(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        output = exc.output or ''
        if isinstance(output, bytes):
            output = output.decode('utf-8', 'replace')
        return f'명령 시간 초과 ({exc.timeout}s)\n{output}'
    return str(getattr(exc, 'output', '') or exc)


def is_transport_error(exc):
    if isinstance(exc, (subprocess.TimeoutExpired, OSError)):
        return True
    text = error_text(exc).lower()
    return any(x in text for x in (
        'write timeout', 'read timeout', 'serial exception', 'could not open',
        'filenotfounderror', 'permissionerror', 'access is denied', 'port is busy',
        'no serial data received', 'failed to connect', 'failed to communicate',
        'invalid head of packet', 'packet content transfer stopped', 'serial data stream stopped',
        'failed to write', 'failed to upload stub', 'failed to start stub', 'stub flasher failed', 'timed out', 'timeout',
        'device disconnected', 'device not connected', 'port does not exist', 'lost connection',
        '포트를 찾지 못', 'mac을 읽지 못', 'rom 재진입 실패'))


def discover_boards(log: Callable[[str], None], found: Callable[[core.Board], None], *, pause=time.sleep):
    """Two fresh sequential enumeration passes. Never report a failed probe as a board."""
    seen_macs, success = set(), set()
    for pass_no in (1, 2):
        infos = core.list_serial_devices()
        candidates = [p for p in infos if is_candidate(p)]
        log(f'USB 검색 {pass_no}/2: 전체 {len(infos)}개 / 검사 {len(candidates)}개')
        if pass_no == 1:
            for p in infos:
                if not is_candidate(p):
                    log(f'{p.device}: Bluetooth 포트 검색 제외')
        failed = False
        for p in candidates:
            identity = scan_identity(p)
            if identity in success:
                continue
            try:
                # Confirm it still exists, not merely in the earlier enumeration.
                current = next((q for q in ports_now() if scan_identity(q) == identity), None)
                if current is None:
                    raise RuntimeError('포트를 찾지 못했습니다 (USB 재인식 중)')
                with port_lock(current.device):
                    b = core.scan_one(current)
                success.add(identity)
                if b.mac not in seen_macs:
                    seen_macs.add(b.mac)
                    found(b)
                else:
                    log(f'{b.port}: 중복 MAC {b.mac} 제외')
            except Exception as exc:
                failed = True
                log(f'{p.device}: ESP32-S3 확인 실패 ({pass_no}/2)\n{error_text(exc)}')
        # Always allow a second enumeration if nothing was detected or a port failed.
        if pass_no == 1 and (failed or not seen_macs):
            pause(1.0)
        else:
            break
    if not seen_macs:
        log('ESP32-S3 미검출: CP210x / USB 케이블 / 포트 점유 확인 후 BOOT+RESET 재검색')


def candidate_ports(board):
    """Only same USB path, same adapter serial, or original COM; all require ROM MAC."""
    infos = ports_now()
    ranked = []
    for p in infos:
        path = getattr(p, 'location', None) or ''
        serial = getattr(p, 'serial_number', None) or ''
        same_path = bool(board.usb_path and path == board.usb_path)
        same_serial = bool(board.serial_number and serial == board.serial_number)
        same_port = p.device.upper() == board.port.upper()
        if same_path or same_serial or same_port:
            ranked.append((0 if same_path and same_serial else 1 if same_path else 2 if same_serial else 3, p.device))
    return list(dict.fromkeys(port for _, port in sorted(ranked)))


def baud_steps(baud):
    speed=int(baud)
    ladder=(460800,230400,115200) if speed>=115200 else (57600,38400,9600)
    steps=[speed]+[b for b in ladder if b<speed]
    return tuple(steps+[steps[-1]])


MODE_LABELS = {
    'Standard': 'Standard — Stub Flasher',
    'Compatibility': 'Compatibility — ROM 직접 기록',
    'Auto': 'Auto — Stub 실패 시 ROM 전환',
}


def validate_mode(mode):
    if mode not in MODE_LABELS:
        raise ValueError('USB 업로드 모드를 선택하세요.')
    return mode


def attempt_plan(mode, baud):
    """Auto tries the chosen speed with Stub, then ROM at the same speed.
    Compatibility never uses a Stub; Standard never switches to ROM.
    """
    validate_mode(mode)
    speeds = baud_steps(baud)
    if mode == 'Auto':
        return (('Standard', int(baud)),) + tuple(('Compatibility', b) for b in speeds)
    return tuple((mode, b) for b in speeds)


def _write_parts(port, parts, baud, timeout, *, mode='Standard'):
    validate_mode(mode)
    if mode == 'Auto':
        raise ValueError('Auto는 구체적인 기록 모드로 변환해야 합니다.')
    args = ['--chip', 'esp32s3', '--port', port, '--baud', str(baud),
            '--before', 'no-reset', '--after',
            'no-reset' if mode == 'Compatibility' else 'no-reset-stub']
    if mode == 'Compatibility':
        args.append('--no-stub')
        # ROM transfers may be slower; budget for full uncompressed data.
        size = sum(Path(path).stat().st_size for _, path in parts)
        timeout = max(timeout, int(120 + 30 * size / baud))
    args.append('write-flash')
    compression=advanced.current().compression
    if compression!='Default': args.append('--compress' if compression=='ON' else '--no-compress')
    if baud<115200:
        size=sum(Path(path).stat().st_size for _,path in parts)
        timeout=max(timeout,int(120+30*size/baud))
    for offset, path in parts:
        args.extend((hex(offset), str(path)))
    return core.run_cmd(core.esptool_cmd(*args), timeout)


def flash_id(port, timeout=90):
    return core.run_cmd(core.esptool_cmd('--chip','esp32s3','--port',port,'--baud','115200',
                        '--before','no-reset','--after','no-reset','--no-stub','flash-id'),timeout)


def diagnose_flash(board,log):
    for port in candidate_ports(board):
        with port_lock(port):
            actual=core.read_mac_from_rom(port,before='default-reset',require_rom=True).upper()
            if actual!=board.mac.upper():
                log(f'{port}: MAC 불일치 — 진단 제외');continue
            if port not in candidate_ports(board): raise RuntimeError('USB 재인식: 진단 중단')
            active=usb_timeout.current()
            output=flash_id(port,active[0].mac if active else 90)
            log(f'{port} / {actual} Flash ID (읽기 전용)\n{output}')
            size=advanced.size_from_flash_id(output)
            log(f'감지 Flash 용량: {size:,} bytes / {size/1048576:g} MiB. 물리 신호/전체 섹터 정상 여부는 미검증.')
            return output
    raise RuntimeError('동일 MAC의 보드를 찾지 못했습니다.')


def _verify_app(port, parts, baud, timeout, *, mode):
    args=['--chip','esp32s3','--port',port,'--baud',str(baud),'--before','no-reset','--after',
          'no-reset' if mode=='Compatibility' else 'no-reset-stub']
    if mode=='Compatibility':args.append('--no-stub')
    args.append('verify-flash')
    for offset,path in parts:args.extend((hex(offset),str(path)))
    return core.run_cmd(core.esptool_cmd(*args),timeout)


def verified_flash(board,image,nvs_path,nvs_offset,baud,log,*,mode='Standard',timeout=360,pause=time.sleep,recovery=None):
    if image is not None and advanced.current().chunk_kib:
        with tempfile.TemporaryDirectory(prefix='erack_chunks_') as temp:
            stages,capacity=advanced.split_plan(image,((nvs_offset,nvs_path),),temp,advanced.current().chunk_kib)
            log(f'앱 분할 기록: {advanced.current().chunk_kib} KiB / {len(stages)}단계 / 필요 Flash 범위 {capacity:#x}. 성공한 단계는 이번 작업 내에서만 재사용.')
            return _verified_flash(board,image,nvs_path,nvs_offset,baud,log,mode=mode,timeout=timeout,pause=pause,recovery=recovery,split=(stages,capacity))
    return _verified_flash(board,image,nvs_path,nvs_offset,baud,log,mode=mode,timeout=timeout,pause=pause,recovery=recovery)


def _verified_flash(board, image, nvs_path: Path, nvs_offset: int, baud: int,
                   log: Callable[[str], None], *, mode='Standard', timeout=360, pause=time.sleep, recovery=None, split=None):
    """Retry only transient USB errors; check actual MAC before every write.

    image=None is NVS-only. Merged images keep NVS last and recheck MAC for both
    writes. The original requested board identity is retained throughout retries.
    """
    validate_mode(mode)
    if not core.MAC_PATTERN.fullmatch(board.mac):
        raise ValueError('유효한 MAC이 필요합니다.')
    expected = board.mac.upper()
    nvs = ((nvs_offset, nvs_path),)
    if image is None:
        stages = [nvs]
    elif len(image.parts) == 1 and image.parts[0][0] == 0:
        stages = [image.parts, nvs]
    else:
        stages = [image.parts + nvs]
    active = usb_timeout.current()
    if active: timeout = active[0].nvs if image is None else active[0].upload
    active_mode = mode
    stage_rows=split[0] if split else [('기존 기록',p,False) for p in stages]
    for stage_no, (stage_label,parts,verify_only) in enumerate(stage_rows, 1):
        stage_timeout = active[0].nvs if active and parts == nvs else timeout
        last = '포트를 찾지 못했습니다.'
        plan = list(attempt_plan(active_mode, baud))
        if split: log(f'분할 단계 {stage_no}/{len(stage_rows)}: {stage_label}')
        for attempt, (write_mode, speed) in enumerate(plan, 1):
            if attempt > 1:
                pause(1.0)
            candidates = candidate_ports(board)
            log(f'{expected} 단계 {stage_no}/{len(stage_rows)} · 시도 {attempt} · {write_mode} · {speed} baud · 후보 {", ".join(candidates) or "없음"}')
            mismatches = []
            transport_failure = False
            completed = False
            for port in candidates:
                with port_lock(port):
                    try:
                        if port not in candidate_ports(board):
                            raise RuntimeError('포트를 찾지 못했습니다 (USB 재인식 중)')
                        # A previous Stub may still be in RAM. Force a ROM reset
                        # for Compatibility before identifying the chip and writing.
                        if write_mode == 'Compatibility' or split:
                            actual = core.read_mac_from_rom(port, before='default-reset', require_rom=True).upper()
                        else:
                            actual = core.verify_rom_mac(port).upper()
                        if actual != expected:
                            mismatches.append(f'{port}: {actual}')
                            log(f'{port}: MAC 불일치 (기대 {expected}, 실제 {actual}) — 쓰기 금지')
                            continue
                        if port not in candidate_ports(board):
                            raise RuntimeError('포트를 찾지 못했습니다 (MAC 검증 후 USB 재인식)')
                        if recovery is not None:
                            recovery.bind_verified(port)
                        if split and stage_no==1:
                            result=flash_id(port,active[0].mac if active else 90)
                            log(f'{port}: Flash ID 사전 검사\n{result}')
                            if advanced.size_from_flash_id(result)<split[1]:
                                raise ValueError('실제 Flash 용량이 파티션/기록 범위보다 작습니다. 쓰기 중단.')
                        if verify_only:
                            output=_verify_app(port,parts,speed,stage_timeout,mode=write_mode)
                        elif write_mode == 'Compatibility':
                            output = _write_parts(port, parts, speed, stage_timeout, mode=write_mode)
                            if mode == 'Auto':
                                active_mode = 'Compatibility'
                        else:
                            output = _write_parts(port, parts, speed, stage_timeout)
                        log(f'{port}: {write_mode} / {speed} baud esptool 쓰기/검증 완료\n{output}')
                        board.port = port
                        if split: baud=speed
                        completed = True
                        break
                    except Exception as exc:
                        last = error_text(exc)
                        log(f'{port}: {write_mode} / {speed} baud 실패\n{last}')
                        if not is_transport_error(exc):
                            raise
                        transport_failure = True
                        if recovery is not None:
                            ready = recovery.on_error(port, exc)
                            if ready is not None:
                                board.port = ready.port
                                # Even the final planned attempt gets one post-restart trial.
                                if attempt == len(plan):
                                    plan.append(('Compatibility' if mode == 'Auto' else write_mode, min(speed,115200)))
                                log(f'{ready.port}: 장치 재인식 후 다음 시도에서 MAC 재검증 (실제 통신 미확인)')
                        if mode == 'Auto' and write_mode == 'Standard':
                            log('Auto: Stub 통신 실패 → ROM 직접 기록으로 전환 (MAC 재검증)')
                        # A write may have partially completed; use the same
                        # stage from the beginning after re-enumeration.
                        break
            if completed:
                break
            if mismatches and not transport_failure:
                raise RuntimeError(f'MAC 불일치: 기대 {expected}, 확인 {", ".join(mismatches)}. 쓰기 중단.')
        else:
            raise RuntimeError(f'{expected}: USB 재시도 모두 실패. {last[-1200:]}')
    return f'{board.port}: 펌웨어/NVS 요청 영역 쓰기 및 esptool 검증 완료'
