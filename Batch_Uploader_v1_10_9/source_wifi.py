"""Extract Wi-Fi *firmware fallback* defaults from a selected Arduino sketch.

NVS settings on a board override these defaults. This module never opens or reads
Wi-Fi settings from connected hardware, never logs or stores passwords.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import ast
import re


@dataclass(frozen=True)
class WifiCodeDefaults:
    ssid: str | None
    password: str | None


def _literal_value(code: str, symbol: str) -> str | None:
    ident = re.escape(symbol)
    # Only ordinary C/C++ double-quoted literal assignments or #defines.
    patterns = (
        rf'^[ \t]*(?:static[ \t]+)?(?:const[ \t]+)?char[ \t]*\*[ \t]*(?:const[ \t]+)?{ident}[ \t]*=[ \t]*("(?:\\.|[^"\\])*")',
        rf'^[ \t]*#[ \t]*define[ \t]+{ident}[ \t]+("(?:\\.|[^"\\])*")',
    )
    for pattern in patterns:
        match = re.search(pattern, code, flags=re.MULTILINE)
        if not match:
            continue
        try:
            value = ast.literal_eval(match.group(1))
        except (ValueError, SyntaxError, UnicodeError):
            return None
        return value if isinstance(value, str) else None
    return None


def read_code_wifi(path: Path) -> WifiCodeDefaults:
    path = Path(path)
    if path.suffix.lower() != '.ino' or not path.is_file():
        return WifiCodeDefaults(None, None)
    code = path.read_text(encoding='utf-8-sig')
    return WifiCodeDefaults(
        ssid=_literal_value(code, 'WIFI_SSID'),
        password=_literal_value(code, 'WIFI_PASSWORD'),
    )


def safe_password_summary(password: str | None, reveal: bool = False) -> str:
    if password is None:
        return '코드에서 확인 불가'
    if password == '':
        return '(빈 값 / 개방형 네트워크)'
    if reveal:
        return password
    return f'●●●● ({len(password)}글자, 숨김)'
