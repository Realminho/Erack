"""Persistent, reversible OTA inventory visibility and confirmed ID moves.

This is PC-side metadata only: hiding a row never publishes MQTT commands and
never erases or reprograms an ESP32.  Move aliases suppress retained old-topic
messages after a *confirmed* identity change, not before.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
from threading import RLock

_KEY = re.compile(r'^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$')


def valid_identity(key):
    return isinstance(key, str) and bool(_KEY.fullmatch(key))


class OTAInventoryPrefs:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = RLock()
        self.hidden = set()
        self.moved = {}     # former MQTT identity -> {'to': current identity, 'mac': factory MAC}
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('OTA 목록 설정 파일의 형식이 잘못되었습니다.')
        self.hidden = {k for k in data.get('hidden', []) if valid_identity(k)}
        for old, item in data.get('moved', {}).items():
            if not valid_identity(old) or not isinstance(item, dict):
                continue
            new = item.get('to')
            if valid_identity(new) and new != old:
                self.moved[old] = {'to': new, 'mac': str(item.get('mac', '')).upper()}

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        try:
            with tmp.open('w', encoding='utf-8') as stream:
                json.dump({'hidden': sorted(self.hidden), 'moved': self.moved}, stream,
                          ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def suppressed(self):
        with self.lock:
            return set(self.hidden).union(self.moved)

    def repair_active_assignments(self, active_records):
        """Registry current IDs are authoritative for visibility, not connectivity.

        A stale move file must never hide an active USB/OTA registration. Keep
        explicit manual hides and all non-current aliases. No MQTT status is
        synthesized, including on restart with retained messages only.
        """
        from ota_board_discovery import verified_mac
        current = {f"{r.get('erack','')}/{r.get('location','')}" for r in active_records
                   if verified_mac(r.get('mac'))}
        with self.lock:
            removed = current.intersection(self.moved)
            if removed:
                previous = dict(self.moved)
                for key in removed:
                    self.moved.pop(key, None)
                try:
                    self._save()
                except OSError:
                    self.moved = previous
                    raise
            return removed

    def hide(self, keys):
        keys = set(keys)
        if any(not valid_identity(key) for key in keys):
            raise ValueError('보드 ID 형식이 잘못되었습니다.')
        with self.lock:
            self.hidden.update(keys)
            self._save()

    def restore(self, keys):
        with self.lock:
            self.hidden.difference_update(keys)
            # Restoring an automatically retired ID must be intentional.
            for key in keys:
                self.moved.pop(key, None)
            self._save()

    def relocate(self, old, new, mac=''):
        if not valid_identity(old) or not valid_identity(new) or old == new:
            raise ValueError('ID 변경 전후의 위치코드가 올바르지 않습니다.')
        with self.lock:
            self.moved[old] = {'to': new, 'mac': str(mac).upper()}
            # The new identity must be visible after a confirmed move.
            self.hidden.discard(new)
            self.moved.pop(new, None)
            self._save()

    def notice_reused_identity(self, key, actual_mac):
        """A different, verified MAC may legitimately reuse a former topic."""
        with self.lock:
            old = self.moved.get(key)
            if old and old.get('mac') and actual_mac and old['mac'] != actual_mac:
                del self.moved[key]
                self._save()
                return True
            return False

    def record_usb_assignment(self, key, mac, old='', active_records=()):
        """Unhide the verified USB assignment, keep only its former aliases retired.

        Do not remove suppression or hide unrelated boards. This does NOT mark
        the target MQTT ONLINE; live connection is established independently.
        """
        from ota_board_discovery import verified_mac
        mac = verified_mac(mac)
        if not valid_identity(key) or not mac:
            raise ValueError('USB 등록 ID/MAC 형식 오류')
        with self.lock:
            before = (set(self.hidden), dict(self.moved))
            aliases = {old} if valid_identity(old) else set()
            for alias, move in self.moved.items():
                if verified_mac(move.get('mac')) == mac:
                    aliases.update((alias, move['to']))
            active_others = {f"{rec.get('erack','')}/{rec.get('location','')}" for rec in active_records
                             if verified_mac(rec.get('mac')) != mac}
            self.hidden.discard(key)
            self.moved.pop(key, None)
            for other in active_others:
                self.moved.pop(other, None)
            for alias in aliases - {key} - active_others:
                self.moved[alias] = {'to': key, 'mac': mac}
            if before != (self.hidden, self.moved):
                self._save()

    def recover_registered_live(self, key, mac, active_records, status, info, conflicts=()):
        """Repair a stale retirement of an already USB-registered ID on live evidence."""
        from ota_board_discovery import verified_mac
        mac = verified_mac(mac)
        with self.lock:
            if (not mac or key not in self.moved or key in self.hidden or key in conflicts or
                status.get('online') is not True or status.get('retained', True) or
                not ((info.get('retained') is False and verified_mac(info.get('mac')) == mac) or
                     verified_mac(status.get('mac')) == mac and not info)):
                return False
            if not any(verified_mac(rec.get('mac')) == mac and
                       f"{rec.get('erack','')}/{rec.get('location','')}" == key for rec in active_records):
                return False
            self.record_usb_assignment(key, mac, active_records=active_records)
            return True
