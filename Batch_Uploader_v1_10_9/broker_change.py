"""E-Rack MQTT broker migration. Version labels are not protocol capabilities."""
from __future__ import annotations
import ipaddress
import re

def broker_change_request(version: str, host: str, port: int) -> dict:
    if not isinstance(version,str) or not re.fullmatch(r'[0-9A-Za-z._+-]{1,32}',version):
        raise ValueError('현재 펌웨어 버전을 입력하세요.')
    if not isinstance(host,str) or host!=host.strip():
        raise ValueError('새 Broker IPv4 주소를 입력하세요.')
    try:
        ip=ipaddress.IPv4Address(host)
        port=int(port)
    except (TypeError,ValueError) as e:
        raise ValueError('Broker IPv4 또는 포트가 올바르지 않습니다.') from e
    if str(ip)!=host or ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.packed[3]==255 or not 1<=port<=65535:
        raise ValueError('허용되지 않는 Broker IPv4/포트입니다.')
    return {'version':version,'configOnly':True,'brokerHost':host,'brokerPort':port}

def supports_broker_change(version: str) -> bool:
    # Legacy helper used only for syntax checks; never block based on semver.
    return isinstance(version,str) and re.fullmatch(r'[0-9A-Za-z._+-]{1,32}',version) is not None
