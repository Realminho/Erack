"""E-Rack OTA Wi-Fi extension: no semver constraints on configuration commands."""
import json
import re


def validate_wifi_settings(ssid:str,password:str):
    if not isinstance(ssid,str) or not 1<=len(ssid.encode('utf-8'))<=32 or any(ord(ch)<32 for ch in ssid):
        raise ValueError('SSID는 UTF-8 1~32바이트여야 합니다.')
    if not isinstance(password,str):raise ValueError('비밀번호를 확인하세요.')
    n=len(password.encode('utf-8'))
    if not (n==0 or 8<=n<=63 or (n==64 and re.fullmatch(r'[A-Fa-f0-9]{64}',password))):
        raise ValueError('Wi-Fi 비밀번호는 빈 값(개방형), 8~63바이트 또는 64자리 HEX여야 합니다.')
    return ssid,password


def wifi_change_request(version,ssid,password):
    if not isinstance(version,str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',version):
        raise ValueError('요청 ID를 확인하세요.')
    ssid,password=validate_wifi_settings(ssid,password)
    return {'version':version,'configOnly':True,'wifiSsid':ssid,'wifiPassword':password}


def redact_sensitive(value):
    if isinstance(value,bytes):value=value.decode('utf-8','replace')
    if not isinstance(value,str) or 'wifiPassword' not in value:return value
    try:
        data=json.loads(value)
        if isinstance(data,dict) and 'wifiPassword' in data:
            data['wifiPassword']='[REDACTED]'
            return json.dumps(data,ensure_ascii=False,separators=(',',':'))
    except ValueError:pass
    return re.sub(r'("wifiPassword"\s*:\s*")(?:\\.|[^"\\])*"',r'\1[REDACTED]"',value)
