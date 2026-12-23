#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E-Rack multi-board WCS test controller, configurable grid (default 4x5).

MQTT 3.1.1 / 11883 / anonymous / QoS1. Boards auto-register when a
status or sensor packet arrives. Each board has its OWN independent WCS
3-second state machine. This is a test/operations console, not an RFID reader.
"""
import json
import math
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
from tkinter.scrolledtext import ScrolledText

import paho.mqtt.client as mqtt
from erack_protocol import mqtt_json, strict_json_loads, valid_display_string
from broker_link import BrokerLink, BROKER_KEEPALIVE, board_link_label
from interface_audit import audit_message
from mqtt_diagnostic import diagnose, format_results
from broker_endpoint import connect_endpoint, prepare_endpoint, local_address
from wcs_multi_core import MultiRack, parse_topic
from wcs_simulator import Simulator, rack_assignments, ALL_RACKS, scope_contains
from rack_dashboard import RackDashboard, snapshot as rack_snapshot, filter_summary, board_snapshot
from rack_alerts import RackAlerts, AlertWindow
from rack_map import normalize_map_prefs
from location_move import LocationMoves, MoveJournal
from bulk_firmware import BulkFirmware
from remote_reboot import RemoteReboot
from rack_blink_sequence import RackBlinkSequence
from board_inventory import inventory_rows, export_inventory
from client_identity import parse_client_info, expected_client_id, identity_label
from local_broker import ensure_local_broker, stop_local_broker
from rack_layout import (PLACEHOLDER_GROUP, rack_group, group_parts, discover_groups, physical_items, location_prefixes, location_choices)
from ota_contract_v11 import validate_https_ota_request, extend_ota_identity, config_only_request, broker_only_request, validate_broker_change
from wcs_multi_controller_testable import (
    natural_key, paginate, validate_grid_size, load_grid_size,
    DEFAULT_COLUMNS, DEFAULT_ROWS, MAX_COLUMNS, MAX_ROWS,
)

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / 'wcs_multi_settings.json'
SUBS = [('erack/board/+/+/status', 1), ('erack/board/+/+/sensor', 1), ('erack/board/+/+/display', 1), ('erack/board/+/+/ota-state', 1), ('erack/board/+/+/ota', 1), ('erack/board/+/+/info', 1)]
STATES = ('EMPTY', 'DISABLED', 'INBOUNDING', 'INBOUND', 'ERROR', 'RESERVED')
STATE_COLORS = {
    'EMPTY': ('#ffffff', '#101010'),
    'DISABLED': ('#000000', '#ffffff'),
    'INBOUNDING': ('#0000ff', '#ffffff'),
    'INBOUND': ('#00ff00', '#101010'),
    'ERROR': ('#ff0000', '#ffffff'),
    'RESERVED': ('#ffff00', '#101010'),
    None: ('#e7ebf2', '#39475b'),
}


def load_settings():
    data = {'broker': '192.168.2.189', 'port': 11883, 'group': '전체',
            'last_rfid': '', 'last_displays': {}, 'selected': None,
            'columns': DEFAULT_COLUMNS, 'rows': DEFAULT_ROWS,
            'rack_view': True, 'rack_number': '1', 'local_broker_enabled': True,
            'broker_v10_compatible': True}
    try:
        got = json.loads(SETTINGS.read_text(encoding='utf-8'))
        if isinstance(got, dict):
            data.update(got)
    except (OSError, ValueError, TypeError):
        pass
    return data


def safe_connection_code(reason):
    value = getattr(reason, 'value', reason)
    try:
        return int(value) == 0
    except (TypeError, ValueError):
        return str(value).strip().lower() in ('success', '0')


class MultiController:
    def __init__(self, root):
        self.root = root
        root.title('E-Rack Windows Controller | INO / BIN OTA / Inventory · FW 1.13.3')
        root.geometry('1320x940')
        root.minsize(1090, 760)
        prefs = load_settings()
        self.list_columns, self.list_rows = load_grid_size(prefs)
        self.rack_view = tk.BooleanVar(value=bool(prefs.get('rack_view', True)))
        self.columns, self.rows = (4, 3) if self.rack_view.get() else (self.list_columns, self.list_rows)
        self.rack_number = tk.StringVar(value=str(prefs.get('rack_number', '1')))
        self.grid_columns = tk.StringVar(value=str(self.columns))
        self.grid_rows = tk.StringVar(value=str(self.rows))
        self.layout_label = tk.StringVar(value=f'{self.columns}열 × {self.rows}행 = {self.page_size}대/페이지')
        self.broker = tk.StringVar(value=str(prefs['broker']))
        self.port = tk.StringVar(value=str(prefs['port']))
        self.group_filter = tk.StringVar(value=PLACEHOLDER_GROUP)
        self.search = tk.StringVar(value='')
        self.rfid = tk.StringVar(value=str(prefs.get('last_rfid') or ''))
        self.error_code = tk.StringVar(value='MANUAL_ERROR')
        self.connection = tk.StringVar(value='BROKER: 수동 연결 해제')
        self.broker_link = BrokerLink()
        self.local_broker_state = tk.StringVar(value='로컬 Broker: 확인 대기')
        self.local_broker_enabled = tk.BooleanVar(value=bool(prefs.get('local_broker_enabled', True)))
        self.broker_v10_compatible = tk.BooleanVar(value=bool(prefs.get('broker_v10_compatible', True)))
        self.auto_connect_startup = tk.BooleanVar(value=prefs.get('auto_connect_startup', True) is not False)
        self.rack_map_prefs = normalize_map_prefs(prefs.get('rack_map_prefs'))
        self._startup_pending = prefs.get('startup_mode') if self.auto_connect_startup.get() else None
        if not isinstance(self._startup_pending,dict):self._startup_pending=None
        self._startup_observe_blocked = prefs.get('startup_observe_blocked', False) is True
        self._startup_saved_mode = None  # written only on a clean, authorized shutdown
        self._resume_failures = []  # bounded same-session transport retries
        self._resume_after = 0.0
        self._startup_ready_at = None
        self._startup_cancelled = False
        self._broker_starting = False
        self._broker_request = 0
        self._active_endpoint = None
        self.counter = tk.StringVar(value='등록 0 · ONLINE 0 · ERROR 0')
        self.rack_summary = tk.StringVar(value='모드 대기 | ONLINE 0/0')
        self._rack_dashboard = None
        self._alert_window = None
        self.rack_alerts = RackAlerts(HERE / "logs" / "rack_alert_history.jsonl")
        self.alert_label = tk.StringVar(value="알림 대기")
        self.alert_sound = tk.BooleanVar(value=False)
        self._alert_last_unread = 0
        self._alert_ota_endpoint = {}
        self._rack_summary_at = 0.0
        self.page_label = tk.StringVar(value='1 / 1 페이지')
        self.selected_label = tk.StringVar(value='보드를 클릭해 선택하세요')
        self.sensor_label = tk.StringVar(value='S1: --   S2: --')
        self.pending_label = tk.StringVar(value='3초 판정: 대기')
        self.display_label = tk.StringVar(value='WCS LCD: --')
        self.blink_label = tk.StringVar(value='Blink: --')
        self.last_message_label = tk.StringVar(value='')
        self.fw_label = tk.StringVar(value='FW: --   OTA: --')
        self.client_id_label = tk.StringVar(value='MQTT Client ID: --')
        self.ota_version_input = tk.StringVar(value='1.13.3')
        self.sim = Simulator(prefs.get('rfid_assignments', {}))
        try:
            self.sim.configure('Observe', delay=prefs.get('rfid_read_delay', 1.0))
        except (TypeError, ValueError):
            pass
        preferred_mode = prefs.get('sim_selected_mode', 'Observe')
        if preferred_mode not in ('Observe', 'Manual', 'Auto'):
            preferred_mode = 'Observe'
        # Restore a previously authorized clean-exit mode on the same broker.
        # Never arm Auto/Manual just because the combobox was selected.
        if self._startup_observe_blocked:
            self._startup_pending = None
        elif preferred_mode == 'Observe':
            if self.auto_connect_startup.get() and self._startup_pending is None:
                try:
                    self._startup_pending = {'mode':'Observe', 'endpoint':list(connect_endpoint(prefs['broker'], prefs['port']))}
                except (TypeError, ValueError):
                    pass
        self.sim_mode = tk.StringVar(value=preferred_mode)
        self.sim_delay = tk.StringVar(value=str(self.sim.delay))
        self.sim_label = tk.StringVar(value=f'{preferred_mode} · Broker 연결 / 자동 시작 대기' if self._startup_pending else f'{preferred_mode} 일시정지 · 송신 OFF / 저장된 실행 권한 없음 / 재적용 필요')
        self.observe_auto_sync=tk.BooleanVar(value=bool(prefs.get('observe_auto_sync',True)))
        self._observe_sync_sent=set()
        self._board_recovery={}  # per-board fresh SYNC / DISPLAY recovery
        self._observe_sync_next=0.0
        self._bulk_retry_input=None
        self.assigned_label = tk.StringVar(value='시험 RFID: --')
        self.new_broker_host = tk.StringVar(value='')
        self.new_broker_port = tk.StringVar(value='11883')
        self.new_wifi_ssid = tk.StringVar(value='')
        self.new_wifi_password = tk.StringVar(value='')
        self.new_erack_id = tk.StringVar(value='')
        self.new_location_code = tk.StringVar(value='')
        self.ota_url_input = tk.StringVar(value='')
        self._closed = False
        self._after_process = None
        self._after_tick = None
        self.events = queue.Queue()
        self.engine = MultiRack(debounce=3.0)
        self.moves = LocationMoves()
        self.bulk = BulkFirmware()
        self.reboot = RemoteReboot()
        self._reboot_queue=[]
        self._info_requests={}
        self._info_results={}
        self._info_scope=[]
        self.bulk_progress_label=tk.StringVar(value="OTA 진행률 대기")
        self.bulk_progress_value=tk.DoubleVar(value=0)
        self._info_status=tk.StringVar(value="실시간 정보 요청 대기")
        self.reboot_label = tk.StringVar(value=self.reboot.detail)
        self._reboot_signature = None
        self._local_ota = None
        self._ino_building = False
        self._identify_dialog = None
        self._rack_blink = None
        self.bulk_label = tk.StringVar(value="일괄 OTA 대기")
        self.drag_enabled = tk.BooleanVar(value=False)
        self._drag = None
        self._bulk_signature = None
        self._bulk_view = None
        self.move_journal = MoveJournal(HERE / 'logs' / 'location_history.jsonl')
        self.move_grants = False
        self.move_label = tk.StringVar(value='위치 변경 대기')
        self._move_signature = None
        self._swap_preflight = None
        self._swap_notice = None
        self._swap_resume = None
        self._mode_resume = None
        self._drag_approval = None
        self._manual_scope = None
        self._auto_groups = set()
        self.move_progress_value = tk.DoubleVar(value=0)
        self.engine.load_states(prefs.get('last_displays', {}))
        self.selected = None
        self.page = 0
        self.client = None
        self.connected = False
        self.subscriptions_ready = False
        self._dirty = True
        self._last_refresh = 0.0
        self._last_save = 0.0
        self._seen_groups = []
        self._hidden_groups = {v for v in prefs.get("hidden_groups",[]) if isinstance(v,str) and group_parts(v)}
        # Legacy filter-only deletions become temporary hides; preserve their saved RFID/DISPLAY.
        self._hidden_groups.update(v for v in prefs.get('pinned_hidden_groups',[]) if isinstance(v,str) and group_parts(v))
        self._pinned_hidden_groups = {v for v in prefs.get('deleted_groups',[]) if isinstance(v,str) and group_parts(v)}
        self._hidden_groups.update(self._pinned_hidden_groups)
        self._forget_rack_cells(self._pinned_hidden_groups)
        self.records = []
        self.rx_count = self.tx_count = self.invalid_count = 0
        self._build()
        previous = prefs.get('selected')
        if isinstance(previous, list) and len(previous) == 2 and tuple(previous) in self.engine.cells:
            self.selected = tuple(previous)
            self.rfid.set(self.sim.assignments.get(self.selected,self.engine.cells[self.selected].logic.rfid or ''))
        self.group_filter.set(prefs.get('group') if prefs.get('group') == '전체' or group_parts(prefs.get('group')) else PLACEHOLDER_GROUP)
        self._refresh(force=True)
        self._after_process = self.root.after(50, self._process)
        self._after_tick = self.root.after(100, self._tick)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        # On a locally configured MQTT host, ensure Mosquitto exists and
        # immediately connect without requiring the user to press CONNECT.
        self._save()  # consume the previous clean-exit candidate; crash cannot replay it
        self.root.after(250, self._initial_connection)

    def _build(self):
        top = ttk.Frame(self.root, padding=(12, 10))
        top.pack(fill='x')
        ttk.Label(top, text='Broker IP (실제 MQTT 접속 주소)').grid(row=0, column=0, sticky='w')
        ttk.Entry(top, textvariable=self.broker, width=23).grid(row=1, column=0, padx=(0, 8), sticky='w')
        ttk.Label(top, text='MQTT Port').grid(row=0, column=1, sticky='w')
        ttk.Entry(top, textvariable=self.port, width=7).grid(row=1, column=1, padx=(0, 10), sticky='w')
        ttk.Button(top, text='CONNECT', command=self.connect).grid(row=1, column=2, padx=3)
        ttk.Button(top, text='DISCONNECT', command=self.disconnect).grid(row=1, column=3, padx=3)
        ttk.Button(top, text='SYNC ALL ONLINE', command=self.sync_all).grid(row=1, column=4, padx=3)
        ttk.Button(top, text='MQTT DIAG', command=self.diagnose_mqtt).grid(row=1, column=5, padx=3)
        ttk.Button(top, text='BROKER START / CHECK', command=self.start_local_broker).grid(row=0, column=5, padx=3)
        ttk.Checkbutton(top, text='이 PC에서 Mosquitto 실행 (해제: 외부 Broker 접속만)',
                        variable=self.local_broker_enabled, command=self._save).grid(row=2, column=0, columnspan=3, sticky='w', pady=(5, 0))
        ttk.Button(top, text='IP·PORT 저장', command=self.save_broker_settings).grid(row=2, column=3, padx=3)
        ttk.Button(top, text='BROKER STOP', command=self.stop_local_broker).grid(row=2, column=5, padx=3)
        ttk.Checkbutton(top, text='v10 방식: 0.0.0.0으로 LAN 수신 (입력 IP로 Controller 접속)',
                        variable=self.broker_v10_compatible, command=self._save).grid(
                            row=3, column=0, columnspan=5, sticky='w', pady=(4, 0))
        ttk.Label(top, textvariable=self.local_broker_state, foreground='#12653b').grid(row=0, column=6, padx=(12, 0), sticky='w')
        ttk.Label(top, textvariable=self.connection, foreground='#176399').grid(row=1, column=6, padx=(12, 0), sticky='w')
        ttk.Checkbutton(top,text='시작 시 Broker 자동 연결',variable=self.auto_connect_startup,
                        command=self._startup_option_changed).grid(row=2,column=6,sticky='w',padx=(12,0))
        top.grid_columnconfigure(6, weight=1)

        toolbar = ttk.Frame(self.root, padding=(12, 0, 12, 6))
        toolbar.pack(fill='x')
        ttk.Label(toolbar, text='Rack filter').pack(side='left')
        self.group_box = ttk.Combobox(toolbar, textvariable=self.group_filter,
                                      state='readonly', width=27, values=['전체', PLACEHOLDER_GROUP])
        self.group_box.pack(side='left', padx=(6, 12))
        self.group_box.bind('<<ComboboxSelected>>', self._rack_selected)
        ttk.Button(toolbar, text='선택 랙 삭제', command=self.remove_selected_rack_filter).pack(side='left', padx=(0,8))
        ttk.Label(toolbar, textvariable=self.rack_summary, foreground='#176399', font=('Segoe UI', 10, 'bold')).pack(side='left', padx=(0,8))
        ttk.Button(toolbar, text='전체 랙 대시보드', command=self.open_rack_dashboard).pack(side='left', padx=(0,8))
        ttk.Button(toolbar, text='선택 해제', command=lambda: self._set_rack_filter('전체')).pack(side='left', padx=(0,8))
        alertbar=ttk.Frame(self.root,padding=(12,0,12,4));alertbar.pack(fill='x')
        ttk.Button(alertbar,text='오류 / OFFLINE 이력',command=self.open_alert_history).pack(side='left',padx=(0,8))
        ttk.Button(alertbar,text='전체 랙 배치',command=self.open_rack_map).pack(side='left',padx=(0,8))
        ttk.Checkbutton(alertbar,text='알림음',variable=self.alert_sound).pack(side='left',padx=(0,8))
        self.alert_status_widget=ttk.Label(alertbar,textvariable=self.alert_label,foreground='#b91c1c');self.alert_status_widget.pack(side='left',fill='x',expand=True)
        toolbar = ttk.Frame(self.root, padding=(12, 0, 12, 6))
        toolbar.pack(fill='x')
        ttk.Label(toolbar, text='랙 번호').pack(side='left')
        ttk.Spinbox(toolbar, from_=0, to=999, textvariable=self.rack_number, width=5).pack(side='left',padx=4)
        ttk.Button(toolbar, text='선택 랙 표시', command=self.choose_rack_number).pack(side='left',padx=(0,10))
        ttk.Label(toolbar, text='Search').pack(side='left')
        ttk.Entry(toolbar, textvariable=self.search, width=23).pack(side='left', padx=(6, 14))
        self.search.trace_add('write', lambda *_: self._filter_changed())
        ttk.Label(toolbar, textvariable=self.counter, font=('Segoe UI', 10, 'bold')).pack(side='right')

        layoutbar = ttk.Frame(self.root, padding=(12, 0, 12, 7))
        layoutbar.pack(fill='x')
        ttk.Checkbutton(layoutbar, text='실제 랙 3층×4열 (F3 → F1)', variable=self.rack_view,
                        command=self.switch_view).pack(side='left',padx=(0,14))
        ttk.Label(layoutbar, text='목록형 열/행').pack(side='left')
        ttk.Label(layoutbar, text='Columns').pack(side='left', padx=(10, 4))
        self.columns_spin = ttk.Spinbox(layoutbar, from_=1, to=MAX_COLUMNS, increment=1,
                                        textvariable=self.grid_columns, width=4)
        self.columns_spin.pack(side='left')
        ttk.Label(layoutbar, text='Rows').pack(side='left', padx=(12, 4))
        self.rows_spin = ttk.Spinbox(layoutbar, from_=1, to=MAX_ROWS, increment=1,
                                     textvariable=self.grid_rows, width=4)
        self.rows_spin.pack(side='left')
        self.grid_apply_btn = ttk.Button(layoutbar, text='APPLY GRID', command=self.apply_grid)
        self.grid_apply_btn.pack(side='left', padx=(10, 4))
        self.grid_reset_btn = ttk.Button(layoutbar, text='RESET 4×5', command=self.reset_grid)
        self.grid_reset_btn.pack(side='left', padx=(2, 12))
        ttk.Label(layoutbar, textvariable=self.layout_label, foreground='#176399').pack(side='left')
        ttk.Label(layoutbar, text='(1~10 each · large grids scroll)',
                  foreground='#657383').pack(side='right')
        self.columns_spin.bind('<Return>', lambda _event: self.apply_grid())
        self.rows_spin.bind('<Return>', lambda _event: self.apply_grid())
        self._set_grid_controls()

        simbar = ttk.LabelFrame(self.root, text='WCS 시뮬레이터 (실제 WCS와 동시 제어 금지)', padding=5)
        simbar.pack(fill='x', padx=12, pady=(0,5))
        self.mode_combo = ttk.Combobox(simbar, textvariable=self.sim_mode, values=('Observe','Manual','Auto'), state='readonly', width=10)
        self.mode_combo.pack(side='left')
        self.mode_combo.bind('<<ComboboxSelected>>', self._mode_selected)
        ttk.Label(simbar,text='RFID 읽기 지연(초)').pack(side='left',padx=(8,3))
        ttk.Spinbox(simbar,from_=0.2,to=60,increment=0.5,textvariable=self.sim_delay,width=6).pack(side='left')
        ttk.Button(simbar,text='전체 랙 모드 적용',command=self.apply_sim_mode).pack(side='left',padx=5)
        ttk.Button(simbar,text='랙별 RFID 12셀 설정',command=self.edit_rack_rfids).pack(side='left',padx=5)
        ttk.Button(simbar,text='즉시 정지',command=self.stop_sim).pack(side='left',padx=5)
        ttk.Label(simbar,textvariable=self.sim_label,foreground='#176399').pack(side='left',padx=6)
        ttk.Checkbutton(top,text='Observe 대기 중 초기 센서 SYNC 자동 (WCS 재판정 가능)',variable=self.observe_auto_sync,command=self._save).grid(row=4,column=0,columnspan=6,sticky='w')

        # Fixed shortcuts outside the scrollable right-side Notebook.
        quick = ttk.LabelFrame(self.root, text='보드 유지보수 · 빠른 실행', padding=4)
        quick.pack(fill='x', padx=12, pady=(0,5))
        ttk.Button(quick, text='일괄 보드 OTA', command=self.bulk_dialog).pack(side='left', padx=3)
        ttk.Button(quick, text='일괄 보드 재부팅', command=self.bulk_restart_dialog).pack(side='left', padx=3)
        ttk.Button(quick, text='Location Code 변경 / 교환', command=self.location_dialog).pack(side='left', padx=3)
        ttk.Button(quick, text='선택 보드 재부팅', command=self.remote_restart).pack(side='left', padx=3)
        ttk.Button(quick, text='두 랙 / 다중 재배치', command=self.multi_location_dialog).pack(side='left', padx=3)
        ttk.Button(quick, text='랙 필터 정리', command=self.rack_filter_dialog).pack(side='left', padx=3)
        ttk.Label(quick, text='일괄 작업: 특정 랙 선택', foreground='#536e86').pack(side='left', padx=5)
        move_progress=ttk.Frame(self.root)
        move_progress.pack(fill='x',padx=12,pady=(0,3))
        ttk.Button(move_progress,text='위치 교환 중지',command=self.cancel_location).pack(side='right')
        ttk.Button(move_progress,text='랙 순차 BLINK 검수',command=self.rack_blink_dialog).pack(side='right',padx=4)
        ttk.Button(move_progress,text='랙 DISPLAY 갱신',command=self.refresh_observe_rack).pack(side='right',padx=4)
        ttk.Progressbar(move_progress,variable=self.move_progress_value,maximum=100,length=125).pack(side='right',padx=5)
        ttk.Label(move_progress,textvariable=self.move_label,wraplength=780,foreground='#176399').pack(side='left',fill='x',expand=True)

        body = ttk.Frame(self.root, padding=(12, 0, 12, 4))
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=7)
        body.columnconfigure(1, weight=3)
        body.rowconfigure(0, weight=1)

        self.left = ttk.LabelFrame(body, text='Boards', padding=6)
        self.left.grid(row=0, column=0, sticky='nsew', padx=(0, 10))
        self.left.rowconfigure(0, weight=1)
        self.left.columnconfigure(0, weight=1)
        # The scrollable canvas prevents 8x8/10x10 layouts from shrinking text to
        # unreadable sizes. Layouts smaller than the viewport expand to fill it.
        self.card_canvas = tk.Canvas(self.left, background='#f7f9fc',
                                     highlightthickness=0, bd=0)
        self.card_canvas.grid(row=0, column=0, sticky='nsew')
        self.card_vscroll = ttk.Scrollbar(self.left, orient='vertical',
                                          command=self.card_canvas.yview)
        self.card_vscroll.grid(row=0, column=1, sticky='ns')
        self.card_hscroll = ttk.Scrollbar(self.left, orient='horizontal',
                                          command=self.card_canvas.xview)
        self.card_hscroll.grid(row=1, column=0, sticky='ew')
        self.card_canvas.configure(yscrollcommand=self.card_vscroll.set,
                                   xscrollcommand=self.card_hscroll.set)
        self.card_canvas.bind('<Configure>', self._size_card_grid)
        self.card_grid = None
        self.card_window = None
        self.cards = []
        self._build_card_grid()

        right_container = ttk.LabelFrame(body, text='Selected board / independent control', padding=4)
        right_container.grid(row=0, column=1, sticky='nsew')
        right_container.rowconfigure(0,weight=1)
        right_container.columnconfigure(0,weight=1)
        right_canvas = tk.Canvas(right_container, background='#f3f6fa',highlightthickness=0,borderwidth=0)
        right_canvas.grid(row=0,column=0,sticky='nsew')
        right_scroll = ttk.Scrollbar(right_container,orient='vertical',command=right_canvas.yview)
        right_scroll.grid(row=0,column=1,sticky='ns')
        right_canvas.configure(yscrollcommand=right_scroll.set)
        right = ttk.Frame(right_canvas,padding=8)
        right_window = right_canvas.create_window(0,0,window=right,anchor='nw')
        right.bind('<Configure>',lambda _event: right_canvas.configure(scrollregion=right_canvas.bbox('all')))
        right_canvas.bind('<Configure>',lambda event: right_canvas.itemconfigure(right_window,width=event.width))
        ttk.Label(right, textvariable=self.selected_label, font=('Segoe UI', 11, 'bold'),
                  wraplength=300).pack(anchor='w', pady=(0, 8))
        ttk.Label(right, textvariable=self.sensor_label).pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.pending_label, wraplength=300).pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.display_label, wraplength=300).pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.blink_label).pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.last_message_label, wraplength=300,
                  foreground='#536e86').pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.client_id_label, wraplength=300,
                  foreground='#16567e').pack(anchor='w', pady=3)
        ttk.Label(right, textvariable=self.fw_label, wraplength=300,
                  foreground='#17577b').pack(anchor='w', pady=3)
        maintenance = ttk.LabelFrame(right, text='보드 관리 (유지보수 전용)', padding=5)
        maintenance.pack(fill='x', pady=8)
        tabs=ttk.Notebook(maintenance);tabs.pack(fill='x')
        position=ttk.Frame(tabs,padding=3);firmware=ttk.Frame(tabs,padding=3);diagnostic=ttk.Frame(tabs,padding=3)
        tabs.add(position,text='위치');tabs.add(firmware,text='OTA / 재부팅');tabs.add(diagnostic,text='정보')
        ttk.Button(position,text='Location Code 이동 / 위치 교환',command=self.location_dialog).pack(fill='x')
        ttk.Checkbutton(position,text='드래그 위치 변경 활성화 (같은 ERX)',variable=self.drag_enabled,command=self._authorize_drag).pack(anchor='w')
        ttk.Button(firmware,text='펌웨어 버전 / 구버전 일괄 OTA',command=self.bulk_dialog).pack(fill='x',pady=2)
        ttk.Button(firmware,text='선택 보드 INO / BIN OTA',command=self.selected_ino_ota).pack(fill='x',pady=2)
        ttk.Button(diagnostic,text='보드 정보 조회 (재부팅 불필요)',command=self.board_info_dialog).pack(fill='x',pady=2)
        ttk.Button(firmware,text='선택 보드 원격 재부팅',command=self.remote_restart).pack(fill='x',pady=2)
        ttk.Label(firmware,textvariable=self.reboot_label,wraplength=290).pack(anchor='w')
        ttk.Label(firmware,textvariable=self.bulk_label,wraplength=290).pack(anchor='w')
        ttk.Button(firmware,text='일괄 OTA 중지',command=self.cancel_bulk).pack(fill='x',pady=2)
        ttk.Button(position,text='BLINK → 실물 위치 선택 / 교환',command=self.identify_swap_dialog).pack(fill='x',pady=2)
        ttk.Button(diagnostic,text='랙 / 전체 보드 Excel 저장',command=self.export_boards).pack(fill='x',pady=2)
        ttk.Button(position,text='랙 순차 BLINK 검수',command=self.rack_blink_dialog).pack(fill='x',pady=2)
        ttk.Button(position,text='위치 확인 BLINK ON',command=lambda:self.identify_location(True)).pack(fill='x',pady=2)
        ttk.Button(position,text='위치 확인 BLINK OFF',command=lambda:self.identify_location(False)).pack(fill='x',pady=2)
        ttk.Label(position,textvariable=self.move_label,wraplength=290).pack(anchor='w')
        ttk.Button(position,text='다음 단계 실행',command=self.run_location_step).pack(fill='x',pady=2)
        ttk.Button(position,text='위치 변경 중지',command=self.cancel_location).pack(fill='x',pady=2)
        ttk.Button(position,text='위치 변경 이력',command=self.location_history).pack(fill='x',pady=2)
        ttk.Button(firmware,text='랙 보드 일괄 원격 재부팅',command=self.bulk_restart_dialog).pack(fill='x',pady=2)
        ttk.Button(firmware,text='재부팅 대기열 중지',command=lambda:self._reboot_stop('사용자 중지: 이미 전송된 명령은 취소되지 않습니다.')).pack(fill='x',pady=2)
        ttk.Button(diagnostic,text='선택 보드 실시간 정보 요청',command=self.request_live_info).pack(fill='x',pady=2)
        ttk.Button(diagnostic,text='현재 랙 전체 실시간 MAC 요청',command=self.request_rack_info).pack(fill='x',pady=2)
        ttk.Label(diagnostic,textvariable=self._info_status,wraplength=290).pack(anchor='w')
        ttk.Separator(right).pack(fill='x', pady=12)
        ttk.Label(right, textvariable=self.assigned_label,wraplength=300).pack(anchor='w')
        ttk.Label(right, text='RFID (수동 INBOUND / 시험 RFID 입력)').pack(anchor='w')
        ttk.Entry(right, textvariable=self.rfid).pack(fill='x', pady=(2, 4))
        ttk.Button(right,text='선택 셀 시험 RFID 저장',command=self.save_cell_rfid).pack(fill='x',pady=(0,6))
        ttk.Button(right,text='DISPLAY / SYNC / OTA JSON 미리보기',command=self.preview_wcs).pack(fill='x',pady=(0,6))
        ttk.Label(right, text='ERROR code (LCD hidden)').pack(anchor='w')
        ttk.Entry(right, textvariable=self.error_code).pack(fill='x', pady=(2, 9))
        ttk.Label(right, text='Send state to this board only').pack(anchor='w', pady=(0, 4))
        stateframe = ttk.Frame(right)
        stateframe.pack(fill='x')
        for i, state in enumerate(STATES):
            ttk.Button(stateframe, text=state, command=lambda s=state: self.set_state(s)).grid(
                row=i // 2, column=i % 2, sticky='ew', padx=2, pady=3)
        stateframe.columnconfigure(0, weight=1)
        stateframe.columnconfigure(1, weight=1)
        action = ttk.Frame(right)
        action.pack(fill='x', pady=(14, 2))
        for i, (label, callback) in enumerate([
            ('BLINK STATE ON', lambda: self.set_blink(True)),
            ('BLINK OFF', lambda: self.set_blink(False)),
            ('SEND SYNC', self.send_sync),
            ('RESEND DISPLAY', self.resend),
        ]):
            ttk.Button(action, text=label, command=callback).grid(row=i//2, column=i%2,
                                                               sticky='ew', padx=2, pady=3)
        action.columnconfigure(0, weight=1)
        action.columnconfigure(1, weight=1)
        ttk.Label(right, text='BLINK: current state color/RFID ↔ BLACK, every 0.5s.\n'
                 'EMPTY is WHITE by specification.\n'
                 'Observe 적용: RESEND DISPLAY / 랙 DISPLAY 갱신은 새 SYNC 후 3초 센서 판정.\n'
                 'Auto: 3초 양쪽 ON → INBOUNDING → RFID 지연 → INBOUND.', foreground='#657383',
                 justify='left', wraplength=300).pack(anchor='w', pady=(8, 0))
        ota_box = ttk.LabelFrame(right, text='WCS Standard OTA · selected board ONLY', padding=5)
        ota_box.pack(fill='x', pady=(8, 0))
        ttk.Label(ota_box, text='Target version').grid(row=0, column=0, sticky='w')
        ttk.Entry(ota_box, textvariable=self.ota_version_input, width=15).grid(row=0,column=1,sticky='ew')
        ttk.Label(ota_box, text='HTTPS firmware URL').grid(row=1, column=0, sticky='w')
        ttk.Entry(ota_box, textvariable=self.ota_url_input).grid(row=1,column=1,sticky='ew')
        ttk.Label(ota_box,text='새 eRackId (선택)').grid(row=2,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_erack_id).grid(row=2,column=1,sticky='ew')
        ttk.Label(ota_box,text='새 Location Code (선택)').grid(row=3,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_location_code).grid(row=3,column=1,sticky='ew')
        ttk.Button(ota_box,text='선택 보드 ID 불러오기',command=self.fill_identity_from_selection).grid(
            row=4,column=0,columnspan=2,sticky='ew',pady=(3,0))
        ttk.Label(ota_box,text='새 Broker IP (선택)').grid(row=5,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_broker_host).grid(row=5,column=1,sticky='ew')
        ttk.Label(ota_box,text='새 Broker Port').grid(row=6,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_broker_port).grid(row=6,column=1,sticky='ew')
        ttk.Label(ota_box,text='새 Wi-Fi SSID (선택)').grid(row=7,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_wifi_ssid).grid(row=7,column=1,sticky='ew')
        ttk.Label(ota_box,text='새 Wi-Fi 비밀번호').grid(row=8,column=0,sticky='w')
        ttk.Entry(ota_box,textvariable=self.new_wifi_password,show='*').grid(row=8,column=1,sticky='ew')
        ttk.Button(ota_box, text='① 펌웨어 OTA (+ 선택한 설정 변경)',
                   command=self.send_ota).grid(row=9,column=0,columnspan=2,sticky='ew',pady=(5,0))
        ttk.Button(ota_box, text='② ID 변경 / 위치 교환',
                   command=self.send_identity_only).grid(row=10,column=0,columnspan=2,sticky='ew',pady=(3,0))
        ttk.Button(ota_box,text='③ Broker만 변경',
                   command=self.send_broker_only).grid(row=11,column=0,columnspan=2,sticky='ew',pady=(3,0))
        ttk.Button(ota_box,text='④ Wi-Fi만 변경',
                   command=self.send_wifi_only).grid(row=12,column=0,columnspan=2,sticky='ew',pady=(3,0))
        ttk.Button(ota_box,text='⑤ Broker + Wi-Fi 동시 변경',
                   command=self.send_broker_wifi).grid(row=13,column=0,columnspan=2,sticky='ew',pady=(3,0))
        ttk.Label(ota_box, text='단독 변경 버튼은 다른 입력란에 값이 있어도 해당 항목만 전송합니다.\n'
                  '설정만 변경하는 명령은 버전 숫자로 차단하지 않습니다.\n'
                  '보드에 설정 변경 기능이 없으면 응답 없이 시간 초과될 수 있습니다.\n'
                  '다른 Wi-Fi에서도 Broker에 접근할 수 있어야 완료됩니다.',
                  foreground='#657383', justify='left',wraplength=310).grid(row=14,column=0,columnspan=2,sticky='w')
        ota_box.columnconfigure(1,weight=1)

        nav = ttk.Frame(self.root, padding=(12, 3, 12, 5))
        nav.pack(fill='x')
        self.prev_button = ttk.Button(nav, text='◀ PREVIOUS', command=lambda: self.change_page(-1))
        self.prev_button.pack(side='left')
        self.first_button = ttk.Button(nav, text='FIRST', command=lambda: self.goto_page(0))
        self.first_button.pack(side='left', padx=4)
        ttk.Label(nav, textvariable=self.page_label, font=('Segoe UI', 11, 'bold')).pack(side='left', padx=12)
        self.last_button = ttk.Button(nav, text='LAST', command=self.goto_last)
        self.last_button.pack(side='left', padx=4)
        self.next_button = ttk.Button(nav, text='NEXT ▶', command=lambda: self.change_page(1))
        self.next_button.pack(side='left')
        ttk.Button(nav, text='EXPORT LOG JSONL', command=self.export_log).pack(side='right')
        ttk.Label(nav, text='All boards keep receiving MQTT on every page.',
                  foreground='#52667a').pack(side='right', padx=15)

        log = ttk.LabelFrame(self.root, text='Recent MQTT events (daily JSONL stored under logs/)', padding=5)
        log.pack(fill='x', padx=12, pady=(0, 9))
        self.log_text = ScrolledText(log, height=7, wrap='none', font=('Consolas', 9))
        self.log_text.pack(fill='x')
        self.log_text.configure(state='disabled')
        # Reserve real space for navigation and logs even with the OTA panel
        # in the selected-board column. The detail panel scrolls independently.
        body.pack_forget()
        nav.pack_forget()
        log.pack_forget()
        log.pack(side='bottom',fill='x',padx=12,pady=(0,9))
        nav.pack(side='bottom',fill='x')
        body.pack(side='top',fill='both',expand=True)

    @property
    def page_size(self):
        return self.columns * self.rows

    def _size_card_grid(self, _event=None):
        if self.card_window is None:
            return
        # A card's minimum size keeps all four status rows readable even when
        # the user asks for an unusually dense layout.
        width = max(self.card_canvas.winfo_width(), self.columns * 155 + (76 if self.rack_view.get() else 12))
        height = max(self.card_canvas.winfo_height(), self.rows * 150 + (42 if self.rack_view.get() else 12))
        self.card_canvas.itemconfigure(self.card_window, width=width, height=height)
        self.card_canvas.configure(scrollregion=self.card_canvas.bbox('all'))

    def _build_card_grid(self):
        if self.card_grid is not None:
            self.card_canvas.delete(self.card_window)
            self.card_grid.destroy()
        self.card_grid = ttk.Frame(self.card_canvas)
        self.card_window = self.card_canvas.create_window(0, 0, window=self.card_grid,
                                                           anchor='nw')
        self.card_grid.bind('<Configure>', self._size_card_grid)
        shift = 1 if self.rack_view.get() else 0
        if self.rack_view.get():
            self.card_grid.columnconfigure(0, weight=0, minsize=53)
            self.card_grid.rowconfigure(0, weight=0, minsize=28)
            for col in range(4):
                ttk.Label(self.card_grid, text=f'C{col+1}열', anchor='center',
                          font=('Segoe UI', 10, 'bold')).grid(row=0,column=col+1,sticky='ew')
            for row, floor in enumerate((3,2,1)):
                ttk.Label(self.card_grid, text=f'F{floor}\n{floor}층', anchor='center',
                          font=('Segoe UI', 10, 'bold')).grid(row=row+1,column=0,sticky='nsew')
        for col in range(self.columns):
            self.card_grid.columnconfigure(col+shift, weight=1, minsize=155, uniform='boardcol')
        for row in range(self.rows):
            self.card_grid.rowconfigure(row+shift, weight=1, minsize=150, uniform='boardrow')
        self.cards = []
        for index in range(self.page_size):
            row, col = divmod(index, self.columns)
            cellframe = tk.Frame(self.card_grid, bg='#e7ebf2', highlightthickness=2,
                                 highlightbackground='#c7d3e2', bd=0)
            cellframe.grid(row=row+shift, column=col+shift, padx=3, pady=3, sticky='nsew')
            head = tk.Label(cellframe, text='', bg='#e7ebf2', fg='#243a54',
                            font=('Segoe UI', 9, 'bold'), anchor='center')
            head.pack(fill='x', pady=(7, 0))
            desc = tk.Label(cellframe, text='', bg='#e7ebf2', fg='#354f68',
                            font=('Segoe UI', 9, 'bold'), wraplength=148)
            desc.pack(fill='both', expand=True, padx=4, pady=3)
            sensors = tk.Label(cellframe, text='', bg='#e7ebf2', fg='#354f68',
                               font=('Segoe UI', 8))
            sensors.pack(fill='x', pady=1)
            online = tk.Label(cellframe, text='', bg='#e7ebf2', fg='#354f68',
                              font=('Segoe UI', 8))
            online.pack(fill='x', pady=(0, 6))
            for widget in (cellframe, head, desc, sensors, online):
                widget.bind('<Button-1>', lambda e, idx=index: self._drag_start(e,idx))
                widget.bind('<B1-Motion>', self._drag_motion)
                widget.bind('<ButtonRelease-1>', self._drag_end)
            self.cards.append((cellframe, head, desc, sensors, online))
        self.left.configure(text=('실제 랙 배치 · F3(위) / F2(중간) / F1(아래) · 4열 × 3층'
                                  if self.rack_view.get() else
                                  f'보드 목록 · {self.columns}열 × {self.rows}행'))
        self.layout_label.set(('고정 4열 × 3층 = 12셀/랙' if self.rack_view.get() else
                               f'{self.columns}열 × {self.rows}행 = {self.page_size}대/페이지'))
        self._size_card_grid()
        self.card_canvas.xview_moveto(0)
        self.card_canvas.yview_moveto(0)

    def _set_grid_controls(self):
        state = 'disabled' if self.rack_view.get() else 'normal'
        for widget in (self.columns_spin, self.rows_spin, self.grid_apply_btn, self.grid_reset_btn):
            widget.configure(state=state)

    def choose_rack_number(self):
        try:
            chosen = rack_group(self.rack_number.get())
        except ValueError as exc:
            messagebox.showwarning('랙 번호', str(exc))
            return
        if not self.rack_view.get():
            self.rack_view.set(True)
            self.switch_view()
        self._set_rack_filter('전체' if chosen == self.group_filter.get() else chosen)

    def _rack_selected(self, _event=None):
        chosen = self.group_filter.get()
        if group_parts(chosen) and chosen == getattr(self, '_last_group_filter', None):
            chosen = '전체'
        self._set_rack_filter(chosen)

    def _set_rack_filter(self, chosen):
        if chosen in self._hidden_groups:
            chosen = '전체'
        previous = getattr(self, '_last_group_filter', self.group_filter.get())
        self.group_filter.set(chosen)
        if chosen != previous:
            self._drag_approval=None
            self.drag_enabled.set(False)
            # The rack filter controls presentation only. Never reset a running
            # sensor debounce, RFID timer or approved maintenance scope here.
            self.selected = None
            self._drag = None
        self._filter_changed()
        self._save()

    def switch_view(self):
        self._drag_approval=None
        self.drag_enabled.set(False)
        self._drag=None
        if self.rack_view.get():
            self.list_columns, self.list_rows = self.columns, self.rows
            self.columns, self.rows = 4, 3
        else:
            self.columns, self.rows = self.list_columns, self.list_rows
        self.page = 0
        self.selected = None
        self._set_grid_controls()
        self._build_card_grid()
        self._dirty = True
        self._refresh(force=True)
        self._save()

    def _display_items(self):
        if self.rack_view.get():
            from rack_layout import board_group
            hidden=getattr(self,'_hidden_groups',set())
            visible={k:c for k,c in self.engine.cells.items() if board_group(c) not in hidden}
            return physical_items(self.group_filter.get(), visible,
                                  default=PLACEHOLDER_GROUP if PLACEHOLDER_GROUP not in hidden else None)
        return [(cell.location,cell) for cell in self._filtered_cells()]

    def apply_grid(self):
        if self.rack_view.get(): return
        try:
            columns, rows = validate_grid_size(self.grid_columns.get(),
                                               self.grid_rows.get())
        except ValueError as exc:
            messagebox.showwarning('Grid size', str(exc))
            self.grid_columns.set(str(self.columns))
            self.grid_rows.set(str(self.rows))
            return
        if (columns, rows) == (self.columns, self.rows):
            self._save()
            return
        old_first_index = self.page * self.page_size
        cells = self._filtered_cells()
        preferred_index = next((i for i, cell in enumerate(cells) if cell.key == self.selected),
                               old_first_index)
        self.columns, self.rows = columns, rows
        self.list_columns, self.list_rows = columns, rows
        self.page = preferred_index // self.page_size
        self._build_card_grid()
        self._dirty = True
        self._refresh(force=True)
        self._save()

    def reset_grid(self):
        self.grid_columns.set(str(DEFAULT_COLUMNS))
        self.grid_rows.set(str(DEFAULT_ROWS))
        self.apply_grid()

    def stop_sim(self, reason='사용자 정지'):
        # Preserve already approved mode only for reversible maintenance pauses.
        temporary = {'Broker 연결 변경','일괄 재부팅','원격 재부팅',
                     '위치 기능 확인','자동 위치 변경 확인','랙 순차 BLINK 검수',
                     '실물 위치 확인','INO 컴파일','일괄 OTA'}
        transport_failure = reason in {'DISPLAY 송신 실패','재접속 DISPLAY 송신 실패','재접속 SYNC 송신 실패',
                                       '초기 DISPLAY 실패','초기 SYNC 실패','자동 DISPLAY 갱신 실패','DISPLAY 갱신 실패','DISPLAY 갱신 SYNC 실패'}
        if transport_failure:
            now=time.monotonic()
            self._resume_failures=[t for t in self._resume_failures if now-t<60]
            if len(self._resume_failures)<3 and (self._current_control() or self._mode_resume):
                self._resume_failures.append(now)
                self._resume_after=now+5
                temporary.add(reason)
            else:
                reason += ' / 자동 재시도 한도 또는 실행 권한 없음'
        if reason in temporary:
            current = self._current_control()
            if current and not getattr(self,'_mode_resume',None):
                client,endpoint,mode,scope,delay,manual,group=current
                self._mode_resume=dict(client=client,endpoint=endpoint,mode=mode,delay=delay,
                                       manual=manual,scope=scope,group=group,reasons=set())
            if getattr(self,'_mode_resume',None):self._mode_resume['reasons'].add(reason)
        else:
            self._mode_resume=None
            self._startup_pending=None
        self._board_recovery.clear()
        self.sim.configure('Observe', delay=self.sim.delay)
        self._manual_scope = None
        self._swap_resume = None
        note='자동 재개 대기' if getattr(self,'_mode_resume',None) else '재적용 필요'
        if transport_failure and self._mode_resume:note+=f' (5초 후 재시도 {len(self._resume_failures)}/3)'
        if self._startup_pending and reason=='Broker 연결 변경':note='자동 시작 대기'
        if self._startup_pending and reason == 'Broker 연결 변경':
            self.sim_label.set(f'{self.sim_mode.get()} · Broker 연결 / 자동 시작 대기')
        else:
            self.sim_label.set(f'{self.sim_mode.get()} 일시정지 · {reason} / {note}')
        if reason not in temporary and reason not in ('Broker 연결 해제','모드 적용 대기'):
            self._startup_observe_blocked = True
            if not self._closed:self._save()
        self._log('MODE PAUSE','-',f'{reason} / {note}')
        self._dirty = True

    def _resume_approved_mode(self):
        job=getattr(self,'_mode_resume',None)
        if not job:return False
        if time.monotonic()<self._resume_after:return False
        if (self.client is not job['client'] or self._active_endpoint!=job['endpoint']
                or self.sim_mode.get()!=job['mode']):
            self.stop_sim('Broker 또는 모드 변경 / 재적용 필요');return False
        seq=getattr(self,'_rack_blink',None)
        inspection_busy=bool(self._identify_dialog and not (seq and seq.phase in ('DONE','STOPPED') and '랙 순차 BLINK 검수' in job['reasons']))
        if (not self.connected or not self.subscriptions_ready or not self.events.empty()
                or self._swap_preflight or self.moves.active or self.moves.recovery_pending
                or self.bulk.active or self._ino_building or self._reboot_active()
                or self._local_ota is not None or inspection_busy or self._info_requests):return False
        reasons=job['reasons']
        if (('일괄 OTA' in reasons and self.bulk.phase!='DONE')
                or (reasons & {'일괄 재부팅','원격 재부팅'} and self.reboot.phase!='DONE')
                or ('자동 위치 변경 확인' in reasons and self.moves.phase not in ('DONE','ROLLED_BACK'))):
            self.stop_sim('유지보수 결과 확인 필요');return False
        try:
            if self.move_journal.unfinished():
                self.stop_sim('미완료 위치 이력 확인 필요');return False
        except OSError:
            self.stop_sim('위치 이력 확인 실패');return False
        scope=job['scope']
        mode=job['mode'];manual=job['manual']
        try:
            self.sim.configure(mode,scope,job['delay'])
            self._manual_scope=manual if mode=='Manual' else None
        except ValueError as exc:
            self.stop_sim(str(exc));return False
        self._mode_resume=None;self._swap_resume=None
        self._observe_sync_sent.clear()
        self.sim_label.set(f'{mode} · 자동 적용 / 전체 랙 DISPLAY 갱신' if ALL_RACKS in (scope,manual) else f'{mode} · 자동 적용 / DISPLAY 자동 갱신')
        for cell in list(self.engine.cells.values()):
            if cell.online is True and (self.sim.active(cell) or self._manual_target(cell)):
                if mode=='Auto' and '자동 위치 변경 확인' in reasons and cell.key in self.moves.reserved and cell.logic.state not in ('ERROR','DISABLED'):
                    cell.logic.state=None;cell.logic.rfid='';cell.logic.error_code=''
                if 'Broker 연결 변경' in reasons or any('실패' in r for r in reasons):
                    self._queue_board_recovery(cell)
                elif not self._prepare_sim_cell(cell):
                    self.stop_sim('자동 DISPLAY 갱신 실패');return False
        self._poll_board_recovery()
        if not self._current_control():return False
        self._log('MODE RESUME','-',f'{mode} 자동 복구: '+', '.join(sorted(reasons)))
        self._dirty=True;self._save();return True

    def _mode_selected(self, _event=None):
        # A different selection must not leave the previous mode publishing.
        if self.sim.mode != self.sim_mode.get() or self.sim.scope is None and self.sim.mode == 'Observe' or getattr(self,'_mode_resume',None):
            self.stop_sim('모드 선택 변경')
        self._save()

    def _manual_target(self, cell):
        return self.sim.mode == 'Manual' and scope_contains(self._manual_scope, cell)

    def _init_auto_group(self, cell):
        # Generate defaults once per newly discovered group, not on every reconnect.
        if cell.group not in self._auto_groups:
            self.sim.update({k:v for k,v in rack_assignments(*cell.group).items() if k not in self.sim.assignments})
            self._auto_groups.add(cell.group)

    def _prepare_sim_cell(self, cell):
        self._board_recovery.pop(cell.key,None)
        # Observe refresh waits for a fresh stable sensor pair even when
        # the desired DISPLAY is identical to the previous command.
        if self.sim.mode == 'Observe':
            self.sim.request_observe_refresh(cell)
            self._observe_sync_sent.add(cell.key)
            return self._send_sync(cell)
        if self.sim.mode == 'Auto' and self.sim.scope == ALL_RACKS:
            try: self._init_auto_group(cell)
            except ValueError as exc:
                self._log('AUTO STOP',cell.location,str(exc));return False
        cell.logic.reset_sensors()
        if not self._send_sync(cell):
            return False
        command = self.engine.resend(cell)
        return not command or self._send(cell, 'display', command)

    def _queue_board_recovery(self, cell):
        # An ONLINE event is not proof of fresh sensors or a restored LCD.
        self._board_recovery[cell.key] = dict(attempts=0, due=0.0, status='SYNC 대기')
        self.sim.cancel(cell)
        self.sim.observe_refresh.discard(cell.key)
        self._dirty=True

    def _poll_board_recovery(self):
        if (not self._board_recovery or not self.connected or not self.subscriptions_ready
                or self.client is None or not self.events.empty() or self._swap_preflight
                or self.moves.active or self.moves.recovery_pending or self.bulk.active
                or self._ino_building or self._reboot_active() or self._local_ota is not None
                or self._identify_dialog or self._info_requests or self._mode_resume):return
        now=time.monotonic()
        for key,job in list(self._board_recovery.items()):
            cell=self.engine.cells.get(key)
            if cell is None or cell.online is not True or not (self.sim.active(cell) or self._manual_target(cell)):
                self._board_recovery.pop(key,None);continue
            if key in self.moves.conflicted:
                if job['status']!='MAC 충돌 / 복구 보류':
                    job['status']='MAC 충돌 / 복구 보류';self._dirty=True
                continue
            logic=cell.logic
            if job['attempts'] and None not in logic.sensors.values():
                # Use a fresh, unchanged pair, even if the saved DISPLAY matches.
                if logic.sensor_changed_at is None or logic.clock()-logic.sensor_changed_at < logic.debounce:
                    if job['status']!='센서 3초 안정 대기':
                        job['status']='센서 3초 안정 대기';self._dirty=True
                    continue
                before=dict(vars(logic))
                if self.sim.mode=='Observe':
                    # Existing Observe semantics: no RFID; latched errors preserved.
                    try: command=self.sim.step(cell,self._send)
                    except RuntimeError:
                        self.stop_sim('재접속 DISPLAY 송신 실패');return
                    if not command and key in self.sim.observe_refresh:continue
                else:
                    command=(logic.tick() or self.engine.resend(cell)) if self.sim.mode=='Auto' else self.engine.resend(cell)
                    if command and not self._send(cell,'display',command):
                        vars(logic).update(before);self.stop_sim('재접속 DISPLAY 송신 실패');return
                self._board_recovery.pop(key,None)
                self._log('BOARD RECOVERY',self.engine.topic(cell,'status'), '센서 확인 / DISPLAY '+('재전송' if command else '저장값 없음'))
                self._dirty=True;continue
            if now<job['due']:continue
            if job['attempts']>=3:
                if job['status']!='센서 응답 없음 / 복구 대기':
                    job['status']='센서 응답 없음 / 복구 대기';self._dirty=True
                    self._log('BOARD RECOVERY WAIT',self.engine.topic(cell,'sync'),'3회 SYNC 후 센서 응답 미완료; 이 보드만 대기')
                continue
            if self.sim.mode=='Auto' and self.sim.scope==ALL_RACKS:
                try:self._init_auto_group(cell)
                except ValueError as exc:
                    self.stop_sim(str(exc));return
            if self.sim.mode=='Observe':self.sim.request_observe_refresh(cell)
            else:
                logic.reset_sensors();cell.reset_sensor_observation()
            self._observe_sync_sent.add(key)
            if not self._send_sync(cell):
                self.stop_sim('재접속 SYNC 송신 실패');return
            job['attempts']+=1;job['due']=now+5.0
            job['status']=f"센서 응답 대기 ({job['attempts']}/3)";self._dirty=True
            self._log('BOARD RECOVERY',self.engine.topic(cell,'sync'),job['status'])

    def apply_sim_mode(self, startup_job=None):
        if startup_job is None:self._startup_pending=None
        mode = self.sim_mode.get()
        if startup_job is None and (self.sim.mode != mode or getattr(self,'_mode_resume',None)):
            self.stop_sim('모드 적용 대기')
        self._save()
        if self._swap_preflight or self.moves.active or self.moves.recovery_pending or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota is not None or self._identify_dialog:
            messagebox.showwarning('유지보수','유지보수 중에는 DISPLAY 송신을 시작할 수 없습니다.')
            self.stop_sim('유지보수 중'); return
        scope = ALL_RACKS if mode in ('Auto','Observe') else None
        groups = {c.group for c in self.engine.cells.values() if scope_contains(ALL_RACKS,c)}
        try:
            delay = float(self.sim_delay.get()) if mode=='Auto' else self.sim.delay
            if not 0.2 <= delay <= 60:
                raise ValueError('RFID 지연 0.2~60초')
            if not self.connected or not self.subscriptions_ready:
                raise ValueError('MQTT 연결 및 status/sensor/display SUBACK QoS1 확인 후 모드를 적용하세요.')
            missing = {k:v for group in groups for k,v in rack_assignments(*group).items() if k not in self.sim.assignments} if mode=='Auto' else {}
        except ValueError as exc:
            if startup_job is not None:
                self.stop_sim(str(exc));return
            messagebox.showwarning('WCS simulator', str(exc)); return
        extra = f'\n미할당 {len(missing)}셀에 TEST RFID 자동 생성 (기존값 유지)' if missing else ''
        if mode=='Observe':extra+='\n센서 3초 판정으로 LCD에 EMPTY/INBOUNDING/ERROR 송신 (RFID/INBOUND 없음)'
        startup_client=self.client
        startup_endpoint=self._active_endpoint
        prompt=(f'이전 정상 종료 시 실행 모드: {mode}\nBroker: {startup_endpoint[0]}:{startup_endpoint[1]}\n새 센서 응답 확인 후 DISPLAY 복구.\n\n' if startup_job is not None else '')
        approved=(startup_job is not None) or messagebox.askyesno('이전 모드 복구 확인' if startup_job is not None else 'WCS 테스트 모드', prompt+f'{mode} / 전체 랙 (현재 {len(groups)}개, 이후 ONLINE 등록 포함){extra}\n현재 Broker의 모든 일반 랙에 적용합니다. R990~R999 임시 주소 제외.\n실제 WCS 송신을 중지한 시험 환경인가요?')
        if startup_job is not None:
            if self._closed:return
            valid=(self._startup_pending is startup_job and self.client is startup_client and self._active_endpoint==startup_endpoint
                   and self.connected and self.subscriptions_ready and self.sim_mode.get()==mode and self.events.empty()
                   and not self._startup_busy() and self.auto_connect_startup.get())
            if not valid:
                # A packet arriving between checks is not grounds for losing the job.
                if self._startup_pending is startup_job and self.client is startup_client and self._active_endpoint==startup_endpoint:
                    self.sim_label.set(f'{mode} · 연결/안전 상태 확인 후 자동 복구 대기')
                return
            self._startup_pending=None
        elif not approved:return
        try:
            self.sim.update(missing)
            self.sim.configure(mode, scope, delay)
            self._auto_groups=groups if mode=='Auto' else set()
            self._manual_scope=ALL_RACKS if mode=='Manual' else None
            self._mode_resume=None
            self._startup_observe_blocked=False
            self._resume_failures=[];self._resume_after=0.0
        except ValueError as exc:
            if startup_job is not None:self.stop_sim(str(exc));return
            messagebox.showerror('RFID 설정',str(exc)); return
        self._board_recovery.clear()
        self.sim_label.set(f'{mode} · 전체 랙 실행 중' + (' / RFID 없음' if mode=='Observe' else ''))
        if mode!='Observe' and self.selected in self.sim.assignments:
            self.rfid.set(self.sim.assignments[self.selected])
        if startup_job is not None:
            self._observe_sync_sent.clear()
            for cell in self.engine.cells.values():
                if cell.online is True and (self.sim.active(cell) or self._manual_target(cell)):
                    self._queue_board_recovery(cell)
            self._log('STARTUP MODE','-',f'{mode} 자동 시작 / 보드별 새 SYNC')
            self._poll_board_recovery()
        elif mode == 'Manual':
            for cell in self.engine.cells.values():
                if self._manual_target(cell) and cell.online is True:
                    if not self._prepare_sim_cell(cell):
                        self.stop_sim('초기 DISPLAY 실패'); break
        if startup_job is None and mode in ('Auto','Observe'):
            self._observe_sync_sent.clear()
            for cell in self.engine.cells.values():
                if self.sim.active(cell) and cell.online is True:
                    if not self._prepare_sim_cell(cell):
                        self.stop_sim('초기 SYNC 실패'); break
        self._save()
        self._dirty = True

    def save_cell_rfid(self):
        cell = self._selected_cell()
        if not cell: return
        try:
            self.sim.update({cell.key: self.rfid.get()})
        except ValueError as exc:
            messagebox.showerror('RFID',str(exc)); return
        self._save(); self._refresh(force=True)

    def edit_rack_rfids(self):
        scope = group_parts(self.group_filter.get())
        if not scope:
            messagebox.showwarning('RFID','전체 대신 특정 랙을 선택하세요.'); return
        try: defaults = rack_assignments(*scope)
        except ValueError as exc: messagebox.showerror('RFID',str(exc)); return
        win = tk.Toplevel(self.root); win.title('12셀 시험 RFID · '+ ' / '.join(scope))
        win.transient(self.root); win.grab_set()
        frame = ttk.Frame(win,padding=12); frame.pack(fill='both',expand=True)
        ttk.Label(frame,text='실제 RFID 리더가 아닌 시험용 할당값 (미등록 셀도 미리 설정 가능)').grid(row=0,column=0,columnspan=2,sticky='w')
        entries = {}
        for i,key in enumerate(defaults,1):
            ttk.Label(frame,text=key[1]).grid(row=i,column=0,sticky='w',pady=2)
            var = tk.StringVar(value=self.sim.assignments.get(key,'')); entries[key]=var
            ttk.Entry(frame,textvariable=var,width=38).grid(row=i,column=1,sticky='ew')
        def generate():
            for key,var in entries.items():
                if not var.get().strip(): var.set(defaults[key])
        def save():
            try: self.sim.update({k:v.get() for k,v in entries.items()})
            except ValueError as exc: messagebox.showerror('RFID',str(exc),parent=win); return
            if self.selected in entries:
                self.rfid.set(self.sim.assignments.get(self.selected,''))
            self._save(); self._refresh(force=True); win.destroy()
        ttk.Button(frame,text='빈 셀 TEST RFID 자동 생성',command=generate).grid(row=13,column=0,pady=8)
        ttk.Button(frame,text='저장',command=save).grid(row=13,column=1,pady=8,sticky='ew')

    def preview_wcs(self):
        cell = self._selected_cell()
        if not cell: return
        win = tk.Toplevel(self.root); win.title('WCS MQTT 미리보기 (송신하지 않음)')
        win.transient(self.root); win.grab_set()
        state = tk.StringVar(value=cell.logic.state or 'EMPTY')
        ttk.Combobox(win,textvariable=state,values=STATES,state='readonly').pack(fill='x',padx=8,pady=5)
        out=ScrolledText(win,width=86,height=18); out.pack(fill='both',expand=True,padx=8,pady=5)
        def render():
            display={'refSeq':0,'state':state.get(),'rfid':self.rfid.get().strip() if state.get()=='INBOUND' else '', 'errorCode':self.error_code.get().strip() if state.get()=='ERROR' else '', 'blink':cell.logic.blink}
            ota={'version':self.ota_version_input.get().strip(),'url':self.ota_url_input.get().strip()}
            out.delete('1.0','end')
            for suffix,data in [('display',display),('sync',{}),('ota',ota)]:
                out.insert('end',self.engine.topic(cell,suffix)+'\nQoS=1 / retain=false\n'+mqtt_json(data)+'\n\n')
        ttk.Button(win,text='미리보기 갱신',command=render).pack(pady=4); render()

    def _save(self):
        try:
            port = int(self.port.get())
        except (TypeError, ValueError):
            return
        data = {'broker': self.broker.get().strip(), 'port': port,
                'group': self.group_filter.get(), 'last_rfid': self.rfid.get(),
                'last_displays': self.engine.serialize(),
                'rfid_assignments': self.sim.serialize(), 'rfid_read_delay': self.sim.delay,
                'selected': list(self.selected) if self.selected else None,
                'columns': self.list_columns, 'rows': self.list_rows,
                'rack_view': self.rack_view.get(), 'rack_number': self.rack_number.get(),
                'local_broker_enabled': self.local_broker_enabled.get(),
                'broker_v10_compatible': self.broker_v10_compatible.get(),
                'observe_auto_sync':self.observe_auto_sync.get(),
                'sim_selected_mode':self.sim_mode.get(), 'hidden_groups':sorted(getattr(self,'_hidden_groups',set())),
                'auto_connect_startup':self.auto_connect_startup.get(), 'startup_mode':self._startup_saved_mode,
                'startup_observe_blocked':self._startup_observe_blocked, 'deleted_groups':sorted(self._pinned_hidden_groups),
                'rack_map_prefs':self.rack_map_prefs}
        tmp = SETTINGS.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
            tmp.replace(SETTINGS)
            self._last_save = time.monotonic()
        except OSError as exc:
            self._log('SAVE', '-', f'Failed: {exc}')

    def _log(self, direction, topic, payload, reason=''):
        now = datetime.now().astimezone().isoformat(timespec='milliseconds')
        raw = payload.decode('utf-8', 'replace') if isinstance(payload, bytes) else str(payload)
        # Never write OTA Wi-Fi passwords to the persistent JSONL/UI logs.
        from ota_contract_v11 import redact_wifi_password
        raw = redact_wifi_password(raw)
        record = {'time': now, 'direction': direction, 'topic': topic, 'payload': raw,
                  'note': reason}
        self.records.append(record)
        if len(self.records) > 3000:
            self.records = self.records[-2500:]
        if hasattr(self, 'log_text'):
            self.log_text.configure(state='normal')
            self.log_text.insert('end', f'{now[11:23]} {direction:<8} {topic} {raw[:130]} {reason}\n')
            if int(float(self.log_text.index('end-1c').split('.')[0])) > 280:
                self.log_text.delete('1.0', '100.0')
            self.log_text.see('end')
            self.log_text.configure(state='disabled')
        try:
            logs = HERE / 'logs'
            logs.mkdir(exist_ok=True)
            with (logs / ('wcs_multi_' + now[:10] + '.jsonl')).open('a', encoding='utf-8') as file:
                file.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def _selected_cell(self, need_online=False):
        cell = self.engine.cells.get(self.selected)
        if cell is None:
            messagebox.showwarning('Select board', '먼저 보드 카드에서 대상을 선택하세요.')
            return None
        if need_online and (self.sim.mode == 'Observe' or (self.sim.mode == 'Auto' and not self.sim.active(cell))):
            messagebox.showwarning('WCS test mode', 'Manual 모드 또는 현재 Auto 대상 랙에서만 송신할 수 있습니다.')
            return None
        if need_online and (not self.connected or cell.online is not True):
            messagebox.showwarning('Board offline', '선택 보드가 ONLINE이 아닙니다. MQTT 접속과 보드 상태를 확인하세요.')
            return None
        return cell

    def _send(self, cell, suffix, data, *, identify=False):
        if (getattr(self,'_swap_preflight',None) or (getattr(self, 'moves', None) is not None and self.moves.active) or
                (getattr(self, 'bulk', None) is not None and self.bulk.active) or getattr(self,'_ino_building',False) or self._reboot_active()):
            self._log('NO SEND', cell.location, 'Location maintenance in progress')
            return False
        if not identify and (self.sim.mode in ('Observe','Auto') and not self.sim.active(cell) or
                self.sim.mode=='Manual' and self._manual_scope==ALL_RACKS and suffix in ('sync','display') and not self._manual_target(cell)):
            self._log('NO SEND', cell.location, 'Observe / Auto scope restriction')
            return False
        if not identify and self.sim.mode=='Observe' and (suffix not in ('sync','display') or (suffix=='display' and (data.get('state') not in ('EMPTY','INBOUNDING','ERROR','DISABLED') or data.get('rfid')))):
            self._log('NO SEND',cell.location,'Observe sensor-only restriction');return False
        if not self.connected or not self.subscriptions_ready or self.client is None:
            self._log('NO SEND', cell.location, 'MQTT disconnected or required SUBACK not ready')
            return False
        topic = self.engine.topic(cell, suffix)
        raw = mqtt_json(data)
        try:
            result = self.client.publish(topic, raw, qos=1, retain=False)
        except Exception as exc:
            self._log('ERROR', topic, f'publish exception: {exc}')
            return False
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            self._log('ERROR', topic, f'publish rc={result.rc}')
            return False
        audit, detail = audit_message('TX', topic, raw, 1, False,
                                       {key: self.engine.topic(cell, key) for key in ('status','sensor','display','sync','ota','ota-state')})
        self.tx_count += 1
        self._log('TX', topic, raw, audit + ' ' + detail)
        if suffix == 'display':
            cell.note_sent(data, time.monotonic())
            self._save()  # WCS holds last state; no retained display topic
        return True

    def _send_sync(self, cell):
        return self._send(cell, 'sync', {})

    def _observe_sync(self,cell):
        # Only the documented read-current-sensors command. No DISPLAY/RFID.
        if (self.sim.mode!='Observe' or not self.connected or not self.subscriptions_ready or self.client is None
                or (self.sim.scope is not None and not self.sim.active(cell))
                or cell.online is not True or self.moves.active or self.bulk.active or self._ino_building
                or self._reboot_active() or self._local_ota is not None):return False
        topic=self.engine.topic(cell,'sync')
        try:
            result=self.client.publish(topic,'{}',qos=1,retain=False)
            if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise RuntimeError(f'publish rc={result.rc}')
        except Exception as exc:
            self._log('SYNC ERROR',topic,str(exc));return False
        self.tx_count+=1;self._log('OBSERVE SYNC',topic,'{}','현재 센서 2개 요청 / DISPLAY 송신 없음')
        return True

    def _observe_initial_sync(self):
        if (self._swap_preflight or self._identify_dialog or self.sim.mode!='Observe' or not self.observe_auto_sync.get() or not self.connected
                or not self.subscriptions_ready or self.moves.active or self.bulk.active or self._ino_building
                or self._reboot_active() or self._local_ota is not None or self._info_requests or getattr(self,'_mode_resume',None) or self._startup_pending):return
        now=time.monotonic()
        if now<self._observe_sync_next:return
        for cell in list(self.engine.cells.values()):
            if cell.online is True and (self.sim.scope is None or self.sim.active(cell)) and None in cell.sensor_logic.sensors.values() and cell.key not in self._observe_sync_sent and cell.key not in self._board_recovery:
                # Once per online session; no endless automatic requests on nonresponse.
                self._observe_sync_sent.add(cell.key);self._observe_sync_next=now+0.25
                self._observe_sync(cell);break

    def send_sync(self):
        if self.sim.mode=='Observe':
            cell=self._selected_cell()
            if cell and messagebox.askyesno('센서 SYNC','현재 센서값만 요청합니다. 실제 WCS에서 센서 재판정이 발생할 수 있습니다. 계속합니까?'):
                if not self._observe_sync(cell):messagebox.showwarning('SYNC','ONLINE / SUBACK 및 유지보수 상태 확인 필요')
            return
        cell = self._selected_cell(need_online=True)
        if cell:self._send_sync(cell)

    def sync_all(self):
        if not self.connected:
            messagebox.showwarning('Not connected', 'MQTT 브로커에 먼저 연결하세요.')
            return
        if self.sim.mode == 'Observe':
            if not messagebox.askyesno('센서 SYNC ALL','ONLINE 보드의 센서 현재값만 요청합니다. 실제 WCS의 센서 재판정이 발생할 수 있습니다. 계속합니까?'):return
            count=0
            for cell in list(self.engine.cells.values()):
                if self._observe_sync(cell):
                    self._observe_sync_sent.add(cell.key);count+=1
            self._log('ACTION','-',f'Observe SYNC sent to {count} online board(s)');return
        count = 0
        for cell in list(self.engine.cells.values()):
            if cell.online is True and (self.sim.mode != 'Auto' or self.sim.active(cell)) and self._send_sync(cell):
                count += 1
        self._log('ACTION', '-', f'SYNC sent to {count} online board(s)')

    def set_state(self, state):
        if self.sim.mode != 'Manual':
            messagebox.showwarning('Manual mode', '수동 DISPLAY는 Manual 모드에서 실행하세요.')
            return
        cell = self._selected_cell(need_online=True)
        if cell is None:
            return
        before = dict(vars(cell.logic))
        try:
            rfid = self.rfid.get().strip() if state == 'INBOUND' else ''
            error = self.error_code.get().strip() if state == 'ERROR' else ''
            command = self.engine.display(cell, state, rfid, error)
        except ValueError as exc:
            messagebox.showerror('Invalid state', str(exc))
            return
        if not self._send(cell, 'display', command):
            vars(cell.logic).update(before)
        self._dirty = True

    def set_blink(self, on):
        return self.identify_location(on)

    def _refresh_observe_cells(self, cells):
        if (self.sim.mode != 'Observe' or self.sim.scope is None or not self.connected
                or not self.subscriptions_ready or self.moves.active or self.bulk.active
                or self._ino_building or self._reboot_active() or self._local_ota is not None):
            messagebox.showwarning('Observe DISPLAY', '시험 대상 랙에서 Observe 모드 적용 / MQTT 연결 / 유지보수 종료 후 실행하세요.')
            return
        targets = [c for c in cells if c.online is True and self.sim.active(c)]
        if not targets:
            messagebox.showwarning('Observe DISPLAY', '현재 Observe 대상 랙에 ONLINE 보드가 없습니다.')
            return
        count = 0
        for cell in targets:
            if not self._prepare_sim_cell(cell):
                self.stop_sim('DISPLAY 갱신 SYNC 실패')
                messagebox.showwarning('Observe DISPLAY', 'SYNC 전송 실패: 자동 제어를 중지했습니다.')
                break
            count += 1
        self._log('ACTION', '-', f'Observe DISPLAY refresh: {count} board(s), fresh SYNC + 3s')
        self._dirty = True
        self._refresh(force=True)

    def refresh_observe_rack(self):
        # Explicit rack refresh remains scoped to the visible filter; automatic
        # processing is always independent of it.
        group=group_parts(self.group_filter.get())
        cells=[c for c in self.engine.cells.values() if group is None or c.group==group]
        if self.sim.mode=='Observe':
            self._refresh_observe_cells(cells);return
        targets=[c for c in cells if c.online is True and (self.sim.active(c) or self._manual_target(c))]
        if not targets:
            messagebox.showwarning('DISPLAY','대상 랙 선택 및 모드 적용 후 갱신하세요.');return
        for cell in targets:
            if not self._prepare_sim_cell(cell):
                self.stop_sim('DISPLAY 갱신 실패');break
        self._dirty=True

    def resend(self):
        if self.sim.mode == 'Observe':
            cell = self._selected_cell()
            if cell:
                self._refresh_observe_cells([cell])
            return
        cell = self._selected_cell(need_online=True)
        if cell is None:
            return
        command = self.engine.resend(cell)
        if command:
            self._send(cell, 'display', command)
        else:
            messagebox.showinfo('No display', '이 보드에 저장된 표시 상태가 없습니다.')

    def fill_identity_from_selection(self):
        cell=self._selected_cell()
        if cell is None:
            return
        self.new_erack_id.set(cell.erack_id)
        self.new_location_code.set(cell.location)

    def _identity_for_command(self, cell):
        rack=self.new_erack_id.get().strip()
        loc=self.new_location_code.get().strip()
        if bool(rack)!=bool(loc):
            raise ValueError('ID를 바꾸려면 새 eRackId와 Location Code를 모두 입력하세요.')
        if rack and (rack,loc)==cell.key:
            return '', ''
        if rack:
            raise ValueError('ID 변경은 Location Code 이동 / 위치 교환 메뉴에서 별도로 수행하세요.')
        return rack,loc

    def _optional_wifi(self):
        from ota_contract_v11 import validate_wifi_change
        ssid=self.new_wifi_ssid.get()
        password=self.new_wifi_password.get()
        if not ssid and not password:return None
        return validate_wifi_change(ssid,password)

    def _config_version(self,cell):
        # For config-only commands, the version is a correlation token, not a
        # minimum supported build. The firmware echoes it back in ota-state.
        return cell.fw_version or 'config'

    def _optional_broker(self):
        host=self.new_broker_host.get().strip()
        if not host:return None
        host,port=validate_broker_change(host,self.new_broker_port.get().strip())
        if host==self.broker.get().strip() and port==int(self.port.get()):
            raise ValueError('새 Broker가 현재 Broker와 같습니다.')
        return {'brokerHost':host,'brokerPort':port}

    def send_broker_only(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        cell=self._selected_cell(need_online=True)
        if cell is None:return False
        try:
            broker=self._optional_broker()
            if not broker:raise ValueError('새 Broker IPv4 주소를 입력하세요.')
            rack,loc=self._identity_for_command(cell)
            command=broker_only_request(self._config_version(cell),broker['brokerHost'],broker['brokerPort'],
                                         erack_id=rack,location_code=loc)
            # Broker-only MUST NOT silently include stale Wi-Fi field values.
        except ValueError as exc:
            messagebox.showerror('Broker 변경 오류',str(exc))
            return False
        if not messagebox.askyesno('Broker 변경 확인',
             f'{cell.erack_id}/{cell.location}\n새 Broker: {broker["brokerHost"]}:{broker["brokerPort"]}\n\n'
             '기존 Broker에 명령을 전송합니다. 보드가 재부팅한 뒤 새 Broker에서 확인해야 합니다.\n'
             '접속에 실패하면 보드는 기존 Broker로 자동 복귀합니다.'):
            return False
        sent=self._send(cell,'ota',command)
        if sent:self.engine.observe_ota(self.engine.topic(cell,'ota'),command)
        return sent

    def send_ota(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        """Standard OTA with optional ID, Broker and Wi-Fi changes."""
        cell = self._selected_cell(need_online=True)
        if cell is None:
            return False
        version = self.ota_version_input.get().strip()
        url = self.ota_url_input.get().strip()
        try:
            command = validate_https_ota_request(version, url)
            rack,loc=self._identity_for_command(cell)
            if rack and version == cell.fw_version:
                raise ValueError('같은 버전은 OTA가 SKIPPED 처리됩니다. 아래 ID만 변경 버튼을 사용하세요.')
            command = extend_ota_identity(command,rack,loc)
            broker=self._optional_broker()
            if broker:
                command.update(broker)
            wifi=self._optional_wifi()
            if wifi:command.update(wifi)
        except ValueError as exc:
            messagebox.showerror('OTA 설정 오류', str(exc))
            return False
        moving=f'{rack}/{loc}' if rack else '변경 없음'
        if not messagebox.askyesno('선택 보드 OTA 확인',
                f'대상: {cell.erack_id}/{cell.location}\n'
                f'변경 후 ID: {moving}\n'
                f'현재 FW: {cell.fw_version or "unknown"}\n'
                f'새 FW: {version}\nHTTPS URL: {url}\n\n'
                '한 대만 업데이트합니다. ID를 바꾸면 기존 MQTT 주소에서 사라집니다. 계속할까요?'):
            return False
        sent=self._send(cell, 'ota', command)
        if sent:
            self.engine.observe_ota(self.engine.topic(cell,'ota'),command)
            self._dirty=True
        return sent

    def send_identity_only(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        return self.location_dialog()

    def _info_summary(self):
        scope=self._info_scope
        if not scope:return
        counts={v:sum(self._info_results.get(k,'').startswith(v) for k in scope) for v in ('실시간','응답 대기','실패','제외')}
        self._info_status.set(f"정보 요청 {len(scope)}셀 · 확인 {counts['실시간']} / 대기 {counts['응답 대기']} / 실패 {counts['실패']} / 제외 {counts['제외']}")
        self._dirty=True

    def _request_infos(self,keys):
        self._location_ready()
        if self.moves.active or self.bulk.active or self._reboot_active() or self._ino_building:raise ValueError('유지보수 진행 중')
        if self._info_requests:raise ValueError('이전 정보 요청 완료/시간 초과 후 다시 요청하세요.')
        self._info_scope=list(dict.fromkeys(keys));self._info_results={}
        for key in self._info_scope:
            cell=self.engine.cells.get(key)
            if cell is None or cell.online is not True:
                self._info_results[key]='제외: 미등록/OFFLINE';continue
            token=uuid.uuid4().hex
            topic=self.engine.topic(cell,'sync');raw=mqtt_json({'erackInfoRequest':token})
            try:
                result=self.client.publish(topic,raw,qos=1,retain=False)
                if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise ValueError('정보 요청 송신 실패')
                self._info_requests[key]=(token,time.monotonic()+12,self.client)
                self._info_results[key]='응답 대기'
                self.tx_count+=1;self._log('INFO REQUEST',topic,raw,'optional diagnostic; normal SYNC unchanged')
            except Exception as exc:self._info_results[key]='실패: '+str(exc)
        self._info_summary()
        return bool(self._info_requests)

    def request_live_info(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        cell=self._selected_cell()
        if cell is None:return False
        try:return self._request_infos([cell.key])
        except Exception as exc:messagebox.showwarning('실시간 정보',str(exc));return False

    def request_rack_info(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        try:
            group=group_parts(self.group_filter.get())
            if not group:raise ValueError('특정 랙을 먼저 선택하세요.')
            keys=[(group[0],loc) for loc,_ in physical_items(' / '.join(group),self.engine.cells)]
            return self._request_infos(keys)
        except Exception as exc:messagebox.showwarning('랙 실시간 정보',str(exc));return False

    def _confirm_requested_info(self,key,info,retain,duplicate):
        pending=getattr(self,'_info_requests',{}).get(key)
        if not pending or retain or duplicate or not info.get('request_id'):return
        token,deadline,client=pending
        if info['request_id']!=token or time.monotonic()>=deadline or client is not self.client:return
        self._info_requests.pop(key,None)
        try:
            self.moves.confirm_info(key,info,self.engine.cells)
            if info.get('ip'):self.engine.cells[key].wifi_ip_live=True
            self._info_results[key]='실시간 MAC 확인 / '+('위치 변경 지원' if key in self.moves.move_verified else '위치 변경 기능 미확인')
        except ValueError as exc:self._info_results[key]='실패: '+str(exc)
        self._info_summary()

    def bulk_restart_dialog(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        try:
            self._location_ready()
            if self.moves.active or self.bulk.active or self._reboot_active() or self._ino_building or self._local_ota or self.move_journal.unfinished():raise ValueError('다른 유지보수 작업 중')
            group=group_parts(self.group_filter.get())
            if not group:raise ValueError('대상 랙 선택 필요')
        except ValueError as exc:messagebox.showwarning('일괄 재부팅',str(exc));return False
        win=tk.Toplevel(self.root);win.title('랙 일괄 원격 재부팅');win.geometry('760x520')
        panel=ttk.Frame(win,padding=12);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text='버전 제한 없음 · Ctrl/Shift 다중 선택 · 명령 응답 검증 후 한 대씩 진행').pack(anchor='w')
        tree=ttk.Treeview(panel,columns=('loc','fw','mac','result'),show='headings',selectmode='extended')
        for c,t in zip(('loc','fw','mac','result'),('Location','FW','MAC','가능 여부')):tree.heading(c,text=t);tree.column(c,width=160)
        tree.pack(fill='both',expand=True);items={}
        for loc,cell in physical_items(' / '.join(group),self.engine.cells):
            if not cell:continue
            try:expected=self.reboot.candidate(cell.key,self.engine.cells,self.moves);result='가능'
            except ValueError as exc:expected=None;result=str(exc)
            row=tree.insert('','end',values=(loc,cell.fw_version,expected[0] if expected else cell.board_mac,result));items[row]=(cell.key,expected)
            if expected:tree.selection_add(row)
        def start():
            chosen=[items[x] for x in tree.selection()]
            if not chosen or any(v is None for k,v in chosen):messagebox.showwarning('일괄 재부팅','ONLINE / MAC 확인 가능한 보드만 선택하세요.',parent=win);return
            if not messagebox.askyesno('일괄 재부팅',f'{len(chosen)}대 순차 재부팅 / 표시 버전 제한 없음. 구형 소스가 configOnly를 지원하지 않으면 응답 실패로 중단합니다. WCS 중지와 대상 확인에 동의합니까?',parent=win):return
            try:
                self._location_ready()
                if self.moves.active or self.bulk.active or self._reboot_active() or self._ino_building or self._local_ota or self.move_journal.unfinished():raise ValueError('다른 유지보수 작업 중')
                for k,v in chosen:
                    if self.reboot.candidate(k,self.engine.cells,self.moves)!=v:raise ValueError('대상 변경')
                self.stop_sim('일괄 재부팅');self.reboot=RemoteReboot();self._reboot_signature=None;self._reboot_queue=list(chosen);self._next_reboot();win.destroy()
            except ValueError as exc:messagebox.showwarning('일괄 재부팅',str(exc),parent=win)
        ttk.Button(panel,text='선택 보드 일괄 재부팅',command=start).pack(side='left')
        return True

    def _next_reboot(self):
        pending=getattr(self,'_reboot_queue',[])
        if not pending or self.reboot.active:return
        if self.reboot.phase=='STOPPED':pending.clear();return
        key,expected=pending.pop(0)
        try:
            self._location_ready()
            if self.moves.active or self.bulk.active or self._ino_building or self._local_ota or self.move_journal.unfinished():raise ValueError('다른 유지보수 작업 중')
            cmd=self.reboot.begin(key,self.engine.cells,self.moves,expected)
            topic=self.engine.topic(self.engine.cells[key],'ota');raw=mqtt_json(cmd)
            self._log('REBOOT INTENT',topic,raw)
            result=self.client.publish(topic,raw,qos=1,retain=False)
            if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise ValueError('재부팅 송신 실패')
            self.tx_count+=1;self.engine.observe_ota(topic,cmd);self._reboot_update()
        except Exception as exc:
            pending.clear();self.reboot.stop(str(exc));self._log('REBOOT STOP','-',str(exc));self._reboot_update()

    def _reboot_active(self):
        return (getattr(self,'reboot',None) is not None and self.reboot.active) or bool(getattr(self,'_reboot_queue',[]))

    def _reboot_update(self):
        r=getattr(self,'reboot',None)
        if r is None:return
        pending=len(getattr(self,'_reboot_queue',[]))
        sig=(r.phase,r.detail,r.rebooting,r.offline,r.online,pending)
        if sig==self._reboot_signature:return
        self._reboot_signature=sig
        self.reboot_label.set(r.phase+' · '+r.detail+(f' / 대기 {pending}대' if pending else ''))
        self._log('REMOTE REBOOT',r.key[1] if r.key else '-',r.detail)
        self._dirty=True

    def _reboot_event(self,key,suffix,data,retained=False,duplicate=False):
        if self._reboot_active():
            self.reboot.event(key,suffix,data,self.moves,retained,duplicate);self._reboot_update()

    def _reboot_stop(self,reason):
        getattr(self,'_reboot_queue',[]).clear()
        for k in getattr(self,'_info_requests',{}):self._info_results[k]='실패: 요청 중단/연결 변경'
        getattr(self,'_info_requests',{}).clear()
        if 'Broker' in reason or '구독' in reason:
            for k in self._info_scope:
                if self._info_results.get(k,'').startswith('실시간'):self._info_results[k]='실패: 이전 연결 정보 (다시 요청 필요)'
        self._info_summary()
        if self.reboot.active:self.reboot.stop(reason)
        self._reboot_update()

    def remote_restart(self, key=None, parent=None):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        cell=self._selected_cell() if key is None else self.engine.cells.get(key)
        if cell is None:return False
        try:
            self._location_ready()
            if self.moves.active or self.bulk.active or self._ino_building or self._local_ota is not None or self._reboot_active() or self.move_journal.unfinished():
                raise ValueError('다른 유지보수 작업 또는 미완료 위치 이력 확인 필요')
            key=cell.key;expected=self.reboot.candidate(key,self.engine.cells,self.moves)
            endpoint=self._active_endpoint;client=self.client
            evidence='실시간' if key in self.moves.live and self.moves.macs.get(key)==expected[0] else 'Broker 저장값 (실물 신원 미확인)'
            if not messagebox.askyesno('선택 보드 원격 재부팅',f'{key[0]} / {key[1]}\nMAC: {expected[0]} ({evidence})\nFW: {expected[1]}\n\n동일한 ID를 configOnly로 다시 저장하고 재부팅합니다. 펌웨어 다운로드는 하지 않습니다. 표시 버전 제한은 없으며 실제 configOnly 응답을 확인합니다.\n현재 주소의 실제 보드가 맞고 WCS 송신/운전이 중지되었습니까?',parent=parent or self.root):
                return False
            self._location_ready()
            if (self.client is not client or self._active_endpoint!=endpoint or self.moves.active or self.bulk.active or self._ino_building or self._local_ota is not None or self._reboot_active() or self.move_journal.unfinished()):raise ValueError('승인 중 Broker / 유지보수 상태 변경')
            command=self.reboot.begin(key,self.engine.cells,self.moves,expected)
            self.stop_sim('원격 재부팅')
            topic=self.engine.topic(cell,'ota');raw=mqtt_json(command)
            self._log('REBOOT INTENT',topic,raw)
            result=self.client.publish(topic,raw,qos=1,retain=False)
            if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise RuntimeError(f'publish rc={result.rc}')
            self.tx_count+=1;self.engine.observe_ota(topic,command);self._reboot_update()
            return True
        except Exception as exc:
            self._reboot_stop('전송/검증 실패: '+str(exc))
            messagebox.showwarning('원격 재부팅',str(exc));return False

    def _location_ready(self):
        if not self.connected or not self.subscriptions_ready or not self.move_grants or self.client is None:
            raise ValueError('MQTT 연결 및 status/sensor/display/ota/ota-state/info QoS1 SUBACK이 필요합니다.')

    def _move_record(self, action):
        self.move_journal.append(action,self.moves,self._active_endpoint)

    def _move_update(self):
        m=self.moves
        signature=(m.phase,m.index,m.detail,m.token,m.rebooting,m.offline,m.online,m.new_mac,m.recovering,m.recovery_pending)
        if signature==self._move_signature:return
        self._move_signature=signature
        scope=' ↔ '.join(sorted({k[0] for v in m.original_steps for k in (v.source,v.target)}))+' · ' if m.steps else ''
        mode='복구 ' if m.recovering else '교환/이동 '
        self.move_label.set(f'{scope}{mode}{m.phase} {m.index}/{len(m.steps)}: {m.detail}')
        if m.phase in ('DONE','ROLLED_BACK'):self._save()
        if m.phase in ('DONE','ROLLED_BACK'):
            try:
                # Shared handoff is a hint, never permission to overwrite USB records.
                from controller_registry_sync import publish_move_hint
                publish_move_hint(m,self._active_endpoint)
            except (OSError,ValueError) as exc:
                self._log('REGISTRY SYNC','',str(exc))

        if m.phase!='IDLE':
            try:self._move_record(m.phase)
            except OSError as exc:
                if m.active or m.recovery_pending:m.fail('이력 저장 실패: 추가 이동 중지')
                self.move_label.set(f'{m.phase}: {m.detail} / 이력 저장 오류: {exc}')
        if m.steps and not self._swap_preflight:
            self.move_progress_value.set(40+60*m.index/max(1,len(m.steps)) if m.active else (100 if m.phase in ('DONE','ROLLED_BACK') else 40+60*m.index/max(1,len(m.steps))))
        if self._swap_notice and m.phase in ('DONE','ROLLED_BACK','STOPPED') and not m.recovery_pending:
            source,target=self._swap_notice;self._swap_notice=None
            first={};last={}
            for step in m.original_steps:
                first.setdefault(step.mac,step.source);last[step.mac]=step.target
            text='\n'.join('/'.join(first[mac])+' → '+'/'.join(dest) for mac,dest in last.items())+'\n'+m.detail
            if m.phase!='DONE':self._swap_resume=None
            if m.phase=='STOPPED' and getattr(self,'_mode_resume',None):self.stop_sim('위치 변경 결과 확인 필요')
            fn=messagebox.showinfo if m.phase=='DONE' else messagebox.showwarning
            title={'DONE':'위치 변경 성공','ROLLED_BACK':'교환 실패 · 원위치 복구 완료','STOPPED':'위치 변경 실패'}[m.phase]
            self.root.after_idle(lambda f=fn,t=title,d=text:f(t,d,parent=self.root))
        self._dirty=True

    def _location_occupied(self):
        return set(self.engine.cells)|set(self.moves.reported)|set(self.moves.reported_status)|set(self.moves.live)|set(self.moves.conflicted)

    def _suggest_spare(self,source,target,excluded=()):
        return self.moves.suggest_spare(source,target,self.engine.cells,self.move_journal.used_addresses(),self.move_journal.released_spares(self._active_endpoint),excluded)

    def _validate_spare(self,spare,source,excluded):
        from ota_contract_v11 import validate_identity_move
        validate_identity_move(*spare)
        reusable=self.moves.reusable_spares(self.engine.cells,self.move_journal.released_spares(self._active_endpoint))
        if spare[0]!=source[0] or spare in excluded or (spare not in reusable and (spare in self._location_occupied() or spare in self.move_journal.used_addresses())):
            raise ValueError('임시 주소 중복 또는 안전 해제 미확인: '+ '/'.join(spare))

    def _forget_rack_cells(self, groups):
        """Remove local records only; never publish MQTT or alter a physical board."""
        from rack_layout import board_group
        groups=set(groups)
        keys=[k for k,c in self.engine.cells.items() if board_group(c) in groups]
        for key in keys:
            cell=self.engine.cells.pop(key)
            self.sim.cancel(cell);self.sim.observe_refresh.discard(key)
            self._board_recovery.pop(key,None);self._observe_sync_sent.discard(key)
            self._alert_ota_endpoint.pop(key,None)
            for name in ('live','move_verified','conflicted'):
                getattr(self.moves,name).discard(key)
            for name in ('macs','versions','reported','reported_status'):
                getattr(self.moves,name).pop(key,None)
        # Include pre-assigned RFID for empty positions in this rack.
        from wcs_multi_core import rack_of
        self.sim.update({k:'' for k in self.sim.assignments if f'{k[0]} / {rack_of(k[1])}' in groups})
        self._auto_groups.difference_update(group_parts(g) for g in groups)
        if self.selected in keys:self.selected=None

    def _deleted_group(self, erack, location):
        from wcs_multi_core import rack_of
        return f'{erack} / {rack_of(location)}' in self._pinned_hidden_groups

    def _rediscover_rack(self, erack, location):
        from wcs_multi_core import rack_of
        group=f'{erack} / {rack_of(location)}'
        if group in self._pinned_hidden_groups:
            self._pinned_hidden_groups.discard(group);self._hidden_groups.discard(group)
            self._log('RACK REDISCOVERED','-',group+' / 자동 재등록')
            self._dirty=True;self._save()

    def _remove_rack_filters(self, groups, parent=None):
        groups = {g for g in groups if group_parts(g)}
        if not groups:
            messagebox.showwarning('랙 삭제', '삭제할 특정 랙을 선택하세요.', parent=parent or self.root)
            return False
        from rack_layout import board_group
        if self._startup_busy() or not self.events.empty() or getattr(self,'_rack_blink',None) and self._rack_blink.active:
            messagebox.showwarning('랙 삭제','유지보수/자동 복구 또는 수신 처리 중에는 삭제할 수 없습니다.',parent=parent or self.root);return False
        cells=[c for c in self.engine.cells.values() if board_group(c) in groups]
        if any(c.online is True or c.ota_state in ('DOWNLOADING','REBOOTING','REQUEST OBSERVED') and not c.ota_result for c in cells):
            messagebox.showwarning('랙 삭제','ONLINE 또는 OTA 진행 중인 보드가 있는 랙은 삭제할 수 없습니다. 작업 종료 및 보드 연결 해제 후 삭제하세요.',parent=parent or self.root);return False
        if not messagebox.askyesno('랙 등록 삭제', f'{len(groups)}개 랙의 로컬 등록, 저장 DISPLAY 및 시험 RFID를 삭제합니다.\n실물 주소/펌웨어 및 오류 이력은 유지합니다.\n다시 ONLINE 또는 새 센서/정보 수신 시 자동 등록됩니다. 계속할까요?', parent=parent or self.root):
            return False
        # A modal confirmation processes Tk callbacks; re-check before mutation.
        if self._startup_busy() or not self.events.empty() or any(c.online is True or c.ota_state in ('DOWNLOADING','REBOOTING','REQUEST OBSERVED') and not c.ota_result for c in self.engine.cells.values() if board_group(c) in groups):
            messagebox.showwarning('랙 삭제','연결 또는 작업 상태가 변경되었습니다. 다시 확인하세요.',parent=parent or self.root);return False
        self._pinned_hidden_groups.update(groups)
        self._hidden_groups.update(groups)
        self._forget_rack_cells(groups)
        if self.group_filter.get() in groups:self._set_rack_filter('전체')
        self._log('RACK DELETED','-',', '.join(sorted(groups)))
        self._dirty=True;self._refresh(force=True);self._save()
        return True

    def remove_selected_rack_filter(self):
        self._remove_rack_filters([self.group_filter.get()])

    def rack_filter_dialog(self):
        from rack_layout import board_group
        win=tk.Toplevel(self.root);win.title('랙 필터 정리 / 삭제 복원');win.geometry('780x440')
        ttk.Label(win,text='등록 삭제는 로컬 데이터 제거 후 ONLINE/새 센서·정보 수신 시 자동 재등록됩니다. 임시 숨김은 ONLINE 재발견 시 복원됩니다. 실물 주소와 오류 이력은 유지합니다.',wraplength=620).pack(anchor='w',padx=10,pady=10)
        tree=ttk.Treeview(win,columns=('status','filter'),show='tree headings',selectmode='extended')
        tree.heading('#0',text='ERX / R');tree.heading('status',text='ONLINE / 등록');tree.heading('filter',text='필터');tree.column('#0',width=220);tree.column('status',width=120);tree.column('filter',width=100);tree.pack(fill='both',expand=True,padx=10)
        def refresh():
            tree.delete(*tree.get_children())
            for g in sorted(set(discover_groups(self.engine.cells.values(),self.group_filter.get()))|self._hidden_groups):
                cells=[c for c in self.engine.cells.values() if board_group(c)==g];n=sum(c.online is True for c in cells)
                tree.insert('', 'end',iid=g,text=g,values=(f'{n} / {len(cells)}','삭제/재인식 대기' if g in self._pinned_hidden_groups else '숨김' if g in self._hidden_groups else '표시'))
        def change(hide):
            selection=tree.selection()
            if hide:
                if any(board_group(c) in selection and c.online is True for c in self.engine.cells.values()):messagebox.showwarning('랙 필터','ONLINE 랙은 숨길 수 없습니다.',parent=win);return
                if any(board_group(c) in selection and c.online is None for c in self.engine.cells.values()) and not messagebox.askyesno('상태 미확인 랙','필터에서만 숨깁니다. ONLINE 재발견 시 자동 표시합니다. 계속할까요?',parent=win):return
                self._hidden_groups.update(selection)
                if self.group_filter.get() in selection:self._set_rack_filter('전체')
            else:
                self._hidden_groups.difference_update(selection)
                self._pinned_hidden_groups.difference_update(selection)
            self._dirty=True;self._refresh(force=True);self._save();refresh()
        bar=ttk.Frame(win);bar.pack(fill='x',padx=10,pady=10)
        ttk.Button(bar,text='선택 랙 필터에서 삭제 (숨김)',command=lambda:change(True)).pack(side='left')
        ttk.Button(bar,text='선택 랙 등록 삭제',command=lambda: (self._remove_rack_filters(tree.selection(),win) and refresh())).pack(side='left',padx=6)
        ttk.Button(bar,text='선택 랙 복원',command=lambda:change(False)).pack(side='left',padx=6)
        ttk.Button(bar,text='새로고침',command=refresh).pack(side='left')
        refresh()

    def multi_location_dialog(self):
        from rack_layout import physical_slots
        from multi_location import swap_slots,changed_mapping
        try:
            self._location_ready()
            if self._swap_preflight or self.moves.active or self.bulk.active or self._reboot_active() or self._ino_building or self._local_ota or self._info_requests:raise ValueError('다른 유지보수 진행 중')
            groups=[g for g in discover_groups(self.engine.cells.values(),None) if g not in self._hidden_groups]
            if not groups:raise ValueError('등록 랙이 없습니다.')
        except ValueError as exc:messagebox.showwarning('다중 위치 재배치',str(exc));return
        client,endpoint=self.client,self._active_endpoint
        # Snapshot addresses, including offline/unknown cells. No MQTT TX while editing.
        original={k:k for k in self.engine.cells};layout=dict(original)
        snapshot={k:(self.moves.reported.get(k,{}).get('mac'),c.fw_version,c.online) for k,c in self.engine.cells.items()}
        win=tk.Toplevel(self.root);win.title('두 랙 미리보기 / 여러 보드 재배치');win.geometry('1000x640')
        top=ttk.Frame(win,padding=10);top.pack(fill='x')
        ttk.Label(top,text='두 랙을 선택한 뒤 보드를 드래그하거나 두 셀을 순서대로 클릭하세요. 적용 전에는 실제 주소가 바뀌지 않습니다.',wraplength=960).pack(anchor='w')
        body=ttk.Frame(win,padding=8);body.pack(fill='both',expand=True)
        status=tk.StringVar(value='');summary=tk.StringVar(value='');chosen=[None];drag=[None];widgets={};panels=[]
        first=self.group_filter.get() if self.group_filter.get() in groups else groups[0]
        second=next((g for g in groups if g!=first),first)
        variables=[tk.StringVar(value=first),tk.StringVar(value=second)]
        def choose(a,b):
            if a==b:return
            try:
                if layout.get(a) is None:raise ValueError('출발 셀에 보드가 없습니다.')
                for k in (a,b):
                    orig=layout.get(k)
                    if orig is not None and snapshot[orig][2] is not True:raise ValueError('OFFLINE/미확인 등록 보드는 교환할 수 없습니다.')
                swap_slots(layout,a,b);chosen[0]=None;status.set('배치 변경됨 · 아직 송신하지 않음');render()
            except ValueError as exc:status.set(str(exc))
        def press(event,key):drag[0]=(key,event.x_root,event.y_root)
        def release(event,key):
            d=drag[0];drag[0]=None
            if d is None:return
            if abs(event.x_root-d[1])+abs(event.y_root-d[2])>=8:
                w=win.winfo_containing(event.x_root,event.y_root)
                while w is not None and w not in widgets:w=getattr(w,'master',None)
                if w in widgets:choose(d[0],widgets[w])
                return
            if chosen[0] is None:
                if layout.get(key) is None:status.set('출발 보드를 먼저 선택하세요.');return
                chosen[0]=key;status.set('대상 셀 선택');render()
            else:
                a=chosen[0];chosen[0]=None;choose(a,key);render()
        def render(*_):
            widgets.clear()
            for var,grid in zip(variables,panels):
                for w in grid.winfo_children():w.destroy()
                for i,(loc,_) in enumerate(physical_slots(var.get(),self.engine.cells)):
                    key=(group_parts(var.get())[0],loc);layout.setdefault(key,None)
                    orig=layout.get(key);mac,fw,online=snapshot.get(orig,('', '', None))
                    title=loc.rsplit('-',2)[-2]+'-'+loc.rsplit('-',1)[-1]
                    desc=('/'.join(orig)+'\n'+str(mac or 'MAC 미확인')+'\n'+('ONLINE' if online is True else 'OFFLINE/미확인')) if orig else '미등록'
                    label=tk.Label(grid,text=title+'\n'+desc,relief='solid',bd=1,bg='#dbeafe' if chosen[0]==key else '#fff1c5' if orig and orig!=key else '#e7ebf2',fg='#243a54',wraplength=108,height=5,width=14,font=('Segoe UI',9),cursor='hand2')
                    label.grid(row=i//4,column=i%4,padx=2,pady=3,sticky='nsew');widgets[label]=key
                    label.bind('<ButtonPress-1>',lambda e,k=key:press(e,k));label.bind('<ButtonRelease-1>',lambda e,k=key:release(e,k))
            m=changed_mapping(layout);summary.set(f'변경 예정 {len(m)}대\n'+'\n'.join('/'.join(a)+' → '+'/'.join(b) for a,b in list(m.items())[:4])+ ('\n… 나머지는 승인창에 표시' if len(m)>4 else ''))
        for i,var in enumerate(variables):
            frame=ttk.LabelFrame(body,text=f'랙 {i+1}',padding=6);frame.pack(side='left',fill='both',expand=True,padx=4)
            cb=ttk.Combobox(frame,textvariable=var,values=groups,state='readonly');cb.pack(fill='x');cb.bind('<<ComboboxSelected>>',render)
            grid=ttk.Frame(frame);grid.pack(fill='both',expand=True);panels.append(grid)
        ttk.Label(win,textvariable=summary,wraplength=970).pack(anchor='w',padx=10)
        ttk.Label(win,textvariable=status,foreground='#176399').pack(anchor='w',padx=10)
        bar=ttk.Frame(win,padding=8);bar.pack(fill='x')
        def reset():layout.clear();layout.update(original);chosen[0]=None;render()
        def apply():
            m=changed_mapping(layout)
            if not m:status.set('변경할 보드가 없습니다.');return
            if len(m)>24:status.set('한 작업당 최대 24대까지 승인할 수 있습니다.');return
            try:
                if self.client is not client or self._active_endpoint!=endpoint:raise ValueError('Broker 변경: 다시 열어 주세요.')
                if any((self.moves.reported.get(k,{}).get('mac'),self.engine.cells[k].fw_version,self.engine.cells[k].online)!=snapshot[k] for k in m):raise ValueError('미리보기 이후 보드 정보 변경')
                pins={k:(snapshot[k][0],snapshot[k][1]) for k in m}
                a=next(iter(m));b=m[a]
                if self._start_auto_swap(a,b,mapping=m,expected_pins=pins,parent=win):win.destroy()
            except (ValueError,KeyError) as exc:status.set(str(exc))
        ttk.Button(bar,text='배치 초기화',command=reset).pack(side='left')
        ttk.Button(bar,text='전체 재배치 승인 / 자동 실행',command=apply).pack(side='right')
        render()

    def location_dialog(self, target_hint=None, expected_mac=None, target_erx_hint=None):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        cell=self._selected_cell()
        if cell is None:return False
        try:
            self._location_ready()
            if self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota:raise ValueError('이미 유지보수 진행 중입니다.')
            if cell.online is not True:raise ValueError('출발 보드가 ONLINE이어야 합니다.')
            # Opening the form is harmless: do not require move capability yet.
            # Pin any known identity, but never treat a retained MAC as live proof.
            source_mac=self.moves.macs.get(cell.key) or self.moves.reported.get(cell.key,{}).get('mac')
            if expected_mac is not None and source_mac!=expected_mac:raise ValueError('실물 확인 MAC이 변경되었습니다.')
            if self.move_journal.unfinished():
                if not messagebox.askyesno('이전 작업 확인 필요','이력에 미완료 작업이 있습니다. 모든 관련 보드의 실제 위치와 MAC 및 WCS 예약을 확인했습니까? 자동 복구는 하지 않습니다.'):
                    return False
                self._move_record('OPERATOR_REVIEW')
        except (ValueError,OSError) as exc:
            messagebox.showwarning('위치 변경',str(exc));return False
        client,endpoint=self.client,self._active_endpoint
        win=tk.Toplevel(self.root);win.title(f'{cell.erack_id} · Location Code 이동 / 위치 교환');win.transient(self.root);win.grab_set()
        panel=ttk.Frame(win,padding=16);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text=f'선택: {cell.erack_id}/{cell.location}\nMAC: {source_mac or "미보고"} (표시 버전 제한 없음)',wraplength=540).pack(anchor='w')
        target=tk.StringVar(value=target_hint or self.new_location_code.get().strip() or cell.location)
        spare=tk.StringVar(value='')
        auto_steps=tk.BooleanVar(value=True)
        auto_recover=tk.BooleanVar(value=True)
        spare_note=tk.StringVar(value='')
        target_erx=tk.StringVar(value=target_erx_hint or cell.erack_id)
        ttk.Label(panel,text='대상 ERack ID (다른 ERX 가능)').pack(anchor='w',pady=(8,0))
        ttk.Combobox(panel,textvariable=target_erx,values=sorted({k[0] for k in self.engine.cells})).pack(fill='x')
        ttk.Label(panel,text='대상 Location Code (다른 R 번호 가능)').pack(anchor='w',pady=(8,0))
        target_box=ttk.Combobox(panel,textvariable=target,values=location_choices((target_erx.get(),target.get()),self.engine.cells))
        target_box.pack(fill='x')
        target_box.configure(postcommand=lambda:target_box.configure(values=location_choices((target_erx.get(),target.get()),self.engine.cells)))
        ttk.Label(panel,text='예: R002-F1-C1 → R001-F2-C3. 목록에서 선택하거나 전체 주소 직접 입력.',wraplength=540).pack(anchor='w')
        ttk.Label(panel,text='임시 주소 자동 선택 (직접 지정은 선택 사항)').pack(anchor='w',pady=(8,0))
        ttk.Entry(panel,textvariable=spare).pack(fill='x')
        ttk.Label(panel,textvariable=spare_note,wraplength=540).pack(anchor='w')
        ttk.Checkbutton(panel,text='교환 단계 자동 진행 (기본)',variable=auto_steps).pack(anchor='w')
        ttk.Checkbutton(panel,text='확정 실패 시 완료 단계 역순 자동 복구',variable=auto_recover).pack(anchor='w')
        ttk.Label(panel,text='대상 등록이 있으면 두 ONLINE 보드를 교환합니다. OFFLINE 등록은 빈 위치가 아닙니다.\n이동 / 교환 계획 확인 버튼을 누르면 필요한 정보 요청과 동일 주소 원격 재부팅을 자동 진행합니다. 별도 확인 버튼은 선택 사항입니다.',wraplength=540).pack(anchor='w',pady=6)
        checked=tk.BooleanVar(value=False)
        ttk.Checkbutton(panel,text='실물 위치 / WCS 중지 / 대상 및 임시 주소 예약 확인',variable=checked).pack(anchor='w')
        status=tk.StringVar(value='')
        ttk.Label(panel,textvariable=status,wraplength=540,foreground='#176399').pack(anchor='w',pady=6)
        def destination():return (target_erx.get().strip(),target.get().strip())
        def guard(require_checked=True):
            self._location_ready()
            if self.client is not client or self._active_endpoint!=endpoint:raise ValueError('Broker 연결 변경: 창을 다시 열어 주세요.')
            if self.engine.cells.get(cell.key) is not cell:raise ValueError('출발 보드 등록 변경: 창을 다시 열어 주세요.')
            if self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota:raise ValueError('다른 유지보수 진행 중')
            if require_checked and not checked.get():raise ValueError('유지보수 조건을 확인하세요.')
        def board_status(key):
            b=self.engine.cells.get(key)
            if b is None:return '미등록 (WCS 예약 확인 필요)'
            mac=self.moves.macs.get(key) or self.moves.reported.get(key,{}).get('mac') or '미보고'
            try:self.moves.source_mac(key,self.engine.cells);note='기능 / 실시간 MAC 확인 완료'
            except ValueError as exc:note=str(exc)
            return f'{mac} · {note}'
        def selected_spare():
            dest=destination()
            if dest==cell.key or dest not in self.engine.cells:return None
            if spare.get().strip():return (cell.erack_id,spare.get().strip())
            return self._suggest_spare(cell.key,dest)
        def refresh_status(*_):
            status.set('출발 '+cell.location+': '+board_status(cell.key)+'\n대상 '+target.get()+': '+board_status(destination()))
            try:
                candidate=selected_spare()
                spare_note.set(('임시 주소 후보: '+ '/'.join(candidate)+' · WCS 예약 확인 필수') if candidate else '빈 위치 이동에는 임시 주소 불필요')
            except (ValueError,OSError) as exc:spare_note.set(str(exc))
        def verify():
            try:
                guard()
                self.stop_sim('위치 기능 확인')
                keys=[cell.key]
                dest=destination()
                if dest!=cell.key and dest in self.engine.cells:keys.append(dest)
                self._request_infos(keys)
                refresh_status()
            except (ValueError,OSError) as exc:messagebox.showwarning('기능 확인',str(exc),parent=win)
        def restart(key):
            try:
                guard()
                if self._info_requests:raise ValueError('정보 요청 완료 또는 12초 응답 제한 후 재부팅하세요.')
                if key not in self.engine.cells:raise ValueError('등록된 보드만 재부팅할 수 있습니다.')
                if key==cell.key and source_mac is not None and self.moves.bootstrap_mac(key,self.engine.cells)!=source_mac:raise ValueError('출발 보드 MAC이 변경되었습니다. 창을 다시 열어 확인하세요.')
                self.remote_restart(key=key,parent=win)
                refresh_status()
            except (ValueError,OSError) as exc:messagebox.showwarning('기능 확인',str(exc),parent=win)
        ttk.Button(panel,text='출발 / 대상 보드 실시간 기능 확인',command=verify).pack(fill='x',pady=2)
        actions=ttk.Frame(panel);actions.pack(fill='x')
        ttk.Button(actions,text='출발 보드 원격 재부팅',command=lambda:restart(cell.key)).pack(side='left',fill='x',expand=True)
        ttk.Button(actions,text='대상 보드 원격 재부팅',command=lambda:restart(destination())).pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(panel,textvariable=self._info_status,wraplength=540).pack(anchor='w')
        ttk.Label(panel,textvariable=self.reboot_label,wraplength=540).pack(anchor='w')
        def plan():
            try:
                guard(False)
                if self._info_requests:raise ValueError('실시간 기능 확인 응답을 기다려 주세요.')
                dest=destination();tmp=selected_spare()
                if self._start_auto_swap(cell.key,dest,tmp,expected_mac=source_mac,automatic=auto_steps.get(),recover=auto_recover.get(),parent=win):win.destroy()
            except (ValueError,OSError) as exc:
                if self.moves.active:self.moves.fail(str(exc));self._move_update()
                messagebox.showerror('위치 변경',str(exc),parent=win)
        ttk.Button(panel,text='이동 / 교환 계획 확인',command=plan).pack(fill='x',pady=8)
        ttk.Button(panel,text='닫기 (전송된 명령은 취소되지 않음)',command=win.destroy).pack(fill='x')
        def update_status():
            refresh_status()
            if win.winfo_exists():win._status_after=win.after(500,update_status)
        def cleanup(event):
            if event.widget is win and getattr(win,'_status_after',None):
                win.after_cancel(win._status_after)
        win.bind('<Destroy>',cleanup)
        target.trace_add('write',refresh_status)
        target_erx.trace_add('write',refresh_status)
        spare.trace_add('write',refresh_status)
        update_status()
        return True

    def _start_auto_swap(self, source, target, spare=None, *, expected_mac=None, automatic=True, recover=True, parent=None, drag=False, mapping=None, expected_pins=None):
        """One approval covers diagnostic, necessary reboot(s), and move plan.
        Never infer WCS reservation from an absent MQTT topic."""
        try:
            self._location_ready()
            if self._swap_preflight or self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota or self._info_requests or self.move_journal.unfinished():
                raise ValueError('다른 유지보수 또는 미확인 위치 이력 확인 필요')
            if source==target:raise ValueError('다른 위치를 선택하세요.')
            from ota_contract_v11 import validate_identity_move
            from multi_location import build_moves
            multi=mapping is not None
            if not multi:
                mapping={source:target}
                if target in self.engine.cells:mapping[target]=source
            else:mapping=dict(mapping)
            keys=list(mapping)
            endpoints=set(mapping)|set(mapping.values())
            for k in endpoints:validate_identity_move(*k)
            pins={k:self.reboot.candidate(k,self.engine.cells,self.moves) for k in keys}
            if expected_pins is not None and pins!=expected_pins:raise ValueError('배치 미리보기 이후 MAC/FW 변경')
            if expected_mac and pins[source][0]!=expected_mac:raise ValueError('출발 MAC 변경')
            occupied=self._location_occupied()
            if any(k in occupied and k not in mapping for k in mapping.values()):raise ValueError('이동 계획 없는 등록 위치 (OFFLINE 포함)')
            if len({v[0] for v in pins.values()})!=len(pins):raise ValueError('동일 MAC')
            # Try acyclic paths first; cycles require just one reusable temporary address.
            try:build_moves(mapping,occupied,pins,None);needs_spare=False
            except ValueError as exc:
                if '순환 교환' not in str(exc):raise
                needs_spare=True
            if needs_spare:
                spare=spare or self._suggest_spare(source,target,excluded=endpoints)
                self._validate_spare(spare,source,endpoints)
                build_moves(mapping,occupied-{spare},pins,spare)
            else:spare=None
            client,endpoint=self.client,self._active_endpoint
            approved_scope=self._drag_approval[2] if self._drag_approval and self._drag_approval[:2]==(client,endpoint) else None
            authorized=drag and not multi and source[0]==target[0] and (
                (approved_scope==group_parts(self.group_filter.get()) and approved_scope is not None
                 and source[0]==approved_scope[0] and source[1].rsplit('-F',1)[0]==approved_scope[1]
                 and target[1].rsplit('-F',1)[0]==approved_scope[1])
                or (not self.rack_view.get() and self.group_filter.get()=='전체' and approved_scope==(source[0],None)))
            preview='\n'.join('/'.join(k)+' → '+'/'.join(v) for k,v in mapping.items())
            if not authorized and not messagebox.askyesno('자동 위치 변경 승인',preview+'\n'+('임시 주소: '+ '/'.join(spare)+'\n' if spare else '')+'필요한 보드만 자동 재부팅하고 MAC 확인 후 교환합니다.\n실물 위치 확인, WCS 운전 중지 및 대상/임시 주소 예약을 승인합니까?',parent=parent or self.root):return False
            self._location_ready()
            if self.client is not client or self._active_endpoint!=endpoint or self._swap_preflight or self.moves.active or self.bulk.active or self._reboot_active() or self._ino_building or self._local_ota or self._info_requests:raise ValueError('승인 중 연결/작업 상태 변경')
            if any(self.reboot.candidate(k,self.engine.cells,self.moves)!=v for k,v in pins.items()):raise ValueError('승인 중 보드 변경')
            if any(k in self._location_occupied() and k not in mapping for k in mapping.values()):raise ValueError('승인 중 주소 등록 변경')
            if spare:self._validate_spare(spare,source,endpoints)
            resume=self._current_control()
            self.stop_sim('자동 위치 변경 확인')
            self._swap_resume=resume
            self._swap_preflight=dict(source=source,target=target,spare=spare,pins=pins,client=client,endpoint=endpoint,automatic=automatic,recover=recover,phase='INFO',restarted=set(),mapping=mapping,multi=multi)
            self.move_progress_value.set(5);self.move_label.set('자동 교환 · 실시간 MAC / 기능 확인')
            missing=[]
            for k in keys:
                try:self.moves.source_mac(k,self.engine.cells)
                except ValueError:missing.append(k)
            if missing:self._request_infos(missing)
            self._auto_swap_tick()
            return True
        except Exception as exc:
            if getattr(self,'_swap_preflight',None):self._fail_auto_swap(str(exc))
            else:messagebox.showwarning('위치 변경 실패',str(exc),parent=parent or self.root)
            return False

    def _fail_auto_swap(self, reason):
        p=self._swap_preflight
        if not p:return
        self._swap_preflight=None
        self._swap_resume=None
        if getattr(self,'_mode_resume',None):self.stop_sim('위치 변경 사전 확인 실패')
        self._reboot_stop(reason)
        self.move_label.set('자동 위치 변경 실패 · '+reason)
        self._log('LOCATION PREFLIGHT FAILED','-',reason)
        messagebox.showwarning('위치 변경 실패',reason,parent=self.root)

    def _current_control(self):
        if self.sim.mode in ('Auto','Observe') and self.sim.scope is not None:
            return (self.client,self._active_endpoint,self.sim.mode,self.sim.scope,self.sim.delay,None,self.group_filter.get())
        if self.sim.mode=='Manual':
            return (self.client,self._active_endpoint,'Manual',None,self.sim.delay,self._manual_scope,self.group_filter.get())
        return None

    def _resume_swap_control(self):
        if getattr(self,'_mode_resume',None):
            self._resume_approved_mode();return
        if not self._swap_resume or self._swap_preflight or self.moves.phase!='DONE' or not self.events.empty():return
        client,endpoint,mode,scope,delay,manual,group=self._swap_resume;self._swap_resume=None
        if (not self.connected or not self.subscriptions_ready or self.client is not client or self._active_endpoint!=endpoint or self.sim_mode.get()!=mode or self.bulk.active or self._reboot_active()):return
        self.sim.configure(mode,scope,delay);self._manual_scope=manual
        self.sim_label.set(f'{mode} · 위치 교환 완료 / DISPLAY 자동 갱신')
        for cell in self.engine.cells.values():
            if cell.online is True and (self.sim.active(cell) or self._manual_target(cell)):
                # For moved cells, avoid replaying stale RFID from the former board.
                if mode=='Auto' and cell.key in self.moves.reserved and cell.logic.state not in ('ERROR','DISABLED'):
                    cell.logic.state=None;cell.logic.rfid='';cell.logic.error_code=''
                if not self._prepare_sim_cell(cell):self.stop_sim('교환 후 DISPLAY 갱신 실패');break

    def _auto_swap_event(self,key,suffix,data,retained=False,own=False):
        p=self._swap_preflight
        if not p or retained:return
        reserved=set(p['pins'])|set(p['mapping'].values())|{p['spare']}
        # A reboot is the only authorized topology change during preflight.
        active_reboot=self.reboot.active and self.reboot.key==key
        if suffix=='display' and key in reserved and not own:
            self._fail_auto_swap('외부 DISPLAY 감지: WCS 송신 중지 확인 필요')
        elif suffix=='ota' and (key in reserved or (data.get('eRackId'),data.get('locationCode')) in reserved) and not (active_reboot and data==self.reboot.command):
            self._fail_auto_swap('다른 OTA/설정 명령 감지')
        elif suffix=='status' and key in reserved and not active_reboot:
            self._fail_auto_swap('사전 확인 중 예약 주소 연결 변경: 다시 확인 필요')

    def _auto_swap_tick(self):
        p=self._swap_preflight
        if not p or not self.events.empty():return
        try:
            self._location_ready()
            if self.client is not p['client'] or self._active_endpoint!=p['endpoint'] or self.bulk.active or self.moves.active or self._ino_building or self._local_ota:raise ValueError('Broker/작업 상태 변경')
            if self._info_requests or self.reboot.active:return
            if p['phase']=='REBOOT' and self.reboot.phase!='DONE':raise ValueError(self.reboot.detail or '재부팅 실패')
            keys=list(p['pins']);target=p['target'];spare=p['spare']
            if any(k in self._location_occupied() and k not in p['mapping'] for k in p['mapping'].values()):raise ValueError('대상 주소 등록 변경')
            if spare:self._validate_spare(spare,p['source'],set(p['mapping'])|set(p['mapping'].values()))
            for k,v in p['pins'].items():
                if self.reboot.candidate(k,self.engine.cells,self.moves)!=v:raise ValueError('MAC/FW 변경: '+k[1])
                try:self.moves.source_mac(k,self.engine.cells)
                except ValueError:
                    if k in p['restarted']:raise ValueError(k[1]+': 재부팅 후 위치 변경 기능 미확인')
                    p['restarted'].add(k);p['phase']='REBOOT'
                    self.move_progress_value.set(10+25*len(p['restarted'])/max(1,len(keys)))
                    self.move_label.set('자동 교환 · '+k[1]+' 원격 재부팅 및 MAC 확인 중')
                    self.reboot=RemoteReboot();self._reboot_signature=None;self._reboot_queue=[(k,v)]
                    self._next_reboot()
                    if not self.reboot.active:raise ValueError(self.reboot.detail)
                    return
            released=self.move_journal.released_spares(self._active_endpoint)
            if p['multi']:self.moves.plan_many(p['mapping'],self.engine.cells,spare,released=released)
            else:self.moves.plan(p['source'],target,self.engine.cells,spare,released=released)
            self._swap_notice=(p['source'],target)
            self._swap_preflight=None
            self._move_record('PLAN');self._move_update()
            self.moves.auto_execute=p['automatic'];self.moves.auto_recover=p['recover']
            self.run_location_step()
        except Exception as exc:
            if getattr(self,'_swap_preflight',None):self._fail_auto_swap(str(exc))
            else:
                self.moves.fail(str(exc));self._move_update()

    def run_location_step(self):
        if self.moves.phase!='READY' or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota is not None:return False
        try:
            self._location_ready()
            command=self.moves.begin(self.engine.cells)
            step=self.moves.current
            self._move_record('SEND_INTENT') # durable before sending; no retry on uncertainty
            cell=self.engine.cells[step.source];topic=self.engine.topic(cell,'ota');raw=mqtt_json(command)
            result=self.client.publish(topic,raw,qos=1,retain=False)
            if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise RuntimeError(f'publish rc={result.rc}')
            self.tx_count+=1;self._log('LOCATION TX',topic,raw)
            self.engine.observe_ota(topic,command)
        except Exception as exc:
            self.moves.fail('전송/검증 실패: '+str(exc))
        self._move_update()
        return self.moves.phase=='WAIT'

    def _advance_location(self):
        # Process queued MQTT evidence first; never advance inside an RX callback.
        if not self.events.empty():return
        m=self.moves
        if m.recovery_pending:
            try:
                self._location_ready()
                if self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota is not None or self._info_requests:
                    raise ValueError('다른 유지보수 작업 중')
                m.prepare_recovery(self.engine.cells)
                self._move_record('RECOVERY_PLAN')
                self._move_update()
            except (ValueError,OSError) as exc:
                m.fail('자동 복구 중지: '+str(exc));self._move_update();return
        if m.phase=='READY' and m.auto_execute:
            self.run_location_step()

    def cancel_location(self):
        if getattr(self,'_swap_preflight',None):
            self._fail_auto_swap('사용자 중지: 이미 전송된 재부팅은 취소되지 않습니다.');return
        self.moves.cancel();self._move_update()

    def location_history(self):
        win=tk.Toplevel(self.root);win.title('Location Code 변경 이력');win.geometry('900x550')
        view=ScrolledText(win,wrap='word');view.pack(fill='both',expand=True)
        try:
            for line in self.move_journal.path.read_text(encoding='utf-8').splitlines():
                item=json.loads(line)
                view.insert('end',f"{item['time']} · {item['action']} · 단계 {item['step']}/{len(item['steps'])} · {item['endpoint']}\n{item['detail']}\n")
                for n,step in enumerate(item['steps'],1):
                    view.insert('end',f"  {n}. {'/'.join(step['source'])} → {'/'.join(step['target'])} · {step['mac']}\n")
                for pos in item.get('last_verified_locations',[]):
                    view.insert('end',f"  마지막 검증 위치 (현재 위치 보장 아님): {'/'.join(pos['address'])} · {pos['mac']}\n")
                view.insert('end',f"  확인: {item['evidence']} · token={item['token']}\n\n")
        except (OSError,ValueError,KeyError):view.insert('end','저장된 이력이 없거나 읽을 수 없습니다.')
        view.configure(state='disabled')
        ttk.Label(win,text=str(self.move_journal.path)).pack(anchor='w')

    def rack_blink_dialog(self):
        scope=group_parts(self.group_filter.get())
        try:
            self._location_ready()
            if not scope:raise ValueError('검수할 ERX / R 랙을 먼저 선택하세요.')
            if (self._swap_preflight or self.moves.active or self.moves.recovery_pending or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota or self._identify_dialog):
                raise ValueError('진행 중인 유지보수 작업을 먼저 종료하세요.')
        except ValueError as exc:
            messagebox.showwarning('랙 순차 BLINK',str(exc));return False
        win=tk.Toplevel(self.root);win.title('랙 순차 BLINK 검수 · '+' / '.join(scope));win.transient(self.root);win.grab_set()
        self._identify_dialog=win
        panel=ttk.Frame(win,padding=12);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text=' / '.join(scope)+' · F1-C1 → F3-C4',font=('TkDefaultFont',12,'bold')).pack(anchor='w')
        ttk.Label(panel,text='한 번에 한 LCD만 점멸. 실제 위치가 맞으면 정상, 다르면 불일치.\n현재 DISPLAY 미수신 / DISABLED / 기존 BLINK / OFFLINE은 제외.\n검수 중 자동 제어 일시정지; 정상 종료 후 모드 및 DISPLAY 자동 갱신.',wraplength=620).pack(anchor='w',pady=5)
        opts=ttk.Frame(panel);opts.pack(fill='x')
        automatic=tk.BooleanVar(value=True);dwell=tk.StringVar(value='5')
        ttk.Checkbutton(opts,text='자동 다음 셀 (미판정 기록)',variable=automatic).pack(side='left')
        ttk.Label(opts,text='점멸 유지(초)').pack(side='left',padx=8)
        ttk.Spinbox(opts,from_=2,to=60,textvariable=dwell,width=5).pack(side='left')
        grid=ttk.Frame(panel);grid.pack(fill='x',pady=8)
        labels={}
        for f in (3,2,1):
            for c in range(1,5):
                key=(scope[0],f'{scope[1]}-F{f}-C{c}')
                lab=tk.Label(grid,text=f'F{f}-C{c}\n대기',width=20,height=3,relief='solid',bd=1,bg='#e7ebf2',wraplength=145)
                lab.grid(row=3-f,column=c-1,padx=2,pady=2,sticky='nsew');labels[key]=lab;grid.columnconfigure(c-1,weight=1)
        status=tk.StringVar(value='시작 대기');ttk.Label(panel,textvariable=status,wraplength=620).pack(fill='x')
        progress=tk.DoubleVar(value=0);ttk.Progressbar(panel,variable=progress,maximum=12).pack(fill='x',pady=5)
        bar=ttk.Frame(panel);bar.pack(fill='x')
        session={'seq':None,'task':None,'reported':False}
        def read(key):
            self._location_ready()
            if self.moves.active or self.bulk.active or self._reboot_active() or self._swap_preflight or self._ino_building:raise ValueError('다른 유지보수 작업 진행 중')
            cell=self.engine.cells.get(key)
            if cell is None:raise ValueError('미등록')
            if cell.online is not True:raise ValueError('OFFLINE / 미확인')
            mac=self.moves.identify_mac(key,self.engine.cells)
            return mac,cell.observed_display,cell.display_at,cell.observed_own
        def send(key,data):
            cell=self.engine.cells.get(key)
            return bool(cell and self._send(cell,'display',data,identify=True))
        def start():
            try:
                duration=float(dwell.get())
                if not 2<=duration<=60:raise ValueError('점멸 시간은 2~60초')
                self._location_ready()
            except ValueError as exc:status.set(str(exc));return
            if not messagebox.askyesno('랙 순차 BLINK','실제 WCS 송신을 중지한 유지보수 환경인가요?\n현재 자동 제어는 일시정지됩니다.',parent=win):return
            self.stop_sim('랙 순차 BLINK 검수')
            seq=RackBlinkSequence(scope,read,send,dwell=duration,automatic=automatic.get());session['seq']=seq;self._rack_blink=seq
            start_button.configure(state='disabled');seq.start();render()
        def mark(v):
            if session['seq']:session['seq'].mark(v);render()
        def stop():
            if session['seq']:session['seq'].stop();render()
        def close_dialog():
            seq=session['seq']
            if seq and seq.active:
                stop();status.set('중지 처리 중: 현재 BLINK OFF 확인 후 닫으세요.');return
            if session['task'] is not None:win.after_cancel(session['task'])
            self._rack_blink=None;self._identify_dialog=None;win.destroy();self._resume_approved_mode()
        def render():
            seq=session['seq']
            if not seq:return
            colors={'정상':'#b9edc6','불일치':'#ffc8c8','미판정':'#fff0b0'}
            for key,lab in labels.items():
                result=seq.results[key];current=key==seq.current and seq.active
                lab.configure(text=key[1].split('-',1)[1]+'\n'+result,bg='#b9d6ff' if current else colors.get(result,'#e7ebf2'))
            completed=sum(not v.startswith('점멸') and v!='대기' for v in seq.results.values())
            progress.set(completed)
            countdown=f' / 다음 셀까지 {max(0,math.ceil(seq.deadline-time.monotonic()))}초' if seq.phase=='ON' and seq.automatic else ''
            status.set(f'{completed}/12 · {seq.current[1] if seq.current else ""} · {seq.detail}{countdown}')
            for button in verdict_buttons:button.configure(state='normal' if seq.phase=='ON' else 'disabled')
            stop_button.configure(state='normal' if seq.active else 'disabled')
            if seq.phase in ('DONE','FAILED','STOPPED') and not session['reported']:
                session['reported']=True
                if seq.phase=='FAILED' and getattr(self,'_mode_resume',None):self.stop_sim('BLINK 결과 확인 필요')
                summary=' / '.join(f'{label} {sum(v.startswith(label) for v in seq.results.values())}' for label in ('정상','불일치','미판정','제외','실패','대기'))
                self._log('RACK BLINK',' / '.join(scope),summary+' | '+seq.detail)
                for key,result in seq.results.items():self._log('RACK BLINK', '/'.join(key),result)
                status.set(summary+'\n'+seq.detail)
                fn=messagebox.showinfo if seq.phase=='DONE' else messagebox.showwarning
                fn('랙 순차 BLINK 검수 결과',summary+'\n'+seq.detail+'\n실물 검수는 작업자 판정 기준입니다.',parent=win)
                self._resume_approved_mode()
        def poll():
            seq=session['seq']
            if seq:seq.tick();render()
            session['task']=win.after(100,poll)
        start_button=ttk.Button(bar,text='순차 BLINK 시작',command=start);start_button.pack(side='left',padx=2)
        verdict_buttons=[]
        for v in ('정상','불일치','미판정'):
            b=ttk.Button(bar,text=v+' / 다음',command=lambda v=v:mark(v),state='disabled');b.pack(side='left',padx=2);verdict_buttons.append(b)
        stop_button=ttk.Button(bar,text='중지',command=stop,state='disabled');stop_button.pack(side='left',padx=2)
        ttk.Button(bar,text='닫기',command=close_dialog).pack(side='right',padx=2)
        win.protocol('WM_DELETE_WINDOW',close_dialog);poll();return True

    def identify_location(self,on):
        cell=self._selected_cell()
        if cell is None:return False
        if self._swap_preflight or self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota or self._identify_dialog or not self.connected or not self.subscriptions_ready or cell.online is not True:
            messagebox.showwarning('위치 확인','WCS 송신을 중지한 유지보수 환경 및 ONLINE 보드가 필요합니다.');return False
        try:mac=self.moves.identify_mac(cell.key,self.engine.cells)
        except ValueError as exc:messagebox.showwarning('위치 확인',str(exc));return False
        d=cell.observed_display
        if not d or d['state'] not in STATES or d['state']=='DISABLED':
            messagebox.showwarning('위치 확인','현재 표시 명령 미확인 또는 DISABLED: 상태를 임의 변경하지 않습니다.');return False
        if not messagebox.askyesno('위치 확인',f'{cell.erack_id}/{cell.location} BLINK {"ON" if on else "OFF"}\n실제 WCS 송신이 중지되어 있습니까?'):
            return False
        if (self.engine.cells.get(self.selected) is not cell or cell.online is not True or
                cell.observed_display!=d):
            messagebox.showwarning('위치 확인','선택 / 표시 상태가 변경되었습니다. 다시 확인하세요.');return False
        try:
            if self.moves.identify_mac(cell.key,self.engine.cells)!=mac:raise ValueError('MAC 변경: 위치 확인 취소')
        except ValueError as exc:messagebox.showwarning('위치 확인',str(exc));return False
        ok=self._send(cell,'display',{**d,'refSeq':0,'blink':bool(on)},identify=True)
        if ok:cell.logic.blink=bool(on)
        return ok

    def identify_swap_dialog(self):
        cell=self._selected_cell()
        if cell is None:return False
        try:
            self._location_ready()
            if self._swap_preflight or self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self._local_ota or self._identify_dialog:raise ValueError('WCS 중지 / 유지보수 작업 없음 필요')
            mac=self.moves.identify_mac(cell.key,self.engine.cells)
            original=cell.observed_display
            d=original
            if d is None:
                # DISPLAY is non-retained. Never silently restore a guessed state.
                if not messagebox.askyesno('DISPLAY 미수신','이 Controller가 늦게 연결되어 현재 DISPLAY를 받지 못했습니다. WCS를 중지한 상태에서 실물 LCD의 현재 상태/값을 알고 있습니까? 모르면 취소하고 WCS에서 DISPLAY를 다시 보내세요.'):
                    return False
                state=simpledialog.askstring('현재 LCD 상태 확인','실물 LCD의 현재 상태를 입력: EMPTY / INBOUNDING / INBOUND / ERROR / RESERVED',parent=self.root)
                if state is None:return False
                state=state.strip().upper()
                if state not in STATES or state=='DISABLED':raise ValueError('검정/DISABLED 또는 미확인 상태는 점멸하지 않습니다.')
                rfid=error=''
                if state=='INBOUND':
                    rfid=simpledialog.askstring('현재 RFID','실제 표시 중인 RFID를 정확히 입력',parent=self.root)
                    if not rfid or not valid_display_string(rfid):raise ValueError('정확한 RFID가 필요합니다.')
                if state=='ERROR':
                    error=simpledialog.askstring('현재 오류 코드','WCS에서 확인한 현재 errorCode 입력',parent=self.root)
                    if not error or not valid_display_string(error):raise ValueError('정확한 errorCode가 필요합니다.')
                d=dict(refSeq=0,state=state,rfid=rfid,errorCode=error,blink=False)
            if d['state'] not in STATES or d['state']=='DISABLED' or d['blink']:
                raise ValueError('현재 LCD DISPLAY가 확인된 비점멸 상태여야 합니다. DISABLED는 점멸 불가.')
        except ValueError as exc:messagebox.showwarning('실물 위치 확인',str(exc));return False
        self.stop_sim('실물 위치 확인')
        win=tk.Toplevel(self.root);win.title(f'{cell.erack_id} · 실물 위치 확인 → 교환 계획');win.transient(self.root);win.grab_set()
        panel=ttk.Frame(win,padding=14);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text=f'등록: {cell.erack_id}/{cell.location} / MAC {mac}'+ (' (실시간)' if self.moves.macs.get(cell.key)==mac else ' (Broker 저장값 / 위치 확인용)')).pack(anchor='w')
        ttk.Label(panel,text='재부팅 없이 점멸 가능. 실제 교환/OTA는 실시간 MAC 검증 필요.',wraplength=480).pack(anchor='w')
        ttk.Label(panel,text='1. WCS 중지 확인 후 BLINK ON\n2. 점멸하는 실물 보드 위치 선택\n3. BLINK OFF 수신 확인 후 교환 계획 열기',wraplength=480).pack(anchor='w',pady=6)
        rack=cell.location.rsplit('-F',1)[0];target=tk.StringVar(value='')
        actual_rack=tk.StringVar(value=rack)
        actual_erx=tk.StringVar(value=cell.erack_id)
        ttk.Label(panel,text='실제 설치 R 번호').pack(anchor='w')
        rack_box=ttk.Combobox(panel,textvariable=actual_rack,values=location_prefixes(cell.key,self.engine.cells),state='readonly')
        rack_box.pack(fill='x')
        ttk.Label(panel,text='실제 설치 ERX').pack(anchor='w')
        erx_box=ttk.Combobox(panel,textvariable=actual_erx,values=sorted({k[0] for k in self.engine.cells}),state='readonly');erx_box.pack(fill='x')
        grid=ttk.Frame(panel);grid.pack(fill='x')
        def rebuild_slots(*_):
            target.set('')
            for w in grid.winfo_children():w.destroy()
            for row,f in enumerate((3,2,1)):
                for col,c in enumerate(range(1,5)):
                    loc=f'{actual_rack.get()}-F{f}-C{c}'
                    ttk.Radiobutton(grid,text=f'F{f}-C{c}',variable=target,value=loc).grid(row=row,column=col,padx=5,pady=4)
        rack_box.bind('<<ComboboxSelected>>',rebuild_slots)
        rack_box.configure(postcommand=lambda:rack_box.configure(values=location_prefixes((actual_erx.get(),''),self.engine.cells)))
        def change_erx(_=None):
            values=location_prefixes((actual_erx.get(),''),self.engine.cells)
            rack_box.configure(values=values);actual_rack.set(values[0] if values else 'R001');rebuild_slots()
        erx_box.bind('<<ComboboxSelected>>',change_erx)
        rebuild_slots()
        granted=tk.BooleanVar(value=False);ttk.Checkbutton(panel,text='WCS 송신 중지 및 실물 위치 확인',variable=granted).pack(anchor='w')
        status=tk.StringVar(value='BLINK ON 대기');ttk.Label(panel,textvariable=status,wraplength=480).pack(anchor='w')
        phase={'name':'IDLE','sent_at':0.,'expected':None,'on_sent':False,'task':None}
        base=dict(d)
        def valid():
            self._location_ready()
            if self.moves.active or self.bulk.active or self._ino_building or self._reboot_active() or self.engine.cells.get(cell.key) is not cell or self.moves.identify_mac(cell.key,self.engine.cells)!=mac:
                raise ValueError('보드 / 연결 / 유지보수 상태 변경: 실물 위치 다시 확인 필요')
        def send(on):
            try:
                valid()
                if not granted.get():raise ValueError('WCS 중지 확인 필요')
                expected={**base,'refSeq':0,'blink':bool(on)}
                if on and (phase['name']!='IDLE' or cell.observed_display!=original):raise ValueError('초기 LCD 상태 변경: 다시 확인')
                if not on and (phase['name']!='ON' or cell.observed_display!=phase['expected']):raise ValueError('BLINK ON 수신 확인 또는 기존 표시 상태 확인 필요')
                phase['sent_at']=time.monotonic()
                if not self._send(cell,'display',expected,identify=True):raise ValueError('BLINK 전송 실패')
                cell.logic.blink=bool(on)
                phase.update(name='WAIT_ON' if on else 'WAIT_OFF',expected=expected,on_sent=True)
                status.set('Broker DISPLAY echo 대기 (LCD 실물 ACK 아님)')
            except ValueError as exc:status.set(str(exc))
        def poll():
            try:
                valid()
                name=phase['name']
                if name in ('WAIT_ON','WAIT_OFF'):
                    if cell.display_at>=phase['sent_at'] and cell.observed_display==phase['expected'] and cell.observed_own:
                        phase['name']='ON' if name=='WAIT_ON' else 'OFF';status.set('BLINK ON 확인: 실물 위치 선택' if name=='WAIT_ON' else 'BLINK OFF 확인: 교환 계획 가능')
                    elif time.monotonic()-phase['sent_at']>10:phase['name']='FAILED';status.set('수신 확인 시간 초과: LCD 및 WCS 상태를 직접 확인하세요.')
                    elif cell.display_at>=phase['sent_at'] and cell.observed_display!=phase['expected']:
                        phase['name']='FAILED';status.set('외부 DISPLAY 변경 감지: 중단')
                elif name in ('ON','OFF') and cell.observed_display!=phase['expected']:
                    phase['name']='FAILED';status.set('외부 DISPLAY 변경 감지: 중단')
            except ValueError as exc:phase['name']='FAILED';status.set(str(exc))
            on_button.configure(state='normal' if phase['name']=='IDLE' else 'disabled')
            off_button.configure(state='normal' if phase['name']=='ON' else 'disabled')
            plan_button.configure(state='normal' if phase['name']=='OFF' and target.get() and (actual_erx.get(),target.get())!=cell.key else 'disabled')
            phase['task']=win.after(100,poll)
        def close_wizard(force=False):
            if not force and phase['on_sent'] and phase['name']!='OFF':
                if not messagebox.askyesno('점멸 상태 확인','BLINK OFF가 확인되지 않았습니다. LCD 점멸을 WCS/수동 기능에서 해제해야 할 수 있습니다. 닫을까요?',parent=win):return
            if phase['task'] is not None:win.after_cancel(phase['task'])
            if phase['on_sent'] and phase['name']!='OFF' and getattr(self,'_mode_resume',None):self.stop_sim('BLINK OFF 미확인')
            self._identify_dialog=None;win.destroy()
        def plan():
            try:
                valid()
                if phase['name']!='OFF' or cell.observed_display!=phase['expected'] or not target.get() or (actual_erx.get(),target.get())==cell.key or not granted.get():raise ValueError('실물 위치 / BLINK OFF 확인 필요')
                # BLINK may use retained reports; a real move must pass the stronger gate.
                # The location dialog performs live capability/MAC verification before sending.
                self.selected=cell.key;loc=target.get();dest_erx=actual_erx.get();close_wizard(True)
                if dest_erx==cell.erack_id:self.location_dialog(target_hint=loc,expected_mac=mac)
                else:self.location_dialog(target_hint=loc,expected_mac=mac,target_erx_hint=dest_erx)
            except ValueError as exc:status.set(str(exc))
        on_button=ttk.Button(panel,text='1. BLINK ON',command=lambda:send(True));on_button.pack(fill='x',pady=2)
        off_button=ttk.Button(panel,text='2. BLINK OFF',command=lambda:send(False));off_button.pack(fill='x',pady=2)
        plan_button=ttk.Button(panel,text='3. 선택한 실물 위치로 교환 계획',command=plan);plan_button.pack(fill='x',pady=2)
        win.protocol('WM_DELETE_WINDOW',close_wizard);self._identify_dialog=win;poll();return True

    def board_info_dialog(self):
        win=tk.Toplevel(self.root);win.title('보드 정보 조회 · Broker 보고값');win.geometry('1100x460')
        panel=ttk.Frame(win,padding=10);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text='Broker 저장값과 실시간 응답을 구분합니다. 랙 요청은 재부팅 없이 진단 SYNC를 보내며 기존 센서 응답도 발생합니다.',wraplength=1050).pack(anchor='w')
        ttk.Button(panel,text='현재 랙 전체 실시간 MAC 요청',command=self.request_rack_info).pack(anchor='w')
        ttk.Label(panel,textvariable=self._info_status).pack(anchor='w')
        cols=('rack','location','link','fw','mac','cid','ip','source')
        table=ttk.Treeview(panel,columns=cols,show='headings')
        for col,title,width in zip(cols,('ERack','Location','연결 상태','FW','MAC','Client ID','Wi-Fi IP','확인 근거'),(85,120,95,70,140,190,110,165)):
            table.heading(col,text=title);table.column(col,width=width,stretch=True)
        scroll=ttk.Scrollbar(panel,orient='vertical',command=table.yview);table.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y');table.pack(fill='both',expand=True)
        from board_ip_tools import bind_ping
        bind_ping(table)
        task=None
        def refresh():
            nonlocal task
            if not win.winfo_exists():return
            rows=[]
            for k,cell in sorted(self.engine.cells.items()):
                report=self.moves.reported.get(k,{}) if self.connected else {}
                live=k in self.moves.live and self.moves.macs.get(k)==report.get('mac') and bool(report.get('mac')) and k not in self.moves.conflicted
                evidence='충돌 / 확인 필요' if k in self.moves.conflicted else ('실시간 MAC' if live else ('Broker 저장/보고값' if report else '현재 Broker 미보고'))
                if k in self._info_results:evidence+=' / '+self._info_results[k]
                elif live and k in self.moves.move_verified:evidence+=' / 위치 변경 지원'
                rows.append((k[0],k[1],board_link_label(self.connected,cell.online),cell.fw_version or '미확인',report.get('mac','미보고'),report.get('client_id','미보고'),report.get('ip','미보고'),evidence))
            old=[table.item(i,'values') for i in table.get_children()]
            if old!=rows:
                table.delete(*table.get_children())
                for row in rows:table.insert('','end',values=row)
            task=win.after(500,refresh)
        def close():
            if task is not None:win.after_cancel(task)
            win.destroy()
        win.protocol('WM_DELETE_WINDOW',close);refresh()
        return True

    def export_boards(self):
        selection=self.group_filter.get()
        all_racks=messagebox.askyesnocancel('보드 목록 Excel','전체 랙을 저장하시겠습니까?\n예: 전체 / 아니오: 현재 선택 랙')
        if all_racks is None:return False
        if all_racks:selection='전체'
        if selection!='전체' and not group_parts(selection):return False
        path=filedialog.asksaveasfilename(defaultextension='.xlsx',filetypes=[('Excel workbook','*.xlsx')],initialfile='ERack_Board_Inventory_'+datetime.now().strftime('%Y%m%d_%H%M')+'.xlsx')
        if not path:return False
        try:
            rows=inventory_rows(self.engine.cells,selection,self.connected,self.moves)
            export_inventory(path,rows,self._active_endpoint)
            messagebox.showinfo('Excel 저장',f'{len(rows)}행 저장 완료: {path}');return True
        except ImportError:messagebox.showerror('Excel 저장 실패','openpyxl 필요: py -3 -m pip install openpyxl');return False
        except (OSError,ValueError) as exc:messagebox.showerror('Excel 저장 실패',str(exc));return False

    def send_wifi_only(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        cell=self._selected_cell(need_online=True)
        if cell is None:return False
        try:
            wifi=self._optional_wifi()
            if not wifi:raise ValueError('새 Wi-Fi SSID와 비밀번호를 입력하세요.')
            from ota_contract_v11 import network_config_request
            command=network_config_request(self._config_version(cell),
                   wifi_ssid=wifi['wifiSsid'],wifi_password=wifi['wifiPassword'])
        except ValueError as exc:
            messagebox.showerror('Wi-Fi 변경 오류',str(exc));return False
        if not messagebox.askyesno('Wi-Fi 변경 확인',
            f'{cell.erack_id}/{cell.location}\n새 Wi-Fi: {wifi["wifiSsid"]}\n\n'
            '비밀번호는 로그에 기록되지 않습니다. 새 Wi-Fi에서 기존 Broker에 재접속해야 성공합니다.\n'
            '실패 시 약 75초 후 기존 네트워크로 복구합니다. 진행할까요?'):
            return False
        sent=self._send(cell,'ota',command)
        if sent:self.engine.observe_ota(self.engine.topic(cell,'ota'),command)
        return sent

    def send_broker_wifi(self):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        """Explicit combined network migration, never implied by stale fields."""
        cell=self._selected_cell(need_online=True)
        if cell is None:return False
        try:
            broker=self._optional_broker()
            wifi=self._optional_wifi()
            if not broker or not wifi:
                raise ValueError('Broker IP/Port와 Wi-Fi SSID/비밀번호를 모두 입력하세요.')
            from ota_contract_v11 import network_config_request
            command=network_config_request(
                self._config_version(cell), broker_host=broker['brokerHost'],
                broker_port=broker['brokerPort'],
                wifi_ssid=wifi['wifiSsid'], wifi_password=wifi['wifiPassword'])
        except ValueError as exc:
            messagebox.showerror('Broker + Wi-Fi 변경 오류',str(exc))
            return False
        if not messagebox.askyesno('Broker + Wi-Fi 동시 변경 확인',
            f'{cell.erack_id}/{cell.location}\n'
            f'새 Broker: {broker["brokerHost"]}:{broker["brokerPort"]}\n'
            f'새 Wi-Fi SSID: {wifi["wifiSsid"]}\n\n'
            '새 Broker가 새 Wi-Fi 네트워크에서 접근 가능해야 합니다.\n'
            '연결에 실패하면 약 75초 후 기존 설정으로 복귀를 시도합니다. 진행할까요?'):
            return False
        sent=self._send(cell,'ota',command)
        if sent:self.engine.observe_ota(self.engine.topic(cell,'ota'),command)
        return sent

    def save_broker_settings(self):
        """Persist both the MQTT client endpoint and the local listen endpoint."""
        try:
            host, port = self._validate_broker_endpoint()
        except ValueError as exc:
            messagebox.showerror('Broker IP / Port', str(exc))
            return
        self._save()
        self.local_broker_state.set(f'설정 저장됨: {host}:{port}')

    def _validate_broker_endpoint(self):
        host = self.broker.get().strip()
        if not host:
            raise ValueError('Broker IP를 입력하세요.')
        try:
            port = int(self.port.get())
        except (TypeError, ValueError):
            raise ValueError('Broker Port는 1~65535의 숫자여야 합니다.')
        if not 1 <= port <= 65535:
            raise ValueError('Broker Port는 1~65535 범위여야 합니다.')
        return host, port

    def _startup_option_changed(self):
        if not self.auto_connect_startup.get() and self._startup_pending:
            self.stop_sim('시작 시 자동 연결 해제')
        self._save()

    def _startup_busy(self):
        return bool(self._swap_preflight or self.moves.active or self.moves.recovery_pending or self.bulk.active
                    or self._ino_building or self._reboot_active() or self._local_ota is not None
                    or self._identify_dialog or self._info_requests or self._mode_resume)

    def _startup_restore(self):
        job=self._startup_pending
        if not job or not self.connected or not self.subscriptions_ready or not self.events.empty():return
        if self._startup_ready_at is None or time.monotonic()<self._startup_ready_at:return
        mode=job.get('mode')
        if (not self.auto_connect_startup.get() or mode not in ('Observe','Auto','Manual')
                or mode!=self.sim_mode.get() or job.get('endpoint')!=list(self._active_endpoint or ())):
            self.stop_sim('시작 설정 또는 Broker 변경');return
        if self._startup_busy():
            self.sim_label.set(f'{mode} 일시정지 · 유지보수 종료 후 자동 복구 대기');return
        try:
            if self.move_journal.unfinished():raise ValueError('미완료 위치 변경 이력')
        except (OSError,ValueError) as exc:
            self.stop_sim(str(exc));return
        self.apply_sim_mode(startup_job=job)

    def _initial_connection(self):
        if self._closed or self._startup_cancelled or not self.auto_connect_startup.get() or self.client is not None or self._broker_starting:
            return
        if self.local_broker_enabled.get():
            self.start_local_broker(auto_connect=True)
        else:
            self.local_broker_state.set('외부 Broker 접속 모드 / 로컬 실행 안 함')
            self.connect(_broker_checked=True)

    def start_local_broker(self, auto_connect=True):
        """Start v10-compatible wildcard listener or an explicitly requested exact-IP listener."""
        try:
            host, port = self._validate_broker_endpoint()
        except ValueError as exc:
            messagebox.showerror('Broker 설정', str(exc))
            return
        if not self.local_broker_enabled.get():
            messagebox.showwarning('Broker 실행 모드',
                '이 PC에서 Mosquitto 실행을 체크한 다음 시작하세요.\n'
                '외부 Broker에 접속만 하려면 CONNECT 버튼을 사용하세요.')
            return
        if self._broker_starting:
            return
        self.disconnect(_preserve_startup=True)  # stop old target/automation before switching endpoints
        self._broker_starting = True
        self._broker_request += 1
        request = self._broker_request
        self._save()
        mode = self.broker_v10_compatible.get()
        self.local_broker_state.set(f'MQTT 접속/로컬 주소 확인: {host}:{port} ...')
        self.broker_link.transition('CONNECTING')
        self.connection.set(f'BROKER CONNECTING · {host}:{port}')
        def run():
            try:
                ok, route, detail, report = prepare_endpoint(host, port, mode, diagnose, ensure_local_broker)
            except Exception as exc:
                ok, route, detail, report = False, 'UNKNOWN', str(exc), None
            self.events.put(('broker_ready', ok, detail, auto_connect, host, port, route, report, request))
        threading.Thread(target=run, daemon=True).start()

    def stop_local_broker(self):
        """Stop ONLY the Mosquitto instance started by E-Rack, not a Windows service."""
        try:
            host, port = self._validate_broker_endpoint()
        except ValueError as exc:
            messagebox.showerror('Broker 설정', str(exc))
            return
        if not messagebox.askyesno('로컬 Broker 중지',
            f'이 프로그램이 관리하는 {"0.0.0.0" if self.broker_v10_compatible.get() else host}:{port} Mosquitto를 중지할까요?\n'
            '해당 Broker에 연결된 ESP32와 Monitor의 접속도 끊깁니다.\n'
            'Windows 서비스나 외부 Broker는 중지하지 않습니다.\n'
            '기존 v14 E-Rack 관리 Broker가 같은 포트에 있다면 그 Broker를 중지합니다.'):
            return
        if not local_address(host):
            messagebox.showwarning('Broker 중지', '이 PC의 IP가 아닙니다. 외부 Broker는 중지하지 않습니다.')
            return
        mode = self.broker_v10_compatible.get()
        self.local_broker_state.set(f'Mosquitto 중지 중: {host}:{port}')
        def run():
            ok, detail = stop_local_broker(host, port, validate_via_windows=True, listen_all=mode)
            self.events.put(('broker_stopped', ok, detail, host, port))
        threading.Thread(target=run, daemon=True).start()

    def connect(self, _broker_checked=False):
        if not _broker_checked and self.local_broker_enabled.get():
            self.start_local_broker(auto_connect=True)
            return
        try:
            host, port = self._validate_broker_endpoint()
        except ValueError as exc:
            messagebox.showerror('Broker settings', str(exc))
            return
        self.disconnect(_preserve_startup=True)
        self._save()
        try:
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                    client_id='wcs-multi-'+uuid.uuid4().hex[:12],
                                    protocol=mqtt.MQTTv311)
            except (AttributeError, TypeError):
                client = mqtt.Client(client_id='wcs-multi-'+uuid.uuid4().hex[:12],
                                    protocol=mqtt.MQTTv311)
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            client.on_subscribe = self._on_subscribe
            client.on_connect_fail = self._on_connect_fail
            client.reconnect_delay_set(min_delay=1, max_delay=5)
            self.client = client
            self.broker_link.transition('CONNECTING')
            connect_host, port = connect_endpoint(host, port)
            self._active_endpoint = (connect_host, port)
            self.connection.set(f'BROKER CONNECTING {connect_host}:{port}')
            self._log('MQTT', '-', f'Actual TCP endpoint {connect_host}:{port} keepalive={BROKER_KEEPALIVE}')
            client.connect_async(connect_host, port, BROKER_KEEPALIVE)
            client.loop_start()
        except Exception as exc:
            self._log('ERROR', '-', f'Connect failed: {exc}')
            self.broker_link.transition('LOST')
            self.connection.set(f'BROKER LOST: {exc}')

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        okay = safe_connection_code(reason_code)
        self.events.put(('connection', client, okay, str(reason_code)))
        if okay:
            try:
                result, mid = client.subscribe(SUBS)
                if result != mqtt.MQTT_ERR_SUCCESS:
                    self.events.put(('subscribe_failed', client, f'SUBSCRIBE returned {result}'))
            except Exception as exc:
                self.events.put(('subscribe_failed', client, f'SUBSCRIBE failed: {exc}'))

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties=None):
        # Paho v1 granted_qos integers and v2 ReasonCode objects.
        codes = [getattr(code, 'value', code) for code in reason_codes]
        self.events.put(('suback', client, codes))

    def _on_connect_fail(self, client, userdata):
        self.events.put(('connection', client, False, 'TCP connection failed'))

    def _on_disconnect(self, *args, **kwargs):
        client = args[0] if args else kwargs.get('client')
        # Paho API v2: client, userdata, flags, reason, properties;
        # API v1: client, userdata, rc (or rc, properties for MQTT v5).
        reason = args[3] if len(args) >= 5 else (args[2] if len(args) >= 3 else 'disconnected')
        self.events.put(('connection', client, False, str(reason)))

    def _on_message(self, client, userdata, msg):
        self.events.put(('message', client, msg.topic, bytes(msg.payload), msg.qos, msg.retain, bool(getattr(msg, 'dup', False))))

    def disconnect(self, _preserve_startup=False):
        startup=self._startup_pending if _preserve_startup else None
        self._startup_ready_at=None
        if not _preserve_startup:
            self._startup_cancelled=True
            if not self._closed:self._startup_observe_blocked=True
        if self._swap_preflight and not self._closed:self._fail_auto_swap('Broker 연결 해제')
        self._drag_approval=None;self.drag_enabled.set(False)
        self._broker_request += 1  # ignore a stale startup result after user disconnect
        self._broker_starting = False
        self._active_endpoint = None
        client = self.client
        self.client = None
        self.connected = False
        self.subscriptions_ready = False
        if client is not None:
            try:
                client.disconnect()
                client.loop_stop()
            except Exception:
                pass
        self.engine.reconnect()
        self._observe_sync_sent.clear()
        self.bulk.stop("Broker 연결 해제: 현 보드 확인 필요"); self._bulk_update()
        self._reboot_stop('Broker 연결 변경: 재부팅 결과 미확인'); self.moves.reset_link(); self.move_grants=False; self._move_update()
        self.stop_sim('Broker 연결 해제')
        self._startup_pending=startup
        if not _preserve_startup and not self._closed:self._save()
        if startup:self.sim_label.set(f'{self.sim_mode.get()} · Broker 연결 / 자동 시작 대기')
        self.broker_link.transition('MANUAL')
        self.connection.set('BROKER: 수동 연결 해제')
        self._dirty = True

    def diagnose_mqtt(self):
        host = self.broker.get().strip()
        try:
            port = int(self.port.get())
            if not host or not 1 <= port <= 65535:
                raise ValueError('Invalid host or port')
        except ValueError as exc:
            messagebox.showerror('Broker diagnostic', str(exc))
            return
        endpoint = connect_endpoint(host, port)
        active = self._active_endpoint
        self._log('DIAG', '-', f'Testing configured MQTT endpoint {endpoint[0]}:{endpoint[1]}')
        def work():
            reports = [diagnose(*endpoint, timeout=3.0)]
            if active and active != endpoint:
                reports.append(diagnose(*active, timeout=3.0))
            self.events.put(('diagnostic', reports))
        threading.Thread(target=work, daemon=True).start()

    def _process(self):
        if self._closed:
            return
        processed = 0
        try:
            while processed < 500:
                item = self.events.get_nowait()
                processed += 1
                kind = item[0]
                if kind == 'broker_ready':
                    _, ok, detail, auto_connect, requested_host, requested_port, route, report, request = item
                    if request != self._broker_request:
                        continue
                    self._broker_starting = False
                    self._log('BROKER', '-', ('READY: ' if ok else 'FAILED: ') + detail)
                    if report:
                        self._log('DIAG', '-', format_results(report))
                    endpoint = connect_endpoint(requested_host, requested_port)
                    if ok:
                        self.local_broker_state.set(f'{route} Broker: {endpoint[0]}:{endpoint[1]}')
                        if (auto_connect and not self._closed and
                            self.broker.get().strip() == requested_host and
                            self.port.get().strip() == str(requested_port)):
                            self.connect(_broker_checked=True)
                    else:
                        self.local_broker_state.set(f'Broker 준비 실패: {endpoint[0]}:{endpoint[1]}')
                        if not self.connected:
                            self.broker_link.transition('LOST')
                            self.connection.set('BROKER LOST · MQTT DIAG / 로그 확인')
                        messagebox.showerror('MQTT Broker 연결 실패',
                            detail[-1100:] + ('\n\n'+format_results(report) if report else ''))
                elif kind == 'broker_stopped':
                    _, ok, detail, host, port = item
                    self._log('BROKER', '-', ('STOPPED: ' if ok else 'STOP FAILED: ') + detail)
                    self.local_broker_state.set(f'{host}:{port} ' + ('중지 완료' if ok else '중지 실패'))
                    if ok:
                        self.disconnect()
                    else:
                        messagebox.showerror('Broker 중지 실패', detail[-1100:])
                elif kind == 'diagnostic':
                    text = '\n\n'.join(format_results(report) for report in item[1])
                    self._log('DIAG', '-', text)
                    messagebox.showinfo('Broker diagnostic', text)
                elif len(item) > 1 and item[1] is not self.client:
                    continue  # ignore callbacks from a previous MQTT connection
                elif kind == 'connection':
                    _, _, okay, reason = item
                    self.connected = bool(okay)
                    self._startup_ready_at=None
                    if self._swap_preflight:self._fail_auto_swap('Broker 연결 변경')
                    self._drag_approval=None;self.drag_enabled.set(False)
                    self.bulk.stop("Broker 연결 변경: 일괄 OTA 중지"); self._bulk_update()
                    self._reboot_stop('Broker 연결 변경: 재부팅 결과 미확인'); self.moves.reset_link(); self.move_grants=False; self._move_update()
                    self.subscriptions_ready = False
                    self._observe_sync_sent.clear()
                    self.sim.cancel()
                    self.stop_sim('Broker 연결 변경') # same client/endpoint after QoS1 SUBACK
                    changed, previous = self.broker_link.transition('ONLINE' if okay else 'LOST')
                    if okay:
                        self.engine.reconnect()
                        ep = self._active_endpoint or ('?', 0)
                        self.connection.set(f'BROKER ONLINE · {ep[0]}:{ep[1]}')
                    else:
                        self.engine.reconnect()
                        ep = self._active_endpoint or ('?', 0)
                        self.connection.set(f'BROKER LOST · {ep[0]}:{ep[1]} · {reason}')
                    if changed:
                        event = ('BROKER RECOVERED' if previous == 'LOST' else 'BROKER ONLINE') if okay else 'BROKER LOST'
                        self._log(event, '-', f'{reason} (local link event; not board status)')
                    self._dirty = True
                elif kind == 'suback':
                    codes = item[2]
                    # status/sensor/display are mandatory. The remaining topics
                    # can be denied on a strict RPi-only ACL without blocking observation.
                    self.subscriptions_ready = self.connected and len(codes)==len(SUBS) and codes[:3]==[1,1,1]
                    self.move_grants = self.connected and codes == [1]*len(SUBS)
                    if self.moves.active and not self.move_grants:self.moves.fail('필수 구독 상실');self._move_update()
                    if not self.move_grants and self._swap_preflight:self._fail_auto_swap('필수 QoS1 구독 상실')
                    if not self.move_grants:self._reboot_stop('필수 QoS1 구독 상실')
                    if not self.move_grants:self.bulk.stop('필수 구독 상실');self._bulk_update()
                    if self.subscriptions_ready:
                        self._startup_ready_at=time.monotonic()+1.0
                        self._log('MQTT', '-', f'SUBACK status / sensor / display QoS1 confirmed; all grants={codes}')
                    else:
                        self.stop_sim('SUBACK 실패')
                        self._log('ERROR', '-', f'SUBACK required QoS1 denied: {codes}; DISPLAY disabled')
                    self._dirty = True
                elif kind == 'subscribe_failed':
                    self.subscriptions_ready = False
                    self._reboot_stop('구독 실패');self.move_grants=False;self.moves.reset_link();self._move_update()
                    self.bulk.stop("구독 실패");self._bulk_update()
                    self.stop_sim('구독 실패')
                    self._log('ERROR', '-', item[2])
                elif kind == 'error':
                    self._log('ERROR', '-', item[2])
                elif kind == 'message':
                    _, _, topic, raw, qos, retain, *extra = item
                    duplicate = bool(extra and extra[0])
                    # /info is an optional diagnostics extension (retained)
                    # and deliberately NOT part of the strict WCS status schema.
                    # Do not claim a calculated Client ID is an observed one.
                    info = parse_client_info(topic, raw, qos=qos)
                    if info is not None:
                        if self._deleted_group(info['erack'],info['location']):
                            if retain or duplicate:continue
                            self._rediscover_rack(info['erack'],info['location'])
                        cell = self.engine.ensure(info['erack'], info['location'])
                        if info['client_id']:
                            cell.client_id_reported = info['client_id']
                            cell.client_id_info_retained = bool(retain)
                        if info.get('mac'):
                            if cell.board_mac!=info['mac']:
                                cell.wifi_ip='';cell.wifi_ip_at='';cell.wifi_ip_live=False
                            cell.board_mac = info['mac']
                        if info.get('ip'):
                            cell.wifi_ip=info['ip'];cell.wifi_ip_at=datetime.now().astimezone().isoformat(timespec='seconds')
                            cell.wifi_ip_live=not retain and cell.key in self.moves.live and cell.online is True
                        elif not retain:
                            cell.wifi_ip_live=False
                        self.moves.event(cell.key,'info',info,retain,duplicate);self._confirm_requested_info(cell.key,info,retain,duplicate);self._move_update();self._reboot_event(cell.key,'info',info,retain,duplicate)
                        self.bulk.event(cell.key,'info',info,self.moves,retain,duplicate);self._bulk_update()
                        self._log('INFO', topic, raw,
                                  'board-reported Client ID' if info['client_id'] else
                                  'legacy MAC-only info (Client ID unknown)')
                        self._dirty = True
                        self._observe_alert_cell(cell, 'MQTT info')
                        if not retain:self._save()
                        continue
                    if topic.endswith('/info'):
                        self._log('INVALID', topic, raw, 'invalid /info diagnostic payload')
                        continue
                    parsed = parse_topic(topic)
                    if not parsed or parsed[2] not in ('status', 'sensor', 'display', 'ota', 'ota-state'):
                        continue
                    erack, location, suffix = parsed
                    cell_topics = {name: f'erack/board/{erack}/{location}/{name}'
                                   for name in ('status', 'sensor', 'display', 'sync', 'ota', 'ota-state')}
                    verdict, reason = audit_message('RX', topic, raw, qos, retain, cell_topics)
                    self.rx_count += 1
                    if verdict != 'PASS':
                        self.invalid_count += 1
                        self._log('INVALID', topic, raw, reason)
                        continue
                    try:
                        payload = strict_json_loads(raw.decode('utf-8'))
                    except (UnicodeDecodeError, ValueError):
                        self.invalid_count += 1
                        self._log('INVALID', topic, raw, 'not JSON UTF8')
                        continue
                    rediscovered=self._deleted_group(erack,location)
                    if rediscovered:
                        # Stale offline/retained diagnostics cannot resurrect a removed rack.
                        if (suffix=='status' and payload.get('status')=='online') or (suffix=='sensor' and not retain and not duplicate):
                            self._rediscover_rack(erack,location)
                        else:
                            if suffix=='display' and (self._current_control() or self._startup_pending or self._mode_resume):
                                self.stop_sim('외부 DISPLAY 감지')
                            continue
                    if suffix in ('ota','ota-state'):
                        cell = self.engine.observe_ota(topic,payload)
                        self._auto_swap_event((erack,location),suffix,payload,retain)
                        self.moves.event((erack,location),suffix,payload,retain,duplicate);self._move_update();self._reboot_event((erack,location),suffix,payload,retain,duplicate)
                        self.bulk.event((erack,location),suffix,payload,self.moves,retain,duplicate);self._bulk_update()
                        if cell is not None:
                            self._log('RX', topic, raw, cell.last_message)
                            self._dirty = True
                            self._alert_ota_endpoint[cell.key]=self._alert_endpoint()
                            self._observe_alert_cell(cell, 'MQTT '+suffix)
                        continue
                    event, cell, _ = self.engine.ingest(topic, payload, qos, retain, duplicate)
                    if event in ('invalid', 'ignored') or cell is None:
                        self.invalid_count += 1
                        self._log('INVALID', topic, raw, event)
                        continue
                    if rediscovered:self._save()
                    if event!='status-duplicate':self._auto_swap_event(cell.key,suffix,payload,retain,event=='display-own')
                    self.moves.event(cell.key,suffix,payload,retain,duplicate);self._move_update();self._reboot_event(cell.key,suffix,payload,retain,duplicate)
                    self.bulk.event(cell.key,suffix,payload,self.moves,retain,duplicate);self._bulk_update()
                    self._log('RX', topic, raw, event)
                    self._dirty = True
                    self._observe_alert_cell(cell, 'MQTT '+suffix+(' (retained)' if retain else ''), display_payload=payload if suffix=='display' else None)
                    sequence=getattr(self,'_rack_blink',None)
                    if sequence and event in ('display-external','online','offline') and not (event=='online' and retain):
                        sequence.external(cell.key,identity_changed=event!='display-external')
                    if event == 'display-external' and self._swap_resume and cell.key in getattr(self.moves,'reserved',set()):
                        self._swap_resume=None
                    if event == 'display-external' and self._drag_approval and self._drag_approval[2] in (cell.group,(cell.erack_id,None)):
                        self._drag_approval=None;self.drag_enabled.set(False)
                    pending=getattr(self,'_mode_resume',None)
                    pending_target=bool(pending and (scope_contains(pending['scope'],cell) or scope_contains(pending['manual'],cell)))
                    startup_target=bool(self._startup_pending and scope_contains(ALL_RACKS,cell))
                    if event == 'display-external' and (self.sim.active(cell) or self._manual_target(cell) or pending_target or startup_target):
                        self._log('AUTO STOP', topic, 'External DISPLAY observed; avoid two WCS writers')
                        self.stop_sim('외부 DISPLAY 감지')
                    if event in ('online', 'offline'):
                        self._board_recovery.pop(cell.key,None)
                        self._observe_sync_sent.discard(cell.key)
                        self.sim.cancel(cell)
                        self.sim.observe_refresh.discard(cell.key)
                    if event == 'sensor' and cell.logic.sensors != {1: 'ON', 2: 'ON'}:
                        self.sim.cancel(cell)
                    if event == 'online' and (self.sim.active(cell) or self._manual_target(cell)):
                        self._queue_board_recovery(cell)
        except queue.Empty:
            pass
        self._poll_board_recovery()
        self._after_process = self.root.after(50, self._process)

    def _tick(self):
        if self._closed:
            return
        self.moves.poll();self._move_update();self._advance_location()
        if self._reboot_active():self.reboot.poll();self._reboot_update();self._next_reboot()
        for k,(_,deadline,_) in list(getattr(self,'_info_requests',{}).items()):
            if time.monotonic()>=deadline:
                self._info_requests.pop(k,None);self._info_results[k]='실패: 응답 없음 (구형 FW 또는 통신 확인)';self._info_summary()
        self._auto_swap_tick()
        self._resume_swap_control()
        self._startup_restore()
        self.bulk.poll();self._bulk_update()
        if self.bulk.phase in ('READY','VERIFIED'):self._run_bulk_step()
        self._poll_board_recovery()
        self._observe_initial_sync()
        if self.connected:
            for cell in self.engine.cells.values():
                if cell.online is True and cell.sensor_logic.tick():
                    self._dirty=True;self._observe_alert_cell(cell, "센서 3초 판정")
        expired = self.engine.poll_ota_timeouts()
        for cell in expired:
            self._log('OTA', self.engine.topic(cell,'ota-state'),
                      cell.ota_result+' (WCS local verdict, not a received MQTT message)')
            self._observe_alert_cell(cell, 'OTA 타임아웃')
        if expired: self._dirty = True
        if self.connected and self.subscriptions_ready and self.sim.mode in ('Auto','Observe') and self.sim.scope is not None:
            try:
                for cell in list(self.engine.cells.values()):
                    if cell.key in self._board_recovery:continue
                    if self.sim.step(cell, self._send):
                        self._dirty = True
            except RuntimeError as exc:
                self._log('AUTO STOP', '-', str(exc))
                self.stop_sim('DISPLAY 송신 실패')
        self._refresh()
        self._after_tick = self.root.after(100, self._tick)

    def _filter_changed(self, *_):
        self.page = 0
        visible, _, _ = paginate(self._display_items(), 0, self.page_size)
        if self.selected not in [cell.key for _,cell in visible if cell is not None]:
            self.selected = None
        self._dirty = True
        self._refresh(force=True)

    def _filtered_cells(self):
        group = self.group_filter.get()
        query = self.search.get().strip().lower()
        result = []
        for cell in self.engine.cells.values():
            label = f'{cell.erack_id} / {cell.location}'
            groupname = f'{cell.group[0]} / {cell.group[1]}'
            if groupname in getattr(self,'_hidden_groups',set()):continue
            if group != '전체' and groupname != group:
                continue
            if query and query not in label.lower():
                continue
            result.append(cell)
        result.sort(key=lambda c: (natural_key(c.erack_id), natural_key(c.location)))
        return result

    def _authorize_drag(self):
        self._drag_approval=None
        if not self.drag_enabled.get():return
        try:
            self._location_ready()
            group=group_parts(self.group_filter.get())
            if not group:
                if self.rack_view.get() or self.group_filter.get()!='전체' or self.selected not in self.engine.cells:
                    raise ValueError('특정 랙 선택 또는 전체 보드 목록에서 출발 ERX 보드를 먼저 선택하세요.')
                group=(self.selected[0],None)
            scope=f'{group[0]} / {group[1]}' if group[1] is not None else f'{group[0]}의 모든 R 번호 (현재 보드 목록)'
            client,endpoint=self.client,self._active_endpoint
            view,selection=self.rack_view.get(),self.group_filter.get()
            if not messagebox.askyesno('드래그 즉시 교환 승인',f'{scope}에서 드롭 즉시 자동 교환합니다.\n실제 WCS를 정지하고 R990~R999 임시 주소 범위와 해당 범위의 이동 대상이 예약된 것을 확인했습니까?\n이 범위/연결에서만 승인됩니다.'):self.drag_enabled.set(False);return
            self._location_ready()
            if self.client is not client or self._active_endpoint!=endpoint or self.rack_view.get()!=view or self.group_filter.get()!=selection or not self.drag_enabled.get():
                raise ValueError('승인 중 Broker 또는 화면 범위 변경: 다시 활성화하세요.')
            if group[1] is None and (not self.selected or self.selected[0]!=group[0]):
                raise ValueError('승인 중 출발 ERX 변경: 다시 활성화하세요.')
            self._drag_approval=(client,endpoint,group)
        except ValueError as exc:
            self.drag_enabled.set(False);messagebox.showwarning('드래그 위치 교환',str(exc))

    def _drag_start(self,event,index):
        self._drag=None
        self._click_card(index)
        if (not self.drag_enabled.get() or
                (not group_parts(self.group_filter.get()) and (self.rack_view.get() or self.group_filter.get()!='전체')) or self._swap_preflight or self.moves.active or self.bulk.active or self._ino_building or self._reboot_active()):return
        values,_,_=paginate(self._display_items(),self.page,self.page_size)
        if index>=len(values) or values[index][1] is None:return
        cell=values[index][1]
        if not group_parts(self.group_filter.get()) and self._drag_approval!=(self.client,self._active_endpoint,(cell.erack_id,None)):return
        self._drag=(cell.key,self.group_filter.get(),self.page,event.x_root,event.y_root,index)

    def _drag_motion(self,event):
        if self._drag and abs(event.x_root-self._drag[3])+abs(event.y_root-self._drag[4])>=12:
            self.card_canvas.configure(cursor='fleur')

    def _drag_end(self,event):
        drag,self._drag=self._drag,None
        self.card_canvas.configure(cursor='')
        if not drag or not self.drag_enabled.get():return
        key,group,page,x,y,start=drag
        if (group!=self.group_filter.get() or page!=self.page or self.selected!=key or
                abs(event.x_root-x)+abs(event.y_root-y)<12):return
        # Root coordinates, not the widget receiving the grabbed mouse release.
        widget=self.root.winfo_containing(event.x_root,event.y_root)
        index=None
        while widget is not None:
            for i,card in enumerate(self.cards):
                if widget is card[0]:index=i;break
            if index is not None:break
            widget=getattr(widget,'master',None)
        if index is None or index==start:return
        values,_,_=paginate(self._display_items(),self.page,self.page_size)
        if start>=len(values) or index>=len(values) or values[start][1] is None or values[start][1].key!=key:return
        if self.rack_view.get():
            target=(key[0],values[index][0])
        else:
            dest=values[index][1]
            if dest is None:return
            target=dest.key
            if not group_parts(group) and self._drag_approval!=(self.client,self._active_endpoint,(key[0],None)):return
        self._start_auto_swap(key,target,drag=True)

    def _ota_link_label(self,cell):
        label=board_link_label(self.connected,cell.online if cell else None)
        if self.connected and cell and cell.online is True:
            if cell.key in self.moves.live and self.moves.macs.get(cell.key):return 'ONLINE (실시간 MAC)'
            if self.moves.reported.get(cell.key,{}).get('mac'):return 'ONLINE (저장 MAC)'
            return 'ONLINE (MAC 미확인)'
        return label

    def _bulk_update(self):
        b=self.bulk
        signature=(b.phase,b.index,b.detail,tuple(b.results.items()))
        if signature!=self._bulk_signature:
            self._bulk_signature=signature
            self.bulk_label.set(f'{b.phase} {b.index}/{len(b.items)}: {b.detail}')
            if b.phase!='IDLE':self._log('BULK OTA','-',self.bulk_label.get())
            self._dirty=True
        progress=b.progress()
        total=progress['total'];done=progress['done'];eta=progress['eta']
        self.bulk_progress_value.set(100*done/total if total else 0)
        if total:
            eta_text=(f"약 {int(eta//60)}분 {int(eta%60)}초" if eta is not None else '산정 대기/불가')
            self.bulk_progress_label.set(f"검증 완료 {done}/{total}대 · 경과 {int(progress['elapsed'])}초 · 남은 시간 {eta_text} · {progress['note']}")
        else:self.bulk_progress_label.set('OTA 진행률 대기')
        if b.phase=="DONE" and self._local_ota is not None:
            self._stop_local_image()
        view=self._bulk_view
        if view is not None and view.winfo_exists():
            for row in view.get_children():
                values=list(view.item(row,'values'));key=(values[0],values[1]);cell=self.engine.cells.get(key)
                values[2]=cell.fw_version if cell else ''
                values[3]=self._ota_link_label(cell)
                values[4]=b.results.get(key, '—')
                if b.current and key==b.current.key and b.phase=='WAIT':values[4]+=' / '+progress['note']
                if tuple(values)!=view.item(row,'values'):view.item(row,values=values)

    def _stop_local_image(self):
        image=self._local_ota
        if image is not None:
            self._local_ota=None;image.stop()
            self._log('LOCAL OTA','-','HTTP 서버 중지')

    def stop_local_image(self):
        if self.bulk.active:
            messagebox.showwarning('로컬 OTA','진행 중에는 서버를 중지할 수 없습니다. 먼저 일괄 작업을 중지하세요.');return False
        if self._local_ota is None:return True
        if not messagebox.askyesno('로컬 서버 중지','전송된 OTA가 아직 실행 중일 수 있습니다. 보드 다운로드가 끝났는지 확인했습니까?'):return False
        self._stop_local_image();return True

    def cancel_bulk(self):
        self.bulk.stop('사용자 중지: 전송된 OTA는 취소되지 않습니다. 보드 확인 필요')
        self._bulk_update()

    def _run_bulk_step(self):
        b=self.bulk
        if b.phase not in ('READY','VERIFIED') or self._ino_building or self._reboot_active():return False
        try:
            self._location_ready()
            command=b.begin(self.engine.cells,self.moves)
            cell=self.engine.cells[b.current.key];topic=self.engine.topic(cell,'sync' if command is None else 'ota');raw=mqtt_json({} if command is None else command)
            # Log before publish; never retry an uncertain request.
            self._log('BULK OTA INTENT',topic,raw)
            result=self.client.publish(topic,raw,qos=1,retain=False)
            if result.rc!=mqtt.MQTT_ERR_SUCCESS:raise RuntimeError(f'publish rc={result.rc}')
            self.tx_count+=1
            if command is not None:self.engine.observe_ota(topic,command)
            self._log('BULK OTA TX' if command is not None else 'BULK SYNC CHECK',topic,raw)
        except Exception as exc:b.stop(str(exc))
        self._bulk_update()
        return b.phase=='WAIT'

    def selected_ino_ota(self):
        cell=self._selected_cell()
        if cell is None:return False
        if not self.connected or cell.online is not True:
            messagebox.showwarning("INO / BIN OTA", "ONLINE 보드가 필요합니다.");return False
        return self.bulk_dialog(single_key=cell.key)

    def bulk_dialog(self, single_key=None):
        if getattr(self,'_swap_preflight',None):
            messagebox.showwarning('유지보수','자동 위치 변경 진행 중입니다.');return False
        if self._bulk_view is not None and self._bulk_view.winfo_exists():
            self._bulk_view.winfo_toplevel().lift();return True
        group=group_parts(' / '.join(self.engine.cells[single_key].group) if single_key else self.group_filter.get())
        if not group:
            messagebox.showwarning('일괄 OTA','특정 랙을 먼저 선택하세요.');return False
        win=tk.Toplevel(self.root);win.title('랙별 펌웨어 버전 / 일괄 OTA');win.geometry('980x790');win.transient(self.root)
        panel=ttk.Frame(win,padding=12);panel.pack(fill='both',expand=True)
        version=tk.StringVar(value=self.ota_version_input.get());url=tk.StringVar(value=self.ota_url_input.get())
        from controller_local_ota import suggest_pc_ip, inspect_image
        from controller_ino_ota import DEFAULT_INO, DEFAULT_FQBN, default_cli, BATCH, sketch_version, build_ino
        mode=tk.StringVar(value='ino');image=tk.StringVar(value='');ip=tk.StringVar(value=suggest_pc_ip((self._active_endpoint or (self.broker.get(),0))[0]))
        local_status=tk.StringVar(value='로컬 BIN: 미선택')
        ino=tk.StringVar(value=str(DEFAULT_INO));cli=tk.StringVar(value=default_cli(BATCH));fqbn=tk.StringVar(value=DEFAULT_FQBN)
        install=tk.BooleanVar(value=False);allow_saved=tk.BooleanVar(value=True);build_queue=queue.Queue();build_job=None
        ttk.Label(panel,text='대상 랙: '+ ' / '.join(group)+' · Ctrl/Shift로 보드 다중 선택').pack(anchor='w')
        ttk.Label(panel,text='목표 FW 표시 버전 (INO는 소스 버전 자동)').pack(anchor='w');ttk.Entry(panel,textvariable=version).pack(fill='x')
        ttk.Label(panel,text='WCS HTTPS .bin URL (기존 ID/Wi-Fi/Broker 유지)').pack(anchor='w');ttk.Entry(panel,textvariable=url).pack(fill='x')
        choice=ttk.Frame(panel);choice.pack(fill='x',pady=4)
        ttk.Radiobutton(choice,text='WCS HTTPS URL',variable=mode,value='https').pack(side='left')
        ttk.Radiobutton(choice,text='로컬 앱 BIN (PC 서버 자동)',variable=mode,value='local').pack(side='left',padx=8)
        ttk.Radiobutton(choice,text='INO 자동 컴파일 + OTA',variable=mode,value='ino').pack(side='left',padx=8)
        def choose_bin():
            p=filedialog.askopenfilename(parent=win,filetypes=[('Arduino 앱 BIN','*.ino.bin'),('BIN','*.bin')])
            if not p:return
            image.set(p);mode.set('local')
            try:
                manifest=Path(p).with_suffix('.json')
                if manifest.exists():
                    meta=json.loads(manifest.read_text(encoding='utf-8'));v=meta['version']
                    inspect_image(p,v);version.set(v)
                _,digest,size,verified=inspect_image(p,version.get().strip())
                local_status.set(f'{size:,} bytes / SHA256 {digest[:16]} / '+('manifest 확인' if verified else '버전 수동 확인 필요'))
            except (ValueError,OSError,KeyError,TypeError) as exc:local_status.set(str(exc))
        line=ttk.Frame(panel);line.pack(fill='x');ttk.Entry(line,textvariable=image).pack(side='left',fill='x',expand=True)
        ttk.Button(line,text='앱 BIN 선택',command=choose_bin).pack(side='left',padx=4)
        def choose_ino():
            p=filedialog.askopenfilename(parent=win,filetypes=[('Arduino INO','*.ino')])
            if not p:return
            try:v=sketch_version(p)
            except (ValueError,OSError) as exc:messagebox.showwarning('INO',str(exc),parent=win);return
            ino.set(p);version.set(v);mode.set('ino');select_old() if not single_key else None
            local_status.set('INO 선택 완료: FW '+v+' / 자동 헤더 검사')
        line=ttk.Frame(panel);line.pack(fill='x');ttk.Label(line,text='INO').pack(side='left');ttk.Entry(line,textvariable=ino).pack(side='left',fill='x',expand=True)
        ttk.Button(line,text='INO 선택',command=choose_ino).pack(side='left',padx=4)
        def choose_cli():
            p=filedialog.askopenfilename(parent=win,filetypes=[('Arduino CLI','arduino-cli*'),('All files','*')])
            if p:cli.set(p)
        line=ttk.Frame(panel);line.pack(fill='x');ttk.Label(line,text='CLI').pack(side='left');ttk.Entry(line,textvariable=cli).pack(side='left',fill='x',expand=True)
        ttk.Button(line,text='CLI 선택',command=choose_cli).pack(side='left',padx=4)
        line=ttk.Frame(panel);line.pack(fill='x');ttk.Label(line,text='FQBN').pack(side='left');ttk.Entry(line,textvariable=fqbn).pack(side='left',fill='x',expand=True)
        ttk.Checkbutton(line,text='누락 공식 라이브러리 자동 설치',variable=install).pack(side='left')
        line=ttk.Frame(panel);line.pack(fill='x');ttk.Label(line,text='ESP가 접근할 PC LAN IPv4').pack(side='left')
        ttk.Entry(line,textvariable=ip,width=20).pack(side='left',padx=4)
        ttk.Button(line,text='로컬 서버 중지',command=self.stop_local_image).pack(side='left',padx=4)
        ttk.Label(panel,textvariable=local_status,wraplength=850).pack(anchor='w')
        ttk.Checkbutton(panel,text='저장 MAC 보드도 OTA 후보에 포함 (SYNC 응답 확인 후 HTTPS / 최종 승인 필요)',variable=allow_saved).pack(anchor='w')
        cols=('rack','location','version','link','result')
        tree=ttk.Treeview(panel,columns=cols,show='headings',selectmode='extended',height=12)
        for name,title,width in zip(cols,('ERack','Location','현재 FW','연결','일괄 OTA 결과'),(95,130,95,165,300)):
            tree.heading(name,text=title);tree.column(name,width=width)
        tree.pack(fill='both',expand=True,pady=5);self._bulk_view=tree
        def refresh():
            tree.delete(*tree.get_children())
            for loc,cell in physical_items(' / '.join(group),self.engine.cells):
                tree.insert('', 'end', values=(group[0],loc,cell.fw_version if cell else '',self._ota_link_label(cell),self.bulk.results.get((group[0],loc),'—')))
        def select_old(any_version=False):
            tree.selection_remove(*tree.selection())
            for row in tree.get_children():
                values=tree.item(row,'values');cell=self.engine.cells.get(tuple(values[:2]))
                if cell and self.bulk.eligible(cell,self.moves,version.get().strip(),self.engine.cells,allow_bootstrap=allow_saved.get(),allow_any_version=any_version):tree.selection_add(row)
        retry_guard=None
        def select_failed():
            nonlocal retry_guard
            try:
                if self.bulk.active or self._ino_building or self.moves.active or self._reboot_active():raise ValueError('유지보수 진행 중')
                job=self._bulk_retry_input
                if not job or job['endpoint']!=self._active_endpoint:raise ValueError('같은 Broker의 직전 OTA 작업 기록이 필요합니다.')
                keys,blocked=self.bulk.retry_candidates(self.engine.cells,self.moves)
                rows=[row for row in tree.get_children() if tuple(tree.item(row,'values')[:2]) in keys]
                if not rows:raise ValueError('현재 랙에서 재시도 가능한 실패 보드 없음. '+str(blocked))
                if not messagebox.askyesno('실패 보드 확인','이전 OTA가 완전히 종료되었고 실패 보드의 현재 상태를 확인했습니까?\n완료/미시작 보드는 제외합니다. 자동 전송하지 않습니다.',parent=win):return
                if self._local_ota is not None and not self.stop_local_image():return
                if job['mode']=='local':
                    _,digest,size,_=inspect_image(job['image'],job['version'])
                    if (digest,size)!=(job['digest'],job['size']):raise ValueError('이전 BIN과 파일 내용이 다릅니다.')
                mode.set(job['mode']);version.set(job['version']);url.set(job['url']);image.set(job['image']);ip.set(job['ip']);allow_saved.set(True)
                tree.selection_set(rows)
                retry_guard=(job,tuple(keys),{b.key:b.mac for b in self.bulk.items if b.key in keys})
                local_status.set('실패 보드만 선택됨 / 이전 설정 복원 / 실행 승인 필요')
            except (ValueError,OSError,RuntimeError) as exc:messagebox.showwarning('실패 OTA 재시도',str(exc),parent=win)
        def current_plan(keys,ver):
            self._location_ready()
            if self.moves.active or self.bulk.active or self._reboot_active() or self._local_ota is not None or self.move_journal.unfinished():raise ValueError('다른 유지보수 또는 미완료 이력 확인 필요')
            candidate=BulkFirmware();candidate.plan(keys,ver,'https://localhost/preview',self.engine.cells,self.moves,allow_bootstrap=allow_saved.get(),allow_any_version=True)
            return candidate
        def compile_then_start():
            nonlocal build_job
            if self._ino_building:return
            try:
                from controller_local_ota import private_ip
                path=ino.get().strip();ver=sketch_version(path);version.set(ver)
                keys=[tuple(tree.item(i,'values')[:2]) for i in tree.selection()]
                candidate=current_plan(keys,ver);bind=private_ip(ip.get());endpoint=self._active_endpoint;client=self.client
                if not messagebox.askyesno('INO 컴파일 확인',f'{path}\nFW {ver} / {len(keys)}대\n먼저 컴파일합니다. 실제 OTA는 완료 후 다시 확인합니다.',parent=win):return
                # Freeze the intended targets and compiler settings before entering worker.
                build_job=(tuple(keys),tuple(candidate.items),ver,bind,endpoint,client,path,cli.get().strip(),fqbn.get().strip(),install.get())
                self._ino_building=True;self.stop_sim('INO 컴파일');start_button.configure(state='disabled');local_status.set('컴파일 준비 중...')
                def work(job=build_job):
                    try:
                        entry=build_ino(job[6],job[2],job[7],job[8],auto_install=job[9],log=lambda msg:build_queue.put(('log',msg)))
                        build_queue.put(('done',entry))
                    except Exception as exc:build_queue.put(('error',str(exc)))
                threading.Thread(target=work,daemon=True).start()
                win.after(100,poll_build)
            except (ValueError,OSError,RuntimeError) as exc:messagebox.showwarning('INO OTA',str(exc),parent=win)
        def poll_build():
            nonlocal build_job
            try:
                while True:
                    kind,data=build_queue.get_nowait()
                    if kind=='log':
                        local_status.set(str(data).splitlines()[0][:220]);self._log('INO BUILD','-',str(data)[-3500:]);continue
                    job=build_job;build_job=None;self._ino_building=False;start_button.configure(state='normal')
                    if kind=='error':local_status.set('컴파일 실패');messagebox.showerror('INO 컴파일 실패',data,parent=win);return
                    image.set(data['path']);local_status.set('컴파일 완료 / BIN 검증 완료: '+data['path'])
                    if job is None:return
                    try:
                        keys,items,ver,bind,endpoint,client,*_=job
                        if self.client is not client or self._active_endpoint!=endpoint or not self.connected:raise ValueError('컴파일 중 Broker 연결 변경: 자동 OTA 중단')
                        checked=current_plan(keys,ver)
                        if tuple(checked.items)!=items:raise ValueError('컴파일 중 대상 MAC/FW 변경: OTA 중단')
                        # Restore the frozen selection and settings. Final confirmation is shared with BIN mode.
                        mode.set('local');version.set(ver);ip.set(bind)
                        tree.selection_set([r for r in tree.get_children() if tuple(tree.item(r,'values')[:2]) in keys])
                        start(expected_items=items,expected_endpoint=endpoint,expected_client=client)
                    except (ValueError,OSError,RuntimeError) as exc:messagebox.showwarning('INO OTA',str(exc),parent=win)
                    return
            except queue.Empty:win.after(100,poll_build)
        def cancel_or_stop():
            nonlocal build_job
            if self._ino_building:
                build_job=None;local_status.set('자동 OTA 취소: 컴파일 종료 후 BIN만 보관')
            else:self.cancel_bulk()
        def close_dialog():
            if self._ino_building:
                cancel_or_stop();messagebox.showinfo('INO 컴파일','자동 OTA를 취소했습니다. 컴파일이 종료되면 창을 닫을 수 있습니다.',parent=win);return
            win.destroy()
        win.protocol('WM_DELETE_WINDOW',close_dialog)
        def start(expected_items=None,expected_endpoint=None,expected_client=None):
            if self._ino_building:return
            if mode.get()=='ino':
                if retry_guard is not None:messagebox.showwarning('재시도','기존 BIN을 사용하거나 창을 다시 열어 새 작업을 시작하세요.',parent=win);return
                compile_then_start();return
            prepared=None
            try:
                self._location_ready()
                if self.moves.active or self.bulk.active or self._reboot_active():raise ValueError('유지보수 진행 중')
                if self._local_ota is not None:raise ValueError('이전 로컬 OTA 서버를 먼저 중지하세요. 진행 중인 보드를 확인하세요.')
                if self.move_journal.unfinished():raise ValueError('미완료 위치 변경 이력을 먼저 확인하세요.')
                keys=[tuple(tree.item(i,'values')[:2]) for i in tree.selection()]
                ver=version.get().strip();u=url.get().strip()
                local=mode.get()=='local'
                if retry_guard is not None:
                    job,retry_keys,retry_macs=retry_guard
                    if not keys or not set(keys)<=set(retry_keys) or ver!=job['version'] or mode.get()!=job['mode'] or self._active_endpoint!=job['endpoint'] or (not local and u!=job['url']):raise ValueError('재시도 대상/버전/서버 변경: 창을 다시 열어 새 작업을 시작하세요.')
                # Build an eligibility plan without opening a server or sending MQTT.
                candidate=BulkFirmware();candidate.plan(keys,ver,'https://localhost/preview' if local else u,self.engine.cells,self.moves,allow_bootstrap=allow_saved.get(),allow_any_version=True)
                if expected_items is not None and (tuple(candidate.items)!=expected_items or self.client is not expected_client or self._active_endpoint!=expected_endpoint):raise ValueError('컴파일 승인 대상 또는 Broker 변경')
                if retry_guard is not None and any(retry_macs.get(b.key)!=b.mac for b in candidate.items):raise ValueError('재시도 MAC 변경')
                text='\n'.join(f'{b.key[1]}: {b.firmware} → {ver} ({b.mac})' for b in candidate.items)
                bootstrap=any(b.bootstrap for b in candidate.items)
                https_required=any(b.standard_only for b in candidate.items)
                detail='\n\n저장 MAC 대상: SYNC 센서 2건으로 주소 응답만 확인합니다. MAC 실시간 확인은 업데이트 후 가능하며, OTA 지원 여부는 실제 응답으로 확인합니다. 물리 보드/주소 및 WCS 중지 확인 필수.' if bootstrap else ''
                if local:
                    from controller_local_ota import LocalImage, private_ip
                    p,digest,size,verified=inspect_image(image.get(),ver);bind=private_ip(ip.get())
                    if retry_guard is not None and (digest,size)!=(job['digest'],job['size']):raise ValueError('재시도 BIN 내용 변경')
                    detail+= ('\n\n표준 HTTPS 로컬 서버 자동 사용 (저장 MAC 또는 미검증 표시 버전).' if https_required else '')
                    detail+=f'\n\nBIN: {p.name} ({size:,} bytes)\nSHA256: {digest}\nPC IP: {bind}\n'+('보관 manifest 일치' if verified else 'manifest 없음: 실제 컴파일 버전은 작업자가 확인해야 함')
                if not messagebox.askyesno('일괄 OTA 확인',text+detail+'\n\nWCS 송신 중지, 올바른 BIN/버전 확인 및 한 대씩 업데이트에 동의합니까?',parent=win):return
                self._location_ready()
                if self.bulk.active or self.moves.active or self._reboot_active():raise ValueError('다른 유지보수 진행 중')
                if expected_items is not None and (self.client is not expected_client or self._active_endpoint!=expected_endpoint):raise ValueError('확인 중 Broker 변경')
                if local:
                    prepared=LocalImage(p,ver,bind,https=True) if https_required else LocalImage(p,ver,bind)
                    if prepared.sha256!=digest or prepared.size!=size:raise ValueError('확인 후 BIN 변경 감지')
                    u=prepared.url;local_status.set(f'PC 다운로드 서버 준비: {u} / HEAD {size:,} bytes OK')
                checked=BulkFirmware();checked.plan(keys,ver,u,self.engine.cells,self.moves,local_image=prepared,allow_bootstrap=allow_saved.get(),allow_any_version=True)
                if checked.items!=candidate.items:raise ValueError('확인 중 대상 MAC/FW 변경')
                self.bulk.plan(keys,ver,u,self.engine.cells,self.moves,local_image=prepared,allow_bootstrap=allow_saved.get(),allow_any_version=True)
                self._bulk_retry_input=dict(endpoint=self._active_endpoint,mode='local' if local else 'https',version=ver,url='' if local else u,image=str(p) if local else '',ip=bind if local else '',digest=digest if local else '',size=size if local else 0)
                self._local_ota=prepared;prepared=None
                self.stop_sim('일괄 OTA');self._bulk_update();self._run_bulk_step()
            except (ValueError,OSError,RuntimeError) as exc:messagebox.showwarning('일괄 OTA',str(exc),parent=win)
            finally:
                if prepared:prepared.stop()
        buttons=ttk.Frame(panel);buttons.pack(fill='x')
        ttk.Button(buttons,text='새로고침',command=refresh).pack(side='left')
        ttk.Button(buttons,text='구버전 선택',command=select_old).pack(side='left',padx=4)
        ttk.Button(buttons,text='전체 OTA 후보 선택',command=lambda:select_old(True)).pack(side='left',padx=4)
        ttk.Button(buttons,text='실패 보드만 재시도 선택',command=select_failed).pack(side='left',padx=4)
        start_button=ttk.Button(buttons,text='선택 보드 순차 OTA',command=start);start_button.pack(side='left',padx=4)
        ttk.Button(buttons,text='중지',command=cancel_or_stop).pack(side='left',padx=4)
        ttk.Label(panel,textvariable=self.bulk_label,wraplength=790).pack(anchor='w')
        ttk.Progressbar(panel,variable=self.bulk_progress_value,maximum=100,mode='determinate').pack(fill='x',pady=3)
        ttk.Label(panel,textvariable=self.bulk_progress_label,wraplength=900).pack(anchor='w')
        ttk.Label(panel,text='표시 버전 순서와 무관하게 선택 가능 (동일 버전 제외). 저장 MAC은 SYNC 후 HTTPS. 실패 시 중단.').pack(anchor='w')
        refresh()
        if single_key:
            version.set(sketch_version(DEFAULT_INO))
            tree.selection_set([r for r in tree.get_children() if tuple(tree.item(r,'values')[:2])==single_key])
        else:select_old(True)
        return True

    def _click_card(self, index):
        values, _, _ = paginate(self._display_items(), self.page, self.page_size)
        if index >= len(values):
            return
        _, cell = values[index]
        if cell is None: return
        self.selected = cell.key
        self.rfid.set(self.sim.assignments.get(cell.key, cell.logic.rfid or ''))
        self.error_code.set(cell.logic.error_code or 'MANUAL_ERROR')
        self._dirty = True
        self._refresh(force=True)

    def change_page(self, delta):
        self.goto_page(self.page + delta)

    def goto_last(self):
        self.goto_page(math.ceil(len(self._display_items()) / self.page_size) - 1)

    def goto_page(self, number):
        values, page, pages = paginate(self._display_items(), number, self.page_size)
        self.page = page
        # Selecting a different page must not silently control an off-screen board.
        if self.selected not in [cell.key for _,cell in values if cell is not None]:
            self.selected = None
        self._dirty = True
        self._refresh(force=True)

    def _alert_endpoint(self):
        if not self.connected:return None
        endpoint=self._active_endpoint
        if endpoint is None: # mock/test clients; real connections have an endpoint
            endpoint=(self.broker.get(), self.port.get())
        return f'{endpoint[0]}:{endpoint[1]}'

    def _observe_alert_cell(self, cell, source, display_payload=None):
        endpoint=self._alert_endpoint()
        if endpoint and source=='MQTT info':
            from board_ip_tools import IPHistory
            if not hasattr(self,'_ip_history'):self._ip_history=IPHistory(self)
            self._ip_history.observe(endpoint,[(x.board_mac,str(x.key),x.wifi_ip) for x in self.engine.cells.values() if x.online is True and x.wifi_ip_live and x.key not in self.moves.conflicted and self.moves.macs.get(x.key)==x.board_mac])
        if endpoint:
            row=board_snapshot(self,cell)
            if self._alert_ota_endpoint.get(cell.key)!=endpoint:row['conditions']['OTA']=None
            if display_payload is not None:
                row['conditions']['DISPLAY']=(display_payload['errorCode'] or 'ERROR') if display_payload['state']=='ERROR' else ''
            self.rack_alerts.observe(endpoint,row,source)

    def _render_alert_status(self):
        store=self.rack_alerts
        if store.unread>self._alert_last_unread and self.alert_sound.get():self.root.bell()
        self._alert_last_unread=store.unread
        self.alert_label.set(store.summary(self._alert_endpoint())+(' | '+store.failure if store.failure else ''))
        self.alert_status_widget.configure(foreground='#b91c1c' if store.unread or store.failure else '#475569')
        if self._alert_window is not None:self._alert_window.refresh()

    def open_alert_history(self):
        self.rack_alerts.flush()
        if self._alert_window is None:self._alert_window=AlertWindow(self)
        self._alert_window.win.lift();self._render_alert_status()

    def open_rack_map(self):
        self.open_rack_dashboard();self._rack_dashboard.open_map()

    def open_rack_dashboard(self):
        if self._rack_dashboard is None:
            self._rack_dashboard = RackDashboard(self)
        self._rack_dashboard.win.lift()
        self._rack_dashboard.refresh(rack_snapshot(self))

    def _refresh(self, force=False):
        now = time.monotonic()
        if not force and not self._dirty and now - self._last_refresh < 0.1:
            return
        self._dirty = False
        self._last_refresh = now
        allcells = list(self.engine.cells.values())
        online = sum(c.online is True for c in allcells) if self.connected else 0
        errors = sum(c.online is True and c.observed_display and c.observed_display['state'] == 'ERROR' or False for c in allcells) if self.connected else 0
        unknown = sum(not self.connected or c.online is None for c in allcells)
        self.counter.set(f'등록 {len(allcells)} · ONLINE {online} · UNKNOWN {unknown} · ERROR {errors} · RX {self.rx_count} · TX {self.tx_count}')
        from rack_layout import board_group
        hidden=getattr(self,'_hidden_groups',set())
        if self.connected:
            hidden.difference_update(board_group(c) for c in allcells if c.online is True and board_group(c) not in self._pinned_hidden_groups)
        groups = ['전체'] + [g for g in discover_groups(allcells, self.group_filter.get()) if g not in hidden]
        if groups != self._seen_groups:
            self._seen_groups = groups
            self.group_box.configure(values=groups)
        if self.group_filter.get() not in groups:
            self.group_filter.set('전체')
            self.page = 0
        self._last_group_filter = self.group_filter.get()
        if force or now - self._rack_summary_at >= 0.5:
            data = rack_snapshot(self)
            self.rack_summary.set(filter_summary(self, data))
            endpoint=self._alert_endpoint()
            if endpoint:
                for rack in data.values():
                    for row in rack['cells']:
                        if self._alert_ota_endpoint.get(row['key'])!=endpoint:
                            row={**row,'conditions':{**row['conditions'],'OTA':None}}
                        self.rack_alerts.observe(endpoint,row,'상태 판정')
            self.rack_alerts.flush();self._render_alert_status()
            if self._rack_dashboard is not None:
                self._rack_dashboard.refresh(data)
            self._rack_summary_at = now
        values, self.page, total_pages = paginate(self._display_items(), self.page, self.page_size)
        if self.selected is not None and self.selected not in [cell.key for _,cell in values if cell is not None]:
            self.selected = None  # never control a board hidden by paging/filter changes
        self.page_label.set(f'{self.page+1} / {total_pages} 페이지 · ' +
                            ('선택 랙 12칸 (F3→F1)' if self.rack_view.get() else f'이 페이지 {len(values)}대'))
        self.prev_button.configure(state='normal' if self.page > 0 else 'disabled')
        self.first_button.configure(state='normal' if self.page > 0 else 'disabled')
        self.next_button.configure(state='normal' if self.page+1 < total_pages else 'disabled')
        self.last_button.configure(state='normal' if self.page+1 < total_pages else 'disabled')
        for i, card in enumerate(self.cards):
            frame, head, desc, sensor, online_label = card
            if i >= len(values):
                frame.configure(bg='#f6f7f9', highlightbackground='#eff2f6')
                for label in (head, desc, sensor, online_label):
                    label.configure(text='', bg='#f6f7f9', fg='#f6f7f9')
                continue
            location, cell = values[i]
            if cell is None:
                frame.configure(bg='#d4e0ec',highlightbackground='#94a3b8',highlightthickness=2)
                for label in (head, desc, sensor, online_label):
                    label.configure(bg='#d4e0ec',fg='#334155')
                head.configure(text=location)
                parts = group_parts(self.group_filter.get())
                assigned = self.sim.assignments.get((parts[0],location),'') if parts else ''
                desc.configure(text='미등록 / 빈 셀' + ('\nTEST: '+assigned if assigned and self.sim.mode!='Observe' else ''))
                sensor.configure(text='S1: -- / S2: --')
                online_label.configure(text='MQTT 보드 미감지')
                continue
            bg, rfid = cell.lcd_visual(self.connected, now)
            fg = '#000000' if bg in ('#ffffff','#00ff00','#ffff00') else '#ffffff'
            is_selected = cell.key == self.selected
            frame.configure(bg='#e7ebf2', highlightbackground='#186cda' if is_selected else '#bcc8d2',
                            highlightthickness=3 if is_selected else 2)
            for label in (head, sensor, online_label):
                label.configure(bg='#e7ebf2', fg='#243a54')
            observed = cell.observed_display if self.connected and cell.online is True else None
            state = observed['state'] if observed else ('AWAIT DISPLAY' if self.connected and cell.online is True else 'LCD UNKNOWN')
            head.configure(text=cell.location+' · '+state, wraplength=148)
            desc.configure(bg=bg, fg=fg, text=rfid)
            s = cell.sensor_logic.sensors if self.sim.mode=='Observe' else cell.logic.sensors
            sensor.configure(text=f'S1: {s[1] or "--"}  /  S2: {s[2] or "--"}\n센서 판정: {cell.sensor_state(self.connected)}' + ('\nTEST: '+self.sim.assignments[cell.key] if self.sim.mode!='Observe' and cell.key in self.sim.assignments else ''))
            status = board_link_label(self.connected, cell.online)
            cid = cell.client_id_reported or '미확인'
            online_label.configure(text=f'{cell.erack_id} · {status}' + (' · FW:'+cell.fw_version if cell.fw_version else '') +
                                   f'\nClient ID: {cid}')
        cell = self.engine.cells.get(self.selected)
        if cell is None:
            self.selected_label.set('보드를 클릭해 선택하세요')
            self.assigned_label.set('시험 RFID: --')
            self.sensor_label.set('S1: --   S2: --')
            self.pending_label.set('3초 판정: 대기')
            self.display_label.set('WCS LCD: --')
            self.blink_label.set('Blink: --')
            self.last_message_label.set('')
            self.fw_label.set('FW: --   OTA: --')
            self.client_id_label.set('MQTT Client ID: --')
        else:
            self.selected_label.set(f'{cell.erack_id} / {cell.location}\n'
                                    f'{board_link_label(self.connected, cell.online)}')
            self.assigned_label.set('시험 RFID: Observe에서 사용 안 함' if self.sim_mode.get()=='Observe' else '시험 RFID: '+self.sim.assignments.get(cell.key,'미할당'))
            s = cell.sensor_logic.sensors if self.sim.mode=='Observe' else cell.logic.sensors
            self.sensor_label.set(f'S1: {s[1] or "--"}   S2: {s[2] or "--"}')
            if self.sim.mode=='Observe':
                label = ('센서 판정 (LCD 송신): ' if self.sim.active(cell) else '센서 판정 (송신 OFF): ')+cell.sensor_state(self.connected)
                if cell.key in self.sim.observe_refresh:
                    label += ' / DISPLAY 갱신 대기 (SYNC + 3초)'
                self.pending_label.set(label)
            elif cell.logic.candidate and cell.logic.candidate_since is not None:
                remain = max(0.0, cell.logic.debounce - (time.monotonic() - cell.logic.candidate_since))
                self.pending_label.set(f'3초 판정: {cell.logic.candidate} ({remain:.1f}초 남음)')
            elif cell.key in self.sim.pending:
                self.pending_label.set(f'RFID 읽기 대기: {max(0,self.sim.pending[cell.key][0]-time.monotonic()):.1f}초')
            elif cell.logic.state == 'INBOUNDING' and not self.sim.assignments.get(cell.key):
                self.pending_label.set('RFID 미할당: INBOUNDING 유지')
            else:
                self.pending_label.set('3초 판정: 안정 / 대기')
            observed = cell.observed_display if self.connected and cell.online is True else None
            self.display_label.set(f'WCS DISPLAY 수신 (LCD ACK 아님): {observed["state"]}  RFID: {observed["rfid"] or "-"}' if observed else 'WCS DISPLAY: 미확인 (새 명령 대기)')
            self.blink_label.set('Blink: ' + ('ON' if observed['blink'] else 'OFF') if observed else 'Blink: --')
            self.last_message_label.set(f'Last event: {cell.last_message}  seq={cell.last_seq}')
            self.fw_label.set(f'FW: {cell.fw_version or "unknown"}   OTA: {cell.ota_state or "--"} {cell.ota_version or ""}' + (f'  result={cell.ota_result}' if cell.ota_result else '') + (f'  reason={cell.ota_reason}' if cell.ota_reason else ''))
            self.client_id_label.set(identity_label(cell.erack_id, cell.location,
                                  cell.client_id_reported, cell.client_id_info_retained,
                                  online=self.connected and cell.online is True) + '\nMAC: ' + (cell.board_mac or '미보고') + (' (실시간)' if self.connected and cell.key in self.moves.live and self.moves.macs.get(cell.key)==cell.board_mac and cell.board_mac and cell.key not in self.moves.conflicted else ' (저장/미확인)' if cell.board_mac else '') + '\nWi-Fi IPv4: ' + (cell.wifi_ip or '미보고') + (' (마지막 보고 / 현재 미확인)' if cell.wifi_ip and not (self.connected and cell.online is True and cell.wifi_ip_live and self.moves.macs.get(cell.key)==cell.board_mac and cell.key not in self.moves.conflicted) else ''))

    def export_log(self):
        path = filedialog.asksaveasfilename(defaultextension='.jsonl',
                   filetypes=[('JSON Lines', '*.jsonl'), ('All files', '*.*')])
        if not path:
            return
        try:
            with open(path, 'w', encoding='utf-8') as file:
                for item in self.records:
                    file.write(json.dumps(item, ensure_ascii=False) + '\n')
        except OSError as exc:
            messagebox.showerror('Save log failed', str(exc))

    def close(self):
        sequence=getattr(self,'_rack_blink',None)
        if sequence and sequence.active:
            sequence.stop()
            messagebox.showwarning('종료 확인','랙 순차 BLINK 중지 및 OFF 확인 후 종료하세요.');return
        if (self._swap_preflight or self.moves.active or self.moves.recovery_pending) and not messagebox.askyesno('종료 확인','위치 변경/복구 결과 미확인 상태입니다. 종료 시 자동 재개되지 않습니다. 종료할까요?'):return
        if self._reboot_active() and not messagebox.askyesno('종료 확인','원격 재부팅 결과가 아직 확인되지 않았습니다. 종료할까요?'):return
        if self._ino_building:
            messagebox.showwarning("INO 컴파일", "컴파일 종료 후 프로그램을 닫으세요. OTA는 컴파일 후 별도 승인 필요.");return
        if self._local_ota is not None:
            if not messagebox.askyesno("종료 확인","로컬 OTA 서버가 종료됩니다. 진행 중인 보드가 없는지 확인했습니까?"):return
            self.bulk.stop("Controller 종료");self._stop_local_image()
        current=self._current_control()
        if (self.auto_connect_startup.get() and current and self.connected and self.subscriptions_ready
                and self._active_endpoint and not self._startup_busy() and self.events.empty()
                and (current[3]==ALL_RACKS or current[5]==ALL_RACKS)):
            try:
                if not self.move_journal.unfinished() and connect_endpoint(*self._validate_broker_endpoint())==self._active_endpoint:
                    self._startup_saved_mode={'mode':current[2],'endpoint':list(self._active_endpoint)}
            except (OSError,ValueError):pass
        self._closed = True
        for task in (self._after_process, self._after_tick):
            if task is not None:
                try: self.root.after_cancel(task)
                except tk.TclError: pass
        self._save()
        self.rack_alerts.flush()
        self.disconnect()
        self.root.destroy()


if __name__ == '__main__':
    root = tk.Tk()
    MultiController(root)
    root.mainloop()
