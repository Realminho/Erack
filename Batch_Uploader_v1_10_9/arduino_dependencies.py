"""Arduino CLI preflight / allowlisted dependency installation for E-Rack.

No Arduino tooling is executed at import. Dependencies that are not unambiguously
mapped to an Arduino Library Manager package are never installed automatically.
This is a static preflight; the Arduino compiler remains the final authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import re
import subprocess
import sys
from typing import Callable

# Exact header -> official Arduino Library Manager package. Never guess names.
KNOWN_LIBRARIES = {'PubSubClient.h': 'PubSubClient'}
CORE_HEADERS = frozenset({'Arduino.h', 'WiFi.h', 'Preferences.h', 'Wire.h', 'SPI.h',
                          'HardwareSerial.h', 'FS.h', 'SD.h', 'EEPROM.h', 'LittleFS.h',
                          'WiFiClient.h', 'WiFiClientSecure.h', 'HTTPClient.h',
                          'esp_mac.h', 'esp_err.h', 'esp_heap_caps.h', 'esp_cpu.h',
                          'esp_lcd_panel_ops.h', 'esp_lcd_panel_rgb.h',
                          # ESP32 Arduino core / built-in SDK headers (not extra libraries)
                          'Update.h', 'HTTPUpdate.h', 'ArduinoOTA.h', 'Print.h',
                          'Stream.h', 'IPAddress.h', 'Client.h', 'Server.h',
                          'WString.h', 'esp_ota_ops.h', 'esp_partition.h',
                          'esp_system.h', 'esp_app_desc.h', 'esp_http_client.h',
                          # Standard C/C++ runtime headers supplied by the toolchain.
                          'ctype.h', 'stdio.h', 'stdint.h', 'inttypes.h',
                          'stddef.h', 'stdlib.h', 'string.h', 'strings.h',
                          'stdbool.h', 'math.h', 'time.h', 'limits.h',
                          'stdarg.h', 'errno.h', 'assert.h', 'float.h',
                          'memory.h', 'wchar.h', 'wctype.h',
                          'algorithm', 'array', 'atomic', 'bitset', 'cmath',
                          'cctype', 'cerrno', 'cstdint', 'cstdio', 'cstdlib',
                          'cstring', 'ctime', 'deque', 'functional', 'iomanip',
                          'ios', 'iosfwd', 'iostream', 'iterator', 'limits',
                          'list', 'map', 'memory', 'mutex', 'new', 'numeric',
                          'optional', 'queue', 'set', 'sstream', 'stack',
                          'string', 'string_view', 'tuple', 'type_traits',
                          'unordered_map', 'unordered_set', 'utility', 'vector'})
CORE_PREFIXES = ('freertos/', 'driver/', 'soc/', 'hal/', 'esp_', 'lwip/',
                 'rom/', 'sdkconfig', 'mbedtls/', 'newlib/', 'sys/', 'netif/')
INCLUDE_RE = re.compile(r'^\s*#\s*include\s*([<"])([^">]+)[">]', re.M)
SOURCE_EXTS = {'.ino', '.h', '.hpp', '.c', '.cc', '.cpp'}


class DependencyError(RuntimeError):
    pass


@dataclass
class DependencyReport:
    sketch: Path
    cli: str
    fqbn: str
    config_user: Path | None = None
    config_data: Path | None = None
    installed: dict[str, str] = field(default_factory=dict)
    headers: list[str] = field(default_factory=list)
    builtin: list[str] = field(default_factory=list)
    local: list[str] = field(default_factory=list)
    library_ok: list[str] = field(default_factory=list)
    installable: dict[str, str] = field(default_factory=dict)
    missing_custom: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    installed_now: list[str] = field(default_factory=list)
    install_errors: list[str] = field(default_factory=list)
    cli_version: str = ''

    def summary(self) -> str:
        return (f'검사 {len(self.headers)}개 / 설치됨 {len(self.library_ok)}개 / '
                f'설치 필요 {len(self.installable)}개 / 전용 헤더 누락 {len(self.missing_custom)}개')

    def as_text(self) -> str:
        parts = ['E-Rack Arduino CLI 의존성 점검 결과', '-' * 54,
                 f'스케치: {self.sketch}', f'CLI: {self.cli}',
                 f'CLI 버전: {self.cli_version or "확인 불가"}',
                 f'FQBN: {self.fqbn}',
                 f'CLI 스케치북: {self.config_user or "확인 실패"}',
                 f'CLI 보드 패키지 폴더: {self.config_data or "확인 실패"}',
                 f'라이브러리 탐색 경로: {(self.config_user / "libraries") if self.config_user else "확인 실패"}',
                 '', self.summary(), '']
        groups = [('Arduino/ESP32 코어 헤더 (보드 패키지 제공)', self.builtin),
                  ('스케치/추가 폴더에 있는 헤더', self.local),
                  ('확인된 설치 라이브러리', self.library_ok),
                  ('자동 설치 가능한 누락 라이브러리', [f'{h} -> {lib}' for h, lib in self.installable.items()]),
                  ('누락된 전용/로컬 헤더', self.missing_custom),
                  ('직접 확인이 필요한 기타 헤더', self.unknown),
                  ('이번에 자동 설치된 라이브러리', self.installed_now),
                  ('주의/진단', self.warnings),
                  ('자동 설치 오류', self.install_errors)]
        for label, values in groups:
            parts.append(f'[{label}]')
            parts.extend('  - ' + x for x in values) if values else parts.append('  없음')
            parts.append('')
        parts += [
            '[컴파일 해결 팁]',
            'PubSubClient.h 오류: 이 GUI에서 「누락 라이브러리 자동 설치」를 실행하세요.',
            '설치했는데도 못 찾으면 위 CLI 스케치북/libraries 경로와 실제 설치 폴더를 대조하세요.',
            'Arduino IDE와 CLI는 다른 스케치북 경로를 사용할 수 있습니다.',
            'ctype.h, Update.h 같은 표준/ESP32 코어 헤더는 따로 다운로드하지 않습니다.',
            'ErackMqtt311.h는 프로젝트 자체 헤더입니다. 원래 프로젝트의 .h/.cpp를 스케치 폴더에 두거나',
            'GUI의 「추가 헤더 폴더」를 통해 헤더가 들어있는 폴더를 선택하세요.',
            '이 점검은 직접 #include와 현재 폴더만 검사합니다. 라이브러리 내부의 조건부 include는',
            '컴파일 후 오류로 추가 확인해야 합니다.',
        ]
        return '\n'.join(parts)


def _cli(args: list[str], timeout: int = 50) -> str:
    opts = {}
    if sys.platform == 'win32':
        opts['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=timeout, **opts)
    except FileNotFoundError as exc:
        raise DependencyError(f'Arduino CLI 실행 파일을 찾을 수 없습니다: {args[0]}. GUI의 CLI 경로를 확인하세요.') from exc
    except subprocess.TimeoutExpired as exc:
        raise DependencyError(f'Arduino CLI 응답 시간 초과: {args[1:4]}') from exc
    out = (p.stdout or '') + ('\n' + p.stderr if p.stderr else '')
    out = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', out)
    if p.returncode:
        raise DependencyError(f'CLI 종료 코드 {p.returncode}: {out[-1200:]}')
    return out


def _json(text: str) -> dict | list:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # A CLI may print advisory text before its JSON result.
        for sep in ('{', '['):
            start = text.find(sep)
            if start >= 0:
                try: return json.loads(text[start:])
                except json.JSONDecodeError: pass
        raise


def read_cli_config(cli: str) -> tuple[Path | None, Path | None, list[str]]:
    warnings = []
    try:
        cfg = _json(_cli([cli, 'config', 'dump', '--json']))
        dirs = cfg.get('directories', {}) if isinstance(cfg, dict) else {}
        user = Path(dirs['user']).expanduser() if dirs.get('user') else None
        data = Path(dirs['data']).expanduser() if dirs.get('data') else None
        return user, data, warnings
    except (DependencyError, ValueError, json.JSONDecodeError) as exc:
        warnings.append(f'CLI config dump 조회 실패: {str(exc)[:300]}')
        return None, None, warnings


def read_installed_libraries(cli: str) -> tuple[dict[str, str], list[str]]:
    warnings = []
    try:
        obj = _json(_cli([cli, 'lib', 'list', '--all', '--json'], timeout=70))
        found = {}
        if isinstance(obj, dict):
            entries = obj.get('installed_libraries', obj.get('libraries', []))
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict): continue
                    lib = entry.get('library', entry)
                    if not isinstance(lib, dict): continue
                    name = lib.get('name')
                    if isinstance(name, str) and name:
                        found[name.casefold()] = str(entry.get('install_dir', lib.get('install_dir',
                                                     entry.get('location', lib.get('location', '설치됨')))))
        return found, warnings
    except (DependencyError, ValueError, json.JSONDecodeError) as exc:
        warnings.append(f'CLI lib list 조회 실패: {str(exc)[:300]}')
        return {}, warnings


def source_headers(sketch: Path, extra_folder: Path | None = None) -> tuple[set[str], set[str]]:
    folder = sketch.parent
    paths = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SOURCE_EXTS]
    if (folder / 'src').is_dir():
        paths += [p for p in (folder / 'src').rglob('*') if p.is_file() and p.suffix.lower() in SOURCE_EXTS]
    if extra_folder and extra_folder.is_dir():
        paths += [p for p in extra_folder.iterdir() if p.is_file() and p.suffix.lower() in SOURCE_EXTS]
        if (extra_folder / 'src').is_dir():
            paths += [p for p in (extra_folder / 'src').rglob('*') if p.is_file() and p.suffix.lower() in SOURCE_EXTS]
    included: set[str] = set()
    available: set[str] = set()
    for path in paths:
        available.add(path.name.casefold())
        # Relative paths in src are permitted, e.g. include "sub/helper.h".
        try:
            available.add(str(path.relative_to(folder)).replace('\\','/').casefold())
        except ValueError: pass
        if extra_folder:
            try: available.add(str(path.relative_to(extra_folder)).replace('\\','/').casefold())
            except ValueError: pass
        try: content = path.read_text(encoding='utf-8-sig', errors='replace')
        except OSError: continue
        # Exclude ordinary /* ... */ and // comments before identifying includes.
        content = re.sub(r'/\*.*?\*/', '', content, flags=re.S)
        for kind, name in INCLUDE_RE.findall(content):
            if name.strip(): included.add(name.strip())
    return included, available


def library_has_header(library_root: Path | None, library_name: str, header: str) -> bool:
    if not library_root or not library_root.is_dir(): return False
    # Libraries conventionally reside in .../libraries/<LibraryName>/{src/,header}.
    name = library_name.lower().replace('-', '').replace('_', '').replace(' ', '')
    for folder in library_root.iterdir():
        if not folder.is_dir(): continue
        normalized = folder.name.lower().replace('-', '').replace('_', '').replace(' ', '')
        if normalized != name: continue
        if (folder / header).is_file() or (folder / 'src' / header).is_file():
            return True
    return False


def header_in_installed_library(user: Path | None, header: str) -> Path | None:
    """Find a header in ANY installed sketchbook library, not just allowlist."""
    root = user / 'libraries' if user else None
    if root is None or not root.is_dir():
        return None
    try:
        for library in root.iterdir():
            if not library.is_dir():
                continue
            for candidate in (library / header, library / 'src' / header):
                if candidate.is_file():
                    return library
    except OSError:
        return None
    return None


def _other_sketchbook_locations(user: Path | None, header: str) -> list[str]:
    candidates = [Path.home() / 'Documents' / 'Arduino' / 'libraries',
                  Path.home() / 'OneDrive' / 'Documents' / 'Arduino' / 'libraries']
    win = os.environ.get('USERPROFILE')
    if win:
        candidates.append(Path(win) / 'Documents' / 'Arduino' / 'libraries')
        candidates.append(Path(win) / 'OneDrive' / 'Documents' / 'Arduino' / 'libraries')
    msgs = []
    seen = set()
    for root in candidates:
        if str(root).casefold() in seen or (user and root == user / 'libraries'): continue
        seen.add(str(root).casefold())
        if not root.is_dir(): continue
        try:
            for p in root.iterdir():
                if p.is_dir() and ((p/header).is_file() or (p/'src'/header).is_file()):
                    msgs.append(f'{header}가 CLI 기본 경로 밖에서 발견됨: {p}')
        except OSError: pass
    return msgs


def check_dependencies(sketch: Path, cli: str, fqbn: str,
                       extra_folder: Path | None = None,
                       log: Callable[[str], None] | None = None) -> DependencyReport:
    sketch = Path(sketch).resolve()
    if not sketch.is_file() or sketch.suffix.lower() != '.ino':
        raise DependencyError('먼저 유효한 .ino 파일을 선택하세요.')
    if extra_folder is not None and not Path(extra_folder).is_dir():
        raise DependencyError('추가 헤더 폴더가 존재하지 않습니다: ' + str(extra_folder))
    cli = str(cli).strip()
    if not cli: raise DependencyError('Arduino CLI 경로가 비어 있습니다.')
    report = DependencyReport(sketch=sketch, cli=cli, fqbn=fqbn)
    if log: log('Arduino CLI 버전 및 라이브러리 경로를 확인하는 중...')
    report.cli_version = _cli([cli, 'version'], timeout=15).strip()[:180]
    report.config_user, report.config_data, warnings = read_cli_config(cli)
    report.warnings += warnings
    report.installed, warnings = read_installed_libraries(cli)
    report.warnings += warnings
    headers, local = source_headers(sketch, extra_folder)
    # Only unresolved quoted headers are definite project-local dependencies.
    # Angle-bracket includes may come from the ESP32 core and should be left
    # to Arduino CLI rather than causing false "project header missing" blocks.
    angles=set()
    for root in (sketch.parent, extra_folder):
        if root is None or not root.is_dir():continue
        for source in root.rglob('*'):
            if source.is_file() and source.suffix.lower() in SOURCE_EXTS:
                try:
                    content=source.read_text(encoding='utf-8-sig',errors='replace')
                    content=re.sub(r'/\*.*?\*/','',content,flags=re.S)
                    angles.update(name.strip() for kind,name in INCLUDE_RE.findall(content) if kind=='<')
                except OSError:pass
    report.headers = sorted(headers, key=str.casefold)
    for header in report.headers:
        if header.casefold() in local or Path(header).name.casefold() in local:
            report.local.append(header)
        elif header in CORE_HEADERS or header.startswith(CORE_PREFIXES):
            report.builtin.append(header)
        elif header in KNOWN_LIBRARIES:
            name = KNOWN_LIBRARIES[header]
            if (name.casefold() in report.installed or
                    library_has_header(report.config_user / 'libraries' if report.config_user else None, name, header)):
                report.library_ok.append(header + ' (' + name + ')')
            else:
                report.installable[header] = name
                report.warnings += _other_sketchbook_locations(report.config_user, header)
        elif (library := header_in_installed_library(report.config_user, header)) is not None:
            report.library_ok.append(f'{header} ({library.name}, 파일 확인: {library})')
        elif header in angles:
            report.unknown.append(header)
            report.warnings.append(f'{header}: 코어/기타 라이브러리 헤더 여부는 실제 컴파일에서 판정')
        elif header.lower().endswith(('.h','.hpp')):
            # Only unresolved quoted headers are definitely project files.
            report.missing_custom.append(header)
        else:
            report.unknown.append(header)
    if report.config_user and not (report.config_user / 'libraries').exists():
        report.warnings.append('CLI 라이브러리 폴더가 아직 만들어지지 않음: ' + str(report.config_user / 'libraries'))
    if log: log(report.summary())
    return report


def install_known_missing(report: DependencyReport, log: Callable[[str], None] | None = None) -> DependencyReport:
    """Install *only* exact allowlisted libraries, then recheck CLI visibility."""
    wanted = sorted(set(report.installable.values()))
    for name in wanted:
        if name not in KNOWN_LIBRARIES.values():
            continue
        if log: log(f'Arduino CLI 공식 라이브러리 자동 설치: {name}')
        try:
            _cli([report.cli, 'lib', 'install', name], timeout=240)
            installed, warnings = read_installed_libraries(report.cli)
            report.installed = installed
            report.warnings += warnings
            headers = [h for h, n in report.installable.items() if n == name]
            visible = name.casefold() in installed or all(library_has_header(
                report.config_user / 'libraries' if report.config_user else None, name, h)
                for h in headers)
            if not visible:
                raise DependencyError(f'{name} 설치 명령은 성공했지만 같은 CLI 환경의 라이브러리 목록에서 보이지 않습니다. '
                                      'CLI config dump의 directories.user를 확인하세요.')
            for h in headers:
                report.installable.pop(h, None)
                report.library_ok.append(h + ' (' + name + ')')
            report.installed_now.append(name)
            if log: log(f'{name} 설치 및 재확인 완료')
        except DependencyError as exc:
            report.install_errors.append(f'{name}: {exc}')
            if log: log(f'{name} 설치 실패: {exc}')
    return report


def save_report(report: DependencyReport, output: Path) -> Path:
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report.as_text(), encoding='utf-8-sig')
    return output
