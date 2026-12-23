"""Repair Arduino auto-generated prototypes for this E-Rack sketch.

Arduino generates .ino function prototypes before user-defined structs/enums.
When prototypes use names like InitOp or UiButton this yields `does not name a type`.
Move the known, complete types to a separate header included by the .ino.

Only touches temporary build copy; the user's selected sketch stays unchanged.
"""
from __future__ import annotations
import re
from pathlib import Path

HEADER_NAME = 'ErackSketchTypes.h'
KNOWN_TYPES = (
    'UiButton', 'RackBox', 'RackTouchController', 'RackTouchPoint',
    'InitOp', 'RackLabelState', 'RackScreen', 'RackUiMode',
)
PATTERN = re.compile(r'^\s*(?:struct|enum(?:\s+class)?)\s+(' + '|'.join(KNOWN_TYPES) + r')\b[^\n;{]*\{', re.M)


def relocate_types(code: str) -> tuple[str, str | None]:
    """Return patched .ino and optional header body; abort on incomplete layouts."""
    if f'#include "{HEADER_NAME}"' in code:
        return code, None
    matches = list(PATTERN.finditer(code))
    if not matches:
        return code, None
    if {m.group(1) for m in matches} != set(KNOWN_TYPES):
        raise RuntimeError('Arduino 자료형 선언이 일부만 확인됩니다. 자동 수정하지 않습니다.')
    if len(matches) != len(KNOWN_TYPES):
        raise RuntimeError('Arduino 자료형 이름이 중복 정의되었습니다. 자동 수정하지 않습니다.')
    definitions = []
    output = code
    # Extract matches in reverse order to preserve original offsets.
    for m in reversed(matches):
        depth = 0
        end = -1
        for pos in range(m.end()-1, len(code)):
            if code[pos] == '{': depth += 1
            elif code[pos] == '}':
                depth -= 1
                if depth == 0:
                    match = re.match(r'\s*;', code[pos+1:])
                    if not match:
                        raise RuntimeError(f'{m.group(1)} 구조체/열거형 종료 기호가 없습니다.')
                    end = pos + 1 + match.end()
                    break
        if end < 0:
            raise RuntimeError(f'{m.group(1)} 자료형이 닫히지 않았습니다.')
        definitions.append((m.group(1),code[m.start():end].strip()))
        output = output[:m.start()] + ('\n// ' + m.group(1) + ' moved to ' + HEADER_NAME + '\n') + output[end:]
    definitions.reverse()
    if '#include <Arduino.h>' not in output:
        raise RuntimeError('Arduino.h include를 찾지 못해 자료형을 안전하게 분리할 수 없습니다.')
    output = output.replace('#include <Arduino.h>', '#include <Arduino.h>\n#include "'+HEADER_NAME+'"', 1)
    header = '#pragma once\n#include <Arduino.h>\n#include <stdint.h>\n\n' + '\n\n'.join(body for _,body in definitions) + '\n'
    return output, header


def stage_type_header(source: str, folder: Path) -> str:
    modified, header = relocate_types(source)
    if header is not None:
        path = Path(folder)/HEADER_NAME
        if path.exists() and path.read_text(encoding='utf-8-sig') != header:
            raise RuntimeError('동일한 이름의 다른 헤더가 있어 덮어쓰지 않습니다: ' + str(path))
        path.write_text(header, encoding='utf-8')
    return modified
