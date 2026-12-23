"""E-Rack 200-target PC/WCS OTA manager with immutable BIN version catalog.

GUI-thread dispatch only, MQTT callbacks go via Queue.  Successful delivery to
broker / REBOOTING is NOT equivalent to an installed, running new firmware.
"""
from __future__ import annotations
from datetime import datetime
import json
import os
from collections import deque
from pathlib import Path
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from board_ip_tools import bind_ping, IPHistory
from firmware_catalog import load_catalog, match_catalog_bin, validate_version
from resizable_logs import FloatingLog, append_log_line, create_scrollable_log, position_initial_log_sash
from scrollable_page import ScrollablePage
from ota_batch import OTABatch
from board_checklist import click_selection, checked_in_display_order, MAX_OTA_TARGETS
from pc_ota_server import FirmwareServer, suggest_pc_ip, verify_app_bin
from ota_url import validate_url_request, legacy_wcs_request
from broker_change import broker_change_request
from wifi_change import wifi_change_request, validate_wifi_settings, redact_sensitive
from ota_inventory_prefs import OTAInventoryPrefs
from mac_sync import MacProbe, hint_directory, read_hints
from ota_board_table import filter_sort_records, SORTABLE_COLUMNS
from ota_board_discovery import (
    parse_board_status, parse_board_info, verified_mac,
    merge_board_inventory, inventory_row, ip_label, location_conflicts,
    board_visibility_diagnostics,
)

_TOPIC=re.compile(r'^erack/board/([^/]+)/([^/]+)/(status|ota-state|info)$')


def validate_wcs_request(version: str, url: str) -> dict:
    """WCS OTA command: absolute HTTPS (self-signed) or PC HTTP URL."""
    return validate_url_request(version,url)


