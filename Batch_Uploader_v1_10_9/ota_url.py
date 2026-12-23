"""Validate new OTA URL contract for WCS and PC download requests.

The device expects an absolute HTTP or HTTPS URL hosted on trusted RFC1918 LAN IPv4,
with an explicit port and WCS /api/file/{id} download path.
"""
from __future__ import annotations
import ipaddress
import re
from urllib.parse import urlsplit
from firmware_catalog import validate_version

_ROUTE=re.compile(r'/api/file/[A-Za-z0-9_.-]+\Z')
_LANS=(ipaddress.ip_network('10.0.0.0/8'),
       ipaddress.ip_network('172.16.0.0/12'),
       ipaddress.ip_network('192.168.0.0/16'))


def validate_download_url(url: str) -> str:
    url=url.strip()
    if not url.startswith(('http://','https://')):
        raise ValueError('OTA URL은 http:// 또는 https://로 시작해야 합니다. 예: https://192.168.2.189:21012/api/file/파일ID')
    if len(url)>300:
        raise ValueError('OTA URL이 너무 깁니다(최대 300자).')
    try:
        parts=urlsplit(url)
        host=ipaddress.IPv4Address(parts.hostname or '')
        port=parts.port
    except (ValueError,AttributeError) as exc:
        raise ValueError('OTA URL은 사설 IPv4와 유효한 포트를 포함해야 합니다.') from exc
    if parts.scheme not in ('http','https') or parts.username is not None or parts.password is not None:
        raise ValueError('HTTP/HTTPS URL만 허용하며 사용자 인증 정보는 포함할 수 없습니다.')
    if not any(host in net for net in _LANS):
        raise ValueError('OTA URL에는 10.x, 172.16~31.x 또는 192.168.x 사설 IP만 사용할 수 있습니다.')
    if not port or not 1<=port<=65535:
        raise ValueError('OTA URL에 HTTP/HTTPS 포트(1~65535)를 입력해야 합니다.')
    if parts.query or parts.fragment or not _ROUTE.fullmatch(parts.path) or '..' in parts.path:
        raise ValueError('OTA URL 경로는 /api/file/{id} 형식이어야 합니다(쿼리/프래그먼트 불가).')
    if parts.netloc!=f'{host}:{port}':
        raise ValueError('OTA URL에는 IPv4:포트 형식만 사용하세요.')
    return url


def validate_url_request(version: str, url: str) -> dict:
    return {'version':validate_version(version),'url':validate_download_url(url)}


def legacy_wcs_request(version: str, url: str, broker_ip: str) -> dict:
    """Migration path for old boards expecting {version,path,port}.

    Old WCS firmware derives download host from *connected broker IP*, so an
    arbitrary URL host must never silently be replaced with the broker host.
    """
    normalized=validate_download_url(url)
    parts=urlsplit(normalized)
    try:
        broker=ipaddress.IPv4Address(broker_ip.strip())
    except ValueError as exc:
        raise ValueError('구형 WCS 명령은 MQTT Broker IP를 정확히 입력해야 합니다.') from exc
    if broker!=ipaddress.IPv4Address(parts.hostname):
        raise ValueError('구형 펌웨어에서는 URL IP와 MQTT Broker IP가 같아야 합니다. '
                         '다르면 PC 직접 OTA의 구형 호환 옵션으로 새 펌웨어를 먼저 설치하세요.')
    if parts.scheme!='http':
        raise ValueError('구형 펌웨어는 HTTPS를 지원하지 않습니다. PC HTTP OTA로 새 펌웨어를 최초 전환하세요.')
    return {'version':validate_version(version),'path':parts.path,'port':parts.port}
