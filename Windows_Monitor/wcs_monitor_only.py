#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""READ-ONLY E-Rack MQTT traffic monitor: never publishes to MQTT.

Input: status/sensor/display/sync; output: GUI and local JSONL event file.
Display packets are observed commands, not a confirmation that the LCD rendered.
"""
import json
import queue
import threading
import uuid
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox

import paho.mqtt.client as mqtt
from layout_utils import (load_grid_size, natural_key, paginate,
                          validate_grid_size, DEFAULT_COLUMNS, DEFAULT_ROWS)
from wcs_monitor_core import PassiveMonitor, TOPICS
from broker_link import BrokerLink, BROKER_KEEPALIVE, board_link_label
from mqtt_log_formatter import format_rx_log_entry
from rack_layout import (PLACEHOLDER_GROUP, rack_group, group_parts, discover_groups, physical_items)

BASE = Path(__file__).resolve().parent
SETTINGS = BASE / 'monitor_settings.json'
STATE_COLORS = {
    'EMPTY': ('#ffffff', '#171717'),
    'DISABLED': ('#000000', '#ffffff'),
    'INBOUNDING': ('#135bd8', '#ffffff'),
    'INBOUND': ('#00bb3f', '#101010'),
    'ERROR': ('#e52c27', '#ffffff'),
    'RESERVED': ('#ffe34d', '#101010'),
    None: ('#e5e7eb', '#111827')
}


def load_settings():
    result = {'broker': '127.0.0.1', 'port': 11883,
              'columns': DEFAULT_COLUMNS, 'rows': DEFAULT_ROWS,
              'rack_view': True, 'rack_number': '1', 'rack': PLACEHOLDER_GROUP}
    try:
        doc = json.loads(SETTINGS.read_text(encoding='utf-8'))
        if isinstance(doc, dict):
            for key in result:
                if key in doc:
                    result[key] = doc[key]
    except (OSError, ValueError):
        pass
    return result


def successful(reason):
    try:
        return int(getattr(reason, 'value', reason)) == 0
    except (ValueError, TypeError):
        return str(reason).lower() in ('success', '0')


class MonitorGUI:
    def __init__(self, root):
        self.root = root
        root.title('E-Rack Windows Monitor v15 | 랙별 위치 + Wi-Fi/ID/Broker OTA 감시 · 수신 전용')
        root.geometry('1380x960')
        root.minsize(850, 640)
        cfg = load_settings()
        self.list_columns,self.list_rows = load_grid_size(cfg)
        self.rack_view = tk.BooleanVar(value=bool(cfg.get('rack_view', True)))
        self.columns,self.rows = (4,3) if self.rack_view.get() else (self.list_columns,self.list_rows)
        self.rack_number = tk.StringVar(value=str(cfg.get('rack_number','1')))
        self.broker = tk.StringVar(value=str(cfg['broker']))
        self.port = tk.StringVar(value=str(cfg['port']))
        self.col_var = tk.StringVar(value=str(self.columns))
        self.row_var = tk.StringVar(value=str(self.rows))
        self.search_var = tk.StringVar(value='')
        self.rack_var = tk.StringVar(value=cfg.get('rack') if group_parts(cfg.get('rack')) else PLACEHOLDER_GROUP)
        self.conn_var = tk.StringVar(value='BROKER: 수동 연결 해제')
        self.broker_link = BrokerLink()
        self.summary_var = tk.StringVar(value='0 boards | 0 online | 0 errors | 0 display')
        self.page_var = tk.StringVar(value='Page 1 / 1')
        self.selected_var = tk.StringVar(value='보드를 선택하세요')
        self.detail_var = tk.StringVar(value='status / sensors / observed display will appear here')
        self.events = queue.Queue()
        self.model = PassiveMonitor()
        self.client = None
        self.connected = False
        self.page = 0
        self.selected = None
        self._closed = False
        self._dirty = True
        self._last_group_values = []
        self._rendered_key = None
        self._card_widgets = []
        self._split_before_expand = None
        self._split_expanded = None
        self._split_initialized = False
        self._build()
        self.root.after(150, self._set_initial_split)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.root.after(60, self._drain)
        self.root.after(250, self._periodic_refresh)

    def _build(self):
        title = ttk.Frame(self.root, padding=(12, 9))
        title.pack(fill='x')
        ttk.Label(title, text='E-Rack MQTT Traffic Monitor', font=('Segoe UI', 15, 'bold')).pack(side='left')
        ttk.Label(title, text='READ ONLY · OFFLINE→BLACK (MONITOR) · MQTT publish=0',
                  foreground='#ad2525').pack(side='right')
        top = ttk.LabelFrame(self.root, text='Broker connection', padding=7)
        top.pack(fill='x', padx=10)
        ttk.Label(top, text='Broker').pack(side='left')
        ttk.Entry(top, width=22, textvariable=self.broker).pack(side='left', padx=4)
        ttk.Label(top, text='Port').pack(side='left')
        ttk.Entry(top, width=7, textvariable=self.port).pack(side='left', padx=4)
        ttk.Button(top, text='CONNECT', command=self.connect).pack(side='left', padx=3)
        ttk.Button(top, text='DISCONNECT', command=self.disconnect).pack(side='left', padx=3)
        ttk.Label(top, textvariable=self.conn_var).pack(side='left', padx=9)
        bar = ttk.Frame(self.root, padding=(10, 7))
        bar.pack(fill='x')
        ttk.Checkbutton(bar, text='실제 랙 3층×4열',variable=self.rack_view,
                        command=self.switch_view).pack(side='left',padx=(0,8))
        ttk.Label(bar, text='목록 열').pack(side='left')
        self.col_spin=tk.Spinbox(bar, from_=1, to=10, width=3, textvariable=self.col_var)
        self.col_spin.pack(side='left', padx=3)
        ttk.Label(bar, text='행').pack(side='left')
        self.row_spin=tk.Spinbox(bar, from_=1, to=10, width=3, textvariable=self.row_var)
        self.row_spin.pack(side='left', padx=3)
        self.grid_apply_btn = ttk.Button(bar, text='APPLY GRID',command=self.apply_grid)
        self.grid_apply_btn.pack(side='left',padx=4)
        self.grid_reset_btn = ttk.Button(bar,text='RESET 4×5',command=self.reset_grid)
        self.grid_reset_btn.pack(side='left',padx=3)
        ttk.Separator(bar, orient='vertical').pack(side='left', fill='y', padx=8)
        ttk.Label(bar, text='Rack').pack(side='left')
        self.rack_filter = ttk.Combobox(bar, state='readonly', width=24,
                                         textvariable=self.rack_var, values=['전체',PLACEHOLDER_GROUP])
        self.rack_filter.pack(side='left', padx=5)
        self.rack_filter.bind('<<ComboboxSelected>>', self._filter_changed)
        ttk.Label(bar, text='랙 번호').pack(side='left',padx=(7,0))
        ttk.Spinbox(bar, from_=1,to=999,width=5,textvariable=self.rack_number).pack(side='left',padx=3)
        ttk.Button(bar,text='선택 랙 표시',command=self.choose_rack_number).pack(side='left',padx=3)
        self._set_grid_controls()
        ttk.Label(bar, text='Search').pack(side='left')
        search = ttk.Entry(bar, textvariable=self.search_var, width=22)
        search.pack(side='left', padx=4)
        search.bind('<KeyRelease>', self._filter_changed)
        ttk.Label(self.root, textvariable=self.summary_var, padding=(12, 0)).pack(fill='x')

        # Height-adjustable upper preview / lower MQTT log. The splitter is
        # explicitly movable by the operator; no broker publishing is involved.
        self.main_split = ttk.PanedWindow(self.root, orient='vertical')
        self.main_split.pack(fill='both', expand=True, padx=10, pady=(4, 8))
        preview = ttk.Frame(self.main_split)
        self.main_split.add(preview, weight=5)
        logs_pane = ttk.Frame(self.main_split)
        self.main_split.add(logs_pane, weight=3)

        mid = ttk.PanedWindow(preview, orient='horizontal')
        mid.pack(expand=True, fill='both', pady=(0, 3))
        left = ttk.LabelFrame(mid, text='실제 랙 배치 · F3 위 / F2 중간 / F1 아래 · 4열', padding=6)
        mid.add(left, weight=5)
        right = ttk.LabelFrame(mid, text='Selected board (observation only)', padding=10)
        mid.add(right, weight=2)
        self.preview_split = mid

        self.canvas = tk.Canvas(left, highlightthickness=0, bg='#f8fafc')
        self.scroll_y = ttk.Scrollbar(left, orient='vertical', command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scroll_y.set)
        self.scroll_y.pack(side='right', fill='y')
        self.canvas.pack(side='left', expand=True, fill='both')
        self.cards_frame = ttk.Frame(self.canvas)
        # The canvas owns width AND height. Disable geometry propagation so
        # grid row weights can stretch every board card to the preview area.
        self.cards_frame.grid_propagate(False)
        self.canvas_window = self.canvas.create_window((0, 0), window=self.cards_frame, anchor='nw')
        self.canvas.bind('<Configure>', self._on_canvas_resize)
        self._create_cards()
        ttk.Label(right, textvariable=self.selected_var, font=('Segoe UI', 11, 'bold'), wraplength=300).pack(anchor='w', pady=4)
        ttk.Separator(right).pack(fill='x', pady=6)
        ttk.Label(right, textvariable=self.detail_var, justify='left', wraplength=310).pack(fill='x')
        ttk.Separator(right).pack(fill='x', pady=8)
        ttk.Label(right, text='OFFLINE 카드=검정(DISABLED 모양만). DISPLAY 수신 기록은 실제 LCD 적용 ACK가 아닙니다.',
                  foreground='#9e3d0a', wraplength=300).pack(anchor='w')
        ttk.Label(right, text='이 프로그램은 MQTT 메시지를 발행하지 않으며, 센서 상태로 업무 판단도 하지 않습니다.',
                  wraplength=300).pack(anchor='w', pady=8)

        nav = ttk.Frame(preview, padding=(4, 3))
        nav.pack(fill='x')
        self.prev_btn = ttk.Button(nav, text='◀ 이전', command=self.previous)
        self.prev_btn.pack(side='left')
        ttk.Label(nav, textvariable=self.page_var).pack(side='left', padx=12)
        self.next_btn = ttk.Button(nav, text='다음 ▶', command=self.next)
        self.next_btn.pack(side='left')
        ttk.Label(nav, text='연한 회청색 = 미등록 슬롯  |  흰색 = WCS EMPTY',
                  foreground='#475569').pack(side='right')

        log_header = ttk.Frame(logs_pane, padding=(3, 3))
        log_header.pack(fill='x')
        ttk.Label(log_header, text='MQTT RX 상세 로그 · 원본 JSON + 수신시각 (수신 전용)',
                  font=('Segoe UI', 10, 'bold')).pack(side='left')
        ttk.Button(log_header, text='LOG 확대 / 복원',
                   command=self.toggle_log_expand).pack(side='right', padx=3)
        ttk.Button(log_header, text='미리보기 확대 / 복원',
                   command=self.toggle_preview_expand).pack(side='right', padx=3)
        ttk.Button(log_header, text='로그 화면 지우기',
                   command=self.clear_log_view).pack(side='right', padx=3)
        ttk.Label(log_header, text='경계선을 끌어 높이 조절 가능',
                  foreground='#64748b').pack(side='right', padx=10)
        logframe = ttk.Frame(logs_pane)
        logframe.pack(fill='both', expand=True)
        self.log_widget = tk.Text(logframe, font=('Consolas', 9), wrap='none',
                                  bg='#f8fafc', fg='#1f2937', height=16)
        log_y = ttk.Scrollbar(logframe, orient='vertical', command=self.log_widget.yview)
        log_x = ttk.Scrollbar(logframe, orient='horizontal', command=self.log_widget.xview)
        self.log_widget.configure(yscrollcommand=log_y.set, xscrollcommand=log_x.set)
        logframe.columnconfigure(0, weight=1)
        logframe.rowconfigure(0, weight=1)
        self.log_widget.grid(row=0, column=0, sticky='nsew')
        log_y.grid(row=0, column=1, sticky='ns')
        log_x.grid(row=1, column=0, sticky='ew')
        self.log_widget.configure(state='disabled')

    def _set_initial_split(self):
        if self._closed or self._split_initialized:
            return
        height = self.main_split.winfo_height()
        if height < 200:
            self.root.after(100, self._set_initial_split)
            return
        try:
            self.main_split.sashpos(0, int(height * 0.63))
            self._split_initialized = True
        except tk.TclError:
            pass

    def _toggle_split(self, which):
        total = self.main_split.winfo_height()
        if total < 150:
            return
        if self._split_expanded == which and self._split_before_expand is not None:
            target = self._split_before_expand
            self._split_before_expand = None
            self._split_expanded = None
        else:
            if self._split_expanded is None:
                self._split_before_expand = self.main_split.sashpos(0)
            current = self.main_split.sashpos(0)
            target = (max(145, int(total * 0.17)) if which == 'log'
                      else max(145, int(total * 0.83)))
            # Some Tcl/window managers report oversized requested pane height
            # before the first window-resize pass. Expansion must still move
            # the sash in the intended direction.
            if which == 'log' and target >= current:
                target = max(100, current - max(30, int(current * .30)))
            if which == 'preview' and target <= current:
                target = min(total - 100, current + max(30, int(total * .15)))
            self._split_expanded = which
        self._split_initialized = True  # user action overrides delayed layout init
        self.main_split.sashpos(0, target)

    def toggle_log_expand(self):
        self._toggle_split('log')

    def toggle_preview_expand(self):
        self._toggle_split('preview')

    def clear_log_view(self):
        # Clear only the screen. Previously received events remain in JSONL.
        self.log_widget.configure(state='normal')
        self.log_widget.delete('1.0', 'end')
        self.log_widget.configure(state='disabled')

    def _on_canvas_resize(self, event):
        self._fit_cards(event.width, event.height)

    def _fit_cards(self, viewport_width=None, viewport_height=None):
        if not hasattr(self, 'canvas_window'):
            return
        width = max(1, viewport_width or self.canvas.winfo_width())
        view_height = max(1, viewport_height or self.canvas.winfo_height())
        # The grid fills the pane, with a minimum row height. If the operator
        # picks 10 rows inside a small pane, vertical scrolling remains possible.
        content_height = max(view_height, self.rows * 82 + (33 if self.rack_view.get() else 8))
        self.canvas.itemconfigure(self.canvas_window, width=width, height=content_height)
        self.canvas.configure(scrollregion=(0, 0, width, content_height))
        cell_width = (width - (58 if self.rack_view.get() else 0)) / max(1, self.columns)
        cell_height = (content_height - (32 if self.rack_view.get() else 0)) / max(1, self.rows)
        self._card_cell_width = cell_width
        self._card_cell_height = cell_height
        title_size = 9 if cell_width >= 120 else 8 if cell_width >= 90 else 7
        other_size = 9 if cell_width >= 140 else 8 if cell_width >= 100 else 7
        meta_size = 8 if cell_width >= 130 else 7
        for panel, title, state, meta in self._card_widgets:
            title.configure(font=('Segoe UI', title_size, 'bold'),
                            wraplength=max(35, int(cell_width - 24)))
            state.configure(font=('Segoe UI', other_size),
                            wraplength=max(35, int(cell_width - 24)))
            meta.configure(font=('Segoe UI', meta_size),
                           wraplength=max(35, int(cell_width - 24)))
        # When rows are dense, cards show compact labels; full details remain
        # accessible by selecting a card on the right.
        self._dirty = True

    def _create_cards(self):
        for w in self.cards_frame.winfo_children():
            w.destroy()
        self._card_widgets.clear()
        # Reset old weights after e.g. 10×10 -> 4×5; otherwise invisible
        # former columns/rows continue to consume the preview pane.
        for axis in range(10):
            self.cards_frame.columnconfigure(axis, weight=0, uniform='')
            self.cards_frame.rowconfigure(axis, weight=0, uniform='')
        shift = 1 if self.rack_view.get() else 0
        if self.rack_view.get():
            self.cards_frame.columnconfigure(0, weight=0, minsize=55)
            self.cards_frame.rowconfigure(0, weight=0, minsize=28)
            for c in range(4):
                ttk.Label(self.cards_frame, text=f'C{c+1}열', anchor='center',
                          font=('Segoe UI', 10, 'bold')).grid(row=0,column=c+1,sticky='ew')
            for r, f in enumerate((3,2,1)):
                ttk.Label(self.cards_frame, text=f'F{f}\n{f}층', anchor='center',
                          font=('Segoe UI', 10, 'bold')).grid(row=r+1,column=0,sticky='nsew')
        for c in range(self.columns):
            self.cards_frame.columnconfigure(c+shift, weight=1, uniform='boardcolumn')
        for r in range(self.rows):
            self.cards_frame.rowconfigure(r+shift, weight=1, uniform='boardrow')
        for i in range(self.columns * self.rows):
            row, col = divmod(i, self.columns)
            panel = tk.Frame(self.cards_frame, bg='#d4e0ec', bd=2,
                             highlightthickness=1, highlightbackground='#94a3b8', relief='solid')
            panel.grid(row=row+shift, column=col+shift, sticky='nsew', padx=4, pady=4)
            title = tk.Label(panel, text='＋ 빈 슬롯', font=('Segoe UI', 9, 'bold'),
                             bg='#d4e0ec', fg='#334155')
            title.pack(fill='x', pady=(6, 1))
            state = tk.Label(panel, text='NO BOARD', font=('Segoe UI', 9),
                             bg='#d4e0ec', fg='#475569')
            state.pack(fill='x')
            meta = tk.Label(panel, text='미등록', font=('Segoe UI', 8),
                            bg='#d4e0ec', fg='#475569', justify='center')
            meta.pack(fill='x', pady=(1, 4))
            self._card_widgets.append((panel, title, state, meta))
            for w in (panel, title, state, meta):
                w.bind('<Button-1>', lambda _evt, slot=i: self.choose_slot(slot))
        self.canvas.yview_moveto(0)
        self._fit_cards()
        self._dirty = True

    def _settings_save(self):
        try:
            SETTINGS.write_text(json.dumps({'broker': self.broker.get().strip(),
                                            'port': int(self.port.get()),
                                            'columns': self.list_columns, 'rows': self.list_rows,
                                            'rack_view': self.rack_view.get(), 'rack_number': self.rack_number.get(),
                                            'rack': self.rack_var.get()},
                                           ensure_ascii=False, indent=2), encoding='utf-8')
        except (ValueError, OSError) as exc:
            self._log('LOCAL', '-', f'Settings write failed: {exc}')

    def _set_grid_controls(self):
        state = 'disabled' if self.rack_view.get() else 'normal'
        for widget in (self.col_spin,self.row_spin,self.grid_apply_btn,self.grid_reset_btn):
            widget.configure(state=state)

    def choose_rack_number(self):
        try: group = rack_group(self.rack_number.get())
        except ValueError as exc:
            messagebox.showwarning('랙 번호',str(exc))
            return
        self.rack_var.set(group)
        self.page=0
        if not self.rack_view.get():
            self.rack_view.set(True)
            self.switch_view()
        self._dirty=True
        self.refresh()
        self._settings_save()

    def switch_view(self):
        if self.rack_view.get():
            self.list_columns,self.list_rows=self.columns,self.rows
            self.columns,self.rows=4,3
        else:
            self.columns,self.rows=self.list_columns,self.list_rows
        self.page=0
        self.selected=None
        self._set_grid_controls()
        self._create_cards()
        self._settings_save()
        self._dirty=True
        self.refresh()

    def _display_items(self):
        if self.rack_view.get():
            return physical_items(self.rack_var.get(),self.model.boards,
                                  default=PLACEHOLDER_GROUP)
        return [(b.location,b) for b in self._visible_boards()]

    def apply_grid(self):
        if self.rack_view.get(): return
        try:
            columns, rows = validate_grid_size(self.col_var.get(), self.row_var.get())
        except ValueError as exc:
            messagebox.showerror('Invalid grid', str(exc))
            return
        if (columns, rows) != (self.columns, self.rows):
            self.columns, self.rows = columns, rows
            self.list_columns,self.list_rows=columns,rows
            self.page = 0
            self._create_cards()
        self._settings_save()
        self._dirty = True
        self.refresh()

    def reset_grid(self):
        self.col_var.set(str(DEFAULT_COLUMNS))
        self.row_var.set(str(DEFAULT_ROWS))
        self.apply_grid()

    def _filter_changed(self, *_):
        self.page = 0
        self._dirty = True
        self.refresh()

    def _visible_boards(self):
        term = self.search_var.get().strip().casefold()
        rack = self.rack_var.get()
        boards = list(self.model.boards.values())
        if rack != '전체':
            boards = [b for b in boards if '/'.join(b.group) == rack]
        if term:
            boards = [b for b in boards if term in (b.erack_id + ' ' + b.location + ' ' +
                                                      str(b.state or '') + ' ' + b.monitor_label).casefold()]
        return sorted(boards, key=lambda b: natural_key(b.erack_id + '/' + b.location))

    def choose_slot(self, slot):
        page, _, _ = paginate(self._display_items(), self.page, self.columns * self.rows)
        if slot < len(page) and page[slot][1] is not None:
            self.selected = page[slot][1].key
            self._dirty = True
            self.refresh()

    def previous(self):
        self.page = max(0, self.page-1)
        self._dirty = True
        self.refresh()

    def next(self):
        _, index, total = paginate(self._display_items(), self.page, self.columns * self.rows)
        self.page = min(total-1, index+1)
        self._dirty = True
        self.refresh()

    def refresh(self):
        if not self._dirty:
            return
        self._dirty = False
        boards = list(self.model.boards.values())
        n_online = sum(self.connected and b.online is True for b in boards)
        n_error = sum(b.monitor_state == 'ERROR' for b in boards)
        n_offline = sum(self.connected and b.online is False for b in boards)
        n_unknown = len(boards) - n_online - n_offline
        self.summary_var.set(f'등록 {len(boards)} · ONLINE {n_online} · OFFLINE {n_offline} · UNKNOWN {n_unknown} · 현재 ERROR {n_error} · '
                             f'DISPLAY 수신 {self.model.display_events} · BLINK ON {self.model.blink_on_events} · '
                             f'BLINK OFF {self.model.blink_off_events}')
        groups = ['전체'] + discover_groups(boards, self.rack_var.get())
        if groups != self._last_group_values:
            self.rack_filter.configure(values=groups)
            self._last_group_values = groups
            if self.rack_var.get() not in groups:
                self.rack_var.set(PLACEHOLDER_GROUP)
        visible, self.page, total = paginate(self._display_items(), self.page, self.columns * self.rows)
        self.page_var.set(f'{self.page+1} / {total} 페이지 · ' +
                          ('실제 랙: 위 F3 → 중간 F2 → 아래 F1 (12칸)' if self.rack_view.get() else
                           f'{self.columns}×{self.rows} ({self.columns*self.rows}/page)'))
        self.prev_btn.state(['disabled'] if self.page == 0 else ['!disabled'])
        self.next_btn.state(['disabled'] if self.page >= total-1 else ['!disabled'])
        for i, (panel, title, state, meta) in enumerate(self._card_widgets):
            if i >= len(visible):
                # Deliberately conspicuous placeholders: 12 devices in a 4×5
                # grid show 8 clearly visible UNASSIGNED slots, not whitespace.
                for w in (panel, title, state, meta):
                    w.configure(bg='#d4e0ec')
                title.configure(text='＋ 빈 슬롯', fg='#334155')
                state.configure(text='NO BOARD', fg='#475569')
                meta.configure(text=f'미등록 · #{self.page*self.columns*self.rows+i+1:03d}',
                               fg='#475569')
                panel.configure(relief='solid', bd=2, highlightbackground='#64748b')
                continue
            location,b = visible[i]
            if b is None:
                for w in (panel,title,state,meta): w.configure(bg='#d4e0ec')
                title.configure(text=location,fg='#334155')
                state.configure(text='미등록 / 빈 셀',fg='#475569')
                meta.configure(text='MQTT 보드 미감지',fg='#475569')
                panel.configure(relief='solid', bd=2, highlightbackground='#64748b')
                continue
            color, fg = STATE_COLORS.get(b.monitor_state, ('#dbe1ec', '#111827'))
            isselected = b.key == self.selected
            for w in (panel, title, state, meta):
                w.configure(bg=color)
            for w in (title, state, meta):
                w.configure(fg=fg)
            panel.configure(relief='solid' if isselected else 'ridge', bd=3 if isselected else 1,
                            highlightbackground='#2563eb' if isselected else '#94a3b8')
            title.configure(text=b.location)
            compact = self.canvas.winfo_width() / max(1, self.columns) < 128
            state_text = (('OFFLINE' if b.online is False else 'WAIT DISPLAY'
                           if b.online is True and not b.display_observed_this_session else
                           b.monitor_state or 'UNKNOWN') if compact else b.monitor_label)
            state.configure(text=state_text if self.connected else "BROKER UNKNOWN")
            online_text = board_link_label(self.connected, b.online)
            s1 = b.sensors[1] or '-'
            s2 = b.sensors[2] or '-'
            tight = getattr(self, '_card_cell_height', 80) < 94
            meta.configure(text=(f'{online_text} · S1:{s1} S2:{s2}' if tight and not compact else
                                 f'S1:{s1} S2:{s2}' if compact else
                                 f'{online_text} · S1:{s1} S2:{s2}\nFW:{b.fw_version or "?"} · {b.erack_id}'))
        if self.selected in self.model.boards:
            b = self.model.boards[self.selected]
            self.selected_var.set(f'{b.erack_id} / {b.location}')
            self.detail_var.set(
                '연결 표시: ' + board_link_label(self.connected, b.online) +
                (' (retained)' if b.online_retained else '') + '\n'
                f'모니터 화면: {b.monitor_label}\n'
                '※ OFFLINE 검정은 모니터 표시이며 ESP32 명령이 아님\n'
                f'S1: {b.sensors[1] or "-"}  S2: {b.sensors[2] or "-"}\n'
                f'최종 관측 DISPLAY (이력): {b.state or "-"}\n'
                f'BLINK: {"ON" if b.blink else "OFF" if b.blink is not None else "-"}\n'
                f'RFID: {b.rfid or "-"}\n'
                f'ERROR CODE: {b.error_code or "-"}\n'
                f'refSeq: {b.ref_seq if b.ref_seq is not None else "-"}\n'
                f'최종 SENSOR seq: {b.last_sensor_seq if b.last_sensor_seq is not None else "-"}\n'
                f'현재 펌웨어 fwVersion: {b.fw_version or "미상"}\n'
                f'OTA 요청 버전: {b.ota_version or "-"}\n'
                f'OTA 진행 상태: {b.ota_state or "-"}\n'
                f'OTA 버전 확인: {b.ota_result or "-"}\n'
                f'OTA 실패 사유: {b.ota_reason or "-"}\n'
                f'OTA 진행 로그 시각: {b.ota_updated_at or b.ota_requested_at or "-"}\n'
                f'최종 DISPLAY 명령 시각: {b.last_display_at or "-"}\n'
                f'최종 이벤트: {b.last_event or "-"}\n'
                f'최종 수신 시각: {b.last_seen or "-"}\n'
                f'현재 세션에 DISPLAY 관측: {"YES" if b.display_observed_this_session else "NO"}'
            )
        else:
            self.selected_var.set('보드를 선택하세요')
            self.detail_var.set('ESP32 상태·센서·display·blink·sync·fwVersion·OTA 수신 기록을 표시합니다.')

    def _log(self, kind, topic, detail, raw=None, *, received_at=None, qos=None, retained=None):
        # MQTT receipt timestamp is captured in _on_message, not when the UI
        # eventually processes the queue. A payload field named "ts" is never
        # fabricated: it is included only if the publisher actually sent it.
        timestamp = received_at or datetime.now().astimezone().isoformat(timespec='milliseconds')
        if topic.endswith('/ota') and raw and 'wifiPassword' in raw:
            try:
                packet=json.loads(raw)
                if isinstance(packet,dict):
                    packet['wifiPassword']='[REDACTED]'
                    raw=json.dumps(packet,ensure_ascii=False,separators=(',',':'))
            except (ValueError,TypeError):
                import re
                raw=re.sub(r'("wifiPassword"\s*:\s*")(?:\\.|[^"\\])*"',r'\1[REDACTED]"',raw)
        if kind.startswith('RX'):
            line = format_rx_log_entry(kind, topic, detail, raw,
                                       received_at=timestamp, qos=qos, retained=retained)
        else:
            line = f'[{timestamp}] {kind:<12} {topic} {detail}\n'
        self.log_widget.configure(state='normal')
        self.log_widget.insert('end', line[:65536])
        count = int(self.log_widget.index('end-1c').split('.')[0])
        if count > 12000:
            self.log_widget.delete('1.0', '2500.0')
        self.log_widget.see('end')
        self.log_widget.configure(state='disabled')
        try:
            directory = BASE / 'logs'
            directory.mkdir(exist_ok=True)
            with (directory / ('monitor_' + timestamp[:10] + '.jsonl')).open('a', encoding='utf-8') as file:
                file.write(json.dumps({'ts': timestamp, 'receivedAt': timestamp,
                                       'direction':'RX' if kind.startswith('RX') else 'LOCAL',
                                       'event': kind, 'topic':topic, 'detail':detail,
                                       'qos': qos, 'retain': retained, 'payload':raw},
                                      ensure_ascii=False) + '\n')
        except OSError:
            pass

    def connect(self):
        if self.client is not None:
            self.disconnect()
        host = self.broker.get().strip()
        try:
            port = int(self.port.get().strip())
            if not host or not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror('Connection error', 'Broker 호스트와 1~65535 포트를 입력해 주세요.')
            return
        self._settings_save()
        try:
            client_id = 'erack-monitor-' + uuid.uuid4().hex[:12]
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                     client_id=client_id, protocol=mqtt.MQTTv311)
            except (AttributeError, TypeError):
                client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311)
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_connect_fail = self._on_connect_fail
            client.on_message = self._on_message
            client.reconnect_delay_set(min_delay=1, max_delay=5)
            self.client = client
            self.broker_link.transition('CONNECTING')
            self.conn_var.set('BROKER CONNECTING ...')
            self._log('LOCAL', '-', f'Connect to {host}:{port}; receive-only')
            client.connect_async(host, port, keepalive=BROKER_KEEPALIVE)
            client.loop_start()
        except Exception as exc:
            self.broker_link.transition('LOST')
            self.conn_var.set(f'BROKER LOST: {exc}')
            self._log('ERROR', '-', str(exc))

    def _on_connect(self, client, userdata, flags, reason, properties=None):
        ok = successful(reason)
        if ok:
            try:
                rc, mid = client.subscribe(list(TOPICS))
                self.events.put(('subscribed', client, rc, mid))
            except Exception as exc:
                self.events.put(('error', client, f'subscribe failed: {exc}'))
        self.events.put(('connection', client, ok, str(reason)))

    def _on_connect_fail(self, client, userdata):
        self.events.put(('connection', client, False, 'TCP connection failed'))

    def _on_disconnect(self, *args):
        client = args[0] if args else None
        reason = args[3] if len(args) >= 4 else args[2] if len(args) >= 3 else 'unknown'
        self.events.put(('connection', client, False, str(reason)))

    def _on_message(self, client, userdata, msg):
        received_at = datetime.now().astimezone().isoformat(timespec='milliseconds')
        self.events.put(('packet', client, msg.topic, bytes(msg.payload),
                         msg.qos, msg.retain, received_at))

    def disconnect(self):
        old = self.client
        self.client = None
        self.connected = False
        if old is not None:
            try:
                old.disconnect()
                old.loop_stop()
            except Exception:
                pass
        self.model.disconnected()
        self.broker_link.transition('MANUAL')
        self.conn_var.set('BROKER: 수동 연결 해제')
        self._dirty = True

    def _drain(self):
        if self._closed:
            return
        try:
            for _ in range(250):
                try:
                    item = self.events.get_nowait()
                except queue.Empty:
                    break
                kind, client = item[0:2]
                if client is not self.client:
                    continue
                if kind == 'connection':
                    _, _, ok, reason = item
                    self.connected = ok
                    changed, previous = self.broker_link.transition('ONLINE' if ok else 'LOST')
                    self.conn_var.set('BROKER ONLINE · read-only' if ok else f'BROKER LOST · 보드 상태 확인 불가 · {reason}')
                    if changed:
                        event = ('BROKER RECOVERED' if previous == 'LOST' else 'BROKER ONLINE') if ok else 'BROKER LOST'
                        self._log(event, '-', f'{reason} (local link event; not board status)')
                    self.model.disconnected()
                    self._dirty = True
                elif kind == 'subscribed':
                    if item[2] == mqtt.MQTT_ERR_SUCCESS:
                        self._log('LOCAL', '-', 'Subscribed: status / sensor / display / sync / ota / ota-state (QoS 1)')
                    else:
                        self._log('ERROR', '-', f'Subscribe rc={item[2]}')
                elif kind == 'error':
                    self._log('ERROR', '-', item[2])
                elif kind == 'packet':
                    _, _, topic, raw, qos, retained, received_at = item
                    event, board, detail = self.model.receive(topic, raw, qos, retained, at=received_at)
                    try:
                        payload = raw.decode('utf-8')  # exact received UTF-8 text, no transformations
                    except UnicodeDecodeError:
                        payload = repr(raw)  # invalid UTF-8 diagnostic only
                    self._log('RX ' + event, topic, detail, payload,
                              received_at=received_at, qos=qos, retained=retained)
                    self._dirty = True
        finally:
            self.root.after(60, self._drain)

    def _periodic_refresh(self):
        if self._closed:
            return
        self.refresh()
        self.root.after(250, self._periodic_refresh)

    def close(self):
        self._closed = True
        self.disconnect()
        self._settings_save()
        self.root.destroy()


def main():
    root = tk.Tk()
    MonitorGUI(root)
    root.mainloop()


if __name__ == '__main__':
    main()
