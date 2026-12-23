# -*- coding: utf-8 -*-
"""MQTT log rendering. Never constructs missing fields in publisher JSON.

RAW block is exact decoded received payload; a second, clearly-labeled JSON
view changes *only whitespace* and helps compare with the integration spec.
"""
import json


def format_rx_log_entry(kind, topic, detail, raw_text, *, received_at, qos=None, retained=None):
    """Return multiline, human-friendly text while preserving verbatim MQTT payload."""
    lines = [f'[{received_at}] {kind}', f'TOPIC: {topic}']
    if qos is not None:
        lines.append(f'MQTT : QoS={qos}  Retain={"true" if retained else "false"}')
    lines.append(f'STATE: {detail}')
    lines.append('원본 MQTT JSON (전송된 내용 그대로):')
    if raw_text is None:
        lines.append('  (payload 제공되지 않음)')
    elif raw_text == '':
        # sync can be a zero-length payload; do NOT rewrite it as "{}".
        lines.append('  (빈 payload / 0 bytes: JSON 데이터 없음)')
    else:
        if topic.endswith('/ota') and 'wifiPassword' in raw_text:
            # Sensitive credentials are the ONLY exception to verbatim raw JSON logs.
            try:
                parsed_secret=json.loads(raw_text)
                if isinstance(parsed_secret,dict):
                    parsed_secret['wifiPassword']='[REDACTED]'
                    raw_text=json.dumps(parsed_secret,ensure_ascii=False,separators=(',',':'))
            except (ValueError,TypeError):
                import re
                raw_text=re.sub(r'("wifiPassword"\s*:\s*")(?:\\.|[^"\\])*"',r'\1[REDACTED]"',raw_text)
            lines[-1]='원본 MQTT JSON (Wi-Fi 비밀번호 마스킹됨):'
        # Verbatim original is retained for non-secret messages.
        lines.extend(raw_text.split('\n'))
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
                if pretty != raw_text:
                    lines.append('JSON 문서형 보기 (들여쓰기만 정리, 원문은 위에 보존):')
                    lines.extend(pretty.splitlines())
        except (ValueError, TypeError):
            pass
    lines.append('')
    return '\n'.join(lines) + '\n'