class OTAWindow(tk.Toplevel):
    def __init__(self,app):
        super().__init__(app)
        self.app=app
        self.title('E-Rack OTA v27 · MQTT 전체 검색 / 숨김 진단 / MAC 단일 보드')
        self.geometry('1260x900')
        self.minsize(760,500)
        self.events=queue.Queue()
        self.client=None
        self.mqtt_ready=False
        self.connecting=False
        self.discovered_boards={}  # MQTT status topic identities, separate from USB registry
        self.discovered_info={}  # retained /info: actual factory eFuse MAC, not guessed
        self.status_history={}    # actual non-retained transitions, per MQTT identity
        self.identity_conflicts={}  # one MQTT topic announced by different factory MACs
        self._last_collision_notices=set()
        self._mac_probe=None
        self._live_macs={}
        self._live_mac_times={}
        self._verified_network={}
        self._hint_seen=set()
        self._hint_next=0
        self._monitor_endpoint=None
        from erack_batch_uploader import OUT
        self.inventory_prefs=app.inventory_prefs if hasattr(app,'inventory_prefs') else OTAInventoryPrefs(OUT/'ota_inventory_visibility.json')
        self.pc_server=None
        self.pc_image=tk.StringVar(value='')
        self.pc_ip=tk.StringVar(value=suggest_pc_ip(app.broker_ip.get()))
        self.pc_port=tk.StringVar(value='20102')
        self.version=tk.StringVar(value=app.firmware_version.get())
        self.wcs_url=tk.StringVar(value='')
        self.new_erack=tk.StringVar(value='')
        self.new_location=tk.StringVar(value='')
        self.new_broker=tk.StringVar(value='')
        self.new_broker_port=tk.StringVar(value='11883')
        self.new_wifi_ssid=tk.StringVar(value='')
        self.new_wifi_password=tk.StringVar(value='')
        self.target_client=None
        self.target_token=None
        self.target_ready=False
        self.target_online=set()
        self.target_preexisting=set()
        self.target_sent=set()
        self.target_early_status={}
        self.broker_transfer_active=False
        self.legacy_protocol=tk.BooleanVar(value=False)
        self.ignore_old_mac=tk.BooleanVar(value=False)
        self.retry_failed=tk.BooleanVar(value=True)
        self._retry_counts={}
        self._post_ota_info={}
        self.broker=tk.StringVar(value=app.broker_ip.get())
        self.broker_port=tk.StringVar(value=app.broker_port.get())
        self.max_parallel=tk.StringVar(value='20')
        self.response_limit=tk.StringVar(value='90')
        self.connection=tk.StringVar(value='MQTT 미연결')
        self.http_connection=tk.StringVar(value='HTTP 파일 서버 미실행')
        self.batch_progress=tk.StringVar(value='대상 없음 · 연결 후 OTA 시작')
        self.catalog_choice=tk.StringVar(value='')
        self.checked_keys=set()
        self.selection_anchor=None
        self.selection_status=tk.StringVar(value='선택 0대')
        self.board_query=tk.StringVar(value='')
        self.board_rack_filter=tk.StringVar(value='전체')
        self.board_state_filter=tk.StringVar(value='전체')
        self.board_version_filter=tk.StringVar(value='전체')
        self.board_stats=tk.StringVar(value='전체 0대 · 표시 0대')
        self.board_visible_rows=tk.IntVar(value=12)
        self.sort_column='rack'
        self.sort_reverse=False
        self._all_board_keys=set()
        self._inventory_rows={}
        self._inventory_records=[]
        self.large_board_window=None
        self.large_board_table=None
        self.catalog_entries={}
        self.selected_manifest=None
        self.batch=None
        self.batch_payload=''
        self.batch_metadata={}
        self.batch_csv=None
        self._last_export=0.0
        self._last_export_count=-1
        self._batch_finished_log=False
        self.log_popup = None
        self.build()
        self.refresh()
        self.refresh_catalog(auto_select=True)
        if getattr(self,'_post_sync_deadline',0) and time.monotonic()>=self._post_sync_deadline:
            self._post_sync_deadline=0
            OTAWindow._sync_success_registry(self)
            if self.batch.broker_transfer and self.batch.success_count()==len(self.batch.jobs) and self.target_ready:
                endpoint=json.loads(self.batch_payload)
                self._stop_target_broker()
                self.disconnect()
                self.broker.set(endpoint['brokerHost']);self.broker_port.set(str(endpoint['brokerPort']))
                self.connect_monitor()
                self.log('새 Broker 자동 재검색 시작')
        self.after(150,self.pump)
        self.protocol('WM_DELETE_WINDOW',self.close)

    def build(self):
        self.full_page = ScrollablePage(self, padding=9)
        self.full_page.pack(fill='both', expand=True)
        main = self.full_page.page
        ttk.Label(main,text='E-Rack OTA 일괄 배포 · 최대 200개 보드',font=self.app.title_font).pack(anchor='w')
        ttk.Label(main,text='MQTT QoS1 명령 + 보드별 ota-state/status 및 재접속 버전 검증. 기본 20대 동시 진행, 1~200대 조정 가능.',foreground='#555').pack(anchor='w',pady=(1,4))
        r=ttk.Frame(main);r.pack(fill='x',pady=2)
        for lbl,var,w in [('Broker',self.broker,19),('MQTT Port',self.broker_port,7),('대상 FW 버전',self.version,16),('동시 OTA 수 (1~200)',self.max_parallel,7)]:
            ttk.Label(r,text=lbl).pack(side='left',padx=(6,2))
            ttk.Entry(r,textvariable=var,width=w).pack(side='left',padx=(0,5))
        ttk.Label(r,text='보드 응답 제한(초)').pack(side='left',padx=(8,2))
        ttk.Entry(r,textvariable=self.response_limit,width=6).pack(side='left',padx=(0,5))
        ttk.Label(r,textvariable=self.connection,foreground='#156047').pack(side='right',padx=5)
        w=ttk.Frame(main);w.pack(fill='x',pady=2)
        ttk.Label(w,text='WCS OTA 전체 URL (HTTPS 지원)').pack(side='left',padx=3)
        ttk.Entry(w,textvariable=self.wcs_url).pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(w,text='선택 보드 URL OTA 시작',command=self.send_test).pack(side='left',padx=4)
        ttk.Button(w,text='JSON 미리보기',command=self.preview_wcs_json).pack(side='left',padx=3)
        identity_row=ttk.LabelFrame(main,text='eRackId 일괄 변경 / Location Code 개별 변경 (버전 숫자 제한 없음)',padding=5)
        identity_row.pack(fill='x',pady=(4,2))
        ttk.Label(identity_row,text='새 eRackId').pack(side='left',padx=3)
        ttk.Entry(identity_row,textvariable=self.new_erack,width=13).pack(side='left',padx=3)
        ttk.Label(identity_row,text='새 Location Code (선택)').pack(side='left',padx=3)
        ttk.Entry(identity_row,textvariable=self.new_location,width=22).pack(side='left',padx=3)
        ttk.Button(identity_row,text='현재 ID 가져오기',command=self.fill_selected_identity).pack(side='left',padx=4)
        ttk.Button(identity_row,text='ID만 변경 (FW 다운로드 없음)',command=self.send_identity_only).pack(side='left',padx=4)
        ttk.Label(main,text='eRackId만 입력하면 체크한 보드 전체의 eRackId를 변경합니다(각 Location Code 유지). Location Code 입력 시 1대만 허용합니다.',foreground='#995c00').pack(anchor='w')
        broker_row=ttk.LabelFrame(main,text='Broker 원격 변경 · 체크박스 다중 선택 (버전 숫자 제한 없음)',padding=5)
        broker_row.pack(fill='x',pady=(4,2))
        ttk.Label(broker_row,text='새 Broker IPv4').pack(side='left',padx=3)
        ttk.Entry(broker_row,textvariable=self.new_broker,width=20).pack(side='left',padx=3)
        ttk.Label(broker_row,text='새 포트').pack(side='left',padx=3)
        ttk.Entry(broker_row,textvariable=self.new_broker_port,width=9).pack(side='left',padx=3)
        ttk.Button(broker_row,text='☑ 선택 보드 일괄 Broker 변경 (Broker만)',command=self.send_broker_bulk).pack(side='left',padx=5)
        ttk.Label(main,text='선택한 보드마다 독립적으로 MQTT 명령 발행 → REBOOTING 수신 → 새 Broker online 확인. 실패 시 보드가 기존 Broker로 복귀합니다. '
                  '새 Broker에 PC에서 접속할 수 있어야 완료 판정이 가능합니다.',foreground='#995c00',wraplength=1160).pack(anchor='w')
        wifi_row=ttk.LabelFrame(main,text='Wi-Fi SSID / 비밀번호 원격 변경 · 여러 보드 체크 가능',padding=5)
        wifi_row.pack(fill='x',pady=(4,2))
        ttk.Label(wifi_row,text='새 SSID').pack(side='left',padx=3)
        ttk.Entry(wifi_row,textvariable=self.new_wifi_ssid,width=25).pack(side='left',padx=3)
        ttk.Label(wifi_row,text='새 비밀번호').pack(side='left',padx=3)
        ttk.Entry(wifi_row,textvariable=self.new_wifi_password,width=28,show='*').pack(side='left',padx=3)
        ttk.Button(wifi_row,text='☑ Wi-Fi만 변경',command=self.send_wifi_bulk).pack(side='left',padx=5)
        ttk.Button(wifi_row,text='☑ Wi-Fi + Broker 함께 변경',command=self.send_wifi_broker_bulk).pack(side='left',padx=5)
        ttk.Label(main,text='Wi-Fi만 변경 버튼은 Broker 입력란을 무시하고, Broker만 변경 버튼은 Wi-Fi 입력란을 무시합니다.\n'
                  '양쪽을 함께 바꾸려면 Wi-Fi + Broker 함께 변경을 사용하세요.\n'
                  '연결 실패 시 약 75초 후 이전 Wi-Fi/Broker/ID로 복구합니다. 비밀번호는 로그/CSV에 저장하지 않습니다.\n'
                  '일반 MQTT 11883은 암호화되지 않으므로 신뢰할 수 있는 격리 네트워크에서만 이 기능을 사용하세요.',
                  foreground='#995c00',wraplength=1150).pack(anchor='w')
        ttk.Checkbutton(main,text='과거 MAC 불일치 경고 생략 (실시간 중복 차단 유지)',variable=self.ignore_old_mac).pack(anchor='w',padx=4)
        ttk.Checkbutton(main,text='펌웨어 OTA 명시적 실패 자동 재시도 (최대 1회)',variable=self.retry_failed).pack(anchor='w',padx=4)
        ttk.Checkbutton(main,text='최초 전환용: 구형 펌웨어(v1.9.8 이하)에 path/port 형식으로 전송 (URL과 Broker IP 동일한 경우)',variable=self.legacy_protocol).pack(anchor='w',padx=4,pady=(1,3))

        pane=ttk.LabelFrame(main,text='버전별 OTA BIN 보관함 · 파일명에 FW 버전 + SHA 해시 포함',padding=7)
        pane.pack(fill='x',pady=5)
        row=ttk.Frame(pane);row.pack(fill='x')
        ttk.Label(row,text='저장된 버전').pack(side='left')
        self.catalog_combo=ttk.Combobox(row,textvariable=self.catalog_choice,state='readonly',width=78)
        self.catalog_combo.pack(side='left',fill='x',expand=True,padx=5)
        self.catalog_combo.bind('<<ComboboxSelected>>',self.select_catalog_bin)
        ttk.Button(row,text='목록 새로고침',command=self.refresh_catalog).pack(side='left',padx=3)
        ttk.Button(row,text='현재 컴파일 BIN 저장/선택',command=self.use_compiled_bin).pack(side='left',padx=3)
        ttk.Button(row,text='다른 BIN 선택',command=self.browse_app).pack(side='left',padx=3)
        ttk.Button(row,text='앱 BIN 경로 복사',command=self.copy_bin).pack(side='left',padx=3)
        row=ttk.Frame(pane);row.pack(fill='x',pady=(4,0))
        ttk.Label(row,text='배포할 앱 BIN').pack(side='left',padx=3)
        ttk.Entry(row,textvariable=self.pc_image).pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(row,text='파일 폴더 열기',command=self.open_bin_folder).pack(side='left')
        row=ttk.Frame(pane);row.pack(fill='x',pady=(5,0))
        ttk.Label(row,text='PC LAN IPv4').pack(side='left',padx=2)
        ttk.Entry(row,textvariable=self.pc_ip,width=18).pack(side='left',padx=3)
        ttk.Label(row,text='HTTP Port').pack(side='left',padx=3)
        ttk.Entry(row,textvariable=self.pc_port,width=8).pack(side='left',padx=3)
        ttk.Button(row,text='PC HTTP 서버 시작',command=self.start_server).pack(side='left',padx=5)
        ttk.Button(row,text='서버 중지',command=self.stop_server).pack(side='left')
        ttk.Button(row,text='선택 보드에 PC 직접 OTA 시작',command=self.send_direct).pack(side='left',padx=10)
        auto_row=ttk.Frame(pane);auto_row.pack(fill='x',pady=(7,1))
        ttk.Button(auto_row,text='① BIN → HTTP 파일 서버 자동 시작 + URL 생성',command=self.auto_prepare_url).pack(side='left',padx=(3,7))
        ttk.Button(auto_row,text='② 선택 보드 URL 자동 OTA 시작',command=self.send_auto_url).pack(side='left',padx=3)
        ttk.Button(auto_row,text='생성 URL 복사',command=self.copy_local_url).pack(side='left',padx=6)
        ttk.Label(auto_row,textvariable=self.http_connection,foreground='#156047').pack(side='left',padx=7)
        ttk.Label(pane,text='PC 자체 HTTP 검사 → URL 자동 입력 → MQTT {version,url} 전송. WCS 자체서명 HTTPS URL도 위 입력란에서 그대로 사용 가능. 최초 구형 보드는 호환 옵션 사용.',foreground='#995c00',wraplength=1150).pack(anchor='w',pady=(4,0))

        r=ttk.Frame(main);r.pack(fill='x',pady=(5,2))
        ttk.Button(r,text='MQTT 보드 검색 / 새로고침',command=self.refresh_from_mqtt).pack(side='left',padx=3)
        ttk.Button(r,text='발견 상태 진단 · ERX000 확인',command=self.open_board_diagnostics).pack(side='left',padx=3)
        ttk.Button(r,text='전체 선택 (최대 200대)',command=self.select_all).pack(side='left',padx=3)
        ttk.Button(r,text='전체 선택 해제',command=self.clear_selection).pack(side='left',padx=3)
        ttk.Label(r,textvariable=self.selection_status,foreground='#13589b').pack(side='left',padx=(9,0))
        ttk.Button(r,text='상태 MQTT 구독',command=self.connect_monitor).pack(side='left',padx=10)
        ttk.Button(r,text='FW 실제 적용 검증',command=self.show_installation_verification).pack(side='left',padx=3)
        ttk.Button(r,text='결과 CSV 열기',command=self.open_result).pack(side='left',padx=3)
        sync_row=ttk.Frame(main);sync_row.pack(fill='x',pady=2)
        ttk.Button(sync_row,text='MAC / 위치 실시간 동기화',command=self.sync_mac_locations).pack(side='left',padx=3)
        ttk.Label(sync_row,text='위치 교환 후 등록 정보 검증 · 네트워크 일괄 변경 전 자동 확인').pack(side='left',padx=6)
        ttk.Button(r,text='모니터 종료',command=self.disconnect).pack(side='right',padx=3)
        rm=ttk.Frame(main);rm.pack(fill='x',pady=(1,3))
        ttk.Button(rm,text='☑ 선택 보드 목록 제거',command=self.remove_selected_boards).pack(side='left',padx=3)
        ttk.Button(rm,text='제거한 보드 복원',command=self.restore_removed_boards).pack(side='left',padx=3)
        ttk.Label(rm,text='목록 제거는 PC 등록/표시 정보에만 적용합니다. ESP32 설정·MQTT 연결에는 영향 없음.',
                  foreground='#995c00').pack(side='left',padx=9)
        control=ttk.Frame(main);control.pack(fill='x',pady=(2,3))
        ttk.Label(control,text='OTA 배포 제어:').pack(side='left',padx=(3,8))
        self.pause_button=ttk.Button(control,text='일시정지 (새 요청 보류)',command=self.pause_dispatch)
        self.pause_button.pack(side='left',padx=3)
        self.resume_button=ttk.Button(control,text='계속 진행',command=self.resume_dispatch)
        self.resume_button.pack(side='left',padx=3)
        self.cancel_button=ttk.Button(control,text='일괄 OTA 중단 (미전송 취소)',command=self.stop_pending)
        self.cancel_button.pack(side='left',padx=9)
        ttk.Label(control,text='※ 이미 시작한 보드는 안전을 위해 완료까지 추적',foreground='#995c00').pack(side='left',padx=5)
        ttk.Label(main,textvariable=self.batch_progress).pack(anchor='w')
        self._update_dispatch_buttons()
        self.progress=ttk.Progressbar(main,maximum=1,mode='determinate')
        self.progress.pack(fill='x',pady=(3,5))
        # Filters operate on real, MAC-de-duplicated records, not USB history.
        filters=ttk.LabelFrame(main,text='OTA 보드 목록 검색 · 필터 · 정렬',padding=(7,5))
        filters.pack(fill='x',pady=(3,4))
        top=ttk.Frame(filters);top.pack(fill='x')
        ttk.Label(top,text='검색 (MAC / ID / 위치 / IP / 버전 / 상태)').pack(side='left',padx=(1,4))
        ttk.Entry(top,textvariable=self.board_query,width=27).pack(side='left',padx=(0,7))
        ttk.Button(top,text='검색 초기화',command=self.reset_board_filters).pack(side='left',padx=(0,10))
        ttk.Label(top,text='E-Rack ID (단일 랙)').pack(side='left',padx=(0,3))
        self.board_rack_combo=ttk.Combobox(top,textvariable=self.board_rack_filter,
                                          values=['전체'],state='readonly',width=11)
        self.board_rack_combo.pack(side='left',padx=(0,10))
        ttk.Label(top,text='접속 상태').pack(side='left',padx=(0,3))
        self.board_state_combo=ttk.Combobox(top,textvariable=self.board_state_filter,
            values=['전체','ONLINE','OFFLINE','미확인','연결 불안정'],state='readonly',width=13)
        self.board_state_combo.pack(side='left',padx=(0,10))
        ttk.Label(top,text='FW 버전').pack(side='left',padx=(0,3))
        self.board_version_combo=ttk.Combobox(top,textvariable=self.board_version_filter,
                                             values=['전체'],state='readonly',width=13)
        self.board_version_combo.pack(side='left')
        bottom=ttk.Frame(filters);bottom.pack(fill='x',pady=(5,0))
        ttk.Label(bottom,textvariable=self.board_stats,foreground='#13589b').pack(side='left',padx=(2,12))
        ttk.Label(bottom,text='보드 목록 높이').pack(side='left',padx=(5,2))
        ttk.Button(bottom,text='−',width=3,command=lambda:self.change_board_height(-4)).pack(side='left',padx=2)
        self.board_height_label=ttk.Label(bottom,text='12행',width=5,anchor='center')
        self.board_height_label.pack(side='left')
        ttk.Button(bottom,text='+',width=3,command=lambda:self.change_board_height(4)).pack(side='left',padx=2)
        ttk.Button(bottom,text='목록 확대 창',command=self.open_large_board_list).pack(side='left',padx=(16,5))
        ttk.Label(bottom,text='열 제목 클릭: 오름차순/내림차순 · 목록/로그 사이 경계선 드래그',
                  foreground='#555').pack(side='left',padx=5)
        for var in (self.board_query,self.board_rack_filter,self.board_state_filter,self.board_version_filter):
            var.trace_add('write',lambda *_:self._on_filter_change())
        self.ota_log_split = ttk.Panedwindow(main, orient='vertical')
        self.ota_log_split.pack(fill='both', expand=True, pady=(0,2))
        board_region = ttk.Frame(self.ota_log_split)
        self.ota_log_split.add(board_region, weight=3)
        area = ttk.Frame(board_region)
        area.pack(fill='both',expand=True)
        # Native ttk.Treeview has no child Checkbutton widgets. Render an explicit
        # checkbox cell and keep its state synchronized with Treeview highlighting.
        self.table=ttk.Treeview(area,columns=('check','mac','rack','loc','version','ip','state'),show='headings',selectmode='none',height=12)
        for col,label,width in [('check','선택',60),('mac','MAC',180),('rack','E-Rack ID',110),('loc','LocationCode',180),('version','현재 fwVersion',145),('ip','보드 Wi-Fi IP',180),('state','OTA 상태 / 원인',460)]:
            if col=='check':
                self.table.heading(col,text=label)
            else:
                self.table.heading(col,text=label,command=lambda c=col:self.toggle_board_sort(c))
            self.table.column(col,width=width,anchor=('center' if col=='check' else 'w'),stretch=(col=='state'))
        self.table.bind('<Button-1>',self.on_board_click)
        bind_ping(self.table)
        self.table.bind('<space>',self.on_board_key)
        self.table.bind('<Return>',self.on_board_key)
        self.table.bind('<Control-a>',self.on_select_all_key)
        self.table.bind('<Control-A>',self.on_select_all_key)
        scroll=ttk.Scrollbar(area,orient='vertical',command=self.table.yview)
        xscroll=ttk.Scrollbar(area,orient='horizontal',command=self.table.xview)
        self.table.configure(yscrollcommand=scroll.set,xscrollcommand=xscroll.set)
        area.columnconfigure(0,weight=1)
        area.rowconfigure(0,weight=1)
        self.table.grid(row=0,column=0,sticky='nsew')
        scroll.grid(row=0,column=1,sticky='ns')
        xscroll.grid(row=1,column=0,sticky='ew')
        ttk.Label(board_region,text='☐/☑ 클릭: 개별 선택 · Shift + 보드 클릭: 두 보드 사이 연속 선택 · Space: 포커스 행 토글',foreground='#13589b').pack(anchor='w',pady=(4,0))
        ttk.Label(board_region,text='펌웨어 OTA 성공 = REBOOTING 후 재접속 및 fwVersion 확인. 설정 변경 성공 = live online 재접속 확인.',foreground='#555').pack(anchor='w',pady=(5,0))
        logs = ttk.LabelFrame(self.ota_log_split, text='OTA 실행 로그', padding=5)
        self.ota_log_split.add(logs, weight=2)
        logbar=ttk.Frame(logs)
        logbar.pack(fill='x',pady=(0,3))
        ttk.Label(logbar,text='↕ 위쪽 경계선 드래그로 크기 조절 · 휠/세로·가로 스크롤').pack(side='left')
        ttk.Button(logbar,text='로그 별도 창',command=self.open_log_popup).pack(side='right')
        self.log_view=create_scrollable_log(logs,font=('Consolas',9) if sys.platform=='win32' else ('TkFixedFont',9))
        self.after(120, lambda: position_initial_log_sash(self.ota_log_split, 0.53))

    def log(self,line):
        if not self.winfo_exists():return
        msg = datetime.now().strftime('%H:%M:%S ') + line
        append_log_line(self.log_view, msg)
        if self.log_popup is not None and self.log_popup.winfo_exists():
            self.log_popup.append(msg)

    def open_log_popup(self):
        if self.log_popup is not None and self.log_popup.winfo_exists():
            self.log_popup.lift()
            self.log_popup.focus_set()
            return
        self.log_popup = FloatingLog(self, self.log_view, title='E-Rack OTA 실시간 로그 · v15')

    def refresh_from_mqtt(self):
        """Refresh known devices and subscribe to actual MQTT status topics.

        A USB-programmed registry is not sufficient after remote ID changes.
        Retained status messages arrive asynchronously after subscription.
        """
        if self.batch and not self.batch.all_done():
            messagebox.showwarning('OTA 진행 중','배포 진행 중에는 보드 목록을 새로고침할 수 없습니다.',parent=self)
            return
        self.refresh()
        # USB can have been written to a different broker than this monitor.
        # Warn without changing the operator's selected broker or board settings.
        host=self.broker.get().strip()
        port=self.broker_port.get().strip()
        mismatches=[f"{r.get('erack','')}/{r.get('location','')} ({r.get('broker')}:{r.get('broker_port')})"
                    for r in getattr(getattr(getattr(self,'app',None),'device_registry',None),'all_active',lambda:[])()
                    if r.get('broker') and r.get('broker_port') and
                    (str(r['broker']).strip(),str(r['broker_port'])) != (host,port)]
        if mismatches:
            self.log('현재 MQTT Broker와 USB 등록 Broker가 다른 보드: '+', '.join(mismatches[:8]))
        if not self.client and not self.connecting:
            self.log('MQTT 보드 검색: Broker 연결 후 전체 erack/board/+/+/status 구독')
            self.connect_monitor()
        elif self.mqtt_ready and self.client:
            # MQTT 3.1.1 SUBSCRIBE refreshes retained messages for the full
            # wildcard; just re-rendering cached USB/MQTT rows is insufficient.
            for suffix in ('status','info','ota-state'):
                topic='erack/board/+/+/'+suffix
                try:
                    rc, _mid=self.client.subscribe(topic,qos=1)
                    if rc != 0:self.log(f'MQTT {suffix} 재구독 실패: rc={rc}')
                except Exception as exc:
                    self.log(f'MQTT {suffix} 재구독 오류: {exc}')
            self.log(f'MQTT 전체 재구독 요청 · status {len(self.discovered_boards)}개 · '
                     f'info {len(self.discovered_info)}개 · 현재 Broker {self.broker.get()}:{self.broker_port.get()}')
        else:
            self.log('MQTT 연결 중/재연결 대기 · 연결되면 status/info를 다시 구독합니다.')
        prefs=self.inventory_prefs
        suppressed=prefs.suppressed()
        known=set(self.discovered_boards).union(self.discovered_info)
        ignored=known.intersection(suppressed)
        if ignored:
            self.log('주의: MQTT에선 발견됐지만 이전 ID 보류/수동 숨김으로 제외된 보드 '
                     +', '.join(sorted(ignored)[:10])+' · [발견 상태 진단]에서 확인 가능')
        if hasattr(self,'board_stats'):
            self.log('OTA 목록 표시: '+self.board_stats.get()+' · 필터 랙 '+self.board_rack_filter.get()
                     +' · 검색 '+(self.board_query.get() or '(없음)'))

    def _diagnostic_rows(self):
        registry=self.app.device_registry.all_active()
        return board_visibility_diagnostics(registry,self.discovered_boards,self.discovered_info,
            self.inventory_prefs, getattr(self,'_inventory_records',[]),self.table.get_children())

    def open_board_diagnostics(self):
        """Show why a topic is absent from the current OTA table."""
        diag=tk.Toplevel(self)
        diag.title('OTA MQTT 발견 상태 진단 · 보드 숨김/필터/이전 ID 확인')
        diag.geometry('1110x610');diag.minsize(760,360)
        diag.transient(self)
        shell=ttk.Frame(diag,padding=10);shell.pack(fill='both',expand=True)
        ttk.Label(shell,text=('여기에 나타나는 것은 수신된 MQTT status/info와 PC의 USB 등록 이력입니다. '
             'ONLINE(retained)은 지금 연결돼 있다는 증거가 아니며, Broker가 다르면 이 화면에 도착하지 않습니다.'),
             wraplength=1000).pack(anchor='w',pady=(0,7))
        status=tk.StringVar(value='')
        ttk.Label(shell,textvariable=status,foreground='#13589b').pack(anchor='w',pady=(0,6))
        frame=ttk.Frame(shell);frame.pack(fill='both',expand=True)
        columns=('key','mac','connection','reason')
        tree=ttk.Treeview(frame,columns=columns,show='headings',selectmode='extended')
        for col,label,width in [('key','MQTT ID / E-Rack',210),('mac','MAC',160),
                                ('connection','MQTT 수신 상태',215),('reason','목록에 표시되지 않는 이유',520)]:
            tree.heading(col,text=label);tree.column(col,width=width,stretch=(col=='reason'))
        tree.pack(side='left',fill='both',expand=True)
        ybar=ttk.Scrollbar(frame,command=tree.yview)
        tree.configure(yscrollcommand=ybar.set)
        ybar.pack(side='right',fill='y')
        def populate():
            for item in tree.get_children():tree.delete(item)
            rows=OTAWindow._diagnostic_rows(self)
            for i,row in enumerate(rows):
                tree.insert('','end',iid=str(i),values=(row['key'],row['mac'],row['connection'],row['reason']))
            suppressed=sum('수동 제거됨' in r['reason'] or '이전 ID로 보류' in r['reason'] for r in rows)
            erx000=sum(r['key'].startswith('ERX000/') for r in rows)
            status.set(f'Broker {self.broker.get()}:{self.broker_port.get()} · MQTT 연결 '+
                       ('됨' if self.mqtt_ready else '안됨')+f' · 받은/등록된 ID {len(rows)}개 · 숨김/보류 {suppressed}개 · ERX000 {erx000}개')
        def restore():
            rows=OTAWindow._diagnostic_rows(self)
            selected=[rows[int(i)] for i in tree.selection() if int(i)<len(rows)]
            if not selected:return
            restored=[];failed=[]
            for row in selected:
                key=row['key'];prefs=self.inventory_prefs
                if key in prefs.hidden:
                    prefs.restore([key]);restored.append(key+' (수동 숨김 해제)');continue
                if key not in prefs.moved:
                    failed.append(key+': 숨김 ID가 아님');continue
                move=prefs.moved[key]
                msg=self.discovered_boards.get(key,{})
                info=self.discovered_info.get(key,{})
                mac=verified_mac(info.get('mac') or msg.get('mac'))
                target=self.discovered_boards.get(move['to'],{})
                if not (msg.get('online') is True and not msg.get('retained') and
                        mac and mac == verified_mac(move.get('mac')) and
                        target.get('online') is not True and
                        key not in self.identity_conflicts):
                    failed.append(key+': 현재 LIVE ONLINE·MAC 확인 또는 이전 목적지 상태 확인 필요');continue
                # User explicitly approves a reverse move; NEVER auto-reactivate
                # a retired alias based on retained old-topic online.
                if not messagebox.askyesno('이전 ID 다시 사용 확인',
                    f'보드 {mac}가 {key}에서 LIVE ONLINE으로 관측됐습니다.\n'
                    f'이전 등록 목적지 {move["to"]}를 보류하고 현재 ID를 다시 사용할까요?',parent=diag):
                    continue
                registry=self.app.device_registry
                try:
                    if hasattr(registry,'relocate') and not registry.relocate(
                            mac,move['to'],key,self.broker.get(),int(self.broker_port.get())):
                        failed.append(key+': USB 등록 이력이 예상 ID와 다름');continue
                    prefs.restore([key])
                    prefs.relocate(move['to'],key,mac)
                except (ValueError,OSError) as exc:
                    failed.append(key+': '+str(exc));continue
                restored.append(key+' (이전 ID 복귀)')
            if restored:
                OTAWindow._rebuild_inventory(self)
                self.log('OTA 목록 표시 복원: '+', '.join(restored))
            if failed:messagebox.showwarning('복원 일부 제한','\n'.join(failed),parent=diag)
            populate()
        bar=ttk.Frame(shell);bar.pack(fill='x',pady=(8,0))
        ttk.Button(bar,text='MQTT 전체 재검색',command=lambda:(self.refresh_from_mqtt(),populate())).pack(side='left',padx=3)
        ttk.Button(bar,text='필터 초기화 · 전체 보기',command=lambda:(self.reset_board_filters(),populate())).pack(side='left',padx=3)
        ttk.Button(bar,text='선택 숨김/이전 ID 복원',command=restore).pack(side='left',padx=3)
        ttk.Button(bar,text='화면 갱신',command=populate).pack(side='left',padx=3)
        ttk.Button(bar,text='닫기',command=diag.destroy).pack(side='right',padx=3)
        ttk.Label(shell,text='ERX000 항목이 이 창에도 없다면 현재 연결된 Broker에서 그 ID의 status/info를 수신하지 못한 상태입니다.',
                  foreground='#995c00').pack(anchor='w',pady=(8,0))
        populate()

    def _on_filter_change(self):
        """Filtering limits OTA selection to visible rows to avoid hidden targets."""
        if not hasattr(self,'table'):
            return
        OTAWindow._refresh_board_view(self)

    def reset_board_filters(self):
        self.board_query.set('')
        self.board_rack_filter.set('전체')
        self.board_state_filter.set('전체')
        self.board_version_filter.set('전체')
        OTAWindow._refresh_board_view(self)

    def toggle_board_sort(self,column):
        if column not in SORTABLE_COLUMNS:return
        if getattr(self,'sort_column','rack')==column:
            self.sort_reverse=not getattr(self,'sort_reverse',False)
        else:
            self.sort_column=column
            self.sort_reverse=False
        OTAWindow._refresh_board_view(self)

    def change_board_height(self,delta):
        height=max(6,min(40,int(self.board_visible_rows.get())+delta))
        self.board_visible_rows.set(height)
        self.table.configure(height=height)
        self.board_height_label.configure(text=f'{height}행')
        # The OTA dialog is already resizable and sash-draggable.
        self.update_idletasks()

    def _refresh_board_view(self):
        """Apply filters and stable sort without deleting physical inventory rows.

        Tk detach keeps a row's values for OTA progress, but a detached row is
        not selectable.  A filter hides AND unchecks out-of-view rows, so OTA
        cannot silently target devices a user cannot currently see.
        """
        records=getattr(self,'_inventory_records',[])
        if not records:
            # Incomplete lightweight unit-test window has no filter controls.
            if not hasattr(self,'board_query'):
                return
        labels={key:values[-1] for key,values in getattr(self,'_inventory_rows',{}).items()}
        get=lambda name,default:getattr(self,name,None).get() if hasattr(self,name) else default
        visible=filter_sort_records(records,query=get('board_query',''),
            rack=get('board_rack_filter','전체'),
            connection=get('board_state_filter','전체'),
            version=get('board_version_filter','전체'),
            sort_column=getattr(self,'sort_column','rack'),
            reverse=getattr(self,'sort_reverse',False),labels=labels)
        wanted=[r['key'] for r in visible]
        wanted_set=set(wanted)
        for key in tuple(self.table.get_children()):
            if key not in wanted_set:self.table.detach(key)
        for i,key in enumerate(wanted):
            if self.table.exists(key):self.table.move(key,'',i)
        if hasattr(self,'checked_keys'):
            self.checked_keys.intersection_update(wanted_set)
            if self.selection_anchor not in wanted_set:self.selection_anchor=None
        for col,label in [('check','선택'),('mac','MAC'),('rack','E-Rack ID'),
                          ('loc','LocationCode'),('version','현재 fwVersion'),
                          ('ip','보드 Wi-Fi IP'),('state','OTA 상태 / 원인')]:
            suffix=(' ▼' if getattr(self,'sort_reverse',False) else ' ▲') if col==getattr(self,'sort_column','rack') else ''
            self.table.heading(col,text=label+suffix)
        if hasattr(self,'board_stats'):
            self.board_stats.set(f'전체 {len(records)}대 · 표시 {len(visible)}대 · 숨김 {len(records)-len(visible)}대')
        OTAWindow._render_checked(self)

    def open_large_board_list(self):
        """Independent resizeable board table with shared selection and filters."""
        popup=getattr(self,'large_board_window',None)
        if popup is not None and popup.winfo_exists():
            popup.lift();popup.focus_set();return
        popup=tk.Toplevel(self)
        popup.title('E-Rack OTA 보드 목록 · 확대 창')
        popup.geometry('1160x680')
        popup.minsize(620,320)
        popup.transient(self)
        self.large_board_window=popup
        shell=ttk.Frame(popup,padding=9);shell.pack(fill='both',expand=True)
        bar=ttk.Frame(shell);bar.pack(fill='x',pady=(0,6))
        ttk.Label(bar,text='빠른 검색').pack(side='left',padx=(1,5))
        ttk.Entry(bar,textvariable=self.board_query,width=25).pack(side='left',padx=(0,8))
        ttk.Label(bar,text='E-Rack ID').pack(side='left',padx=(0,3))
        self.large_board_rack_combo=ttk.Combobox(bar,textvariable=self.board_rack_filter,
            values=self.board_rack_combo['values'],state='readonly',width=11)
        self.large_board_rack_combo.pack(side='left',padx=(0,8))
        ttk.Label(bar,text='접속 상태').pack(side='left',padx=(0,3))
        ttk.Combobox(bar,textvariable=self.board_state_filter,
            values=self.board_state_combo['values'],state='readonly',width=12).pack(side='left',padx=(0,8))
        ttk.Label(bar,textvariable=self.board_stats,foreground='#13589b').pack(side='left',padx=8)
        ttk.Button(bar,text='검색 초기화',command=self.reset_board_filters).pack(side='right',padx=4)
        ttk.Button(bar,text='전체 선택',command=self.select_all).pack(side='right',padx=4)
        ttk.Button(bar,text='전체 해제',command=self.clear_selection).pack(side='right',padx=4)
        frame=ttk.Frame(shell);frame.pack(fill='both',expand=True)
        table=ttk.Treeview(frame,columns=self.table['columns'],show='headings',selectmode='none')
        self.large_board_table=table
        bind_ping(table)
        for col in self.table['columns']:
            if col=='check':
                table.heading(col,text=self.table.heading(col,'text'))
            else:
                table.heading(col,text=self.table.heading(col,'text'),
                              command=lambda c=col:self.toggle_board_sort(c))
            table.column(col,width=int(self.table.column(col,'width')),
                         anchor='center' if col=='check' else 'w',stretch=(col=='state'))
        frame.grid_rowconfigure(0,weight=1);frame.grid_columnconfigure(0,weight=1)
        table.grid(row=0,column=0,sticky='nsew')
        ys=ttk.Scrollbar(frame,orient='vertical',command=table.yview)
        xs=ttk.Scrollbar(frame,orient='horizontal',command=table.xview)
        table.configure(yscrollcommand=ys.set,xscrollcommand=xs.set)
        ys.grid(row=0,column=1,sticky='ns');xs.grid(row=1,column=0,sticky='ew')
        table.bind('<Button-1>',self.on_board_click)
        table.bind('<space>',self.on_board_key)
        table.bind('<Return>',self.on_board_key)
        table.bind('<Control-a>',self.on_select_all_key)
        table.bind('<Control-A>',self.on_select_all_key)
        ttk.Label(shell,text='원본 OTA 창과 선택 상태 공유 · 이 확대 창은 마우스로 자유롭게 크기 조절 가능',
                  foreground='#13589b').pack(anchor='w',pady=(6,1))
        def cleanup():
            self.large_board_table=None
            self.large_board_window=None
            self.large_board_rack_combo=None
            popup.destroy()
        popup.protocol('WM_DELETE_WINDOW',cleanup)
        OTAWindow._sync_large_board_list(self)

    def _sync_large_board_list(self):
        table=getattr(self,'large_board_table',None)
        if table is None or not table.winfo_exists():return
        keys=self.table.get_children()
        desired=set(keys)
        for key in tuple(table.get_children()):
            if key not in desired:table.delete(key)
        for i,key in enumerate(keys):
            vals=self.table.item(key,'values')
            if table.exists(key):
                if table.item(key,'values')!=vals:table.item(key,values=vals)
                table.move(key,'',i)
            else:table.insert('','end',iid=key,values=vals)
        for col in self.table['columns']:
            table.heading(col,text=self.table.heading(col,'text'))
        table.selection_set([key for key in keys if key in self.checked_keys])

    def _rebuild_inventory(self):
        """Reconcile USB history, MQTT topics and stable factory MACs.

        Never create two rows for one verified MAC, even if an old retained
        status or old USB record arrives after the new identity.  Preserve
        checked rows and active OTA progress during message callbacks.
        """
        prefs=getattr(self,'inventory_prefs',None)
        saved=self.app.device_registry.all_active()
        if prefs:
            try:
                repaired=prefs.repair_active_assignments(saved)
                if repaired:
                    self.log('현재 등록 ID 보류 해제 (MQTT 상태 별도 확인): '+', '.join(sorted(repaired)))
            except OSError as exc:
                self.log(f'OTA 보류 정보 저장 실패: {exc}')
        suppressed=prefs.suppressed() if prefs else set()
        if prefs:
            # Even if preferences cannot be saved, current IDs remain visible.
            current={f"{r.get('erack','')}/{r.get('location','')}" for r in saved if verified_mac(r.get('mac'))}
            suppressed=(suppressed-current)|set(prefs.hidden)
        previous=set(self.checked_keys)
        records=merge_board_inventory(saved,
                                      self.discovered_boards,self.discovered_info,
                                      ignored_keys=suppressed)
        if getattr(self,'mqtt_ready',False) and hasattr(self,'_monitor_endpoint'):
            if not hasattr(self,'_ip_history'):self._ip_history=IPHistory(self)
            self._ip_history.observe(self._monitor_endpoint,[(x.get('mac'),x['key'],x.get('ip')) for x in records if x.get('ip_live') and x.get('online') is True and not x.get('mac_mismatch') and x['key'] not in getattr(self,'identity_conflicts',{})])
        active_jobs=self.batch.jobs if self.batch else {}
        # An identity that changes state >=4 times/90s is genuinely unstable.
        # Do not hide real OFFLINE LWT events; show the diagnostic alongside it.
        status_history=getattr(self,'status_history',{})
        bad_macs=getattr(self,'identity_conflicts',{})
        now=time.monotonic()
        loc_collisions={}
        for rec in records:
            if rec.get('online') is True:
                loc_collisions.setdefault(rec['location'],[]).append(rec)
        collision_keys=set()
        for loc, group in loc_collisions.items():
            if len(group)>1:
                for record in group:
                    # Multiple visible ONLINE identities sharing a location are suspicious
                    # even on different rack IDs. Legacy firmware uses location alone as Client ID.
                    collision_keys.add(record['key'])
        progress={key:self.table.set(key,'state') for key in getattr(self,'_all_board_keys',set(self.table.get_children()))
                  if key in active_jobs and self.table.exists(key)}
        desired={r['key']:r for r in records}
        for key in getattr(self,'_all_board_keys',set(self.table.get_children())):
            if key not in desired and self.table.exists(key):self.table.delete(key)
        for rec in records:
            key=rec['key']
            vals=list(inventory_row(rec))
            vals.insert(-1,ip_label(rec) if key not in bad_macs else (rec.get('ip','')+' (충돌/미확인)' if rec.get('ip') else '미보고'))
            transitions=[t for t in status_history.get(key,()) if now-t[0]<=90]
            if key in bad_macs:
                if hasattr(self,'_live_macs') and len(self._live_macs.get(key,set()))<2:
                    vals[-1]+=' · 과거 MAC 불일치 (실시간 동기화 필요)'
                else:vals[-1]+=' · MAC 충돌 의심 ('+', '.join(sorted(bad_macs[key]))+')'
            elif rec.get('mac_mismatch'):
                vals[-1]+=' · USB 등록 MAC과 MQTT info 불일치 (확인 필요)'
            elif key in collision_keys:
                vals[-1]+=' · Location Code 중복 ONLINE 경고'
            elif len(transitions)>=4:
                vals[-1]+=f' · 연결 불안정 (90초 내 {len(transitions)}회 전환)'
            if key in active_jobs:
                job=active_jobs[key]
                vals[-1]=job.status + ((' · '+job.reason[:110]) if job.reason and job.status!='성공' else '') + (' · 등록 MAC 불일치 (OTA 결과와 별개)' if rec.get('mac_mismatch') else '')
            if self.table.exists(key):
                self.table.item(key,values=vals)
            else:
                self.table.insert('','end',iid=key,values=vals)
        self._all_board_keys=set(desired)
        self._inventory_records=records
        self._inventory_rows={key:list(self.table.item(key,'values')) for key in desired}
        if hasattr(self,'board_rack_combo'):
            racks=['전체']+sorted({r['erack'] for r in records})
            versions=['전체']+sorted({r.get('version') or '미확인' for r in records})
            self.board_rack_combo['values']=racks
            large_rack=getattr(self,'large_board_rack_combo',None)
            if large_rack is not None and large_rack.winfo_exists():
                large_rack['values']=racks
            self.board_version_combo['values']=versions
            if self.board_rack_filter.get() not in racks:self.board_rack_filter.set('전체')
            if self.board_version_filter.get() not in versions:self.board_version_filter.set('전체')
        valid=set(desired)
        self.checked_keys=previous.intersection(valid)
        if self.selection_anchor not in valid:self.selection_anchor=None
        if hasattr(self,'board_query'):
            OTAWindow._refresh_board_view(self)
        else:self._render_checked()
        found=sum(rec['source'] in ('MQTT status','MQTT info') for rec in records)
        if not (self.batch and not getattr(self.batch,'all_done',lambda:True)()):
            self.batch_progress.set(
                f'현재 목록 {len(records)}대 · MQTT 발견 {found}대 · USB 등록 이력 {len(records)-found}대 · '
                f'수동 숨김 {len(prefs.hidden) if prefs else 0}개 · 이전 ID 보류 {len(prefs.moved) if prefs else 0}개 · '
                f'MAC 중복 자동 병합 · 누락 시 [발견 상태 진단]')
        return records

    def refresh(self):
        if self.batch and not self.batch.all_done():
            messagebox.showwarning('OTA 진행 중','배포 진행 중에는 보드 목록을 새로고침할 수 없습니다.',parent=self)
            return
        return OTAWindow._rebuild_inventory(self)

    def _reconcile_live_inventory(self):
        if not getattr(self,'mqtt_ready',False) or getattr(self,'_mac_probe',None):return
        if self.batch and (not self.batch.all_done() or getattr(self,'_post_sync_deadline',0)):return
        registry=self.app.device_registry
        records=registry.all_active()
        registered={verified_mac(r.get('mac')) for r in records}
        good={}
        for key, info in self.discovered_info.items():
            status=self.discovered_boards.get(key,{})
            mac=verified_mac(info.get('mac'))
            if (mac and mac in registered and not info.get('retained',True)
                and status.get('online') is True and not status.get('retained',True)
                and self._live_macs.get(key,set())=={mac} and key not in self.inventory_prefs.hidden):
                good[key]=mac
        counts={m:list(good.values()).count(m) for m in set(good.values())}
        good={k:m for k,m in good.items() if counts[m]==1}
        if not good:return
        signature=(tuple(sorted(good.items())),tuple(sorted((str(r.get('erack')),str(r.get('location')),str(r.get('mac'))) for r in records)))
        if signature==getattr(self,'_live_reconcile_signature',None):return
        try:
            accepted,rejected=registry.reconcile_verified(good,self.broker.get(),int(self.broker_port.get()))
            for key in accepted:self.identity_conflicts.pop(key,None)
            self.inventory_prefs.repair_active_assignments(registry.all_active())
            self._live_reconcile_signature=signature
            self._rebuild_inventory()
            self.log(f'실시간 MAC 등록 동기화: {len(accepted)}대 확인 / {len(rejected)}대 보류')
        except (OSError,ValueError) as exc:self.log('실시간 등록 동기화 실패: '+str(exc))

    def _auto_reconcile_identity(self, key):
        """Persist a new ID only when its *live* ONLINE and MAC are verified."""
        if hasattr(self,'_live_macs'):return  # batch reconciliation in pump
        if getattr(self,'batch',None) and (not self.batch.all_done() or getattr(self,'_post_sync_deadline',0)):return
        if getattr(self,'_mac_probe',None) or (getattr(self,'_verified_network',{}) and getattr(self,'batch',None) and not self.batch.all_done()):return
        pref=getattr(self,'inventory_prefs',None)
        if pref is None or key in pref.hidden:
            return
        status=self.discovered_boards.get(key, {})
        info=self.discovered_info.get(key, {})
        mac=verified_mac(info.get('mac') or status.get('mac'))
        if not mac or status.get('online') is not True or status.get('retained'):
            return
        if hasattr(self,'_mac_probe') and info.get('retained',True):return
        if key in getattr(self,'identity_conflicts',{}):
            return
        registry=self.app.device_registry
        # A verified local USB assignment can intentionally reuse a former ID.
        # Require a live status and fresh MAC info, and don't trust retained
        # packets alone. Otherwise retain the old anti-oscillation protection.
        if key in pref.moved:
            recovered=pref.recover_registered_live(key,mac,registry.all_active(),status,info,
                                                   getattr(self,'identity_conflicts',{}))
            if recovered:
                self.log(f'USB 등록 ID 자동 복원: {key} · MAC {mac}')
            elif not pref.notice_reused_identity(key,mac):
                return
        candidates=set()
        if hasattr(registry,'find_by_mac'):
            historic=registry.find_by_mac(mac)
            if historic and historic.get('active'):
                old=f"{historic.get('erack', '')}/{historic.get('location', '')}"
                if old!=key:candidates.add(old)
        for old, old_info in self.discovered_info.items():
            if old!=key and verified_mac(old_info.get('mac'))==mac:
                # Retained /info may remain forever on the old MQTT topic.
                candidates.add(old)
        if not candidates:
            return
        rack,loc=key.split('/',1)
        for old in sorted(candidates):
            # Old retained /info may belong to a location already assigned to
            # a different physical board. Never retire that board's current ID.
            owner=registry.find_by_identity(old) if hasattr(registry,'find_by_identity') else None
            if owner and verified_mac(owner.get('mac'))!=mac:
                continue
            if old in pref.moved and pref.moved[old].get('to')==key:
                continue
            if hasattr(registry,'relocate'):
                try:
                    moved=registry.relocate(mac,old,key,self.broker.get(),int(self.broker_port.get()))
                    if moved is False:
                        self.log(f'오래된 MQTT 관측 무시: MAC {mac}, {old} → {key} 갱신 거부')
                        continue
                except (OSError,ValueError) as exc:
                    self.log(f'등록정보 이동 실패 {old} → {key}: {exc}')
                    continue
            pref.relocate(old,key,mac)
            if old in self.checked_keys:
                self.checked_keys.discard(old)
                self.checked_keys.add(key)
            self.log(f'MAC 기준 보드 위치 갱신: {mac} · {old} → {key}')

    def _apply_status_discovery(self, topic, raw, retained=False):
        """Store a broker status observation, then rebuild the de-duplicated UI."""
        rec=parse_board_status(topic,raw,retained)
        if not rec:return None
        key=rec['key']
        probe=getattr(self,'_mac_probe',None)
        if probe:probe['probe'].receive_status(rec)
        is_new=key not in self.discovered_boards
        prior=self.discovered_boards.get(key)
        # A retained status replay after a live event is not a new transition.
        if retained and prior and not prior.get('retained',False):
            return prior
        if not retained and prior and prior.get('online') != rec['online']:
            history=getattr(self,'status_history',None)
            if history is not None:
                points=history.setdefault(key,deque(maxlen=24))
                points.append((time.monotonic(),bool(rec['online'])))
                recent=sum(time.monotonic()-t<=90 for t,_ in points)
                if recent==4:
                    self.log(f'MQTT 연결 불안정 감지: {key} · 최근 90초 상태 변경 4회 · 동일 Location Code/중복 보드 확인')
        self.discovered_boards[key]=rec
        info=self.discovered_info.get(key,{})
        if info.get('mac'):rec['mac']=info['mac']
        OTAWindow._auto_reconcile_identity(self,key)
        OTAWindow._rebuild_inventory(self)
        prefs=getattr(self,'inventory_prefs',None)
        if is_new and (not prefs or key not in prefs.suppressed()) and self.table.exists(key):
            self.log(f'MQTT 보드 발견: {key} · {inventory_row(rec)[-1]}')
        return rec

    def _apply_info_discovery(self, topic, raw, retained=False):
        """Correlate /info MAC with a status topic; remove duplicate old rows."""
        rec=parse_board_info(topic,raw,retained)
        if not rec:return None
        probe=getattr(self,'_mac_probe',None)
        if probe:probe['probe'].receive(topic,raw,retained)
        if not retained and getattr(self,'batch',None) and hasattr(self,'_post_ota_info'):
            key=rec['key']
            j=self.batch.jobs.get(key)
            if j and j.status!='대기' and (j.rebooting or j.status=='성공'):
                self._post_ota_info.setdefault(key,set()).add(rec['mac'])
        if not retained and hasattr(self,'_live_macs'):
            self._live_macs.setdefault(rec['key'],set()).add(rec['mac'])
            self._live_mac_times.setdefault(rec['key'],{})[rec['mac']]=time.time()
        previous=self.discovered_info.get(rec['key'])
        if retained and previous and not previous.get('retained',False):
            return previous
        previous_mac=verified_mac(previous.get('mac','')) if previous else ''
        if previous_mac and previous_mac!=rec['mac']:
            conflicts=getattr(self,'identity_conflicts',None)
            if conflicts is not None:
                conflicts.setdefault(rec['key'],set()).update((previous_mac,rec['mac']))
            self.log(f'경고: MQTT 동일 ID {rec["key"]}에서 서로 다른 MAC 수신: {previous_mac} / {rec["mac"]}; 설정 변경 금지')
        self.discovered_info[rec['key']]=rec
        status=self.discovered_boards.get(rec['key'])
        if status:status['mac']=rec['mac']
        OTAWindow._auto_reconcile_identity(self,rec['key'])
        OTAWindow._rebuild_inventory(self)
        if self.table.exists(rec['key']):
            self.log(f'MQTT factory MAC confirmed: {rec["key"]} = {rec["mac"]}')
        return rec

    def remove_selected_boards(self):
        """Persistently hide chosen topic IDs; never publish a delete command."""
        if self.batch and not self.batch.all_done():
            messagebox.showwarning('OTA 진행 중','OTA 작업이 끝난 후 목록을 정리하세요.',parent=self)
            return
        selected=checked_in_display_order(self.table.get_children(),self.checked_keys)
        if not selected:
            messagebox.showinfo('선택 필요','목록에서 제거할 보드의 체크박스를 선택하세요.',parent=self)
            return
        names='\n'.join(selected[:10])
        if len(selected)>10:names+=f'\n... 외 {len(selected)-10}대'
        if not messagebox.askyesno('OTA 보드 목록 제거',
            f'선택한 {len(selected)}개 보드를 이 PC의 OTA 목록에서 숨길까요?\n\n{names}\n\n'
            '실제 ESP32, MQTT Broker, 펌웨어는 삭제되지 않습니다.\n'
            '다시 검색해도 나타나지 않으며, [제거한 보드 복원]으로 되돌릴 수 있습니다.',parent=self):
            return
        self.inventory_prefs.hide(selected)
        self.checked_keys.difference_update(selected)
        if self.selection_anchor in selected:self.selection_anchor=None
        OTAWindow._rebuild_inventory(self)
        self.log(f'보드 {len(selected)}개 목록에서 숨김 · USB/MQTT 등록 기록과 ESP32는 유지')

    def restore_removed_boards(self):
        """Restore chosen hidden topics without mutating any ESP32 device."""
        hidden=sorted(self.inventory_prefs.hidden)
        if not hidden:
            messagebox.showinfo('제거한 보드','목록에서 수동으로 제거한 보드가 없습니다.',parent=self)
            return
        dialog=tk.Toplevel(self)
        dialog.title('제거한 OTA 보드 복원')
        dialog.geometry('520x370')
        dialog.transient(self)
        ttk.Label(dialog,text='다시 표시할 보드를 선택하세요. (Ctrl/Shift 다중 선택)',padding=8).pack(anchor='w')
        frame=ttk.Frame(dialog,padding=(8,0,8,6));frame.pack(fill='both',expand=True)
        lst=tk.Listbox(frame,selectmode='extended',exportselection=False)
        sb=ttk.Scrollbar(frame,command=lst.yview)
        lst.configure(yscrollcommand=sb.set)
        lst.pack(side='left',fill='both',expand=True)
        sb.pack(side='right',fill='y')
        for key in hidden:lst.insert('end',key)
        def restore(all_items=False):
            keys=hidden if all_items else [hidden[i] for i in lst.curselection()]
            if not keys:return
            self.inventory_prefs.restore(keys)
            OTAWindow._rebuild_inventory(self)
            self.log(f'OTA 목록 숨김 해제 {len(keys)}건')
            dialog.destroy()
        bar=ttk.Frame(dialog,padding=8);bar.pack(fill='x')
        ttk.Button(bar,text='선택 보드 복원',command=restore).pack(side='left',padx=3)
        ttk.Button(bar,text='전체 복원',command=lambda:restore(True)).pack(side='left',padx=3)
        ttk.Button(bar,text='취소',command=dialog.destroy).pack(side='right',padx=3)

    def _render_checked(self):
        """Synchronize visible checkboxes and Treeview row highlight."""
        rows=self.table.get_children()
        self.checked_keys.intersection_update(rows)
        for key in rows:
            desired='☑' if key in self.checked_keys else '☐'
            if self.table.set(key,'check')!=desired:self.table.set(key,'check',desired)
        marked=checked_in_display_order(rows,self.checked_keys)
        self.table.selection_set(marked)
        self.selection_status.set(f'선택 {len(marked)}/{len(rows)}대 · 현재 보이는 보드만 OTA 대상 · Shift+클릭 구간 선택')
        OTAWindow._sync_large_board_list(self)

    def _choose_board(self,key,*,shift=False):
        rows=self.table.get_children()
        try:
            checked,anchor=click_selection(rows,self.checked_keys,self.selection_anchor,key,shift=shift)
        except ValueError as exc:
            messagebox.showwarning('OTA 대상 수 제한',str(exc),parent=self)
            return
        self.checked_keys=checked
        self.selection_anchor=anchor
        self.table.focus(key)
        if getattr(self,'large_board_table',None) is not None and self.large_board_table.exists(key):
            self.large_board_table.focus(key)
        self._render_checked()

    def on_board_click(self,event):
        """Any body cell toggles a board; Shift-click checks the inclusive range."""
        table=getattr(event,'widget',self.table)
        row=table.identify_row(event.y)
        region=table.identify_region(event.x,event.y)
        if table.identify_region(event.x,event.y)=='heading':return None
        if not row or region not in ('cell','tree'):
            return None
        self._choose_board(row,shift=bool(event.state & 0x0001))
        return 'break'  # suppress Tk's default row-selection behavior

    def on_board_key(self,event):
        key=getattr(event,'widget',self.table).focus()
        if key and self.table.exists(key):
            self._choose_board(key,shift=bool(event.state & 0x0001))
        return 'break'

    def on_select_all_key(self,event):
        self.select_all()
        return 'break'

    def select_all(self):
        keys=self.table.get_children()
        if len(keys)>MAX_OTA_TARGETS:
            messagebox.showerror('대상 초과',f'최대 {MAX_OTA_TARGETS}대까지만 한 번에 선택할 수 있습니다.',parent=self);return
        self.checked_keys=set(keys)
        if keys:self.selection_anchor=keys[0]
        self._render_checked()
        self.log(f'전체 보드 체크: {len(keys)}대')

    def clear_selection(self):
        self.checked_keys.clear()
        self.selection_anchor=None
        self._render_checked()
        self.log('전체 보드 선택 해제')

    def refresh_catalog(self,auto_select=False):
        from erack_batch_uploader import OTA_BIN_DIR
        entries=load_catalog(OTA_BIN_DIR)
        self.catalog_entries={}
        labels=[]
        for entry in entries:
            label=f"FW {entry['version']}  | {entry['created_at']} | {entry['sha256'][:12]} | {entry['filename']}"
            self.catalog_entries[label]=entry
            labels.append(label)
        self.catalog_combo['values']=labels
        if labels:
            chosen=labels[0]
            if not auto_select:
                old=self.catalog_choice.get()
                if old in self.catalog_entries:chosen=old
            self.catalog_choice.set(chosen)
            self.select_catalog_bin()
        else:
            self.catalog_choice.set('')
            self.log('저장된 OTA BIN이 없습니다. 먼저 메인 창에서 fwVersion 설정 → 미리 컴파일을 실행하세요.')

    def select_catalog_bin(self,event=None):
        entry=self.catalog_entries.get(self.catalog_choice.get())
        if not entry:return
        # load_catalog validates magic/header + metadata digest each time.
        self.selected_manifest=entry
        self.pc_image.set(entry['path'])
        self.version.set(entry['version'])
        self.log(f"버전별 BIN 선택: FW {entry['version']} / SHA256 {entry['sha256'][:16]} / {entry['path']}")

    def get_compiled_bin(self):
        image=self.app.image
        if not image or not self.app.image_source:
            raise ValueError('먼저 메인 창에서 .ino 미리 컴파일을 실행하세요.')
        from erack_core import sha256_file
        source=Path(self.app.firmware_path.get()).resolve()
        if str(source)!=self.app.image_source[0]:
            raise ValueError('선택된 INO가 마지막 컴파일 소스와 다릅니다.')
        if self.app.enable_ota.get() and self.app.image_source[2]!=self.app.firmware_version.get().strip():
            raise ValueError('컴파일 이후 fwVersion이 변경되었습니다. 다시 컴파일해야 합니다.')
        for path,expected in self.app.image_source[-1]:
            if sha256_file(Path(path))!=expected:
                raise ValueError('원본/헤더가 컴파일 이후 변경되었습니다.')
        for off,path in image.parts:
            if not path.is_file() or (off,str(path.resolve()),sha256_file(path)) not in self.app.image_part_hashes:
                raise ValueError('컴파일 BIN이 변경되었습니다. 다시 컴파일하세요.')
        candidates=[path for off,path in image.parts if off==0x10000 and path.name.endswith('.ino.bin')]
        if len(candidates)!=1:raise ValueError('OTA 앱 .ino.bin을 찾지 못했습니다.')
        return candidates[0]

    def use_compiled_bin(self):
        try:
            source=self.get_compiled_bin()
            verify_app_bin(source)
            from erack_batch_uploader import OTA_BIN_DIR
            from firmware_catalog import archive_image
            entry=archive_image(source,OTA_BIN_DIR,self.app.firmware_version.get().strip(),
                                source=Path(self.app.firmware_path.get()),fqbn=self.app.fqbn.get().strip(),
                                provenance=Path(source).parent/'firmware_provenance.json')
            self.refresh_catalog()
            chosen=next((label for label,e in self.catalog_entries.items() if e['path']==entry['path']),None)
            if chosen:
                self.catalog_choice.set(chosen);self.select_catalog_bin()
            self.log('현재 컴파일 BIN을 버전별 보관함에 저장/선택 완료')
        except Exception as exc:messagebox.showerror('BIN 준비 실패',str(exc),parent=self)

    def browse_app(self):
        path=filedialog.askopenfilename(parent=self,title='OTA 앱 BIN 파일 선택',filetypes=[('ESP32 application binary','*.ino.bin')])
        if not path:return
        try:
            verify_app_bin(Path(path))
            from erack_batch_uploader import OTA_BIN_DIR
            entry=match_catalog_bin(OTA_BIN_DIR,Path(path))
            self.selected_manifest=entry
            self.pc_image.set(str(Path(path).resolve()))
            if entry:self.version.set(entry['version'])
            else:
                self.log('주의: 보관함에 기록되지 않은 외부 BIN입니다. 내부 fwVersion을 검증할 수 없어 일괄 배포를 제한합니다.')
        except Exception as exc:messagebox.showerror('BIN 오류',str(exc),parent=self)

    def copy_bin(self):
        try:
            path=Path(self.pc_image.get().strip()).resolve() if self.pc_image.get().strip() else self.get_compiled_bin()
            verify_app_bin(path)
            self.clipboard_clear();self.clipboard_append(str(path))
            self.log('선택한 앱 BIN 경로 복사: '+str(path))
            messagebox.showinfo('복사 완료',str(path),parent=self)
        except Exception as exc:messagebox.showerror('BIN 경로 복사 실패',str(exc),parent=self)

    def open_bin_folder(self):
        from erack_batch_uploader import OTA_BIN_DIR
        path=Path(self.pc_image.get().strip()).parent if self.pc_image.get().strip() else OTA_BIN_DIR
        path.mkdir(parents=True,exist_ok=True) if path==OTA_BIN_DIR else None
        try:
            if sys.platform=='win32':os.startfile(str(path))
            elif sys.platform=='darwin':__import__('subprocess').Popen(['open',str(path)])
            else:__import__('subprocess').Popen(['xdg-open',str(path)])
        except Exception:self.log('BIN 폴더: '+str(path))

    def _validate_selected_local_bin(self, selected=None):
        """Match selected app BIN's archived FW version to requested version."""
        version=validate_version(self.version.get())
        path,digest,size=verify_app_bin(Path(self.pc_image.get().strip()))
        from erack_batch_uploader import OTA_BIN_DIR
        record=match_catalog_bin(OTA_BIN_DIR,path)
        if record and record['version']!=version:
            raise ValueError(f'선택한 BIN은 FW {record["version"]}인데 대상 FW는 {version}입니다. 저장된 버전에서 다시 선택하세요.')
        if not record and selected is not None:
            if len(selected)>1:
                raise ValueError('2대 이상 URL OTA는 보관함에 버전·SHA가 검증된 BIN만 사용할 수 있습니다.')
            if not messagebox.askyesno('외부 BIN 버전 확인 불가',
                '선택한 BIN이 버전별 보관함에 없습니다. BIN 내부 FW 버전을 확인할 수 없습니다.\n'
                '먼저 보드 1대에서 테스트할까요?',parent=self):
                return None
        return version,path,digest,size

    def _ensure_local_http_server(self, image: Path, digest: str, size: int):
        """Start or reuse the matching local server; never switch an active OTA image."""
        ip=self.pc_ip.get().strip()
        try:port=int(self.pc_port.get().strip())
        except ValueError as exc:raise ValueError('HTTP Port에는 1024~65535의 숫자를 입력하세요.') from exc
        from pc_ota_server import private_ip
        private_ip(ip)
        if not 1024<=port<=65535:
            raise ValueError('HTTP Port에는 1024~65535의 숫자를 입력하세요.')
        old=self.pc_server
        if old and (old.image!=image or old.sha256!=digest or old.size!=size or old.ip!=ip or old.port!=port):
            if self.batch and not self.batch.all_done():
                raise ValueError('OTA 진행 중에는 HTTP 서버의 BIN/IP/포트를 바꿀 수 없습니다. 진행 종료 후 다시 시도하세요.')
            old.stop();self.pc_server=None
            self.log('기존 HTTP 서버 종료 후 새 BIN/IP/포트로 재시작')
        if not self.pc_server:
            try:
                server=FirmwareServer(image,ip,port)
                server.start()
                self.pc_server=server
            except OSError as exc:
                raise ValueError(f'{ip}:{port}에서 HTTP 서버를 열 수 없습니다. 이미 사용 중인 포트일 수 있으니 8080 등 다른 포트를 사용하세요. ({exc})') from exc
            self.log('PC HTTP 서버 자동 시작: '+server.url)
        server=self.pc_server
        try:
            checked=server.probe()
        except Exception as exc:
            # Do not silently proceed with a listener that is unreachable even locally.
            self.http_connection.set('HTTP 로컬 검사 실패')
            raise ValueError(f'PC에서 HTTP URL로 파일을 확인하지 못했습니다: {exc}') from exc
        self.wcs_url.set(server.url)
        self.http_connection.set(f'HTTP 실행 중 · 파일 {checked:,}바이트 검사 OK (PC)')
        self.log(f'PC HTTP 파일 URL 준비 완료: {server.url} / SHA256 {digest[:16]} / HTTP HEAD 200 ({checked}바이트)')
        return server

    def auto_prepare_url(self):
        """Button 1: serve selected archived BIN and populate the *URL OTA* field."""
        try:
            info=self._validate_selected_local_bin()
            if info is None:return
            _,image,digest,size=info
            server=self._ensure_local_http_server(image,digest,size)
            self.log('URL 입력칸에 서버 주소 자동 적용. 이제 상태 MQTT 구독 → 보드 선택 → URL OTA 시작을 누르세요.')
        except Exception as exc:messagebox.showerror('HTTP URL 자동 생성 실패',str(exc),parent=self)

    def fill_selected_identity(self):
        selection=checked_in_display_order(self.table.get_children(),self.checked_keys)
        if len(selection)!=1:
            messagebox.showwarning('대상 선택','보드 1대만 선택하세요.',parent=self)
            return
        rack,loc=selection[0].split('/',1)
        self.new_erack.set(rack)
        self.new_location.set(loc)

    def _target_identity(self,selected):
        rack=self.new_erack.get().strip()
        loc=self.new_location.get().strip()
        if not rack and not loc:return None
        if bool(rack)!=bool(loc):
            raise ValueError('새 eRackId와 새 Location Code를 둘 다 입력하세요.')
        if len(selected)!=1:
            raise ValueError('ID 변경은 한 번에 정확히 1대만 허용합니다. 대량 OTA에는 변경 ID를 비워두세요.')
        if self.legacy_protocol.get():
            raise ValueError('구형 path/port OTA와 원격 ID 변경을 함께 사용할 수 없습니다.')
        if not re.fullmatch(r'[A-Z0-9_-]{1,64}',rack) or not re.fullmatch(r'[A-Z0-9_-]+-F[1-3]-C[1-4]',loc):
            raise ValueError('새 ID 형식 오류: 예 ERX002 / R002-F1-C1')
        OTAWindow._validate_identity_destination(self,selected[0],rack,loc)
        return rack,loc

    def _validate_identity_destination(self,source,rack,loc):
        if not re.fullmatch(r'[A-Z0-9_-]{1,64}',rack) or len(loc)>64 or not re.fullmatch(r'[A-Z0-9_-]+-F[1-3]-C[1-4]',loc):
            raise ValueError('새 ID 형식 오류: 예 ERX002 / R002-F1-C1')
        dest=rack+'/'+loc
        if dest==source:
            raise ValueError('기존 ID와 다릅니다. 실제로 변경할 ID를 입력하세요.')
        if self.table.exists(dest):
            raise ValueError('새 ID가 이미 등록되어 있어 충돌 위험이 있습니다. 다른 ID를 지정하세요.')
        prefs=getattr(self,'inventory_prefs',None)
        saved=self.app.device_registry.all_active()
        boards=merge_board_inventory(saved,self.discovered_boards,self.discovered_info,
                                     ignored_keys=prefs.suppressed() if prefs else set())
        known_mac=verified_mac(self.table.set(source,'mac'))
        conflicts=location_conflicts(boards,source,dest,known_mac)
        if conflicts:
            raise ValueError(f'새 Location Code {loc}가 다른 ONLINE 보드와 겹칩니다: '+', '.join(conflicts)+
                             '. MQTT 상태가 반복적으로 끊길 수 있어 변경을 중단합니다.')

    def _rack_only_destinations(self,selected,rack):
        if self.legacy_protocol.get():
            raise ValueError('구형 path/port OTA와 원격 ID 변경을 함께 사용할 수 없습니다.')
        if not re.fullmatch(r'[A-Z0-9_-]{1,64}',rack):
            raise ValueError('새 eRackId 형식 오류: 예 ERX002')
        moves={}
        for source in selected:
            old_rack,loc=source.split('/',1)
            if old_rack==rack:continue
            dest=f'{rack}/{loc}'
            if dest in moves.values():
                raise ValueError(f'변경 후 ID 중복: {dest}')
            # Include hidden/filtered MQTT topics in collision detection.
            dest_status=self.discovered_boards.get(dest,{})
            dest_info=self.discovered_info.get(dest,{})
            source_mac=verified_mac(self.table.set(source,'mac'))
            dest_mac=verified_mac(dest_info.get('mac') or dest_status.get('mac'))
            # A verified offline former identity of this very board may be reused.
            same_offline=bool(source_mac and source_mac==dest_mac and dest_status.get('online') is False)
            if (dest in getattr(self,'identity_conflicts',{}) or
                ((dest in self.discovered_boards or dest in self.discovered_info) and not same_offline)):
                raise ValueError(f'새 ID가 이미 MQTT에서 관측되어 충돌 위험이 있습니다: {dest}')
            if any(f"{r.get('erack','')}/{r.get('location','')}"==dest for r in self.app.device_registry.all_active()):
                raise ValueError(f'새 ID가 이미 등록되어 충돌 위험이 있습니다: {dest}')
            OTAWindow._validate_identity_destination(self,source,rack,loc)
            # Do not let UI suppression hide another live board's WCS-global location.
            raw_records=[]
            for key,rec in self.discovered_boards.items():
                raw_records.append({**rec,'mac':self.discovered_info.get(key,{}).get('mac') or rec.get('mac','')})
            conflicts=location_conflicts(raw_records,source,dest,verified_mac(self.table.set(source,'mac')))
            if conflicts:
                raise ValueError(f'Location Code {loc}가 다른 ONLINE 보드와 겹칩니다: '+', '.join(conflicts))
            moves[source]=dest
        return moves

    def _with_identity(self,payload,selected,*,config_only=False):
        target=self._target_identity(selected)
        if config_only:
            if not target:raise ValueError('변경할 새 ID를 입력하세요.')
            current=str(self.table.set(selected[0],'version')).strip()
            return {'version':current or 'config','configOnly':True,'eRackId':target[0],'locationCode':target[1]}
        if not target:return payload
        if payload['version']==self.table.set(selected[0],'version'):
            raise ValueError('같은 버전은 OTA SKIPPED입니다. ID만 변경 버튼을 사용하세요.')
        return {**payload,'eRackId':target[0],'locationCode':target[1]}

    def send_identity_only(self):
        try:
            selected,concurrency=self._check_targets()
            rack=self.new_erack.get().strip()
            loc=self.new_location.get().strip()
            if rack and not loc:
                moves=OTAWindow._rack_only_destinations(self,selected,rack)
                if not moves:
                    messagebox.showinfo('ID 변경','선택 보드가 모두 이미 해당 eRackId를 사용합니다.',parent=self)
                    return
                if len(moves)!=len(selected):
                    self.log(f'이미 {rack}인 보드 {len(selected)-len(moves)}대 제외 (변경 없음)')
                self._start_batch(list(moves),1,{'version':'config','configOnly':True},
                                  mode='eRackId 일괄 변경',image=None,digest='',destinations=moves)
            else:
                payload=self._with_identity({},selected,config_only=True)
                self._start_batch(selected,1,payload,mode='ID만 변경',image=None,digest='')
        except Exception as exc:messagebox.showerror('ID 변경 실패',str(exc),parent=self)

    def send_auto_url(self):
        """Button 2: real URL-based OTA {version,url} backed by the local HTTP server."""
        try:
            if self.legacy_protocol.get():
                raise ValueError('URL 자동 OTA는 URL 수신 지원 펌웨어용입니다. 최초 전환용 체크를 해제하거나 구형 호환 PC 직접 OTA 버튼을 사용하세요.')
            selected,concurrency=self._check_targets()
            info=self._validate_selected_local_bin(selected)
            if info is None:return
            version,image,digest,size=info
            server=self._ensure_local_http_server(image,digest,size)
            payload=self._with_identity(validate_url_request(version,server.url),selected)
            self._start_batch(selected,concurrency,payload,mode='PC 생성 URL OTA',image=image,digest=digest)
        except Exception as exc:messagebox.showerror('PC URL OTA 시작 실패',str(exc),parent=self)

    def copy_local_url(self):
        try:
            if not self.pc_server:raise ValueError('먼저 HTTP 파일 서버를 시작하세요.')
            self.clipboard_clear();self.clipboard_append(self.pc_server.url)
            self.log('PC 생성 URL 복사: '+self.pc_server.url)
        except Exception as exc:messagebox.showerror('URL 복사 실패',str(exc),parent=self)

    def start_server(self):
        """Existing manual server button now also auto-fills WCS URL field."""
        try:
            info=self._validate_selected_local_bin()
            if info is None:return
            _,image,digest,size=info
            server=self._ensure_local_http_server(image,digest,size)
            messagebox.showinfo('PC HTTP 파일 서버 준비 완료',
                'URL OTA 입력란에 아래 주소를 자동 입력했습니다.\n\n'
                +server.url+'\n\n'
                '이제 상태 MQTT 구독 → 보드 선택 → 선택 보드 URL OTA 시작을 누르세요.\n'
                '이 PC에서는 HTTP 접속을 확인했습니다. ESP32에서 접근하려면 Windows 방화벽 및 같은 LAN을 확인하세요.\n'
                '업데이트 완료 전까지 PC와 이 창을 켜 두세요.',parent=self)
        except Exception as exc:messagebox.showerror('PC HTTP 서버 시작 실패',str(exc),parent=self)

    def stop_server(self):
        if self.pc_server:
            if self.batch and not self.batch.all_done():
                if not messagebox.askyesno('배포 중 서버 중지',
                    'OTA 진행 중입니다. 서버를 끄면 다운로드 중인 보드가 실패할 수 있습니다. 계속할까요?',parent=self):return
            stopped_url=self.pc_server.url
            self.pc_server.stop();self.pc_server=None
            if self.wcs_url.get().strip()==stopped_url:
                self.wcs_url.set('')
            self.http_connection.set('HTTP 파일 서버 미실행')
            self.log('PC HTTP 서버 중지 · 자동 생성 URL 입력란 초기화')

    def connect_monitor(self):
        if self.client or self.connecting:
            self.log('이미 MQTT 연결 또는 구독을 시작했습니다.');return
        broker=self.broker.get().strip()
        try:
            port=int(self.broker_port.get().strip())
            if not 1<=port<=65535:raise ValueError()
        except (ValueError,TypeError):
            messagebox.showerror('포트 오류','MQTT Port를 확인하세요.',parent=self);return
        self.connecting=True
        self._monitor_endpoint=(broker,port)
        self.connection.set('MQTT 연결 중…')
        def run():
            try:
                import paho.mqtt.client as mqtt
                from uuid import uuid4
                cli=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id='erack-bulk-ota-'+uuid4().hex[:10])
                def on_connect(client,userdata,flags,reason,properties):
                    if reason==0:
                        client.subscribe('erack/board/+/+/status',qos=1)
                        client.subscribe('erack/board/+/+/info',qos=1)
                        client.subscribe('erack/board/+/+/ota-state',qos=1)
                        self.events.put(('mqtt_ready',True))
                    else:self.events.put(('mqtt_error',f'MQTT 접속 거부: {reason}'))
                def on_disconnect(client,userdata,flags,reason,properties):
                    self.events.put(('mqtt_ready',False))
                def on_message(client,userdata,msg):
                    self.events.put(('msg',msg.topic,msg.payload.decode('utf-8','replace'),bool(msg.retain)))
                def on_publish(client,userdata,mid,reason_code,properties):
                    self.events.put(('publish_ack',mid))
                cli.on_connect=on_connect;cli.on_disconnect=on_disconnect
                cli.on_message=on_message;cli.on_publish=on_publish
                cli.connect(broker,port,keepalive=60)
                cli.loop_start()
                self.events.put(('connected',cli))
            except Exception as e:self.events.put(('mqtt_error','연결 실패: '+str(e)))
        threading.Thread(target=run,daemon=True).start()

    def disconnect(self):
        if self.batch and not self.batch.all_done():
            self.log('OTA 진행 중 MQTT 모니터를 종료하면 실제 성공 결과를 확인할 수 없습니다.')
        if self.client:
            try:self.client.disconnect();self.client.loop_stop()
            except Exception:pass
        self.client=None;self.mqtt_ready=False;self.connecting=False
        self.discovered_boards.clear()
        self.discovered_info.clear()
        self.identity_conflicts.clear()
        self.status_history.clear()
        self._live_reconcile_signature=None;self._live_macs.clear();self._live_mac_times.clear();self._mac_probe=None;self._verified_network.clear();self._hint_seen.clear()
        self.refresh()
        self.connection.set('MQTT 연결 해제')
        self.log('모니터 연결 해제')

    def _check_targets(self):
        if getattr(self,'_post_sync_deadline',0):raise ValueError('OTA 후 등록 정보 확인 중입니다. 잠시 기다리세요.')
        if getattr(self,'_mac_probe',None):raise ValueError('MAC 실시간 확인 진행 중입니다.')
        selected=checked_in_display_order(self.table.get_children(),self.checked_keys)
        if not selected:raise ValueError('보드 표에서 OTA 대상을 하나 이상 선택하세요.')
        if len(selected)>200:raise ValueError('OTA 한 번에 최대 200대입니다.')
        # A retained /info is evidence of a MAC/topic association, not of an
        # operational board. Never dispatch OTA solely based on that metadata.
        info_only={r['key'] for r in getattr(self,'_inventory_records',[])
                   if r.get('source')=='MQTT info' and r.get('online') is None}
        uncertain=info_only.intersection(selected)
        if uncertain:
            raise ValueError('MQTT info만 수신한 보드는 OTA 대상이 될 수 없습니다. '
                             'status 수신 후 다시 선택하세요: '+', '.join(sorted(uncertain)))
        if self.batch and not self.batch.all_done():raise ValueError('이전 OTA가 진행 중입니다. 완료될 때까지 기다려주세요.')
        if not self.client or not self.mqtt_ready:raise ValueError('먼저 상태 MQTT 구독을 연결해 주세요.')
        collided={k for k in selected if len(getattr(self,'_live_macs',{}).get(k,set()))>1}
        if collided:
            self.log('실시간 MAC 중복 대상 제외: '+', '.join(sorted(collided)))
            selected=[k for k in selected if k not in collided]
            if not selected:raise ValueError('실시간 MAC 중복으로 모든 대상 제외')
        warnings=[k for k in selected if k in getattr(self,'identity_conflicts',{}) or any(r.get('key')==k and r.get('mac_mismatch') for r in getattr(self,'_inventory_records',[]))]
        if warnings:
            self.log('과거 MAC 불일치 경고 (현재 MQTT 주소 기준 OTA): '+', '.join(warnings))
            if not (getattr(self,'ignore_old_mac',None) and self.ignore_old_mac.get()) and not messagebox.askyesno('MQTT 주소 기준 OTA 확인','등록 MAC 불일치가 있습니다. 실제 중복 보드가 없는지 확인한 후 현재 MQTT 주소로 진행할까요?\n'+', '.join(warnings),parent=self):
                raise ValueError('사용자 취소')
        try:concurrency=int(self.max_parallel.get())
        except ValueError:raise ValueError('동시 OTA 수는 1~200 정수로 입력하세요.')
        if not 1<=concurrency<=200:raise ValueError('동시 OTA 수는 1~200으로 입력하세요.')
        return selected,concurrency

    def send_direct(self):
        try:
            selected,concurrency=self._check_targets()
            server=self.pc_server
            if not server:raise ValueError('먼저 PC HTTP 서버 시작을 누르세요.')
            image=Path(self.pc_image.get().strip()).resolve()
            if image!=server.image:raise ValueError('HTTP 서버가 제공하는 BIN과 선택된 BIN이 다릅니다. 서버를 재시작하세요.')
            _,digest,size=verify_app_bin(image)
            if digest!=server.sha256 or size!=server.size:
                raise ValueError('BIN 내용이 서버 시작 후 변경되었습니다. 다시 선택하고 서버를 재시작하세요.')
            version=validate_version(self.version.get())
            from erack_batch_uploader import OTA_BIN_DIR
            catalog_entry=match_catalog_bin(OTA_BIN_DIR,image)
            if catalog_entry:
                if catalog_entry['version']!=version:
                    raise ValueError(f'선택한 BIN의 버전은 {catalog_entry["version"]}인데 대상 버전은 {version}입니다. 버전별 목록에서 다시 선택하세요.')
            elif len(selected)>1:
                raise ValueError('2대 이상 일괄 OTA는 버전/해시가 검증된 보관함 BIN만 사용하세요.')
            elif not messagebox.askyesno('외부 BIN 내부 버전 미확인',
                '이 파일은 프로그램에서 컴파일·보관한 BIN이 아닙니다. 파일 내부의 FW_VERSION을 자동 검증할 수 없습니다. 1대만 시험할까요?',parent=self):return
            payload=server.legacy_request(version) if self.legacy_protocol.get() else server.request(version)
            payload=self._with_identity(payload,selected)
            self._start_batch(selected,concurrency,payload,mode='PC 직접 OTA' + (' (구형)' if self.legacy_protocol.get() else ''),image=image,digest=digest)
        except Exception as exc:messagebox.showerror('PC OTA 시작 실패',str(exc),parent=self)

    def build_wcs_payload(self):
        if self.legacy_protocol.get():
            return legacy_wcs_request(self.version.get(),self.wcs_url.get().strip(),self.broker.get().strip())
        return validate_wcs_request(self.version.get(),self.wcs_url.get().strip())

    def preview_wcs_json(self):
        try:
            payload=self.build_wcs_payload()
            if self.new_erack.get().strip() or self.new_location.get().strip():
                selected,concurrency=self._check_targets()
                payload=self._with_identity(payload,selected)
            pretty=json.dumps(payload,ensure_ascii=False,indent=2)
            self.log('WCS OTA MQTT 전송 JSON 미리보기: '+json.dumps(payload,ensure_ascii=False))
            messagebox.showinfo('MQTT /ota 전송 JSON',pretty,parent=self)
        except Exception as exc:messagebox.showerror('URL 또는 버전 오류',str(exc),parent=self)

    def send_test(self):
        try:
            selected,concurrency=self._check_targets()
            payload=self._with_identity(self.build_wcs_payload(),selected)
            image=None;digest=''
            if self.pc_server and payload.get('url')==self.pc_server.url:
                info=self._validate_selected_local_bin(selected)
                if info is None:return
                version,image,digest,size=info
                if self.pc_server.image!=image or self.pc_server.sha256!=digest or self.pc_server.size!=size:
                    raise ValueError('현재 URL 서버의 BIN과 선택한 BIN이 다릅니다. BIN → HTTP URL 자동 생성 버튼을 다시 누르세요.')
                self.pc_server.probe()
            self._start_batch(selected,concurrency,payload,mode='URL OTA' + (' (구형)' if self.legacy_protocol.get() else ''),image=image,digest=digest)
        except Exception as exc:messagebox.showerror('WCS OTA 시작 실패',str(exc),parent=self)

    def _stop_target_broker(self):
        old=self.target_client
        self.target_client=None
        self.target_token=None
        self.target_ready=False
        self.target_online.clear()
        self.target_preexisting.clear()
        self.target_sent.clear()
        self.broker_transfer_active=False
        self.target_early_status.clear()
        if old:
            try:old.disconnect();old.loop_stop()
            except Exception:pass

    def _open_target_broker(self,host,port):
        """Start second MQTT 3.1.1 observer BEFORE sending any migration command."""
        self._stop_target_broker()
        import socket
        import paho.mqtt.client as mqtt
        import uuid
        token=uuid.uuid4().hex
        self.target_token=token
        try:
            with socket.create_connection((host,port),timeout=3):pass
            cli=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                            client_id='erack-target-observer-'+uuid.uuid4().hex[:10],
                            protocol=mqtt.MQTTv311)
            connected=threading.Event()
            acked={'okay':False}
            def on_connect(c,ud,flags,reason,properties):
                if reason==0:
                    rc,mid=c.subscribe([('erack/board/+/+/status',1),('erack/board/+/+/info',1)])
                    acked['okay']=(rc==mqtt.MQTT_ERR_SUCCESS)
                connected.set()
            def on_message(c,ud,msg):
                raw=msg.payload.decode('utf-8','replace')
                match=_TOPIC.match(msg.topic)
                if token==self.target_token and match and match.group(3)=='status':
                    try:
                        value=json.loads(raw);key=f'{match.group(1)}/{match.group(2)}'
                        if value.get('status')=='online' and key not in self.target_sent:
                            self.target_preexisting.add(key)
                    except (ValueError,AttributeError):pass
                self.events.put(('target_status',token,msg.topic,raw,bool(msg.retain)))
            def on_disconnect(c,ud,flags,reason,properties):
                self.events.put(('target_disconnect',token))
            cli.on_connect=on_connect;cli.on_message=on_message;cli.on_disconnect=on_disconnect
            cli.connect(host,port,keepalive=60)
            cli.loop_start()
            if not connected.wait(5) or not acked['okay']:
                cli.disconnect();cli.loop_stop()
                raise ValueError('새 Broker MQTT 연결 또는 status 토픽 구독에 실패했습니다.')
            self.target_client=cli
            self.target_ready=True
        except Exception:
            self._stop_target_broker()
            raise

    def sync_mac_locations(self):
        try:
            selected=checked_in_display_order(self.table.get_children(),self.checked_keys)
            self._begin_mac_probe(selected or list(self.discovered_boards))
        except Exception as exc:messagebox.showerror('MAC 동기화 실패',str(exc),parent=self)

    def _begin_mac_probe(self, selected, network=None, automatic=False):
        if not self.client or not self.mqtt_ready:raise ValueError('기존 Broker MQTT 구독을 연결하세요.')
        if self.batch and not self.batch.all_done():raise ValueError('기존 OTA 작업이 진행 중입니다.')
        if self._mac_probe:raise ValueError('MAC 실시간 확인 진행 중입니다.')
        endpoint=(self.broker.get().strip(),int(self.broker_port.get()))
        if endpoint!=self._monitor_endpoint:raise ValueError('Broker 입력 변경: 모니터 재접속 필요')
        selected=list(dict.fromkeys(selected))
        if not selected:raise ValueError('확인할 보드가 없습니다.')
        # Include historical owners and other visible candidates, including hidden rows.
        # This allows a full cycle to be committed even if just one board was selected.
        keys=set(selected); records=self.app.device_registry.all_active()
        known=set(self.discovered_boards)|set(self.discovered_info)
        scope={k.split('/')[0] for k in keys}
        keys.update(k for k in known if k.split('/')[0] in scope)
        while True:
            before=set(keys)
            macs={verified_mac(self.discovered_info.get(k,{}).get('mac')) for k in keys}
            macs.update(verified_mac(r.get('mac')) for r in records if f"{r.get('erack')}/{r.get('location')}" in keys)
            macs.discard('')
            keys.update(k for k in known if verified_mac(self.discovered_info.get(k,{}).get('mac')) in macs)
            keys.update(f"{r.get('erack')}/{r.get('location')}" for r in records if verified_mac(r.get('mac')) in macs)
            if before==keys:break
        probe=MacProbe(sorted(keys))
        _,_,hints=read_hints(hint_directory(),endpoint,self._hint_seen)
        self._mac_probe={'probe':probe,'selected':selected,'network':network,'automatic':automatic,
                         'client':self.client,'endpoint':endpoint,'hints':hints,'round':1,'pending':deque(probe.commands(1)), 'deadline':None}
        self.log(f'MAC 실시간 확인 시작: {len(keys)}개 주소 · 읽기 전용 SYNC 2회 · 구형 FW는 확인 중 보드 재접속 시 새 ONLINE/info 수집')
        self.batch_progress.set(f'MAC 실시간 확인 중 · {len(keys)}개 주소')

    def _tick_mac_probe(self):
        job=self._mac_probe
        if not job:return
        if not self.mqtt_ready or self.client is not job['client'] or (self.broker.get().strip(),int(self.broker_port.get()))!=job['endpoint']:
            self._mac_probe=None;self.log('MAC 확인 취소: 연결 변경');return
        probe=job['probe']
        for _ in range(min(20,len(job['pending']))):
            key,cmd=job['pending'].popleft()
            try:
                result=self.client.publish(f'erack/board/{key}/sync',json.dumps(cmd),qos=1,retain=False)
                if result.rc!=0:probe.failed.add(key)
            except Exception:probe.failed.add(key)
        if job['pending']:return
        if job['deadline'] is None:job['deadline']=time.monotonic()+15;return
        if time.monotonic()<job['deadline'] or not self.events.empty():return
        if job['round']==1:
            job.update(round=2,pending=deque(probe.commands(2)),deadline=None);return
        self._mac_probe=None
        try:
            conflicts=set()
            now=time.time(); mono=time.monotonic()
            for k in probe.keys:
                expected,stamp=job['hints'].get(k,('',0))
                # Completed Controller move supersedes only older observations,
                # and only if this new challenge agrees with the verified final MAC.
                cutoff=stamp if expected and probe.observed.get(k)=={expected} and stamp<=now else 0
                observed={m for m in self._live_macs.get(k,set())
                          if self._live_mac_times.get(k,{}).get(m,now)>=cutoff}
                if len(observed|probe.observed.get(k,set()))>1:conflicts.add(k)
                if sum(mono-t<=90 and now-(mono-t)>=cutoff for t,_ in self.status_history.get(k,()))>=4:conflicts.add(k)
            good,bad=probe.verified(conflicts)
            known_macs={verified_mac(r.get('mac')) for r in self.app.device_registry.all_records()}
            for key,mac in probe.legacy_verified(known_macs,conflicts).items():
                if key not in good:
                    good[key]=mac;bad.pop(key,None)
                    self.log(key+' · 기존 등록 MAC + 새 ONLINE/info 확인 (구형 FW 호환)')
            for key in list(good):
                status=self.discovered_boards.get(key,{})
                if status.get('online') is False and not status.get('retained'):
                    bad[key]='실시간 OFFLINE';good.pop(key)
            registry=self.app.device_registry
            accepted,rejected=registry.reconcile_verified(good,*job['endpoint']);bad.update(rejected)
            for key,mac in accepted.items():
                rack,loc=key.split('/',1)
                self.identity_conflicts.pop(key,None)
                self.discovered_info[key]={'key':key,'erack':rack,'location':loc,'mac':mac,'retained':False}
                self.discovered_boards[key]={'key':key,'erack':rack,'location':loc,'mac':mac,'retained':False,
                                              'online':True,'version':probe.versions.get(key,'')}
                self._live_macs[key]={mac}
                self._live_mac_times[key]={mac:time.time()}
            self.inventory_prefs.repair_active_assignments(registry.all_active())
            self._rebuild_inventory()
            self.log(f'MAC 동기화: {len(accepted)}대 확인/등록 · {len(bad)}개 미확인/충돌')
            for k,reason in sorted(bad.items()):self.log(k+' · '+reason)
            self.batch_progress.set(f'MAC 동기화 완료 · 확인 {len(accepted)} / 제외 {len(bad)}')
            if job['network'] is not None:
                selected=[k for k in job['selected'] if k in accepted]
                excluded=[k for k in job['selected'] if k not in accepted]
                if not selected:raise ValueError('실시간 검증된 변경 대상 없음. '+ '\n'.join(k+': '+bad.get(k,'미확인') for k in excluded[:12]))
                if excluded and not messagebox.askyesno('검증되지 않은 보드 제외',
                    '\n'.join(k+': '+bad.get(k,'미확인') for k in excluded[:12])+f'\n\n제외 후 확인된 {len(selected)}대만 변경할까요?',parent=self):return
                self._verified_network={k:accepted[k] for k in selected}
                self._send_network_bulk(**job['network'],verified_targets=selected)
            elif not job['automatic']:
                messagebox.showinfo('MAC 동기화 결과',f'실시간 검증 및 등록 {len(accepted)}대 / 미확인 {len(bad)}개\n상세 원인은 로그를 확인하세요.',parent=self)
        except Exception as exc:
            self._verified_network.clear();self.log('MAC 동기화 실패: '+str(exc))
            if not job['automatic']:messagebox.showerror('MAC 동기화 실패',str(exc),parent=self)

    def _poll_controller_hints(self):
        if not self.mqtt_ready or not self.client or self._mac_probe or (self.batch and not self.batch.all_done()):return
        if time.monotonic()<self._hint_next:return
        self._hint_next=time.monotonic()+3
        try:
            keys,paths,_=read_hints(hint_directory(),self._monitor_endpoint,self._hint_seen)
            if keys:
                self._begin_mac_probe(sorted(keys),automatic=True)
                self._hint_seen.update(paths)
        except Exception as exc:self.log('Controller 위치 동기화 보류: '+str(exc))

    def _send_network_bulk(self, *, change_wifi=False, include_broker=True, verified_targets=None):
        try:
            if not self.mqtt_ready or self.client is None:
                raise ValueError('먼저 기존 Broker에서 상태 MQTT 구독을 시작하세요.')
            if verified_targets is None:
                selected,concurrency=self._check_targets()
                self._verified_network.clear()
            else:
                selected=list(verified_targets);concurrency=int(self.max_parallel.get())
                if not 1<=concurrency<=200:raise ValueError('동시 OTA 수는 1~200으로 입력하세요.')
                if any(k not in self._verified_network or len(self._live_macs.get(k,set()))>1 for k in selected):raise ValueError('MAC 검증 상태 변경')
            concurrency=min(concurrency,4)
            if self.new_erack.get().strip() or self.new_location.get().strip():
                raise ValueError('일괄 네트워크 변경 시 ID 변경 칸을 비워두세요.')
            if self.legacy_protocol.get():raise ValueError('구형 OTA 호환 옵션을 해제하세요.')
            # Version is an opaque correlation ID, not an ordering constraint.
            version='config'
            wifi={}
            if change_wifi:
                wifi=wifi_change_request(version,self.new_wifi_ssid.get(),self.new_wifi_password.get())
            # A single-purpose button may not use stale fields from another operation.
            host_input=self.new_broker.get().strip() if include_broker else ''
            payload={'version':version,'configOnly':True}
            host=port=None
            if host_input:
                broker=broker_change_request(version,host_input,self.new_broker_port.get().strip())
                host,port=broker['brokerHost'],broker['brokerPort']
                if (host,port)==(self.broker.get().strip(),int(self.broker_port.get().strip())):
                    if not change_wifi:raise ValueError('새 Broker가 현재 Broker와 같습니다.')
                    host=port=None
                else:payload.update({'brokerHost':host,'brokerPort':port})
            elif not change_wifi:raise ValueError('새 Broker IP/포트를 입력하세요.')
            if change_wifi:payload.update({'wifiSsid':wifi['wifiSsid'],'wifiPassword':wifi['wifiPassword']})
            if self.batch and not self.batch.all_done():
                raise ValueError('기존 OTA/설정 변경이 아직 진행 중입니다.')
            # If Broker is moving, verify destination connection independently.
            if host:
                self._open_target_broker(host,port)
                time.sleep(0.8)
                conflicts=sorted(set(selected).intersection(self.target_preexisting))
                if conflicts:
                    remaining=[k for k in selected if k not in conflicts]
                    reason='새 Broker에 동일한 ID의 ONLINE 기록이 있습니다 (retained 포함, 현재 중복 여부 확인 필요): '+', '.join(conflicts[:8])
                    if not remaining:raise ValueError(reason)
                    if not messagebox.askyesno('새 Broker 대상 제외',reason+f'\n\n해당 주소를 제외하고 {len(remaining)}대만 변경할까요?',parent=self):
                        self._stop_target_broker();getattr(self,'_verified_network',{}).clear();return
                    selected=remaining
                if not self.target_ready:raise ValueError('새 Broker MQTT 모니터 연결 실패')
            scope='Wi-Fi'+(' + Broker' if host else '') if change_wifi else 'Broker'
            info=f'{len(selected)}대 {scope} 변경\n'
            if change_wifi:info+=f'새 SSID: {wifi["wifiSsid"]} (비밀번호 비공개)\n'
            if host:info+=f'새 Broker: {host}:{port}\n'
            info+='\n'.join(selected[:10])
            info+='\n\n새 Broker에 재접속하지 못하면 약 75초 후 기존 설정으로 복귀합니다. 진행할까요?'
            if not messagebox.askyesno(f'{scope} 일괄 변경 확인',info,parent=self):
                self._stop_target_broker();getattr(self,'_verified_network',{}).clear();return
            self.broker_transfer_active=bool(host)
            if not self._start_batch(selected,concurrency,payload,mode=f'{scope} 변경',image=None,digest=''):
                self._stop_target_broker();self.broker_transfer_active=False
                getattr(self,'_verified_network',{}).clear()
        except Exception as exc:
            self._stop_target_broker();self.broker_transfer_active=False
            getattr(self,'_verified_network',{}).clear()
            messagebox.showerror('네트워크 일괄 변경 실패',str(exc),parent=self)

    def send_broker_bulk(self):
        return self._send_network_bulk(change_wifi=False, include_broker=True)

    def send_wifi_bulk(self):
        return self._send_network_bulk(change_wifi=True, include_broker=False)

    def send_wifi_broker_bulk(self):
        return self._send_network_bulk(change_wifi=True, include_broker=True)

    def _start_batch(self,selected,concurrency,payload,*,mode,image,digest,destinations=None):
        version=payload['version']
        desc='\n'.join(selected[:7])
        if len(selected)>7:desc+=f'\n... 외 {len(selected)-7}개'
        server_desc=('Wi-Fi/Broker 설정 변경 / FW 다운로드 없음' if payload.get('wifiSsid') else
                     'Broker 설정 변경 / FW 다운로드 없음' if payload.get('brokerHost') else
                     'ID만 변경 / FW 다운로드 없음' if payload.get('configOnly') else
                     f'다운로드 URL: {payload["url"]}' if 'url' in payload
                     else f'구형 명령: path={payload["path"]}, port={payload["port"]}'
                          + (f', host={payload["host"]}' if 'host' in payload else ''))
        if destinations:
            server_desc+='\nLocation Code / Wi-Fi / Broker / FW 유지\n'+'\n'.join(f'{old} → {new}' for old,new in list(destinations.items())[:7])
            if len(destinations)>7:server_desc+=f'\n... 외 {len(destinations)-7}대'
        if 'eRackId' in payload:
            server_desc+=f'\n새 ID: {payload["eRackId"]}/{payload["locationCode"]}'
        if 'wifiSsid' in payload:server_desc+=f'\n새 Wi-Fi SSID: {payload["wifiSsid"]} / 비밀번호 비공개' 
        if not messagebox.askyesno(f'{mode} / {len(selected)}대 확인',
            f'대상 {len(selected)}대 / 동시 {concurrency}대\nFW 버전: {version}\n{server_desc}\n\n{desc}\n\n'
            '먼저 한 대에서 성공 확인 후 대량 배포를 권장합니다. 계속할까요?',parent=self):return False
        try:
            response_timeout=int(self.response_limit.get().strip())
            if not 5<=response_timeout<=600:raise ValueError()
        except (ValueError,TypeError):
            messagebox.showerror('응답 제한 오류', '보드 응답 제한은 5~600초로 입력하세요.',parent=self)
            return
        move=dict(destinations) if destinations is not None else ({selected[0]:f'{payload["eRackId"]}/{payload["locationCode"]}'} if 'eRackId' in payload else {})
        config_only=bool(payload.get('configOnly'))
        # Correlate each board with the version it most recently reported,
        # regardless of ordering or numeric value. Older v14 boards require
        # an exact version match; new firmware ignores the version for configOnly.
        target_versions={}
        if config_only:
            for key in selected:
                reported=str(self.table.set(key,'version')).strip()
                target_versions[key]=reported if re.fullmatch(r'[A-Za-z0-9._+-]{1,32}',reported) else 'config'
        self.batch=OTABatch(selected,version,concurrency=concurrency,
                            response_timeout=response_timeout, destinations=move,
                            broker_transfer=bool(payload.get('brokerHost')),
                            config_only=config_only, target_versions=target_versions)
        self._retry_counts={}
        self._post_ota_info={}
        self._post_sync_deadline=0
        self._post_sync_done=False
        self.batch_payload=json.dumps(payload,separators=(',',':'))
        self._transfer_started=time.monotonic()
        self._transfer_server=self.pc_server if image and self.pc_server and (payload.get('url')==self.pc_server.url or payload.get('path')==self.pc_server.path) else None
        self._transfer_base=self._transfer_server.progress_snapshot()[0] if self._transfer_server else 0
        self.batch_metadata={'bin':str(image or ''),'sha256':digest,'broker':self.broker.get()+':'+self.broker_port.get(),
            'mac':{key:verified_mac(self.table.set(key,'mac')) for key in selected},
            'new_broker':f"{payload['brokerHost']}:{payload['brokerPort']}" if payload.get('brokerHost') else ''}
        from erack_batch_uploader import OUT
        timestamp=datetime.now().strftime('%Y%m%d_%H%M%S')
        clean=re.sub(r'[^0-9A-Za-z_.-]','_',version)
        self.batch_csv=OUT/'OTA_Results'/f'OTA_{timestamp}_FW_{clean}_{mode.split()[0]}.csv'
        self._last_export_count=-1;self._last_export=0.0;self._batch_finished_log=False
        for key in selected:self.table.set(key,'state','대기')
        self.progress.configure(maximum=len(selected),value=0)
        self.log(f'{mode}: {len(selected)}대 OTA 요청 예약 / 동시 {concurrency}대 / FW {version} / 전송 SHA256 {digest[:16]}')
        self.log('MQTT /ota payload 템플릿 (configOnly는 보드별 FW 버전 사용): '+redact_sensitive(self.batch_payload))
        if destinations:
            for old,new in destinations.items():self.log(f'eRackId 변경 예약: {old} → {new}')
        self.log(f'시간 제한: MQTT ACK {self.batch.ack_timeout:g}초 / 보드 응답 {response_timeout}초 / '
                 f'다운로드 {self.batch.download_timeout:g}초 / 재부팅 {self.batch.reboot_timeout:g}초 / '
                 f'전체 {self.batch.overall_timeout:g}초 / Broker 복구 {self.batch.broker_timeout:g}초')
        self._show_progress()
        self._update_dispatch_buttons()
        self._export_if_needed(force=True)
        return True

    def _publish(self,key,payload):
        if len(getattr(self,'_live_macs',{}).get(key,set()))>1:
            self.log('OTA 송신 차단: 실시간 MAC 중복 '+key)
            return 1,0
        rack,loc=key.split('/',1)
        if self.batch and self.batch.config_only:
            command=json.loads(payload)
            command['version']=self.batch.jobs[key].version
            destination=getattr(self.batch,'destinations',{}).get(key)
            if destination:
                command['eRackId'],command['locationCode']=destination.split('/',1)
            payload=json.dumps(command,ensure_ascii=False,separators=(',',':'))
        verified=getattr(self,'_verified_network',{})
        if self.batch and getattr(self.batch,'config_only',False) and hasattr(self,'_verified_network'):
            command=json.loads(payload)
            if 'wifiSsid' in command or 'brokerHost' in command:
                if ((self.broker.get().strip(),int(self.broker_port.get()))!=self._monitor_endpoint or
                    len(self._live_macs.get(key,set()))>1 or
                    (verified and (key not in verified or self._live_macs.get(key,set())-{verified[key]}))):
                    self.log('네트워크 변경 차단: 실시간 MAC 중복/연결 변경 '+key)
                    return 1,0
                if 'brokerHost' in command:
                    if not self.target_ready or key in self.target_preexisting:
                        self.log('네트워크 변경 차단: 새 Broker 연결/중복 확인 '+key)
                        return 1,0
                    self.target_sent.add(key)
        info=self.client.publish(f'erack/board/{rack}/{loc}/ota',payload,qos=1,retain=False)
        return info.rc,info.mid

    def _retry_terminal_jobs(self):
        b=self.batch
        if not getattr(self,'retry_failed',None) or not self.retry_failed.get() or b.config_only or b.stopped or b.paused or not self.mqtt_ready:
            return False
        from ota_batch import OTAJob
        queued=False
        for key,j in list(b.jobs.items()):
            if j.status not in ('FAILED','요청 실패') or j.rebooting or self._retry_counts.get(key,0)>=1:
                continue
            if len(self._live_macs.get(key,set()))>1:continue
            if self.discovered_boards.get(key,{}).get('online') is not True:continue
            if self._transfer_server and self._transfer_server is not self.pc_server:continue
            self._retry_counts[key]=1
            b.jobs[key]=OTAJob(key,j.version)
            b.pending.append(key)
            self.log(key+' · 실패 보드 자동 재시도 1/1')
            queued=True
        return queued

    def _sync_success_registry(self):
        b=self.batch
        good={}
        for key,j in b.jobs.items():
            macs=self._post_ota_info.get(key,set())
            if j.status=='성공' and len(macs)==1 and (b.broker_transfer or len(self._live_macs.get(key,set()))==1):
                good[key]=next(iter(macs))
        if not good:return
        try:
            endpoint=json.loads(self.batch_payload) if b.broker_transfer else {}
            accepted,rejected=self.app.device_registry.reconcile_verified(good,endpoint.get('brokerHost',self.broker.get()),int(endpoint.get('brokerPort',self.broker_port.get())))
            for key in accepted:self.identity_conflicts.pop(key,None)
            self.inventory_prefs.repair_active_assignments(self.app.device_registry.all_active())
            self._rebuild_inventory()
            self.log(f'OTA 성공 후 등록 갱신 {len(accepted)}대 / 보류 {len(rejected)}대')
        except (OSError,ValueError) as exc:self.log('OTA 등록 갱신 실패: '+str(exc))

    def _show_job(self,j):
        if self.table.exists(j.identity):
            label=j.status + ((' · '+j.reason[:110]) if j.reason and j.status!='성공' else '')
            self.table.set(j.identity,'state',label)
            OTAWindow._sync_large_board_list(self)
        if j.done():
            destination=self.batch.destinations.get(j.identity) if self.batch else None
            if j.status=='성공' and destination and destination!=j.identity:
                OTAWindow._complete_identity_move(self,j.identity,destination)
            self.log(f'{j.identity}: {j.status} {j.reason}')

    def _complete_identity_move(self, old, new):
        """After confirmed successful OTA, MOVE a single MAC, not copy rows."""
        prefs=getattr(self,'inventory_prefs',None)
        if prefs and prefs.moved.get(old,{}).get('to')==new:
            # Discovery can relocate the row before the batch's live ONLINE check.
            if self.table.exists(new):
                self.table.set(new,'state','성공 · ID 변경 확인')
                OTAWindow._sync_large_board_list(self)
            return
        info=self.discovered_info.get(old,{})
        mac=verified_mac(self.batch_metadata.get('mac',{}).get(old,'') or info.get('mac',''))
        registry=self.app.device_registry
        if not mac and hasattr(registry,'find_by_identity'):
            existing=registry.find_by_identity(old)
            if existing:mac=verified_mac(existing.get('mac',''))
        if mac:
            if hasattr(registry,'relocate'):
                changed=registry.relocate(mac,old,new,self.broker.get(),int(self.broker_port.get()))
                if changed is False:
                    self.log(f'ID 이동 기록 거부(오래된 관측): {old} → {new}; MAC {mac}')
                    return
            rack,loc=new.split('/',1)
            self.discovered_info[new]={'key':new,'erack':rack,'location':loc,
                                       'mac':mac,'retained':False}
            if new in self.discovered_boards:
                self.discovered_boards[new]['mac']=mac
        if prefs:prefs.relocate(old,new,mac)
        if old in self.checked_keys:
            self.checked_keys.discard(old)
            self.checked_keys.add(new)
        if self.selection_anchor==old:self.selection_anchor=new
        OTAWindow._rebuild_inventory(self)
        if self.table.exists(new):
            self.table.set(new,'state','성공 · ID 변경 확인 (기존 MAC 유지)')
            OTAWindow._sync_large_board_list(self)
        self.log(f'OTA ID 변경 완료 · {old} → {new} · MAC {mac or "미확인"} · 이전 행 제거')

    def _show_progress(self):
        if not self.batch:return
        b=self.batch
        finished=b.finished_count()
        total=len(b.jobs)
        self.progress.configure(maximum=total,value=finished)
        mode='배포 중단(미전송 취소)' if b.stopped else ('일시정지(새 요청 보류)' if b.paused else '배포 진행 중')
        started=getattr(self,'_transfer_started',None)
        elapsed=max(0,time.monotonic()-started) if started is not None else 0
        detail=f' · 경과 {elapsed:.0f}s'
        server=getattr(self,'_transfer_server',None)
        if server and server is self.pc_server:
            sent,_,active=server.progress_snapshot()
            sent=max(0,sent-getattr(self,'_transfer_base',0))
            detail+=f' · HTTP 송신 {sent/1048576:.2f}MiB'
            if active:
                # One request = one image, IP is not proof of board identity.
                pct=sum(n for n,_ in active)/(len(active)*server.size)*100
                rate=sum(n/max(.001,time.monotonic()-st) for n,st in active)
                detail+=f' · 활성 요청 {len(active)}건 평균 {pct:.1f}% · {rate/1024:.0f}KiB/s'
                if len(active)==1 and rate>0:
                    detail+=f' · 현재 HTTP 예상 {(server.size-active[0][0])/rate:.0f}s'
        elif not getattr(b,'config_only',False):
            detail+=' · 외부 WCS: DOWNLOADING/REBOOTING 단계만 확인 가능'
        self.batch_progress.set(f'{mode} · 전체 {total} · 완료 {finished} · 성공 {b.success_count()} · ' 
            f'취소 {b.cancelled_count()} · 진행 중 {b.active_count()} · 대기 {len(b.pending)} · '
            f'HTTP 다운로드 완료 {self.pc_server.downloads if self.pc_server else 0}건'+detail)

    def _export_if_needed(self,force=False):
        if not self.batch or not self.batch_csv:return
        done=self.batch.finished_count()
        now=time.monotonic()
        if not force and done==self._last_export_count and now-self._last_export<5:return
        if not force and now-self._last_export<3:return
        try:
            self.batch.export_csv(self.batch_csv,self.batch_metadata)
            self._last_export=now;self._last_export_count=done
        except Exception as exc:self.log('OTA 결과 CSV 저장 오류: '+str(exc))

    def _update_dispatch_buttons(self):
        b=self.batch
        working=bool(b and not b.all_done() and not b.stopped)
        self.pause_button.configure(state='normal' if working and not b.paused else 'disabled')
        self.resume_button.configure(state='normal' if working and b.paused else 'disabled')
        self.cancel_button.configure(state='normal' if working else 'disabled')

    def pause_dispatch(self):
        if self.batch and self.batch.pause():
            self.log(f'일시정지: 앞으로의 OTA 명령 전송 보류 / 현재 진행 중 {self.batch.active_count()}대는 계속 동작')
            self._show_progress()
            self._update_dispatch_buttons()
            self._export_if_needed(force=True)

    def resume_dispatch(self):
        if self.batch and self.batch.resume():
            self.log(f'배포 재개: 대기 보드 {len(self.batch.pending)}대의 OTA 요청 재개')
            self._show_progress()
            self._update_dispatch_buttons()

    def stop_pending(self):
        """Operator stop: cancel not-yet-sent jobs, preserve active in-flight OTA."""
        if not self.batch or self.batch.all_done() or self.batch.stopped:return
        active=self.batch.active_count()
        pending=len(self.batch.pending)
        if not messagebox.askyesno('일괄 OTA 배포 중단',
            f'아직 요청하지 않은 {pending}대의 OTA를 취소하고 추가 전송을 중단할까요?\n\n'
            f'이미 명령을 받은 {active}대는 업데이트 도중 강제로 중단할 수 없습니다.\n'
            '안전을 위해 HTTP 서버와 MQTT 모니터는 그대로 유지하며 진행 중 보드의 완료/실패를 추적합니다.\n\n'
            '중단 후 배포를 다시 시작하려면 새 작업으로 시작해야 합니다.',parent=self):return
        cancelled=self.batch.stop_pending()
        for j in cancelled:self._show_job(j)
        self.log(f'운영자 일괄 OTA 중단: 미전송 {len(cancelled)}대 취소, 이미 시작된 {active}대는 결과 추적 지속')
        if not cancelled and active:
            self.log('안내: 이미 전송된 OTA 명령은 취소할 수 없습니다. 다운로드 서버와 모니터는 유지됩니다.')
        self._show_progress()
        self._update_dispatch_buttons()
        self._export_if_needed(force=True)

    def show_installation_verification(self):
        """Inspect only this session's post-reboot live MQTT observations.

        The retained /status display and a REBOOTING event are not proof that
        the new application actually booted. No on-device SHA is supplied by
        the official WCS MQTT contract, so the image hash cannot be attested.
        """
        if not self.batch:
            messagebox.showinfo('FW 적용 검증',
                '아직 이 OTA 창에서 시작한 배포 작업이 없습니다.\n'
                '등록 보드의 현재 fwVersion은 마지막 MQTT 보고값일 뿐, 새 BIN의 설치 증거가 아닙니다.',parent=self)
            return
        jobs=list(self.batch.jobs.values())
        success=[j for j in jobs if j.status=='성공' and (self.batch.config_only or j.applied_version==j.version)]
        pending=[j for j in jobs if not j.done()]
        other=[j for j in jobs if j.done() and j not in success]
        lines=[f'대상 {len(jobs)}대 / 재부팅 후 버전 일치 {len(success)}대 / 미확인·진행 중 {len(pending)}대 / 실패·기타 {len(other)}대',
               '', '성공 판정: REBOOTING 이후 MQTT live online 및 fwVersion 일치',
               'REBOOTING만 수신했거나 retained status만 있으면 성공으로 보지 않습니다.',
               '주의: MQTT 사양에 보드의 실행 BIN SHA256 보고는 없으므로 해시 검증은 불가합니다.', '',
               '결과 CSV의 reported_fw_version, verification 열에 각 보드별 증거가 저장됩니다.']
        for j in jobs[:15]:
            lines.append(f'{j.identity}: {j.status} / 요청 {j.version} / 보고 {j.applied_version or "없음"}')
        if len(jobs)>15:lines.append(f'... 그 외 {len(jobs)-15}대는 결과 CSV에서 확인')
        self._export_if_needed(force=True)
        messagebox.showinfo('FW 실제 적용 검증', '\n'.join(lines),parent=self)

    def open_result(self):
        if not self.batch_csv:
            messagebox.showinfo('결과 파일','아직 OTA 일괄 작업 기록이 없습니다.',parent=self);return
        self._export_if_needed(force=True)
        path=self.batch_csv
        try:
            if sys.platform=='win32':os.startfile(str(path))
            elif sys.platform=='darwin':__import__('subprocess').Popen(['open',str(path)])
            else:__import__('subprocess').Popen(['xdg-open',str(path)])
        except Exception:self.log('OTA 결과 CSV 파일: '+str(path))

    def pump(self):
        if not self.winfo_exists():return
        changed=False
        for _ in range(300):
            try:item=self.events.get_nowait()
            except queue.Empty:break
            typ=item[0]
            if typ=='connected':self.client=item[1];self.connecting=False
            elif typ=='mqtt_ready':
                self.mqtt_ready=item[1]
                self.connection.set('MQTT 연결됨 · status/info/ota-state 구독 중' if item[1] else 'MQTT 연결 끊김')
                self.log('MQTT 연결 / 상태 구독 성공' if item[1] else 'MQTT 연결 끊김 · 재연결 대기')
                if not item[1]:
                    self.discovered_boards.clear()
                    self.discovered_info.clear()
                    self.identity_conflicts.clear()
                    self.status_history.clear()
                    self._live_reconcile_signature=None;self._live_macs.clear();self._live_mac_times.clear();self._mac_probe=None;self._verified_network.clear();self._hint_seen.clear()
                    OTAWindow._rebuild_inventory(self)
            elif typ=='mqtt_error':
                self.connecting=False;self.mqtt_ready=False;self.connection.set('MQTT 오류');self.log(item[1])
            elif typ=='publish_ack':
                if self.batch:
                    j=self.batch.ack(item[1])
                    if j:self._show_job(j);changed=True
            elif typ=='target_disconnect':
                if item[1]!=self.target_token:continue
                self.target_ready=False
                self.log('주의: 새 Broker 모니터 연결이 끊겼습니다. 결과 검증이 불가능할 수 있습니다.')
            elif typ=='target_status':
                _,token,topic,raw,retained=item
                if token!=self.target_token:continue
                m=_TOPIC.match(topic)
                if not m or not self.batch or not self.batch.broker_transfer:continue
                if m.group(3)=='info':
                    rec=parse_board_info(topic,raw,retained)
                    if rec and not retained and rec['key'] in self.target_sent:
                        self._post_ota_info.setdefault(rec['key'],set()).add(rec['mac'])
                    continue
                if m.group(3)!='status':continue
                key=f'{m.group(1)}/{m.group(2)}'
                if key not in self.batch.jobs:continue
                try:payload=json.loads(raw)
                except ValueError:continue
                if not isinstance(payload,dict):continue
                j=self.batch.on_status(key,str(payload.get('status','')),
                       str(payload.get('fwVersion','')),retained=retained,source_broker=False)
                if (j and not retained and payload.get('status')=='online' and
                    not j.rebooting and j.status!='대기' and not j.done()):
                    self.target_early_status[key]=(time.monotonic(),str(payload.get('fwVersion','')))
                if j:self._show_job(j);changed=True
                self.log(('새 Broker 상태(retained): ' if retained else '새 Broker 상태(live): ')+key+' '+raw[:200])
            elif typ=='msg':
                _,topic,data,*extra=item
                retained=bool(extra[0]) if extra else False
                match=_TOPIC.match(topic)
                if not match:continue
                rack,loc,suffix=match.groups()
                key=f'{rack}/{loc}'
                if suffix=='info':
                    self._apply_info_discovery(topic,data,retained)
                    continue
                # After an ID move, the new status topic is absent from the old table.
                # Discover every board advertising /status, not just USB registry
                # entries. ERX000 and any OTA-renamed IDs must be visible.
                if suffix=='status':
                    self.log(('status(retained): ' if retained else 'status(live): ')+key+' '+data[:200])
                    # Inventory persistence must not prevent OTA status processing.
                    try:self._apply_status_discovery(topic,data,retained)
                    except Exception as exc:self.log(f'등록 정보 갱신 실패 (OTA 판정 별개): {key} / {exc}')
                moved_to=bool(self.batch and key in self.batch.origin_for_destination)
                # Active OTA jobs are keyed by MQTT identity, not inventory rows.
                # MAC reconciliation may temporarily remove or relocate a row.
                tracked=bool(self.batch and key in self.batch.jobs)
                if not self.table.exists(key) and not moved_to and not tracked:continue
                try:payload=json.loads(data)
                except json.JSONDecodeError:continue
                if not isinstance(payload,dict):continue
                if suffix=='status':
                    current=str(payload.get('fwVersion','(버전 미확인)'))
                    if self.batch:
                        j=self.batch.on_status(key,str(payload.get('status','')),current,retained=retained,source_broker=True)
                        if j:self._show_job(j);changed=True
                    OTAWindow._sync_large_board_list(self)
                elif suffix=='ota-state':
                    if retained:
                        self.log('retained ota-state 무시(사양상 retain=false): '+key)
                        continue
                    requested=self.batch.jobs.get(key) if self.batch else None
                    version=str(payload.get('version',''))
                    state=str(payload.get('state',''))
                    if requested:
                        j=self.batch.on_state(key,version,state,str(payload.get('reason','')))
                        if j:
                            if state=='REBOOTING' and self.batch.broker_transfer:
                                early=self.target_early_status.pop(key,None)
                                if early and time.monotonic()-early[0]<5:
                                    self.batch.on_status(key,'online',early[1],source_broker=False)
                            self._show_job(j);changed=True
                    else:
                        self.table.set(key,'state',state+' '+str(payload.get('reason',''))[:70])
                    OTAWindow._sync_large_board_list(self)
                    self.log('ota-state: '+key+' '+data[:240])
        if hasattr(self,'_mac_probe'):
            try:self._tick_mac_probe();self._poll_controller_hints()
            except Exception as exc:
                self._mac_probe=None;self.log('MAC 확인 중단: '+str(exc))
        if self.batch:
            for j in self.batch.tick(mqtt_ready=self.mqtt_ready):self._show_job(j);changed=True
            if (self.batch.broker_transfer and self.batch.pending and not self.batch.paused and
                any(j.done() and j.status!='성공' for j in self.batch.jobs.values())):
                self.batch.pause()
                self.log('Broker 변경 중 실패 보드 발생: 추가 전송 자동 일시정지. 원인 확인 후 계속 진행하세요.')
            if self.mqtt_ready and (not getattr(self,'_verified_network',{}) or self.events.empty()):
                for j in self.batch.dispatch(self._publish,self.batch_payload,limit=5):
                    self._show_job(j);changed=True
            self._show_progress()
            self._update_dispatch_buttons()
            self._export_if_needed(force=False)
            if self.batch.all_done() and not self._batch_finished_log and not OTAWindow._retry_terminal_jobs(self):
                if hasattr(self,'_post_ota_info'):self._post_sync_deadline=time.monotonic()+15
                self._batch_finished_log=True
                getattr(self,'_verified_network',{}).clear()
                self._export_if_needed(force=True)
                self.log(f'OTA 작업 완료: 성공 {self.batch.success_count()}/{len(self.batch.jobs)} / 미전송 취소 {self.batch.cancelled_count()} / CSV: {self.batch_csv}')
        if getattr(self,'_post_sync_deadline',0) and time.monotonic()>=self._post_sync_deadline:
            self._post_sync_deadline=0
            OTAWindow._sync_success_registry(self)
            if self.batch.broker_transfer and self.batch.success_count()==len(self.batch.jobs) and self.target_ready:
                endpoint=json.loads(self.batch_payload)
                self._stop_target_broker()
                self.disconnect()
                self.broker.set(endpoint['brokerHost']);self.broker_port.set(str(endpoint['brokerPort']))
                self.connect_monitor()
                self.log('새 Broker 자동 재검색 시작')
        if hasattr(self,'_live_macs') and self.events.empty():
            OTAWindow._reconcile_live_inventory(self)
        self.after(150,self.pump)

    def close(self):
        if self.batch and not self.batch.all_done():
            if not messagebox.askyesno('OTA 배포 진행 중',
                '아직 OTA 진행 중인 보드가 있습니다. 창을 닫으면 다운로드 서버와 모니터가 종료됩니다. 계속할까요?',parent=self):return
        self._export_if_needed(force=True)
        if self.large_board_window is not None and self.large_board_window.winfo_exists():
            self.large_board_window.destroy()
            self.large_board_window=None
            self.large_board_table=None
        if self.pc_server:
            self.pc_server.stop();self.pc_server=None
        self._stop_target_broker();self.disconnect();self.destroy()
