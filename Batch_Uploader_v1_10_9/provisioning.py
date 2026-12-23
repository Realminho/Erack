"""Provisioning registry. Never stores Wi-Fi passwords.
Legacy HMAC fields in pre-v1.8 registry records are ignored by WCS OTA.
"""
from __future__ import annotations
import ipaddress
import json
import os
from pathlib import Path
import re
import threading

_MAC = re.compile(r'^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$')


def mac_key(mac: str) -> str:
    mac = mac.upper()
    if not _MAC.fullmatch(mac):
        raise ValueError('MAC 주소 형식이 올바르지 않습니다.')
    return mac.replace(':', '')


def check_wifi(ssid: str, password: str) -> tuple[str, str]:
    if not (1 <= len(ssid.encode('utf-8')) <= 32):
        raise ValueError('Wi-Fi SSID는 UTF-8 기준 1~32바이트여야 합니다.')
    if '\r' in ssid or '\n' in ssid or '\r' in password or '\n' in password:
        raise ValueError('Wi-Fi 입력값에 줄바꿈이 포함될 수 없습니다.')
    if password and not (8 <= len(password.encode('utf-8')) <= 63 or (len(password)==64 and all(c in '0123456789abcdefABCDEF' for c in password))):
        raise ValueError('WPA2 비밀번호는 8~63바이트(또는 64자리 HEX)여야 합니다. 개방형 Wi-Fi면 비워주세요.')
    return ssid, password


class DeviceRegistry:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.data = {}
        self._load()

    def _load(self):
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError('OTA 등록 파일 형식이 잘못되었습니다.')
            self.data = data

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        try:
            with temp.open('w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.chmod(temp, 0o600)
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def mark_active(self, mac: str, erack: str, location: str, broker: str, port: int):
        key=mac_key(mac)
        with self.lock:
            rec=self.data.setdefault(key,{'mac':mac.upper(), 'active':False})
            old = f"{rec.get('erack', '')}/{rec.get('location', '')}" if rec.get('active') else ''
            # This is called only after verified USB writing; a permitted physical
            # replacement supersedes the old MAC at this exact rack/location.
            for other_key, other in self.data.items():
                if other_key != key and other.get('active') and (other.get('erack'),other.get('location')) == (erack,location):
                    other['active'] = False
            rec.update({'active': True, 'erack': erack, 'location': location, 'broker': broker, 'broker_port': port})
            self._save()
            return old

    def all_records(self):
        with self.lock:
            return [dict(v) for v in self.data.values()]

    def all_active(self):
        with self.lock:
            return [dict(v) for v in self.data.values() if v.get('active')]



    def find_by_mac(self, mac: str):
        """Copy one historical registration, if available."""
        key=mac_key(mac)
        with self.lock:
            rec=self.data.get(key)
            return dict(rec) if rec else None

    def find_by_identity(self, identity: str):
        with self.lock:
            for rec in self.data.values():
                if (rec.get('active') and
                    f"{rec.get('erack', '')}/{rec.get('location', '')}" == identity):
                    return dict(rec)
        return None

    def relocate(self, mac: str, old: str, new: str, broker: str, port: int):
        """Atomically move the same physical MAC, never clone a second row.

        When registry has a different current ID for this MAC, refuse to
        overwrite it from stale/out-of-order MQTT observations.
        """
        key=mac_key(mac)
        if '/' not in old or '/' not in new or new.count('/') != 1:
            raise ValueError('위치 ID 형식 오류')
        rack, location=new.split('/',1)
        if not rack or not location:
            raise ValueError('새 eRackId/LocationCode가 비어 있습니다.')
        with self.lock:
            rec=self.data.get(key)
            if rec and rec.get('active'):
                current=f"{rec.get('erack', '')}/{rec.get('location', '')}"
                if current not in (old, new):
                    return False
            # An OTA observation must not claim an ID actively owned by another
            # MAC. USB replacement has its own explicit approval path.
            if any(other_key != key and other.get('active') and
                   (other.get('erack'),other.get('location')) == (rack,location)
                   for other_key,other in self.data.items()):
                return False
            if not rec:
                rec={'mac': mac.upper(), 'active': False}
                self.data[key]=rec
            rec.update({'mac':mac.upper(), 'active':True, 'erack':rack,
                        'location':location, 'broker':broker, 'broker_port':int(port)})
            self._save()
        return True

    def reconcile_verified(self, verified, broker, port):
        """Commit a complete verified permutation in one atomic registry write."""
        from mac_sync import reconcile_plan
        with self.lock:
            accepted, rejected = reconcile_plan(self.data.values(), verified)
            before = {k:dict(v) for k,v in self.data.items()}
            try:
                for identity, mac in accepted.items():
                    rack, loc = identity.split('/',1)
                    rec = self.data.setdefault(mac_key(mac), {})
                    rec.update(mac=mac, active=True, erack=rack, location=loc,
                               broker=broker, broker_port=int(port))
                if self.data != before: self._save()
            except Exception:
                self.data=before
                raise
            return accepted,rejected

    def deactivate_identity(self, identities):
        """Hide matching local USB records; does not affect the physical boards."""
        keys=set(identities)
        with self.lock:
            count=0
            for rec in self.data.values():
                if rec.get('active') and f"{rec.get('erack', '')}/{rec.get('location', '')}" in keys:
                    rec['active']=False
                    count+=1
            if count:self._save()
            return count
