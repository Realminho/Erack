"""Backend for the E-Rack ESP32-S3 production flasher.

No hardware is opened on import. esptool is invoked as a subprocess (the official
Espressif tool). The serial commissioning protocol lives in the adapted .ino.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import csv
import datetime as dt
import hashlib
import ipaddress
import json
import re
import shutil
import subprocess
import sys
import time
import usb_timeout
from typing import Callable, Optional

VALID_ID = re.compile(r"^[A-Z0-9_-]{1,64}$")
MAC_PATTERN = re.compile(r"(?<![A-F0-9])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![A-F0-9])")
REPLY_PATTERN = re.compile(r"@ERACK (INFO|OK) MAC=((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}) ERACK=([A-Z0-9_-]{1,64}) LOC=([A-Z0-9_-]{1,64}) MODE=(\d+)")


@dataclass
class Board:
    port: str
    mac: str
    usb_path: str = ""
    serial_number: str = ""
    location_code: str = ""
    status: str = "검색됨"


@dataclass(frozen=True)
class FlashImage:
    parts: tuple[tuple[int, Path], ...]
    description: str


@dataclass
class Result:
    board: Board
    erack_id: str
    status: str
    detail: str
    firmware_ok: bool = False
    config_ok: bool = False


def validate_id(value: str) -> bool:
    return bool(VALID_ID.fullmatch(value))


def validate_location(value: str) -> bool:
    return validate_id(value) and len(value)<=64 and bool(re.fullmatch(r'[A-Z0-9_-]+-F[1-3]-C[1-4]', value))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def source_broker_values(source: Path) -> dict[str, str]:
    """Report the three independent broker defaults. Never pretend legacy is WCS."""
    if Path(source).suffix.lower() != '.ino':
        return {}
    code = Path(source).read_text(encoding='utf-8-sig')
    patterns = {
        'wcs_initial': r'static\s+String\s+rackWcsBroker\s*=\s*"([^"]+)"',
        'wcs_preferences_default': r'prefs\.getString\s*\(\s*"wcsBroker"\s*,\s*"([^"]+)"\s*\)',
        'legacy_mqtt': r'\bMQTT_BROKER\s*=\s*"([^"]+)"',
        'wcs_port_initial': r'\brackWcsPort\s*=\s*(\d+)\s*;',
        'wcs_port_preferences_default': r'prefs\.getUShort\s*\(\s*"wcsPort"\s*,\s*(\d+)\s*\)',
    }
    result = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, code)
        if match:
            result[key] = match.group(1)
    return result


def validate_broker(ip: str, port: int) -> tuple[str, int]:
    try:
        value = str(ipaddress.IPv4Address(ip.strip()))
    except ipaddress.AddressValueError as exc:
        raise ValueError('WCS Broker는 올바른 IPv4 주소여야 합니다: ' + ip) from exc
    if not (1 <= int(port) <= 65535):
        raise ValueError('WCS Broker 포트는 1~65535 사이여야 합니다.')
    return value, int(port)


def make_locations(rack_code: str, floors: int, columns: int) -> list[str]:
    if not validate_id(rack_code) or len(rack_code)>58 or not (1 <= floors <= 3 and 1 <= columns <= 4):
        raise ValueError("WCS 사양: 최대 3층 × 4열, Location Code 64자 이하")
    return [f"{rack_code}-F{f}-C{c}" for f in range(1, floors+1) for c in range(1, columns+1)]


def short_error(output: str) -> str:
    lines = [x.strip() for x in output.splitlines() if x.strip()]
    return " | ".join(lines[-5:])[-1200:]


class CommandFailure(RuntimeError):
    def __init__(self, returncode: int, output: str):
        self.output = output
        super().__init__(f"종료 코드 {returncode}: {short_error(output)}")


def run_cmd(args: list[str], timeout: int, callback: Callable[[str], None] | None = None) -> str:
    opts = {}
    if sys.platform == 'win32':
        opts['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    active = usb_timeout.current()
    if active and args[1:3] == ['-m', 'esptool']:
        settings, log, label = active
        out = usb_timeout.run_monitored(args, timeout, opts, settings, log, label, CommandFailure)
        if callback: callback(out)
        return out
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding='utf-8', errors='replace',
                            timeout=timeout, **opts)
    out = result.stdout or ""
    if callback:
        callback(out)
    if result.returncode:
        raise CommandFailure(result.returncode, out)
    return out


def esptool_cmd(*more: str) -> list[str]:
    from usb_advanced import current
    return [current().executable(), '-m', 'esptool', *more]


def detect_mac_from_esptool(output: str) -> str | None:
    # Never extract an arbitrary MAC from a generic log line.
    for line in output.splitlines():
        if ('mac' in line.lower()) and (match := MAC_PATTERN.search(line)):
            return match.group(0).upper()
    return None


def probe_application_serial(port: str, timeout: float = 2.5) -> dict | None:
    """Identify previously flashed firmware without resetting the MCU."""
    import serial
    stop = time.monotonic() + timeout
    try:
        ser = serial.Serial(port=None, baudrate=115200, timeout=0.18, write_timeout=1)
        ser.dtr = False
        ser.rts = False
        ser.port = port
        ser.open()
        with ser:
            next_write = 0.0
            while time.monotonic() < stop:
                if time.monotonic() >= next_write:
                    ser.write(b'@ERACK GET\n')
                    next_write = time.monotonic() + 0.7
                line = ser.readline().decode('utf-8', 'replace').strip()
                match = REPLY_PATTERN.search(line)
                if match and match.group(1) == 'INFO':
                    return {'mac': match.group(2).upper(), 'erack_id': match.group(3),
                            'location': match.group(4), 'mode': int(match.group(5))}
    except (OSError, serial.SerialException):
        return None
    return None


def read_mac_from_rom(port: str, timeout: int = 25, before: str = 'default-reset', *, require_rom: bool = False) -> str:
    # Keep chip in ROM after reading: GPIO19/20 may be repurposed by the app,
    # making the native USB CDC port vanish after a normal app reset.
    active = usb_timeout.current()
    if active: timeout = active[0].mac
    out = run_cmd(esptool_cmd('--chip', 'esp32s3', '--port', port, '--baud', '115200',
                               '--before', before, '--after', 'no-reset', '--no-stub', 'read-mac'), timeout)
    if require_rom and re.search(r'stub(?: flasher)? (?:is already running|already running|is running|running)|staying in flasher stub', out, re.I):
        raise RuntimeError('ROM 재진입 실패: Stub이 아직 실행 중입니다. BOOT+RESET 후 재시도하세요. ' + short_error(out))
    mac = detect_mac_from_esptool(out)
    if not mac:
        raise RuntimeError('esptool에서 ESP32-S3 MAC을 읽지 못했습니다. ' + short_error(out))
    return mac


def verify_rom_mac(port: str) -> str:
    """Prefer a ROM that's already idle after scan; otherwise enter ROM.
    This avoids rebooting a native-USB board into an app that reuses USB pins.
    """
    try:
        return read_mac_from_rom(port, timeout=9, before='no-reset')
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        # A Windows transport failure is not simply a chip left out of ROM mode.
        # Preserve the actual error for the device recovery layer rather than
        # immediately spending another full serial-write timeout on the same handle.
        from usb_device_health import classify
        if sys.platform == "win32" and classify(exc):
            raise
        return read_mac_from_rom(port, timeout=25, before='default-reset')


def list_serial_devices():
    from serial.tools import list_ports
    return list(list_ports.comports())


def scan_one(port_info) -> Board:
    port = port_info.device
    usb_path = port_info.location or ""
    serial_number = port_info.serial_number or ""
    active = usb_timeout.current()
    started = time.monotonic()
    if active: active[1](f'{port}: 기존 펌웨어 시리얼 조회 시작 (ROM 전 단계)')
    app = probe_application_serial(port)
    if active: active[1](f'{port}: 기존 펌웨어 조회 {time.monotonic()-started:.1f}s / {"성공" if app else "응답 없음 → ROM MAC 조회"}')
    if app:
        mac = app['mac']
    else:
        mac = read_mac_from_rom(port)
    return Board(port=port, mac=mac, usb_path=usb_path,
                 serial_number=serial_number, status='검색됨')


def lookup_usb_port(board: Board) -> list[str]:
    """Only offer ports on the *same physical USB path* or the original port.
    The app replies with its MAC; we always verify it before writing config.
    """
    ports = list_serial_devices()
    matches = []
    if board.usb_path:
        for p in ports:
            if p.location == board.usb_path:
                matches.append(p.device)
    # Same COM path is a fallback, still MAC-verified prior to SET.
    for p in ports:
        if p.device == board.port and p.device not in matches:
            matches.append(p.device)
    return matches


def send_config(board: Board, erack_id: str, location_code: str,
                timeout: float = 40.0) -> str:
    """GET -> exact MAC match -> SET -> NVS readback ACK with exact values.

    This deliberately refuses to send a SET if the received MAC differs.
    """
    if not validate_id(erack_id) or not validate_location(location_code):
        raise ValueError("WCS Location Code 형식 오류: R001-F1-C1 (3층 × 4열)")
    import serial
    expected_mac = board.mac.upper()
    deadline = time.monotonic() + timeout
    last_error = '보드에서 @ERACK GET 응답이 없습니다. USB CDC/부팅 및 COM 포트를 확인하세요.'
    while time.monotonic() < deadline:
        for port in lookup_usb_port(board):
            try:
                ser = serial.Serial(port=None, baudrate=115200, timeout=.25, write_timeout=1)
                ser.dtr = False
                ser.rts = False
                ser.port = port
                ser.open()
                with ser:
                    # The display startup on this firmware can take a few seconds.
                    ready = time.monotonic() + min(5., max(0., deadline-time.monotonic()))
                    next_write = 0.
                    info = None
                    while time.monotonic() < ready:
                        if time.monotonic() >= next_write:
                            ser.write(b'@ERACK GET\n')
                            next_write = time.monotonic()+.6
                        line = ser.readline().decode('utf-8','replace').strip()
                        m = REPLY_PATTERN.search(line)
                        if m and m.group(1) == 'INFO':
                            info = m
                            break
                    if info is None:
                        continue
                    found_mac = info.group(2).upper()
                    if found_mac != expected_mac:
                        last_error = f'MAC 불일치: 기대 {expected_mac}, 연결 {found_mac} ({port})'
                        continue
                    ser.write(f'@ERACK SET {erack_id} {location_code}\n'.encode('ascii'))
                    ack_deadline = min(deadline, time.monotonic()+8)
                    while time.monotonic() < ack_deadline:
                        line = ser.readline().decode('utf-8', 'replace').strip()
                        if '@ERACK ERR' in line:
                            raise RuntimeError(line)
                        m = REPLY_PATTERN.search(line)
                        if m and m.group(1) == 'OK':
                            if (m.group(2).upper() == expected_mac and m.group(3) == erack_id and
                                m.group(4) == location_code and m.group(5) == '2'):
                                return f'NVS 확인 완료 ({port}), 재부팅 예약'
                            raise RuntimeError('보드의 설정 저장 응답이 요청값과 다릅니다: ' + line)
                    last_error = f'@ERACK SET 저장 확인 응답 없음 ({port})'
            except (OSError, serial.SerialException) as ex:
                last_error = f'시리얼 통신 오류 ({port}): {ex}'
        time.sleep(.6)
    raise RuntimeError(last_error)


def locate_boot_app0() -> Path | None:
    bases = []
    if sys.platform == 'win32':
        from os import environ
        if environ.get('LOCALAPPDATA'):
            bases.append(Path(environ['LOCALAPPDATA'])/'Arduino15')
        if environ.get('APPDATA'):
            bases.append(Path(environ['APPDATA'])/'Arduino15')
    bases.extend([Path.home()/'.arduino15', Path.home()/'Library'/'Arduino15'])
    possible = []
    for base in bases:
        possible.extend(base.glob('packages/esp32/hardware/esp32/*/tools/partitions/boot_app0.bin'))
    return sorted(possible, reverse=True)[0] if possible else None


def find_flash_image(source: Path) -> FlashImage:
    """Avoid blindly using a huge padded .merged.bin when segment files exist."""
    source = Path(source)
    if source.name.endswith('.ino'):
        raise ValueError('.ino는 먼저 컴파일해야 합니다.')
    if not source.is_file():
        raise FileNotFoundError(source)
    if source.name.endswith('.merged.bin'):
        return FlashImage(((0, source),), f'병합 BIN ({source.stat().st_size / 1048576:.1f} MiB)')
    if not source.name.endswith('.bin'):
        raise ValueError('BIN 펌웨어 파일만 선택할 수 있습니다.')
    # Arduino CLI output commonly names it <sketch>.ino.bin
    if source.name.endswith('.ino.bin'):
        stem = source.name[:-len('.bin')]
        boot = source.with_name(stem+'.bootloader.bin')
        part = source.with_name(stem+'.partitions.bin')
        app0 = locate_boot_app0()
        if boot.is_file() and part.is_file() and app0 and app0.is_file():
            return FlashImage(((0,boot),(0x8000,part),(0xe000,app0),(0x10000,source)),
                              '분할 BIN (빠른 업로드 / NVS 기존값 보존)')
        merged = source.with_name(stem+'.merged.bin')
        if merged.is_file():
            return FlashImage(((0,merged),), '병합 BIN (필수 분할 파일 누락)')
    raise ValueError('스케치 단독 .bin만으로는 부트로더/파티션을 복원할 수 없습니다. '
                     '.merged.bin 또는 .ino 컴파일 결과 전체가 필요합니다.')


# Some supplied E-Rack sketches contain one known, accidentally line-broken
# Serial.println string. Fix ONLY that exact sequence in the temporary build
# copy. The user-selected source file is never modified.
ERACK_BROKEN_SERIAL = (
    '  Serial.println("[SERIAL] lcdtest | lcd 0..6 | qtytest | qtystatus | '
    'wcsstatus | status | hbstatus | hbtest | hbtestoff | help\n'
    '[WiFi UI] MAIN > SETTINGS > WIFI CONFIG to scan, enter password and JOIN");'
)
ERACK_FIXED_SERIAL = (
    '  Serial.println("[SERIAL] lcdtest | lcd 0..6 | qtytest | qtystatus | '
    'wcsstatus | status | hbstatus | hbtest | hbtestoff | help");\n'
    '  Serial.println("[WiFi UI] MAIN > SETTINGS > WIFI CONFIG to scan, enter password and JOIN");'
)


def repair_known_serial_literal(source: str) -> tuple[str, bool]:
    """Return repaired source; do not guess how to fix unrelated syntax errors."""
    if ERACK_BROKEN_SERIAL not in source:
        return source, False
    return source.replace(ERACK_BROKEN_SERIAL, ERACK_FIXED_SERIAL), True


def compile_sketch(ino_file: Path, fqbn: str, cli_path: str,
                   output_dir: Path, log: Callable[[str], None] | None = None,
                   extra_source_dir: Path | None = None, enable_ota: bool = False, firmware_version: str = "1.9.0") -> FlashImage:
    ino_file = Path(ino_file).resolve()
    if not ino_file.is_file() or ino_file.suffix.lower() != '.ino':
        raise ValueError('유효한 .ino 파일을 선택하세요.')
    if not fqbn.strip().startswith('esp32:esp32:esp32s3'):
        raise ValueError('FQBN은 esp32:esp32:esp32s3... 형식이어야 합니다.')
    source_folder = ino_file.parent
    output_dir = Path(output_dir).resolve()
    if ino_file.is_relative_to(output_dir):
        raise ValueError('선택한 원본 .ino가 임시 빌드 폴더 안에 있습니다. 실제 프로젝트의 .ino를 선택하세요.')
    selected_hash = sha256_file(ino_file)
    if output_dir.exists():
        shutil.rmtree(output_dir)  # Never reuse a previous compiled .bin.
    output_dir.mkdir(parents=True, exist_ok=True)
    # Never change the original sketch; stage a copy if it needs the one exact
    # recognized malformed Serial.println literal corrected before compiling.
    original_code = ino_file.read_text(encoding='utf-8-sig')
    _, known_syntax_issue = repair_known_serial_literal(original_code)
    from sketch_type_repair import relocate_types, stage_type_header
    _, detected_types_header = relocate_types(original_code)
    needs_type_repair = detected_types_header is not None
    # Arduino CLI requires the sketch folder name to match the main .ino.
    # Stage a copy of sketches selected by the user from arbitrary folders.
    if enable_ota or source_folder.name != ino_file.stem or extra_source_dir is not None or known_syntax_issue or needs_type_repair:
        stage = output_dir / 'sketch_source' / ino_file.stem
        if stage.exists():
            shutil.rmtree(stage)  # remove stale sources from earlier compiles
        stage.mkdir(parents=True, exist_ok=True)
        for path in source_folder.iterdir():
            if path.is_file() and path.suffix.lower() in {'.ino','.h','.hpp','.c','.cc','.cpp','.s'}:
                shutil.copy2(path,stage / path.name)
        if (source_folder/'src').is_dir():
            shutil.copytree(source_folder/'src',stage/'src',dirs_exist_ok=True)
        if extra_source_dir is not None:
            extra_source_dir = Path(extra_source_dir).resolve()
            if not extra_source_dir.is_dir():
                raise ValueError('추가 헤더 폴더를 찾을 수 없습니다: ' + str(extra_source_dir))
            for path in extra_source_dir.iterdir():
                if path.is_file() and path.suffix.lower() in {'.h','.hpp','.c','.cc','.cpp'}:
                    destination = stage / path.name
                    if destination.exists() and destination.read_bytes() != path.read_bytes():
                        raise ValueError(f'동일 이름의 소스 충돌: {path.name}. 원본 스케치와 추가 폴더를 확인하세요.')
                    shutil.copy2(path, destination)
            if (extra_source_dir/'src').is_dir():
                for path in (extra_source_dir/'src').rglob('*'):
                    if path.is_file() and path.suffix.lower() in {'.h','.hpp','.c','.cc','.cpp'}:
                        relative = path.relative_to(extra_source_dir/'src')
                        destination = stage / 'src' / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        if destination.exists() and destination.read_bytes() != path.read_bytes():
                            raise ValueError(f'동일 이름의 소스 충돌: {relative}. 추가 폴더를 확인하세요.')
                        shutil.copy2(path, destination)
        source_folder = stage
        if known_syntax_issue:
            staged_file = stage / ino_file.name
            fixed_source, repaired = repair_known_serial_literal(staged_file.read_text(encoding='utf-8-sig'))
            if not repaired:
                raise RuntimeError('알려진 문자열 수정 대상이 임시 스케치에서 사라졌습니다.')
            staged_file.write_text(fixed_source, encoding='utf-8')
            (output_dir / 'source_patch_notice.txt').write_text(
                'Known Serial.println line break repaired in staging copy only. Original file unchanged.\n',
                encoding='utf-8')
    compiled_source = source_folder / ino_file.name
    expected_stage, _ = repair_known_serial_literal(original_code)
    if enable_ota:
        from ota_patch import add_ota_to_sketch, stage_ota_headers
        expected_stage, ota_injected = add_ota_to_sketch(expected_stage, firmware_version)
        stage_ota_headers(source_folder, Path(__file__).resolve().parent)
        (output_dir/'ota_instrumentation.txt').write_text(
            'OTA hooks injected into staged sketch; original .ino unchanged.\n' if ota_injected
            else 'Selected sketch already contains OTA hooks.\n', encoding='utf-8')
    # Arduino CLI auto-generates prototypes BEFORE the .ino's custom type
    # declarations; move eight E-Rack types into a header referenced before
    # the generated prototypes.  Only the temporary compilation copy changes.
    expected_stage = stage_type_header(expected_stage, source_folder)
    if compiled_source.read_text(encoding='utf-8-sig') != expected_stage:
        if source_folder == ino_file.parent:
            raise RuntimeError('원본 스케치를 직접 수정하지 않기 위해 작업을 중단합니다.')
        compiled_source.write_text(expected_stage, encoding='utf-8')
    if compiled_source.read_text(encoding='utf-8-sig') != expected_stage:
        raise RuntimeError('선택한 .ino와 임시 컴파일 파일의 내용이 일치하지 않습니다. 업로드를 중단합니다.')
    if sha256_file(ino_file) != selected_hash:
        raise RuntimeError('컴파일 준비 중 원본 .ino가 변경됐습니다. 다시 시도하세요.')
    cmd = [cli_path, 'compile', '--fqbn', fqbn, '--output-dir', str(output_dir),
           '--export-binaries', str(source_folder)]
    # Save the COMPLETE Arduino CLI output. The last few summary lines
    # (e.g. WiFi / Networking / exit status 1) are not the actual error.
    compile_log = output_dir / 'arduino_compile.log'

    def save_compile_log(output: str) -> None:
        compile_log.write_text(output, encoding='utf-8', errors='replace')
        if log:
            log(output)

    try:
        out = run_cmd(cmd, timeout=900, callback=save_compile_log)
    except RuntimeError as exc:
        output = compile_log.read_text(encoding='utf-8', errors='replace') if compile_log.exists() else ''
        clean = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', output)
        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        error_pattern = re.compile(r'(fatal error:|(?<!exit status )error:|undefined reference|no such file or directory|not found|multiple definition|collect2: error)', re.I)
        matches = [line for line in lines if error_pattern.search(line)]
        details = '\n'.join(matches[:8] if matches else lines[-18:])
        raise RuntimeError('Arduino 컴파일 실패. 실제 오류:\n'
                           + (details or str(exc))
                           + '\n\n전체 컴파일 로그: ' + str(compile_log)) from exc
    if sha256_file(ino_file) != selected_hash:
        raise RuntimeError('컴파일 도중 원본 .ino가 변경됐습니다. 이 펌웨어를 업로드하지 않습니다.')
    provenance = {
        'ota_enabled': enable_ota, 'fwVersion': firmware_version if enable_ota else None,
        'selected_ino': str(ino_file), 'selected_sha256': selected_hash,
        'compiled_ino': str(compiled_source), 'compiled_sha256': sha256_file(compiled_source),
        'fqbn': fqbn, 'broker_defaults_in_selected_ino': source_broker_values(ino_file),
        'compiled_at': dt.datetime.now().astimezone().isoformat(timespec='seconds'),
    }
    bins = list(output_dir.glob('*.ino.bin'))
    if not bins:
        bins = list(source_folder.glob('build/*/*.ino.bin'))
    if not bins:
        merged = list(output_dir.glob('*.merged.bin'))
        if not merged:
            raise RuntimeError('컴파일은 성공했지만 펌웨어 BIN이 생성되지 않았습니다: ' + short_error(out))
        image = find_flash_image(merged[0])
    else:
        image = find_flash_image(bins[0])
    provenance['bin_parts'] = [{'offset': hex(off), 'file': str(binpath),
                                'sha256': sha256_file(binpath)} for off, binpath in image.parts]
    if enable_ota:
        verify_ota_partition(image)
    (output_dir/'firmware_provenance.json').write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2), encoding='utf-8')
    return image


def flash_board(board: Board, image: FlashImage, baud: int = 460800, timeout: int = 300) -> str:
    # USB-native ESP32-S3 can disappear from Windows during an RTS reset.
    # Leave the ROM/stub active; the operator resets only after flash verification.
    args = ['--chip','esp32s3','--port',board.port,'--baud',str(baud),
            '--after','no-reset-stub','write-flash']
    for offset, path in image.parts:
        args.extend((hex(offset),str(path)))
    out = run_cmd(esptool_cmd(*args), timeout=timeout)
    return short_error(out)


CSV_FIELDS = ['timestamp', 'mac', 'port', 'usb_path', 'erack_id',
              'location_code', 'status', 'firmware_ok', 'config_ok', 'detail']


def append_record(path: Path, result: Result) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.is_file() and path.stat().st_size > 0
    with path.open('a', encoding='utf-8-sig' if not existing else 'utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if not existing:
            writer.writeheader()
        writer.writerow({'timestamp': dt.datetime.now().astimezone().isoformat(timespec='seconds'),
                         'mac': result.board.mac, 'port': result.board.port,
                         'usb_path': result.board.usb_path, 'erack_id': result.erack_id,
                         'location_code': result.board.location_code, 'status': result.status,
                         'firmware_ok': result.firmware_ok, 'config_ok': result.config_ok,
                         'detail': result.detail})


def registry_conflicts(csv_path: Path, pairs: list[tuple[str,str]], allow_reassign=False,
                       *, erack_id: str, registry_records=()) -> list[str]:
    """Check ownership by full rack/location, and physical MAC across racks.

    Replay successful USB history; current MAC registry (including inactive
    records) supersedes USB history for those MACs after OTA moves/replacements.
    """
    if allow_reassign:
        return []
    by_mac = {}
    by_identity = {}
    if csv_path.exists():
        with csv_path.open('r', encoding='utf-8-sig', newline='') as f:
            for rec in csv.DictReader(f):
                if rec.get('config_ok') != 'True':
                    continue
                mac = rec.get('mac', '').strip().upper()
                rack = rec.get('erack_id', '').strip()
                loc = rec.get('location_code', '').strip()
                if not (mac and rack and loc):
                    continue
                ident = (rack, loc)
                prior_mac = by_identity.pop(ident, None)
                prior_ident = by_mac.pop(mac, None)
                if prior_mac: by_mac.pop(prior_mac, None)
                if prior_ident: by_identity.pop(prior_ident, None)
                by_mac[mac] = ident
                by_identity[ident] = mac
    # Remove old CSV ownership for every known MAC before applying the current
    # registry snapshot. Keep multiple conflicting owners visible (fail safe).
    records = list(registry_records)
    for rec in records:
        by_mac.pop(str(rec.get('mac', '')).upper(), None)
    for rec in records:
        mac = str(rec.get('mac', '')).upper()
        rack, loc = rec.get('erack'), rec.get('location')
        if rec.get('active') and mac and rack and loc:
            by_mac[mac] = (rack, loc)
    owners = {}
    for mac, ident in by_mac.items():
        owners.setdefault(ident, set()).add(mac)
    errors = []
    for mac, loc in pairs:
        mac = mac.strip().upper()
        ident = (erack_id, loc)
        label = '/'.join(ident)
        if mac in by_mac and by_mac[mac] != ident:
            errors.append(f'{mac}: 이전에는 {"/".join(by_mac[mac])}로 등록됨, 현재 {label}')
        for other in sorted(owners.get(ident, set()) - {mac}):
            errors.append(f'{label}: 이미 다른 MAC {other}로 등록됨')
    return errors

# ---------------- Factory provisioning without app-side USB ---------------
# This is the DEFAULT provisioning path. It works even when GPIO19/20 are used
# as sensor inputs and therefore the flashed app cannot keep native USB alive.

def parse_nvs_partition(partition_binary: bytes) -> tuple[int, int]:
    """Parse an Espressif partition table and return (offset,size) of data/NVS.
    Entry size is 32 bytes; 0x50AA little-endian magic. Never assume 0x9000.
    """
    import struct
    for pos in range(0, min(len(partition_binary),0xC00),32):
        entry=partition_binary[pos:pos+32]
        if len(entry)<32: break
        magic,ptype,subtype,offset,size=struct.unpack_from('<HBBII',entry)
        if magic==0xFFFF: break
        if magic!=0x50AA: continue
        label=entry[12:28].split(b'\x00',1)[0].decode('ascii','replace')
        if ptype==1 and subtype==2 and label=='nvs':
            if offset%4096 or size%4096 or size<0x3000:
                raise RuntimeError(f'NVS 파티션 크기/주소 오류: {offset:#x}, {size:#x}')
            return offset,size
    raise RuntimeError('펌웨어 파티션 테이블에서 data/nvs 파티션을 찾지 못했습니다.')


def get_nvs_partition(image: FlashImage) -> tuple[int,int]:
    for offset,path in image.parts:
        if offset==0x8000:
            return parse_nvs_partition(path.read_bytes())
    for offset,path in image.parts:
        if offset==0 and path.name.endswith('.merged.bin'):
            with path.open('rb') as f:
                f.seek(0x8000)
                return parse_nvs_partition(f.read(0xC00))
    raise RuntimeError('NVS 파티션 확인 불가. .ino에서 컴파일하거나 .merged.bin을 선택하세요.')


def make_nvs_binary(output: Path, erack_id: str, location_code: str,
                    nvs_size: int, broker_ip: str, broker_port: int,
                    wifi_ssid: str = "", wifi_pass: str = "", ota_secret: str = "") -> Path:
    """Generate a whole NVS partition using Espressif's official generator.
    This is for NEW FACTORY boards: previously saved preferences will be erased.
    """
    if not validate_id(erack_id) or not validate_location(location_code):
        raise ValueError('NVS에 저장할 eRackId / locationCode가 유효하지 않습니다.')
    broker_ip, broker_port = validate_broker(broker_ip, broker_port)
    if wifi_ssid:
        from provisioning import check_wifi
        check_wifi(wifi_ssid, wifi_pass)
    if ota_secret and not re.fullmatch(r'[0-9a-f]{64}',ota_secret):
        raise ValueError('OTA secret 형식 오류')
    from tempfile import TemporaryDirectory
    output=Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='erack_nvs_') as temp:
        csv_file=Path(temp)/'nvs.csv'
        with csv_file.open('w',newline='',encoding='utf-8') as f:
            w=csv.writer(f)
            w.writerow(['key','type','encoding','value'])
            w.writerow(['rackui','namespace','',''])
            w.writerow(['wcsRack','data','string',erack_id])
            w.writerow(['wcsLoc','data','string',location_code])
            w.writerow(['wcsBroker','data','string',broker_ip])
            w.writerow(['wcsPort','data','u16',str(broker_port)])
            w.writerow(['uiMode','data','u8','2'])
            if wifi_ssid:
                w.writerow(['erackwifi','namespace','',''])
                w.writerow(['ssid','data','string',wifi_ssid])
                w.writerow(['pass','data','string',wifi_pass])
            if ota_secret:
                w.writerow(['erackota','namespace','',''])
                w.writerow(['secret','data','string',ota_secret])
                w.writerow(['counter','data','u32','0'])
        run_cmd([sys.executable,'-m','esp_idf_nvs_partition_gen','generate',
                 str(csv_file),str(output),hex(nvs_size)],timeout=60)
    if not output.exists() or output.stat().st_size!=nvs_size:
        raise RuntimeError('NVS 생성 크기 불일치')
    return output


def flash_with_nvs(board: Board, image: FlashImage, erack_id: str,
                   baud: int, nvs_path: Path, nvs_offset: int,
                   timeout: int=360) -> str:
    """Flash app and per-board NVS. Hash verification is performed by esptool.
    All flash operations are restricted to the MAC-verified COM port.
    """
    # Previous MAC read has intentionally left this chip in download mode.
    options=['--chip','esp32s3','--port',board.port,'--baud',str(baud)]
    if len(image.parts)==1 and image.parts[0][0]==0:
        # Preserve native ROM USB instead of booting the app between writes.
        # A big merged file may contain 0xFF across NVS; write NVS last.
        run_cmd(esptool_cmd(*options,'--before','no-reset','--after','no-reset-stub',
                            'write-flash','0x0',str(image.parts[0][1])),timeout)
        out=run_cmd(esptool_cmd(*options,'--before','no-reset','--after','no-reset-stub',
                                'write-flash',hex(nvs_offset),str(nvs_path)),timeout)
    else:
        addresses=[]
        for offset,path in image.parts:
            addresses.extend([hex(offset),str(path)])
        addresses.extend([hex(nvs_offset),str(nvs_path)])
        out=run_cmd(esptool_cmd(*options,'--before','no-reset','--after','no-reset-stub',
                                'write-flash',*addresses),timeout)
    return short_error(out)


def verify_ota_partition(image: FlashImage) -> dict:
    """Fail before USB flashing when two OTA app slots won't fit this build."""
    import struct
    table=None
    for off,path in image.parts:
        if off==0x8000:
            table=path.read_bytes();break
        if off==0 and path.name.endswith('.merged.bin'):
            with path.open('rb') as f:
                f.seek(0x8000);table=f.read(0xC00)
            break
    if not table:
        raise RuntimeError('OTA 파티션 검사를 할 수 없습니다. 앱 BIN만으로는 불가하며 .ino 전체 컴파일이 필요합니다.')
    slots={}; otadata=False
    for i in range(0,min(len(table),0xC00),32):
        row=table[i:i+32]
        if len(row)<32: break
        magic,ptype,subtype,offset,size=struct.unpack_from('<HBBII',row)
        if magic==0xffff:break
        if magic!=0x50aa:continue
        if ptype==1 and subtype==0:otadata=True
        if ptype==0 and subtype in (0x10,0x11):slots[subtype]=size
    if not otadata or 0x10 not in slots or 0x11 not in slots:
        raise RuntimeError('현재 Partition Scheme에는 OTA 슬롯 2개와 otadata가 없습니다. Arduino 보드 옵션을 OTA 지원 파티션으로 변경하세요. Huge APP (No OTA)는 사용할 수 없습니다.')
    appfiles=[p for off,p in image.parts if off==0x10000]
    if appfiles and appfiles[0].stat().st_size>min(slots.values()):
        raise RuntimeError(f'펌웨어 {appfiles[0].stat().st_size:,}B > OTA 슬롯 {min(slots.values()):,}B. 더 큰 Flash/OTA 파티션이 필요합니다.')
    return {'slots':slots,'otadata':otadata}
