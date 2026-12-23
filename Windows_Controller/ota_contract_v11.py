"""E-Rack 2026-11-24 WCS OTA command contract: {version, url}."""
import re
import json
from urllib.parse import urlsplit

def validate_https_ota_request(version, url):
    if not isinstance(version,str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',version):
        raise ValueError('version은 1~32자여야 합니다 (문자, 숫자, . _ + -).')
    if not isinstance(url,str) or not url or len(url)>2048 or url.strip()!=url:
        raise ValueError('WCS에서 제공한 HTTPS 절대 URL을 입력하세요.')
    try:
        parts=urlsplit(url)
        port=parts.port
    except ValueError as exc:
        raise ValueError('유효하지 않은 HTTPS URL 또는 포트입니다.') from exc
    if (parts.scheme.lower()!='https' or not parts.hostname or
        parts.username is not None or parts.password is not None or
        parts.fragment or not parts.path.startswith('/') or
        any(c.isspace() for c in url) or
        (parts.port is not None and not (1<=port<=65535))):
        raise ValueError('https://호스트[:포트]/절대경로 형식만 사용할 수 있습니다 (사용자정보·fragment 불가).')
    return {'version':version, 'url':url}


def validate_identity_move(erack_id, location_code):
    import re
    from erack_protocol import validate_identity
    erack_id, location_code = validate_identity(erack_id, location_code)
    if not re.fullmatch(r'[A-Z0-9_-]{1,64}', erack_id):
        raise ValueError('새 eRackId는 영문 대문자, 숫자, -, _ 를 사용하세요.')
    if not re.fullmatch(r'[A-Z0-9_-]+-F[1-3]-C[1-4]', location_code):
        raise ValueError('새 Location Code는 R002-F1-C1 형식이어야 합니다.')
    return erack_id, location_code

def extend_ota_identity(command, erack_id='', location_code=''):
    if bool(erack_id) != bool(location_code):
        raise ValueError('eRackId와 Location Code를 둘 다 입력하거나 모두 비워야 합니다.')
    if erack_id:
        erack_id, location_code = validate_identity_move(erack_id, location_code)
        return {**command, 'eRackId':erack_id, 'locationCode':location_code}
    return dict(command)

def config_only_request(version, erack_id, location_code):
    if not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',version):
        raise ValueError('현재 펌웨어 버전을 입력하세요.')
    erack_id, location_code = validate_identity_move(erack_id,location_code)
    return {'version':version, 'configOnly':True, 'eRackId':erack_id, 'locationCode':location_code}


def validate_broker_change(host, port):
    """Remote broker settings follow the ESP32 WCS Settings IPv4 contract."""
    import ipaddress
    import re
    if not isinstance(host, str) or not host or host.strip()!=host:
        raise ValueError('새 Broker IPv4 주소를 입력하세요.')
    try:
        ip=ipaddress.IPv4Address(host)
        parsed_port=int(port)
    except (ValueError, TypeError) as exc:
        raise ValueError('새 Broker IPv4와 포트를 확인하세요.') from exc
    if str(ip)!=host or ip.is_multicast or ip.is_unspecified or ip.is_loopback or \
       int(ip.packed[3])==255 or not 1<=parsed_port<=65535:
        raise ValueError('허용되지 않는 Broker IPv4 또는 포트입니다.')
    return str(ip),parsed_port


def broker_only_request(version, host, port, *, erack_id='', location_code=''):
    """Extended configOnly request; regular WCS {version,url} remains unchanged."""
    import re
    if not isinstance(version,str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}', version):
        raise ValueError('현재 FW 버전이 필요합니다.')
    host,port=validate_broker_change(host,port)
    result={'version':version,'configOnly':True,'brokerHost':host,'brokerPort':port}
    if erack_id or location_code:
        result=extend_ota_identity(result,erack_id,location_code)
    return result


def validate_wifi_change(ssid, password):
    """Wi-Fi credentials are UTF-8, 32 SSID bytes max. Never print password."""
    if not isinstance(ssid,str) or not 1 <= len(ssid.encode('utf-8')) <= 32 or any(ord(ch)<32 for ch in ssid):
        raise ValueError('새 Wi-Fi SSID는 UTF-8 기준 1~32바이트여야 합니다.')
    if not isinstance(password,str):
        raise ValueError('Wi-Fi 비밀번호를 확인하세요.')
    length=len(password.encode('utf-8'))
    if not (length==0 or 8<=length<=63 or length==64 and re.fullmatch(r'[0-9a-fA-F]{64}',password)):
        raise ValueError('Wi-Fi 비밀번호는 빈 값(개방형), 8~63바이트 또는 64자리 HEX여야 합니다.')
    return {'wifiSsid':ssid,'wifiPassword':password}


def network_config_request(version='config', *, erack_id='', location_code='',
                           broker_host='', broker_port=11883,
                           wifi_ssid='', wifi_password=''):
    """Identity/Broker/Wi-Fi NVS change, independent of any FW_VERSION label."""
    if not isinstance(version,str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',version):
        raise ValueError('설정 변경 요청 ID는 1~32자여야 합니다.')
    command={'version':version,'configOnly':True}
    if erack_id or location_code:command=extend_ota_identity(command,erack_id,location_code)
    if broker_host:
        host,port=validate_broker_change(broker_host,broker_port)
        command.update({'brokerHost':host,'brokerPort':port})
    if wifi_ssid or wifi_password:
        command.update(validate_wifi_change(wifi_ssid,wifi_password))
    if len(command)==2:raise ValueError('변경할 설정이 없습니다.')
    return command


def redact_wifi_password(raw):
    """Redact the password in command logs, including a malformed JSON fallback."""
    if isinstance(raw,bytes):raw=raw.decode('utf-8','replace')
    if not isinstance(raw,str) or 'wifiPassword' not in raw:return raw
    try:
        parsed=json.loads(raw)
        if isinstance(parsed,dict) and 'wifiPassword' in parsed:
            parsed['wifiPassword']='[REDACTED]'
            return json.dumps(parsed,ensure_ascii=False,separators=(',',':'))
    except (ValueError,TypeError):pass
    return re.sub(r'("wifiPassword"\s*:\s*")(?:\\.|[^"\\])*"',r'\1[REDACTED]"',raw)
