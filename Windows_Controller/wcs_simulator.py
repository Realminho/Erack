"""Controller-only RFID reader simulation; no ESP or WCS protocol changes."""
import re
import hashlib
import time
from erack_protocol import validate_identity
from rack_layout import board_group

ALL_RACKS = "ALL_RACKS"

def scope_contains(scope, cell):
    if scope == ALL_RACKS:
        # Temporary swap slots are never included in blanket authorization.
        return board_group(cell) is not None and not re.fullmatch(r"R99[0-9]", cell.group[1], re.I)
    return scope is not None and scope in (cell.group, cell.key)

RFID_RE = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


def rack_assignments(erack, rack):
    validate_identity(erack, rack)
    result = {}
    for f in (3, 2, 1):
        for c in range(1, 5):
            location = f'{rack}-F{f}-C{c}'
            validate_identity(erack, location)
            tag = f'TEST-{erack}-{location}'
            if len(tag) > 64:
                tag = 'TEST-' + hashlib.sha256(f'{erack}/{location}'.encode()).hexdigest()[:32]
            result[(erack, location)] = tag
    return result


class Simulator:
    def __init__(self, saved=None, clock=None):
        self.clock = clock or time.monotonic
        self.assignments = {}
        self.pending = {}
        self.observe_refresh = set()
        self.mode = 'Observe'
        self.scope = None
        self.delay = 1.0
        for key, value in (saved.items() if isinstance(saved, dict) else []):
            try:
                self.update({tuple(key.split('/')): value})
            except (TypeError, ValueError, AttributeError):
                pass

    def update(self, changes):
        proposed = dict(self.assignments)
        for key, value in changes.items():
            if len(key) != 2:
                raise ValueError('Invalid cell identity')
            validate_identity(*key)
            value = str(value).strip()
            if not value:
                proposed.pop(key, None)
            elif not RFID_RE.fullmatch(value):
                raise ValueError('RFID: 1~64 letters, digits, underscore or hyphen')
            else:
                proposed[key] = value
        if len(set(proposed.values())) != len(proposed):
            raise ValueError('RFID must be unique across assigned cells')
        self.assignments = proposed
        for key in changes:
            self.pending.pop(key, None)

    def serialize(self):
        return {'/'.join(key): v for key, v in self.assignments.items()}

    def configure(self, mode, scope=None, delay=1):
        if mode not in ('Observe', 'Manual', 'Auto') or (mode == 'Auto' and not scope):
            raise ValueError('Select one rack before enabling Auto')
        delay = float(delay)
        if not 0.2 <= delay <= 60:
            raise ValueError('RFID read delay: 0.2~60 seconds')
        self.mode, self.scope, self.delay = mode, scope, delay
        self.pending.clear()
        self.observe_refresh.clear()

    def active(self, cell):
        return self.mode in ('Auto', 'Observe') and scope_contains(self.scope, cell)

    def cancel(self, cell=None):
        if cell is None:
            self.pending.clear()
        else:
            self.pending.pop(cell.key, None)

    def request_observe_refresh(self, cell):
        """Require a new sensor pair; do not replay stale cached LCD data."""
        if self.mode != 'Observe' or not self.active(cell) or cell.online is not True:
            raise ValueError('Observe refresh requires an active online cell')
        self.cancel(cell)
        cell.logic.reset_sensors()
        cell.reset_sensor_observation()
        # Keep administrative disable and latched errors. All other states
        # are recomputed, including previously completed INBOUND/RFID.
        if cell.logic.state not in ('DISABLED', 'ERROR'):
            cell.logic.state = None
            cell.logic.rfid = ''
            cell.logic.error_code = ''
        self.observe_refresh.add(cell.key)

    def step(self, cell, publish):
        """Run one cell tick. Return accepted display payload or None.

        A fresh stable sensor snapshot is required before scheduling RFID.
        A failed publish rolls back local state and raises to disarm Auto.
        """
        logic = cell.logic
        if not self.active(cell) or cell.online is not True:
            self.cancel(cell)
            return None
        before = dict(vars(logic))
        # Observe is a sensor-only WCS simulator. Never retain/emit a prior
        # RFID-completed state when taking over from Auto or Manual.
        if self.mode == 'Observe' and logic.state == 'INBOUND':
            logic.state = None
            logic.rfid = ''
            logic._update_candidate()
        command = logic.tick()
        if (command is None and self.mode == 'Observe' and cell.key in self.observe_refresh
                and None not in logic.sensors.values() and logic.sensor_changed_at is not None
                and logic.clock() - logic.sensor_changed_at >= logic.debounce
                and logic.candidate is None and logic.state in ('EMPTY','INBOUNDING','ERROR','DISABLED')):
            # Unchanged/latched state still needs a real DISPLAY after SYNC.
            command = logic.display(logic.last_seq or 0)
        if command:
            self.cancel(cell)
            if not publish(cell, 'display', command):
                vars(logic).update(before)
                raise RuntimeError('Auto DISPLAY publish failed')
            self.observe_refresh.discard(cell.key)
            if self.mode == 'Auto' and command['state'] == 'INBOUNDING' and self.assignments.get(cell.key):
                self.pending[cell.key] = (self.clock() + self.delay, command['refSeq'])
            return command
        if self.mode == 'Observe':
            self.cancel(cell)
            return None
        if (logic.state != 'INBOUNDING' or logic.sensors != {1: 'ON', 2: 'ON'}
                or logic.candidate is not None or not self.assignments.get(cell.key)):
            self.cancel(cell)
            return None
        if cell.key not in self.pending:
            self.pending[cell.key] = (self.clock() + self.delay, logic.last_seq or 0)
            return None
        deadline, seq = self.pending[cell.key]
        if self.clock() < deadline:
            return None
        logic.set_display('INBOUND', self.assignments[cell.key])
        command = logic.display(seq)
        if not publish(cell, 'display', command):
            vars(logic).update(before)
            raise RuntimeError('Auto RFID publish failed')
        self.cancel(cell)
        return command
