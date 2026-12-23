"""E-Rack ESP32-S3 12/20-way USB firmware + location provisioning GUI.

Windows target; standard Tkinter, Arduino CLI, esptool, and pyserial.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import csv
from pathlib import Path
import os
import queue
import re
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

from portable_defaults import default_cli, default_headers
from arduino_dependencies import check_dependencies, install_known_missing, save_report
from provisioning import DeviceRegistry, check_wifi
from ota_inventory_prefs import OTAInventoryPrefs
from firmware_catalog import archive_image, validate_version, load_catalog
from resizable_logs import FloatingLog, append_log_line, create_scrollable_log, position_initial_log_sash
from scrollable_page import ScrollablePage
from source_wifi import WifiCodeDefaults, read_code_wifi, safe_password_summary
from usb_timeout import (UsbTimeouts, usb_job, WRITE_CHOICES, FLASH_CHOICES, MAC_CHOICES, UPLOAD_CHOICES, NVS_CHOICES)
import usb_device_health as device_health
import usb_advanced as advanced
from usb_recovery import diagnose_flash
from usb_recovery import discover_boards, verified_flash, MODE_LABELS, validate_mode
from erack_core import (Board, Result, append_record, compile_sketch,
                        find_flash_image, get_nvs_partition,
                        make_nvs_binary,
                        make_locations, registry_conflicts, validate_id, repair_known_serial_literal,
                        sha256_file, source_broker_values, validate_broker)

BASE = Path(__file__).resolve().parent
EXAMPLE = BASE / 'firmware' / 'ESP32_ERack_240x960' / 'ESP32_ERack_240x960.ino'
DOCUMENTS = Path.home() / 'Documents'
if not DOCUMENTS.exists(): DOCUMENTS = Path.home()
OUT = DOCUMENTS / 'ERackUploader_Results'
REGISTRY = OUT / 'erack_devices.csv'
DEP_REPORT = OUT / 'arduino_dependency_report.txt'
OTA_BIN_DIR = OUT / 'OTA_BIN'


def natural_key(v: str):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r'(\d+)',v)]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('E-Rack ESP32-S3 업로더 v15 Wi-Fi OTA · v31 Touch Reliable / Upload Progress · Bundled CLI')
        self.geometry('1240x915')
        self.minsize(760,500)
        # Tk treats a bare font string containing spaces as separate Tcl tokens.
        # Use a named tkinter Font object to avoid 'expected integer but got 고딕'.
        self.ui_font = tkfont.Font(root=self, family='맑은 고딕' if sys.platform=='win32' else 'TkDefaultFont', size=10)
        self.title_font = tkfont.Font(root=self, family='맑은 고딕' if sys.platform=='win32' else 'TkDefaultFont', size=17, weight='bold')
        self.option_add('*Font', str(self.ui_font))
        self.ev: queue.Queue = queue.Queue()
        self.boards: dict[str,Board] = {}
        self.image = None
        self.image_source = None
        self.busy = False
        self.job_total = 0
        self.job_done = 0
        self.job_good = 0
        self.firmware_path = tk.StringVar(value=str(EXAMPLE))
        self.broker_ip = tk.StringVar(value=source_broker_values(EXAMPLE).get('wcs_preferences_default', ''))
        self.broker_port = tk.StringVar(value=source_broker_values(EXAMPLE).get('wcs_port_preferences_default', '11883'))
        self.source_broker_info = tk.StringVar(value='INO의 WCS Broker 기본값을 읽는 중...')
        self.effective_broker_info = tk.StringVar(value='이번 업로드 WCS Broker NVS 기록값 확인 중...')
        self.wifi_ssid = tk.StringVar(value='')
        self.wifi_pass = tk.StringVar(value='')
        self.code_wifi = WifiCodeDefaults(None, None)
        self.source_wifi_info = tk.StringVar(value='INO의 Wi-Fi 기본값을 읽는 중...')
        self.effective_wifi_info = tk.StringVar(value='업로드 적용값: Wi-Fi SSID 미입력')
        self.device_registry=DeviceRegistry(OUT/'ota_devices_PRIVATE.json')
        self.inventory_prefs=OTAInventoryPrefs(OUT/'ota_inventory_visibility.json')
        self.batch_meta = None
        self.log_popup = None
        self.image_part_hashes = None
        self.archived_bin = None
        self.cli_path = tk.StringVar(value=default_cli(BASE))
        self.extra_source_dir = tk.StringVar(value=default_headers(str(EXAMPLE), EXAMPLE.parent))
        self.firmware_path.trace_add('write', self.auto_headers)
        self.auto_install_libs = tk.BooleanVar(value=True)
        self.enable_ota = tk.BooleanVar(value=True)
        self.firmware_version = tk.StringVar(value="1.13.3")
        self.fqbn = tk.StringVar(value='esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc')
        self.erack_id = tk.StringVar(value='ERX001')
        self.rack_code = tk.StringVar(value='R001')
        self.floors = tk.StringVar(value='3')
        self.columns = tk.StringVar(value='4')
        self.concurrency = tk.StringVar(value='1')
        self.baud = tk.StringVar(value='115200')
        self.upload_mode = tk.StringVar(value='Compatibility')
        self.compression=tk.StringVar(value='Default')
        self.chunk_kib=tk.StringVar(value='0')
        self.esptool_version=tk.StringVar(value='Current')
        defaults=UsbTimeouts()
        self.usb_timeout_vars = [tk.StringVar(value=str(v)) for v in (defaults.serial_write, defaults.flash_response, defaults.mac, defaults.upload, defaults.nvs)]
        self.reassign = tk.BooleanVar(value=False)
        self.auto_device_recovery = tk.BooleanVar(value=False)
        self.place_value = tk.StringVar(value='(미할당)')
        self.status_line = tk.StringVar(value='기본 펌웨어 및 도구 준비 · 보드를 검색하세요.')
        self.build_ui()
        self.load_code_wifi(auto_apply=True)
        self.read_source_broker(auto_apply=True)
        self.broker_ip.trace_add('write', self.refresh_broker_labels)
        self.broker_port.trace_add('write', self.refresh_broker_labels)
        self.refresh_broker_labels()
        self.wifi_ssid.trace_add('write', self.refresh_wifi_labels)
        self.wifi_pass.trace_add('write', self.refresh_wifi_labels)
        self.after(130, self.pump)
        self.log('보드별 Wi-Fi/WCS/OTA 설정은 앱 시리얼이 아닌 NVS 파티션으로 기록합니다.')
        self.log('주의: 원본 센서 GPIO19/20은 내장 USB 핀과 충돌할 수 있어 ROM 모드 NVS 기록 방식을 사용합니다.')
        self.log('실행 버전 v15 Wi-Fi OTA · v31 Touch Reliable / Upload Progress · Bundled CLI / 실행 폴더: '+str(BASE))
        self.log('Arduino CLI 자동 선택: '+self.cli_path.get())
        self.log('추가 헤더 자동 선택: '+self.extra_source_dir.get())
        self.log('OTA 버전별 BIN 보관 폴더: '+str(OTA_BIN_DIR))
        self.log(f'기록 파일: {REGISTRY}')
        self.log('OTA: 신규 URL(version,url) 지원. PC HTTP 서버 자동 실행/URL 생성, 구형 path/port 전환 기능 유지.')
        self.log('OTA 응답·다운로드·재부팅·MQTT 재연결 모두 제한 시간 경과 시 보드별 시간 초과로 기록합니다.')

    def build_ui(self):
        style = ttk.Style(self)
        if 'vista' in style.theme_names(): style.theme_use('vista')
        self.full_page = ScrollablePage(self, padding=12)
        self.full_page.pack(fill='both', expand=True)
        main = self.full_page.page
        header = ttk.Frame(main)
        header.pack(fill='x')
        ttk.Label(header,text='E-Rack ESP32-S3 일괄 업로더',font=self.title_font).pack(side='left')
        ttk.Label(header,text='공통 펌웨어 + MAC 검증 + 개별 locationCode',foreground='#555').pack(side='right',padx=6)

        filebox = ttk.LabelFrame(main,text='1. Arduino 펌웨어 선택 · 컴파일',padding=9)
        filebox.pack(fill='x',pady=(9,5))
        line = ttk.Frame(filebox);line.pack(fill='x')
        self.source_entry=ttk.Entry(line,textvariable=self.firmware_path)
        self.source_entry.pack(side='left',expand=True,fill='x',padx=(0,5))
        self.btn_browse=ttk.Button(line,text='파일 선택',command=self.browse);self.btn_browse.pack(side='left')
        line2 = ttk.Frame(filebox); line2.pack(fill='x',pady=(6,0))
        ttk.Label(line2,text='Arduino CLI').pack(side='left')
        self.cli_entry=ttk.Entry(line2,textvariable=self.cli_path,width=21)
        self.cli_entry.pack(side='left',padx=(5,4))
        self.btn_cli=ttk.Button(line2,text='찾기',command=self.browse_cli); self.btn_cli.pack(side='left')
        self.btn_cli_default=ttk.Button(line2,text='동봉 CLI',command=self.reset_cli); self.btn_cli_default.pack(side='left',padx=(4,0))
        ttk.Label(line2,text='FQBN').pack(side='left',padx=(10,3))
        ttk.Entry(line2,textvariable=self.fqbn).pack(side='left',expand=True,fill='x')
        self.btn_compile=ttk.Button(line2,text='미리 컴파일',command=self.start_compile)
        self.btn_compile.pack(side='left',padx=(7,0))
        dep_line = ttk.Frame(filebox); dep_line.pack(fill='x',pady=(7,0))
        ttk.Label(dep_line,text='추가 헤더 폴더').pack(side='left')
        self.extra_entry=ttk.Entry(dep_line,textvariable=self.extra_source_dir,width=26)
        self.extra_entry.pack(side='left',padx=(5,4))
        self.btn_extra = ttk.Button(dep_line,text='찾기',command=self.browse_extra)
        self.btn_extra.pack(side='left')
        self.btn_auto_headers=ttk.Button(dep_line,text='자동 헤더',command=self.reset_headers)
        self.btn_auto_headers.pack(side='left',padx=(4,0))
        self.btn_check = ttk.Button(dep_line,text='의존성 전체 검사',command=lambda:self.start_dependency_check(False))
        self.btn_check.pack(side='left',padx=(12,4))
        self.btn_install = ttk.Button(dep_line,text='누락 라이브러리 자동 설치',command=lambda:self.start_dependency_check(True))
        self.btn_install.pack(side='left',padx=(0,8))
        ttk.Checkbutton(dep_line,text='컴파일 전 자동 설치',variable=self.auto_install_libs).pack(side='left')
        ttk.Checkbutton(dep_line,text='WCS OTA 규격 자동 추가',variable=self.enable_ota).pack(side='left',padx=(12,0))
        fwver=ttk.Frame(filebox); fwver.pack(fill='x',pady=(5,0))
        ttk.Label(fwver,text='펌웨어 fwVersion (배포할 때마다 변경)').pack(side='left')
        ttk.Entry(fwver,textvariable=self.firmware_version,width=15).pack(side='left',padx=(6,10))
        ttk.Label(fwver,text='예: 1.9.0 → 1.9.1 / WCS OTA 요청의 version과 일치해야 합니다',foreground='#555').pack(side='left')

        brokerline=ttk.Frame(filebox);brokerline.pack(fill='x',pady=(8,0))
        ttk.Label(brokerline,text='이번 업로드 WCS Broker IP').pack(side='left')
        ttk.Entry(brokerline,textvariable=self.broker_ip,width=19).pack(side='left',padx=(5,6))
        ttk.Label(brokerline,text='Port').pack(side='left')
        ttk.Entry(brokerline,textvariable=self.broker_port,width=7).pack(side='left',padx=(5,6))
        self.btn_broker_read=ttk.Button(brokerline,text='선택 INO 기본값 다시 적용',command=lambda:self.read_source_broker(auto_apply=True,confirm=True))
        self.btn_broker_read.pack(side='left')
        ttk.Label(brokerline,text='※ 코드의 기존 MQTT_BROKER와는 구별',foreground='#995c00').pack(side='left',padx=(12,0))
        broker_code_line=ttk.Frame(filebox);broker_code_line.pack(fill='x',pady=(3,0))
        ttk.Label(broker_code_line,text='선택 INO의 WCS 코드 기본값',foreground='#555').pack(side='left')
        ttk.Label(broker_code_line,textvariable=self.source_broker_info,foreground='#555').pack(side='left',padx=(8,0))
        broker_applied_line=ttk.Frame(filebox);broker_applied_line.pack(fill='x',pady=(2,0))
        ttk.Label(broker_applied_line,textvariable=self.effective_broker_info,foreground='#145a32').pack(side='left')
        ttk.Label(broker_applied_line,text='※ 현재 보드값이 아니라 이번 USB 작업에서 기록할 값',foreground='#995c00').pack(side='left',padx=(10,0))
        wifiline=ttk.Frame(filebox);wifiline.pack(fill='x',pady=(7,0))
        ttk.Label(wifiline,text='보드 Wi-Fi SSID (NVS 기록)').pack(side='left')
        ttk.Entry(wifiline,textvariable=self.wifi_ssid,width=32).pack(side='left',padx=(5,12))
        ttk.Label(wifiline,text='Wi-Fi 비밀번호').pack(side='left')
        self.wifi_pass_entry=ttk.Entry(wifiline,textvariable=self.wifi_pass,show='●',width=31)
        self.wifi_pass_entry.pack(side='left',padx=(5,6))
        self.show_password=tk.BooleanVar(value=False)
        ttk.Checkbutton(wifiline,text='표시',variable=self.show_password,
                        command=self.toggle_wifi_password).pack(side='left')
        ttk.Label(wifiline,text='※ 비밀번호는 로그/CSV에 저장하지 않음',foreground='#995c00').pack(side='left',padx=9)

        source_line=ttk.Frame(filebox);source_line.pack(fill='x',pady=(7,0))
        ttk.Label(source_line,text='선택 INO 코드 기본값',foreground='#555').pack(side='left')
        ttk.Label(source_line,textvariable=self.source_wifi_info,foreground='#555').pack(side='left',padx=(8,6))
        self.btn_code_wifi=ttk.Button(source_line,text='코드 Wi-Fi 값 다시 적용',command=self.apply_code_wifi)
        self.btn_code_wifi.pack(side='right')
        effective_line=ttk.Frame(filebox);effective_line.pack(fill='x',pady=(2,0))
        ttk.Label(effective_line,textvariable=self.effective_wifi_info,foreground='#145a32').pack(side='left')
        ttk.Label(effective_line,text='※ 보드 기존 NVS값 조회가 아닌, 이번 업로드에 기록할 값입니다.',foreground='#995c00').pack(side='right')

        rackbox = ttk.LabelFrame(main,text='2. 랙 정보 · 업로드 옵션',padding=9)
        rackbox.pack(fill='x',pady=5)
        fields = ttk.Frame(rackbox);fields.pack(fill='x')
        for label,var,width in [('E-Rack ID',self.erack_id,12),('랙 코드',self.rack_code,10),('층',self.floors,5),('열',self.columns,5),('동시 처리',self.concurrency,5)]:
            ttk.Label(fields,text=label).pack(side='left',padx=(6,3))
            ttk.Entry(fields,textvariable=var,width=width).pack(side='left',padx=(0,5))
        flash_options = ttk.Frame(rackbox); flash_options.pack(fill='x',pady=(5,0))
        ttk.Label(flash_options,text='USB 업로드 모드').pack(side='left',padx=(6,3))
        self.mode_combo = ttk.Combobox(flash_options,textvariable=self.upload_mode,values=tuple(MODE_LABELS),state='readonly',width=16)
        self.mode_combo.pack(side='left',padx=(0,8))
        ttk.Label(flash_options,text='Baud Rate').pack(side='left',padx=(6,3))
        self.baud_combo = ttk.Combobox(flash_options,textvariable=self.baud,values=tuple(map(str,advanced.BAUD_CHOICES)),state='readonly',width=9)
        self.baud_combo.pack(side='left',padx=(0,8))
        ttk.Label(flash_options,text='Standard: Stub / Compatibility: ROM / Auto: Stub 실패 → ROM',foreground='#555').pack(side='left')
        adv_row=ttk.Frame(rackbox);adv_row.pack(fill='x',pady=(5,0))
        self.advanced_combos=[]
        for label,var,choices,width in [('압축 전송',self.compression,advanced.COMPRESSION_CHOICES,9),('앱 분할 KiB (0=OFF)',self.chunk_kib,advanced.CHUNK_CHOICES,6),('esptool 버전',self.esptool_version,advanced.VERSION_CHOICES,10)]:
            ttk.Label(adv_row,text=label).pack(side='left',padx=(6,3))
            combo=ttk.Combobox(adv_row,textvariable=var,values=tuple(map(str,choices)),state='readonly',width=width)
            combo.pack(side='left',padx=(0,6));self.advanced_combos.append(combo)
        self.btn_flash_diag=ttk.Button(adv_row,text='선택 보드 Flash ID/용량',command=self.start_flash_diag)
        self.btn_flash_diag.pack(side='left',padx=5)
        self.btn_fast=ttk.Button(adv_row,text='고속 프리셋',command=self.fast_usb_preset)
        self.btn_fast.pack(side='left',padx=5)
        self.btn_safe=ttk.Button(adv_row,text='안정 프리셋',command=self.safe_usb_preset)
        self.btn_safe.pack(side='left',padx=5)
        ttk.Label(rackbox,text='분할은 Arduino 분할 BIN만 지원 · 구버전은 INSTALL_ESPTOOL_VERSIONS.bat 실행 · 저속 선택은 기록 속도 (MAC 조회 115200)',foreground='#555').pack(anchor='w',padx=6)
        timeout_row = ttk.Frame(rackbox); timeout_row.pack(fill='x',pady=(5,0))
        self.timeout_combos=[]
        for label,var,choices in zip(('Write','Flash 응답','MAC 조회','업로드','NVS'),self.usb_timeout_vars,
                                     (WRITE_CHOICES,FLASH_CHOICES,MAC_CHOICES,UPLOAD_CHOICES,NVS_CHOICES)):
            ttk.Label(timeout_row,text=label+'(초)').pack(side='left',padx=(6,3))
            combo=ttk.Combobox(timeout_row,textvariable=var,values=tuple(map(str,choices)),state='readonly',width=5)
            combo.pack(side='left',padx=(0,5)); self.timeout_combos.append(combo)
        ttk.Label(rackbox,text='Timeout은 명령 1회 기준 · ROM 대용량 기록은 최소 필요 시간으로 자동 연장 · 재시도별 별도 적용',foreground='#555').pack(anchor='w',padx=6)
        recovery_row=ttk.Frame(rackbox); recovery_row.pack(fill='x',pady=(5,0))
        self.recovery_check=ttk.Checkbutton(recovery_row,text='CP210x 오류 시 장치 재시작 허용 (MAC 확인 후 1회, 관리자 권한, 동시 1대)',variable=self.auto_device_recovery)
        self.recovery_check.pack(side='left')
        self.btn_usb_diag=ttk.Button(recovery_row,text='USB / CP210x 진단·복구',command=self.start_usb_diagnostics)
        self.btn_usb_diag.pack(side='left',padx=8)
        ttk.Checkbutton(rackbox,text='기존 MAC ↔ 위치 등록 변경 허용 (재배치 시에만 사용)',variable=self.reassign).pack(anchor='w',pady=(5,0))

        self.main_log_split = ttk.Panedwindow(main, orient='vertical')
        self.main_log_split.pack(fill='both', expand=True, pady=(5,0))
        board_region = ttk.Frame(self.main_log_split)
        self.main_log_split.add(board_region, weight=3)
        boardbox = ttk.LabelFrame(board_region,text='3. 연결된 ESP32-S3 (실제 MAC 식별)',padding=9)
        boardbox.pack(fill='both',expand=True,pady=5)
        controls = ttk.Frame(boardbox); controls.pack(fill='x',pady=(0,6))
        self.btn_scan=ttk.Button(controls,text='USB 보드 검색',command=self.start_scan)
        self.btn_scan.pack(side='left')
        self.btn_assign=ttk.Button(controls,text='위치 자동 할당 (층→열)',command=self.auto_assign)
        self.btn_assign.pack(side='left',padx=6)
        ttk.Label(controls,text='선택 보드의 위치').pack(side='left',padx=(13,5))
        self.location_combo=ttk.Combobox(controls,textvariable=self.place_value,state='readonly',width=22,values=['(미할당)'])
        self.location_combo.pack(side='left')
        self.btn_apply=ttk.Button(controls,text='선택 위치 적용',command=self.manual_assign)
        self.btn_apply.pack(side='left',padx=5)
        ttk.Label(controls,text='※ 물리 설치 위치와 매칭을 확인하세요',foreground='#986000').pack(side='right')
        columns=('port','usb','mac','loc','state')
        self.table=ttk.Treeview(boardbox,columns=columns,show='headings',selectmode='browse',height=11)
        for name,title,width in [('port','포트',95),('usb','USB 경로',185),('mac','MAC 주소',210),('loc','위치코드',180),('state','상태',220)]:
            self.table.heading(name,text=title)
            self.table.column(name,width=width,stretch=(name=='state'))
        scroll=ttk.Scrollbar(boardbox,orient='vertical',command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        self.table.pack(side='left',fill='both',expand=True)
        scroll.pack(side='left',fill='y')
        self.table.bind('<<TreeviewSelect>>',self.select_board)

        actionbox = ttk.Frame(board_region);actionbox.pack(fill='x',pady=5)
        self.btn_run=ttk.Button(actionbox,text='컴파일 + 병렬 업로드 + 위치 저장',command=self.start_all)
        self.btn_run.pack(side='left')
        self.btn_retry=ttk.Button(actionbox,text='선택 보드 NVS 재설정',command=self.retry_config)
        self.btn_retry.pack(side='left',padx=6)
        self.btn_ota=ttk.Button(actionbox,text='OTA 관리 (최대 200대)'  ,command=self.open_ota)
        self.btn_ota.pack(side='left',padx=6)
        ttk.Button(actionbox,text='결과 폴더 열기',command=self.open_results).pack(side='right')
        self.progress=ttk.Progressbar(board_region,maximum=100,mode='determinate')
        self.progress.pack(fill='x',pady=(2,4))
        ttk.Label(board_region,textvariable=self.status_line).pack(anchor='w')
        logbox = ttk.LabelFrame(self.main_log_split, text='실행 로그 (실패 원인 포함)', padding=5)
        self.main_log_split.add(logbox, weight=2)
        logbar = ttk.Frame(logbox)
        logbar.pack(fill='x', pady=(0,3))
        ttk.Label(logbar,text='↕ 위쪽 경계선 드래그로 크기 조절 · 휠/세로·가로 스크롤').pack(side='left')
        ttk.Button(logbar,text='로그 별도 창',command=self.open_log_popup).pack(side='right')
        self.log_widget = create_scrollable_log(logbox, font=('Consolas',9) if sys.platform=='win32' else ('TkFixedFont',9))
        self.after(120, lambda: position_initial_log_sash(self.main_log_split, 0.49))

    def log(self,message):
        line = f'[{datetime.now():%H:%M:%S}] {message}'
        append_log_line(self.log_widget, line)
        if self.log_popup is not None and self.log_popup.winfo_exists():
            self.log_popup.append(line)

    def open_log_popup(self):
        if self.log_popup is not None and self.log_popup.winfo_exists():
            self.log_popup.lift()
            self.log_popup.focus_set()
            return
        self.log_popup = FloatingLog(self, self.log_widget, title='E-Rack USB 업로드 실행 로그 · v15 Wi-Fi OTA')

    def post(self,tag,*values): self.ev.put((tag,values))

    def set_busy(self,flag):
        self.busy = flag
        for btn in (self.btn_browse,self.btn_compile,self.btn_extra,self.btn_check,self.btn_install,self.btn_scan,self.btn_assign,self.btn_apply,self.btn_run,self.btn_retry,self.btn_ota,self.btn_code_wifi,self.btn_broker_read,self.btn_usb_diag,self.recovery_check,self.btn_flash_diag,self.btn_fast,self.btn_safe,self.btn_cli,self.btn_cli_default,self.btn_auto_headers,self.source_entry,self.cli_entry,self.extra_entry):
            btn.configure(state='disabled' if flag else 'normal')
        for combo in (self.mode_combo,self.baud_combo,*self.timeout_combos,*self.advanced_combos):
            combo.configure(state='disabled' if flag else 'readonly')

    def fast_usb_preset(self):
        if self.busy:return
        # Explicit opt-in: previously unstable boards must keep the safe mode.
        self.upload_mode.set('Standard');self.baud.set('460800')
        self.compression.set('ON');self.chunk_kib.set('0')
        self.log('고속 프리셋: Standard / 460800 / 압축 ON / 분할 OFF. 정상 보드 1대 먼저 검증하세요.')

    def safe_usb_preset(self):
        if self.busy:return
        self.upload_mode.set('Compatibility');self.baud.set('115200')
        self.compression.set('Default');self.chunk_kib.set('0')
        self.log('안정 프리셋: Compatibility / 115200 / 기본 압축 / 분할 OFF')

    def browse(self):
        path = filedialog.askopenfilename(title='Arduino 스케치 또는 ESP32-S3 BIN 선택',
                   filetypes=[('Arduino/BIN','*.ino *.bin'),('모든 파일','*.*')])
        if path:
            self.firmware_path.set(path)
            self.image = None
            self.image_source = None
            self.image_part_hashes = None
            self.log('선택 파일: '+path)
            self.log('추가 헤더 자동 선택: '+(self.extra_source_dir.get() or '(없음)'))
            self.load_code_wifi(auto_apply=True)
            self.read_source_broker()

    def refresh_wifi_labels(self, *_):
        self.source_wifi_info.set(
            f'SSID: {self.code_wifi.ssid if self.code_wifi.ssid is not None else "코드에서 확인 불가"}'
            f'  |  비밀번호: {safe_password_summary(self.code_wifi.password, self.show_password.get())}'
        )
        ssid=self.wifi_ssid.get()
        password=self.wifi_pass.get()
        self.effective_wifi_info.set(
            f'이번 USB 업로드 NVS 적용값 → SSID: {ssid or "(미입력)"}'
            f'  |  비밀번호: {safe_password_summary(password, self.show_password.get())}'
        )

    def toggle_wifi_password(self):
        self.wifi_pass_entry.configure(show='' if self.show_password.get() else '●')
        self.refresh_wifi_labels()

    def load_code_wifi(self, auto_apply=False):
        path=Path(self.firmware_path.get().strip())
        try:
            values=read_code_wifi(path)
        except (OSError, UnicodeError) as exc:
            self.code_wifi=WifiCodeDefaults(None, None)
            self.log(f'선택 INO Wi-Fi 기본값 확인 실패: {exc}')
        else:
            self.code_wifi=values
        if auto_apply:
            # Selecting a new source must never silently retain an old source's
            # credentials. Unrecognized values remain empty, requiring input.
            self.wifi_ssid.set(self.code_wifi.ssid if self.code_wifi.ssid is not None else '')
            self.wifi_pass.set(self.code_wifi.password if self.code_wifi.password is not None else '')
            if path.suffix.lower()=='.ino':
                self.log('선택 INO의 Wi-Fi 기본값을 GUI에 불러왔습니다. 비밀번호는 로그에 출력하지 않습니다.')
        self.refresh_wifi_labels()

    def apply_code_wifi(self):
        if self.code_wifi.ssid is None:
            messagebox.showwarning('코드 Wi-Fi 확인 불가',
                                   '선택한 .ino에서 WIFI_SSID의 문자열 기본값을 찾지 못했습니다. 직접 입력하세요.')
            return
        if self.wifi_ssid.get()!=self.code_wifi.ssid or self.wifi_pass.get()!=(self.code_wifi.password or ''):
            if not messagebox.askyesno('코드값 다시 적용',
                    '현재 GUI의 Wi-Fi 입력값을 선택한 .ino의 기본값으로 바꿀까요?\n'
                    '※ 이 동작만으로 연결된 보드 설정은 바뀌지 않습니다.'):
                return
        self.wifi_ssid.set(self.code_wifi.ssid)
        self.wifi_pass.set(self.code_wifi.password if self.code_wifi.password is not None else '')
        self.refresh_wifi_labels()
        self.log('선택 INO Wi-Fi 기본값을 입력란에 다시 적용했습니다. 비밀번호는 출력하지 않습니다.')

    def refresh_broker_labels(self, *_):
        ip = self.broker_ip.get().strip() or '(미입력)'
        port = self.broker_port.get().strip() or '(미입력)'
        self.effective_broker_info.set(f'이번 업로드 NVS 적용값 → WCS Broker: {ip}:{port}')

    def read_source_broker(self, auto_apply=True, confirm=False):
        """Read fallback defaults from the currently selected INO, not device NVS.

        NVS may override sketch defaults at runtime. On source selection both
        the visible source preview and upload edit fields are refreshed. A manual
        re-apply never overwrites edits without a confirmation.
        """
        path = Path(self.firmware_path.get().strip())
        if path.suffix.lower() != '.ino' or not path.is_file():
            self.source_broker_info.set('INO 아님 — 코드 기본값 확인 불가')
            self.log('INO 파일이 아니므로 WCS Broker 기본값을 읽을 수 없습니다. 업로드용 값을 직접 확인하세요.')
            return
        try:
            values = source_broker_values(path)
        except (OSError, UnicodeError) as exc:
            self.source_broker_info.set('파일 읽기 실패')
            self.log(f'선택 INO WCS Broker 기본값 확인 실패: {exc}')
            return
        ip = values.get('wcs_preferences_default') or values.get('wcs_initial')
        port = values.get('wcs_port_preferences_default') or values.get('wcs_port_initial')
        old_ip = self.broker_ip.get().strip()
        old_port = self.broker_port.get().strip()
        self.source_broker_info.set(
            f'IP: {ip or "코드에서 확인 불가"}  |  Port: {port or "코드에서 확인 불가"}'
        )
        self.log('선택 INO의 WCS Broker: '
                 f'IP={ip or "미발견"}, Port={port or "미발견"} (코드 기본값; 실제 보드 NVS 아님)')
        if values.get('wcs_initial') and values.get('wcs_preferences_default') \
                and values['wcs_initial'] != values['wcs_preferences_default']:
            self.log('주의: WCS 전역 초기 IP와 Preferences 기본 IP가 다릅니다. Preferences 기본값을 우선 표시합니다.')
        if values.get('wcs_port_initial') and values.get('wcs_port_preferences_default') \
                and values['wcs_port_initial'] != values['wcs_port_preferences_default']:
            self.log('주의: WCS 포트 초기값과 Preferences 기본값이 다릅니다. Preferences 기본값을 우선 표시합니다.')
        if values.get('legacy_mqtt') and ip and values['legacy_mqtt'] != ip:
            self.log(f'참고: MQTT_BROKER={values["legacy_mqtt"]}는 기존 모드 주소이며 WCS 기본 IP와 다릅니다.')
        if auto_apply:
            if confirm and ((ip is not None and old_ip != ip) or (port is not None and old_port != port)):
                if not messagebox.askyesno('INO WCS Broker 기본값 다시 적용',
                        'GUI에서 직접 수정한 Broker IP/Port를 선택 INO의 기본값으로 바꿀까요?\n'
                        '이 동작만으로 연결된 보드의 NVS는 변경되지 않습니다.'):
                    return
            # On a new source, never silently retain settings from a previous
            # firmware. An unrecognized value stays blank and must be entered.
            self.broker_ip.set(ip or '')
            self.broker_port.set(port or '')
            self.log('선택 INO WCS Broker 기본값을 GUI 입력란에 적용했습니다. 최종 NVS 적용값을 확인하세요.')
        self.refresh_broker_labels()

    def validate_broker_ui(self):
        raw_port=self.broker_port.get().strip()
        if not raw_port.isdecimal():
            raise ValueError('WCS Broker Port에는 1~65535 사이 숫자를 입력하세요.')
        return validate_broker(self.broker_ip.get().strip(), int(raw_port))

    def auto_headers(self, *_):
        # A new sketch must never silently inherit another sketch's manual folder.
        self.extra_source_dir.set(default_headers(self.firmware_path.get(), EXAMPLE.parent))
        self.image = None
        self.image_source = None
        self.image_part_hashes = None

    def reset_headers(self):
        self.auto_headers()
        self.log('추가 헤더 자동 선택: '+(self.extra_source_dir.get() or '(없음)'))

    def reset_cli(self):
        self.cli_path.set(default_cli(BASE))
        self.image = None
        self.image_source = None
        self.log('Arduino CLI 자동 선택: '+self.cli_path.get())

    def browse_extra(self):
        path = filedialog.askdirectory(title='ErackMqtt311.h / .cpp가 들어있는 폴더 선택')
        if path:
            self.extra_source_dir.set(path)
            self.image = None
            self.image_source = None
            self.log('추가 헤더 폴더: ' + path)

    def current_extra(self):
        path = self.extra_source_dir.get().strip()
        source=Path(self.firmware_path.get().strip())
        if source.suffix.lower() != '.ino': return None
        if path:
            extra = Path(path)
            # The compiler already reads adjacent headers. Avoid staging twice.
            return None if extra.resolve() == source.parent.resolve() else extra
        return None

    def run_dependency_check(self, install: bool):
        sketch = Path(self.firmware_path.get().strip())
        if sketch.suffix.lower() != '.ino':
            raise ValueError('라이브러리 검사는 .ino 스케치에만 적용됩니다.')
        report = check_dependencies(sketch, self.cli_path.get().strip(),
            self.fqbn.get().strip(), self.current_extra(),
            log=lambda msg:self.post('log', msg))
        if install and report.installable:
            install_known_missing(report, log=lambda msg:self.post('log', msg))
        save_report(report, DEP_REPORT)
        self.post('log', f'의존성 보고서 저장: {DEP_REPORT}')
        self.post('log', report.summary())
        return report

    def start_dependency_check(self, install):
        if self.busy:return
        self.set_busy(True)
        self.status_line.set('Arduino 라이브러리 경로 및 의존성 진단 중...')
        def work():
            try:
                report=self.run_dependency_check(install)
                self.post('dep_report', report.as_text())
            except Exception as exc:
                self.post('error', '의존성 검사 오류: ' + str(exc))
        threading.Thread(target=work, daemon=True).start()

    def show_dep_report(self, content):
        dlg=tk.Toplevel(self)
        dlg.title('Arduino 의존성 및 경로 진단')
        dlg.geometry('890x680')
        frame=ttk.Frame(dlg,padding=12);frame.pack(fill='both',expand=True)
        ttk.Label(frame,text='라이브러리 의존성 점검 결과',font=self.title_font).pack(anchor='w')
        ttk.Label(frame,text='설치 위치 차이, 누락 헤더, 자동 설치 결과를 확인하세요.').pack(anchor='w',pady=(2,8))
        text_widget=tk.Text(frame,wrap='word',font=('Consolas',10))
        sb=ttk.Scrollbar(frame,command=text_widget.yview,orient='vertical')
        text_widget.configure(yscrollcommand=sb.set)
        text_widget.pack(side='left',fill='both',expand=True)
        sb.pack(side='left',fill='y')
        text_widget.insert('1.0',content)
        text_widget.configure(state='disabled')

    def browse_cli(self):
        path = filedialog.askopenfilename(title='arduino-cli 실행 파일',
                    filetypes=[('Executable','*.exe'),('모든 파일','*.*')])
        if path: self.cli_path.set(path)

    def validate_rack(self):
        rack = self.rack_code.get().strip().upper()
        erack = self.erack_id.get().strip().upper()
        if not validate_id(rack) or not validate_id(erack):
            raise ValueError('E-Rack ID와 랙 코드는 영문 대문자/숫자/-/_만 사용하세요.')
        floors,columns = int(self.floors.get()),int(self.columns.get())
        locations = make_locations(rack,floors,columns)
        if len(locations) > 20:
            raise ValueError('한 번에 최대 20셀을 설정할 수 있습니다. 층·열을 나누어 작업하세요.')
        concurrency=int(self.concurrency.get()); baud=int(self.baud.get())
        if not 1 <= concurrency <= 20: raise ValueError('동시 처리 수는 1~20 사이입니다.')
        if baud not in advanced.BAUD_CHOICES:
            raise ValueError('지원하는 Baud Rate를 선택하세요.')
        return erack,rack,locations,concurrency,baud

    def select_board(self,_=None):
        item=self.table.selection()
        if item and item[0] in self.boards:
            self.place_value.set(self.boards[item[0]].location_code or '(미할당)')

    def paint(self):
        self.table.delete(*self.table.get_children())
        sorted_boards=sorted(self.boards.values(),key=lambda b:(natural_key(b.usb_path or b.port),natural_key(b.port)))
        for b in sorted_boards:
            self.table.insert('','end',iid=b.mac,
                values=(b.port,b.usb_path or '-',b.mac,b.location_code or '(미할당)',b.status))
        try: self.location_combo.configure(values=['(미할당)'] + self.validate_rack()[2])
        except (ValueError,TypeError): pass

    def auto_assign(self):
        try: _,_,locations,_,_=self.validate_rack()
        except Exception as e: messagebox.showerror('랙 설정 오류',str(e)); return
        sorted_boards=sorted(self.boards.values(),key=lambda b:(natural_key(b.usb_path or b.port),natural_key(b.port)))
        for i,b in enumerate(sorted_boards):
            b.location_code = locations[i] if i < len(locations) else ''
            b.status = '위치 확인 필요' if b.location_code else '미할당'
        self.paint()
        self.log(f'{min(len(sorted_boards),len(locations))}개에 위치 할당. 포트 순서는 물리적 위치를 보장하지 않습니다.')

    def manual_assign(self):
        item=self.table.selection()
        if not item: messagebox.showinfo('선택','먼저 보드를 선택하세요.');return
        loc=self.place_value.get()
        if loc=='(미할당)': loc=''
        try: possible=self.validate_rack()[2]
        except Exception as e: messagebox.showerror('입력 오류',str(e));return
        if loc and loc not in possible: messagebox.showerror('입력 오류','정의된 랙 위치에서 선택하세요.');return
        self.boards[item[0]].location_code = loc
        self.boards[item[0]].status = '위치 확인 필요' if loc else '미할당'
        self.paint()
        self.table.selection_set(item[0]);self.table.see(item[0])

    def usb_timeouts(self):
        return UsbTimeouts(*(int(v.get()) for v in self.usb_timeout_vars))

    def advanced_settings(self):
        return advanced.Advanced(self.compression.get(),int(self.chunk_kib.get()),self.esptool_version.get())

    def start_flash_diag(self):
        if self.busy:return
        item=self.table.selection()
        if not item:messagebox.showinfo('선택','Flash ID를 조회할 보드를 선택하세요.');return
        try: settings=self.usb_timeouts(); options=self.advanced_settings().check()
        except Exception as e:messagebox.showerror('설정 오류',str(e));return
        board=Board(**vars(self.boards[item[0]]))
        if not messagebox.askyesno('Flash 진단',f'{board.port} / {board.mac}의 Flash ID 및 용량을 읽습니다. Flash는 수정하지 않지만 보드를 ROM으로 재부팅합니다. 완료 후 수동 RESET이 필요합니다. 계속할까요?'):return
        self.set_busy(True)
        self.status_line.set('Flash ID 및 실제 용량 조회 중...')
        def work():
            try:
                with advanced.job(options),usb_job(settings,lambda text:self.post('usb_log',text),board.mac):
                    output=diagnose_flash(board,lambda text:self.post('usb_log',text))
                self.post('flash_diag_done',output)
            except Exception as e:self.post('error',f'Flash 진단 실패: {e}')
        threading.Thread(target=work,daemon=True).start()

    def start_usb_diagnostics(self):
        if self.busy:return
        self.set_busy(True)
        self.status_line.set('Windows USB/PnP 장치 진단 중...')
        def work():
            try:
                rows,warning=device_health.inventory()
                self.post('usb_log',f'Windows USB/PnP 진단: 관리자 권한={device_health.is_admin()} / 현재 Ports 장치 {len(rows)}개')
                if warning:self.post('usb_log','드라이버 정보 일부 조회 실패: '+warning)
                for d in rows:self.post('usb_log',d.describe())
                # Compare present PnP entries against pySerial enumeration; no port is opened.
                from erack_core import list_serial_devices
                for p in list_serial_devices():
                    d=device_health.unique_port(rows,p.device)
                    self.post('usb_log',f'pySerial {p.device}: {p.description} / USB 경로={p.location} / PnP={d.status if d else "미확인 또는 중복"}')
                self.post('usb_diag_done',rows,warning)
            except Exception as e:self.post('error',f'USB/PnP 진단 실패: {e}')
        threading.Thread(target=work,daemon=True).start()

    def show_usb_diagnostics(self,rows,warning):
        win=tk.Toplevel(self); win.title('USB / CP210x 장치 진단'); win.geometry('1000x440');win.transient(self)
        # Modal to prevent a separate upload from starting during manual recovery.
        win.grab_set()
        ttk.Label(win,text='현재 Windows Ports 장치 (물리 전압/신호 품질은 측정하지 않음)').pack(anchor='w',padx=12,pady=8)
        tree=ttk.Treeview(win,columns=('port','name','status','problem','driver'),show='headings',selectmode='browse')
        for key,label,width in [('port','포트',75),('name','장치',365),('status','상태',80),('problem','PnP 문제',150),('driver','드라이버 버전',150)]:
            tree.heading(key,text=label);tree.column(key,width=width)
        tree.pack(fill='both',expand=True,padx=12,pady=6)
        for i,d in enumerate(rows):tree.insert('', 'end', iid=str(i),values=(d.port,d.name,d.status,d.problem,d.driver))
        ttk.Label(win,text=f'관리자 권한: {"있음" if device_health.is_admin() else "없음"} | CP210x만 재시작 가능 | 상세 정보는 USB 로그에 저장').pack(anchor='w',padx=12)
        if warning:ttk.Label(win,text='드라이버 정보 일부 미확인',foreground='#995c00').pack(anchor='w',padx=12)
        def restart_selected():
            sel=tree.selection()
            if not sel:messagebox.showinfo('선택','재시작할 CP210x 포트를 선택하세요.',parent=win);return
            target=rows[int(sel[0])]
            if not target.cp210x or not target.port:messagebox.showwarning('대상 제한','CP210x USB UART 포트만 재시작할 수 있습니다.',parent=win);return
            if not device_health.is_admin():messagebox.showwarning('권한 필요','프로그램을 관리자 권한으로 다시 실행하거나 USB 케이블을 직접 재연결하세요.',parent=win);return
            if not messagebox.askyesno('CP210x 장치 재시작 승인',target.describe()+'\n\n이 장치의 USB 통신이 일시 중단됩니다. 선택 장치만 재시작할까요? 펌웨어 쓰기는 실행하지 않습니다.',parent=win):return
            win.destroy();self.set_busy(True);self.status_line.set('선택 CP210x 장치 재시작 중...')
            def work():
                try:
                    ready=device_health.restart_device(target,lambda msg:self.post('usb_log',msg))
                    self.post('usb_restart_done',ready)
                except Exception as e:self.post('error',f'CP210x 장치 재시작 실패: {e}')
            threading.Thread(target=work,daemon=True).start()
        buttons=ttk.Frame(win);buttons.pack(fill='x',padx=12,pady=10)
        ttk.Button(buttons,text='선택 CP210x 재시작',command=restart_selected).pack(side='left')
        ttk.Button(buttons,text='닫기',command=win.destroy).pack(side='right')

    def start_scan(self):
        if self.busy: return
        try: self.validate_rack(); settings=self.usb_timeouts(); options=self.advanced_settings().check()
        except Exception as e: messagebox.showerror('랙 설정 오류',str(e));return
        if self.boards and not messagebox.askyesno('재검색','기존 매핑을 MAC 기준으로 보존하며 재검색할까요?'): return
        self.set_busy(True)
        self.log('USB 포트를 검색하고 ESP32-S3 MAC 주소를 조회합니다.')
        self.status_line.set('USB 검색 중...')
        previous={mac:b.location_code for mac,b in self.boards.items()}
        self.boards={}
        def work():
            try:
                def found(b):
                    b.location_code=previous.get(b.mac,'')
                    self.post('scanned',b)
                with advanced.job(options),usb_job(settings,lambda text:self.post('usb_log',text),'검색'):
                    discover_boards(lambda text:self.post('usb_log',text),found)
                self.post('scan_done')
            except Exception as e: self.post('error',f'USB 검색 실패: {e}')
        threading.Thread(target=work,daemon=True).start()

    def prepare_image(self):
        path=Path(self.firmware_path.get().strip())
        if not path.is_file(): raise ValueError('파일이 존재하지 않습니다: '+str(path))
        extra = self.current_extra()
        # Cache key contains actual source/config selections so a changed
        # header, sketch, FQBN or extra directory never reuses a stale BIN.
        inputs = [path]
        if path.suffix.lower() == '.ino':
            inputs += [p for p in path.parent.rglob('*') if p.is_file() and p.suffix.lower() in ('.ino','.h','.hpp','.c','.cpp')]
            if extra and extra.is_dir():
                inputs += [p for p in extra.rglob('*') if p.is_file() and p.suffix.lower() in ('.h','.hpp','.c','.cpp')]
        input_versions = tuple(sorted((str(p.resolve()), sha256_file(p)) for p in set(inputs)))
        self.post('log',f'실제 선택한 소스: {path.resolve()}')
        self.post('log',f'원본 SHA256: {sha256_file(path)}')
        cache_key = (str(path.resolve()), self.enable_ota.get(), self.firmware_version.get().strip(), self.fqbn.get().strip(),
                     self.cli_path.get().strip(), str(extra or ''), input_versions)
        if self.image and self.image_source==cache_key:
            live_parts=tuple((off,str(part.resolve()),sha256_file(part)) for off,part in self.image.parts if part.is_file())
            if self.image_part_hashes==live_parts and len(live_parts)==len(self.image.parts):
                self.post('log','선택 소스와 BIN SHA256이 이전 컴파일과 동일해 검증된 결과를 재사용합니다.')
                if path.suffix.lower()=='.ino' and self.enable_ota.get():
                    self.save_compiled_ota_bin(self.image, path)
                return self.image
            self.post('log','캐시된 BIN 파일이 없어 다시 컴파일합니다.')
        if path.suffix.lower()=='.ino' and self.enable_ota.get():
            validate_version(self.firmware_version.get())
        if path.suffix.lower()=='.ino':
            source_text=path.read_text(encoding='utf-8-sig')
            # The factory NVS injection is specific to this E-Rack firmware contract.
            if not all(key in source_text for key in ('rackui','wcsBroker','wcsLoc','wcsRack','wcsPort')):
                raise RuntimeError('선택한 .ino에서 E-Rack WCS 설정 키를 확인할 수 없습니다. '
                                   '다른 펌웨어를 실수로 선택하지 않았는지 확인하세요.')
            self.post('log','컴파일 전 의존성 검사 중...')
            report=self.run_dependency_check(self.auto_install_libs.get())
            if report.install_errors:
                raise RuntimeError('자동 설치 실패: ' + ' | '.join(report.install_errors) +
                                   f'\n진단 보고서: {DEP_REPORT}')
            if report.installable:
                raise RuntimeError('설치되지 않은 공식 라이브러리: ' +
                    ', '.join(sorted(set(report.installable.values()))) +
                    f'\nGUI의 「누락 라이브러리 자동 설치」를 누르세요. 보고서: {DEP_REPORT}')
            if report.missing_custom:
                raise RuntimeError('프로젝트 헤더 파일 누락: ' + ', '.join(report.missing_custom) +
                    '\n원본 스케치와 같은 폴더에 파일을 놓거나, GUI의 「추가 헤더 폴더」로 지정하세요.' +
                    f'\n진단 보고서: {DEP_REPORT}')
            values = source_broker_values(path)
            self.post('log', 'INO broker defaults: '+', '.join(f'{k}={v}' for k,v in values.items()))
            self.post('log', f'※ 최종 WCS MQTT broker는 GUI의 IP/Port를 NVS에 직접 저장합니다.')
            _, repair_needed = repair_known_serial_literal(path.read_text(encoding='utf-8-sig'))
            if repair_needed:
                self.post('log','알려진 5891~5892행 문자열 오류를 임시 컴파일 사본에서 자동 수정합니다. 원본 .ino는 변경하지 않습니다.')
            self.post('log','Arduino CLI로 펌웨어 1회 컴파일 중...')
            build_dir=OUT/'build'/path.stem
            try:
                img=compile_sketch(path,self.fqbn.get().strip(),self.cli_path.get().strip(),build_dir,
                                   extra_source_dir=extra, enable_ota=self.enable_ota.get(),firmware_version=self.firmware_version.get().strip())
            except RuntimeError as exc:
                if 'PubSubClient.h' in str(exc):
                    raise RuntimeError(str(exc) +
                        '\n\nPubSubClient가 설치되어도 이 오류가 계속되면 Arduino IDE의 스케치북과 '
                        f'CLI의 스케치북 경로({report.config_user})가 서로 다른지 확인하세요. '
                        f'의존성 보고서: {DEP_REPORT}') from exc
                raise
        else:
            img=find_flash_image(path)
        self.image=img; self.image_source=cache_key
        self.image_part_hashes=tuple((off,str(part.resolve()),sha256_file(part)) for off,part in img.parts)
        self.post('log',f'펌웨어 준비 완료: {img.description}, 파트 {len(img.parts)}개')
        for offset, part in img.parts:
            self.post('log',f'  BIN {hex(offset)} {part.name} SHA256 {sha256_file(part)[:16]}')
        if path.suffix.lower()=='.ino':
            self.post('log',f'소스/빌드 증명서: {OUT / "build" / path.stem / "firmware_provenance.json"}')
            if self.enable_ota.get():
                self.save_compiled_ota_bin(img, path)
        return img

    def save_compiled_ota_bin(self, image, source: Path):
        """Archive the actual compiled application with version + SHA, never overwrite."""
        candidates=[Path(part) for off,part in image.parts
                    if off==0x10000 and Path(part).name.endswith('.ino.bin')]
        if len(candidates)!=1:
            raise RuntimeError('OTA용 앱 .ino.bin이 없어 버전별 보관을 할 수 없습니다.')
        version=validate_version(self.firmware_version.get().strip())
        proven=OUT/'build'/source.stem/'firmware_provenance.json'
        archived=archive_image(candidates[0],OTA_BIN_DIR,version,source=source,
                               fqbn=self.fqbn.get().strip(),provenance=proven)
        self.archived_bin=archived
        self.post('log','버전별 OTA BIN 저장/검증: '+archived['path'])
        self.post('log',f"OTA 버전: {version} / SHA256: {archived['sha256']} / 바이트: {archived['size']}")
        return archived

    def start_compile(self):
        if self.busy: return
        self.set_busy(True)
        self.status_line.set('펌웨어 컴파일 중...')
        def work():
            try:self.prepare_image();self.post('compile_done')
            except Exception as e:self.post('error',f'컴파일/펌웨어 준비 실패: {e}')
        threading.Thread(target=work,daemon=True).start()

    def start_all(self):
        if self.busy:return
        try:
            erack,rack,locs,concurrency,baud=self.validate_rack()
            upload_mode=validate_mode(self.upload_mode.get())
            settings=self.usb_timeouts()
            options=self.advanced_settings().check()
            recovery_enabled=self.auto_device_recovery.get()
            if recovery_enabled and concurrency!=1:raise ValueError("CP210x 자동 장치 재시작을 사용할 때 동시 처리를 1로 설정하세요.")
            if recovery_enabled and not device_health.is_admin():raise ValueError("CP210x 자동 재시작에는 관리자 권한이 필요합니다. 관리자 권한으로 다시 실행하거나 자동 재시작을 해제하세요.")
            broker,broker_port=self.validate_broker_ui()
            ssid,password=check_wifi(self.wifi_ssid.get(),self.wifi_pass.get())
            chosen_file=Path(self.firmware_path.get().strip()).resolve()
            if not chosen_file.is_file(): raise ValueError('선택한 펌웨어 파일을 찾을 수 없습니다.')
            chosen_sha=sha256_file(chosen_file)
            jobs=[Board(**vars(b)) for b in self.boards.values() if b.location_code]
            if not jobs: raise ValueError('검색된 보드에 위치를 할당하세요.')
            if len(jobs)>len(locs):raise ValueError('보드 수가 셀 개수를 초과합니다.')
            if len({b.location_code for b in jobs})!=len(jobs):
                raise ValueError('서로 다른 보드에 동일한 위치코드가 중복 할당되어 있습니다.')
            if len({b.mac for b in jobs})!=len(jobs):raise ValueError('MAC이 중복되었습니다.')
            errors=registry_conflicts(REGISTRY,[(b.mac,b.location_code) for b in jobs],self.reassign.get(),
                                      erack_id=erack,registry_records=self.device_registry.all_records())
            if errors: raise ValueError('기존 등록 충돌. 재배치가 의도된 경우에만 변경 허용을 켜세요.\n'+'\n'.join(errors[:8]))
        except Exception as e: messagebox.showerror('업로드 전 확인',str(e));return
        summary=(f'실제 선택 파일: {chosen_file}\nSHA256: {chosen_sha[:24]}...\n'
                 f'WCS MQTT Broker (NVS 저장): {broker}:{broker_port}\n펌웨어 버전: {self.firmware_version.get()}\nWi-Fi SSID (NVS 저장): {ssid} / 비밀번호: 설정됨 ({len(password)}글자)\nE-Rack: {erack}\n'
                 f'USB 업로드: {MODE_LABELS[upload_mode]} / {baud} baud (실패 시 자동 하향)\n'
                 f'USB Timeout: {settings.summary()}\nUSB 고급: {options.summary()}\n'
                 f'CP210x 장치 자동 재시작 승인: {"사용 (실패 시 MAC 확인 장치만 1회)" if recovery_enabled else "미사용"}\n'
                 f'할당 보드: {len(jobs)}개 (동시 {concurrency}개)\n\n'+
                 '\n'.join(f'{b.port}  {b.mac}  →  {b.location_code}' for b in sorted(jobs,key=lambda x:x.location_code)))
        if not messagebox.askyesno('보드별 물리 위치 확인',summary+'\n\n위치/MAC을 확인하세요. 공장 NVS 파티션 전체를 새로 기록하므로 기존 Wi-Fi/환경설정이 지워집니다. 계속할까요?'):return
        if self.reassign.get() and not messagebox.askyesno('재등록 확인','기존 등록값 변경을 허용했습니다. 실제 장비 위치를 다시 확인하셨나요?'):return
        self.batch_meta={'source':str(chosen_file),'sha256':chosen_sha,
                         'broker':broker,'broker_port':broker_port,'wifi_ssid':ssid}
        self.log(f'업로드 대상 실제 원본: {chosen_file}, SHA256={chosen_sha}')
        self.log(f'WCS Broker NVS: {broker}:{broker_port}')
        self.log(f'USB 모드: {MODE_LABELS[upload_mode]} / 시작 Baud: {baud}')
        self.log(f'USB Timeout: {settings.summary()}')
        self.log(f'USB 고급: {options.summary()}')
        self.set_busy(True)
        self.job_total=len(jobs);self.job_done=0;self.job_good=0
        self.progress.configure(value=0,maximum=self.job_total)
        self.status_line.set('펌웨어 컴파일/준비 중...')
        def work():
            try:
                image=self.prepare_image()
                if sha256_file(chosen_file)!=chosen_sha:
                    raise RuntimeError('확인창 이후 선택한 .ino가 변경되었습니다. 업로드를 취소했습니다.')
                if self.image_part_hashes != tuple((off,str(part.resolve()),sha256_file(part)) for off,part in image.parts):
                    raise RuntimeError('컴파일된 BIN 파일 내용이 변경되었습니다. 업로드를 취소합니다.')
                get_nvs_partition(image)  # Abort the whole batch if the image has no NVS.
                if len(image.parts)==1 and image.parts[0][1].stat().st_size>6*1024*1024:
                    self.post('log','주의: 병합 BIN이 커서 업로드 시간이 오래 걸리고 NVS 영역도 덮어쓸 수 있습니다.')
                with ThreadPoolExecutor(max_workers=min(concurrency,len(jobs))) as pool:
                    futures={pool.submit(self.process_board,b,erack,baud,image,broker,broker_port,ssid,password,upload_mode,settings,recovery_enabled,options):b for b in jobs}
                    for task in as_completed(futures):
                        try: self.post('result',task.result())
                        except Exception as e:
                            b=futures[task]
                            self.post('result',Result(b,erack,'실패',str(e)))
                self.post('job_done')
            except Exception as e:self.post('error',f'업로드 시작 실패: {e}')
        threading.Thread(target=work,daemon=True).start()

    def record_verified_usb(self, board, erack, broker, broker_port):
        old=self.device_registry.mark_active(board.mac,erack,board.location_code,broker,broker_port)
        key=f'{erack}/{board.location_code}'
        try:
            self.inventory_prefs.record_usb_assignment(key,board.mac,old,self.device_registry.all_active())
            self.post('log',f'USB 등록 확인: {key} · MAC {board.mac} · 이전 ID 보류 정리 (MQTT 미확인)')
        except (OSError,ValueError) as exc:
            # Flash was already verified; report metadata failure separately.
            self.post('log',f'USB 기록 성공 / OTA 목록 정보 저장 실패: {exc}')

    def process_board(self,board,erack,baud,image,broker,broker_port,ssid,password,upload_mode='Standard',settings=None,recovery_enabled=False,options=None):
        try:
            settings=settings or UsbTimeouts()
            self.post('board_state',board.mac,'개별 NVS 이미지 생성 중')
            nvs_offset,nvs_size=get_nvs_partition(image)
            secret=''  # Document WCS OTA contract does not use the legacy private HMAC key
            with tempfile.TemporaryDirectory(prefix='erack_factory_') as temp:
                nvs_file=make_nvs_binary(Path(temp)/'nvs.bin',erack,board.location_code,nvs_size,broker,broker_port,ssid,password,secret)
                self.post('board_state',board.mac,'펌웨어 + 위치 기록 중')
                with advanced.job(options),usb_job(settings,lambda text:self.post('usb_log',text),board.mac):
                    log=verified_flash(board,image,nvs_file,nvs_offset,baud,
                                       lambda text:self.post('usb_log',text),mode=upload_mode,timeout=settings.upload,
                                       recovery=device_health.Recovery(recovery_enabled,lambda text:self.post('usb_log',text)))
            self.record_verified_usb(board,erack,broker,broker_port)
            return Result(board,erack,'플래시 완료 (재부팅 필요)',
                          f'펌웨어 + NVS 쓰기/검증 성공; 자동 리셋 생략. 수동 재부팅 후 Wi-Fi/MQTT 동작 확인 필요. '
                          f'WCS Broker {broker}:{broker_port}. ({log[-120:]})',True,True)
        except Exception as e:
            return Result(board,erack,'업로드/설정 실패',str(e),False,False)

    def retry_config(self):
        if self.busy: return
        item=self.table.selection()
        if not item:messagebox.showinfo('선택','재설정할 보드를 선택하세요.');return
        try: erack,_,_,_,baud=self.validate_rack(); upload_mode=validate_mode(self.upload_mode.get()); settings=self.usb_timeouts(); options=self.advanced_settings().check(); broker,broker_port=self.validate_broker_ui(); ssid,password=check_wifi(self.wifi_ssid.get(),self.wifi_pass.get())
        except Exception as e: messagebox.showerror('입력 오류',str(e));return
        recovery_enabled=self.auto_device_recovery.get()
        if recovery_enabled and not device_health.is_admin():
            messagebox.showerror('권한 필요','CP210x 자동 재시작은 관리자 권한이 필요합니다.');return
        board=Board(**vars(self.boards[item[0]]))
        if not board.location_code: messagebox.showerror('설정 오류','위치부터 할당하세요.');return
        errors=registry_conflicts(REGISTRY,[(board.mac,board.location_code)],self.reassign.get(),
                                  erack_id=erack,registry_records=self.device_registry.all_records())
        if errors:messagebox.showerror('기존 등록 충돌','\n'.join(errors));return
        if not self.image:
            messagebox.showerror('펌웨어 필요','먼저 펌웨어를 컴파일해 주세요. NVS 주소는 펌웨어의 파티션 테이블에서 읽습니다.');return
        if not messagebox.askyesno('위치 저장 확인',f'{board.port} {board.mac}\n→ {erack} / {board.location_code}\nUSB 모드: {MODE_LABELS[upload_mode]} / {baud} baud\nUSB Timeout: {settings.summary()}\nUSB 고급: {options.summary()} (NVS는 분할하지 않음)\nCP210x 자동 재시작 승인: {recovery_enabled} (MAC 확인 장치만 1회)\nWCS Broker: {broker}:{broker_port}\nWi-Fi SSID: {ssid} / 비밀번호: 입력됨 ({len(password)}글자)\n\n기존 NVS 전체를 새로 기록합니다. 기존 Wi-Fi/환경설정도 삭제됩니다. 계속할까요?'):return
        self.batch_meta={'source':str(Path(self.firmware_path.get()).resolve()),
                         'sha256':sha256_file(Path(self.firmware_path.get())),
                         'broker':broker,'broker_port':broker_port,'wifi_ssid':ssid}
        self.set_busy(True)
        self.job_total=1;self.job_done=0;self.job_good=0
        self.progress.configure(value=0,maximum=1)
        image=self.image
        def work():
            try:
                nvs_offset,nvs_size=get_nvs_partition(image)
                secret=''  # Document WCS OTA contract does not use the legacy private HMAC key
                with tempfile.TemporaryDirectory(prefix='erack_factory_') as temp:
                    nvs_file=make_nvs_binary(Path(temp)/'nvs.bin',erack,board.location_code,nvs_size,broker,broker_port,ssid,password,secret)
                    with advanced.job(options),usb_job(settings,lambda text:self.post('usb_log',text),board.mac):
                        verified_flash(board,None,nvs_file,nvs_offset,baud,
                                       lambda text:self.post('usb_log',text),mode=upload_mode,timeout=settings.nvs,
                                       recovery=device_health.Recovery(recovery_enabled,lambda text:self.post('usb_log',text)))
                self.record_verified_usb(board,erack,broker,broker_port)
                self.post('result',Result(board,erack,'NVS 완료 (재부팅 필요)',
                    '개별 NVS 기록/검증 완료. 펌웨어는 재기록하지 않았습니다. 수동 재부팅 후 실제 설정 적용 확인이 필요합니다.',False,True))
            except Exception as e:
                self.post('result',Result(board,erack,'설정 실패',str(e),False,False))
            self.post('job_done')
        threading.Thread(target=work,daemon=True).start()

    def open_ota(self):
        if self.busy:
            messagebox.showwarning("USB 작업 중", "USB 컴파일/플래시 작업이 끝난 후 OTA 관리 창을 열어주세요.")
            return
        from ota_gui import OTAWindow
        OTAWindow(self)

    def open_results(self):
        OUT.mkdir(parents=True,exist_ok=True)
        try:
            if sys.platform=='win32':os.startfile(str(OUT))
            elif sys.platform=='darwin':__import__('subprocess').Popen(['open',str(OUT)])
            else: __import__('subprocess').Popen(['xdg-open',str(OUT)])
        except Exception as e: messagebox.showinfo('결과 파일',f'저장 위치: {OUT}\n{e}')

    def pump(self):
        for _ in range(100):
            try: tag,vals=self.ev.get_nowait()
            except queue.Empty:break
            if tag=='log':self.log(vals[0])
            elif tag=='usb_log':
                self.log(vals[0])
                match=re.match(r'^\[([^/]+)/([^/]+)/[^]]+\] FLASH_PROGRESS (.*)',vals[0])
                if match and match.group(1) in self.boards:
                    mac=match.group(1); detail=match.group(3)
                    self.boards[mac].status=detail
                    if self.table.exists(mac):self.table.set(mac,'state',detail)
                try:
                    OUT.mkdir(parents=True,exist_ok=True)
                    with (OUT/'usb_recovery.log').open('a',encoding='utf-8') as stream:
                        stream.write(f'[{datetime.now():%Y-%m-%d %H:%M:%S}] {vals[0]}\n')
                except OSError as exc:
                    self.log(f'USB 상세 로그 저장 실패: {exc}')
            elif tag=='flash_diag_done':
                self.set_busy(False)
                self.status_line.set('Flash ID 조회 완료 · 수동 RESET 필요')
                messagebox.showinfo('Flash ID / 용량',vals[0]+'\n\n보드 정상 동작을 위해 RESET을 누르세요.')
            elif tag=='usb_diag_done':
                self.set_busy(False)
                self.status_line.set('USB/PnP 진단 완료. 상세 로그 확인.')
                self.show_usb_diagnostics(*vals)
            elif tag=='usb_restart_done':
                self.set_busy(False)
                self.status_line.set(f'{vals[0].port} CP210x 재인식 확인. USB 보드 재검색 필요.')
                messagebox.showinfo('장치 재인식','Windows 장치 재인식 확인. USB 보드 검색을 다시 실행하세요. ESP32 MAC 및 업로드 성공은 아직 미확인입니다.')
            elif tag=='scanned':
                board=vals[0]
                if board.mac in self.boards:
                    self.log(f'중복 MAC 감지: {board.mac}, 두 포트 중 한 개 제외')
                else:
                    self.boards[board.mac]=board;self.paint()
                    self.log(f'ESP32-S3: {board.port} / {board.mac} / USB {board.usb_path}')
            elif tag=='scan_done':
                self.set_busy(False)
                self.auto_assign() if self.boards and not any(b.location_code for b in self.boards.values()) else None
                self.paint()
                self.status_line.set(f'검색 완료: {len(self.boards)}개. MAC-위치 매핑 확인 필요.')
            elif tag=='board_state':
                mac,status=vals
                if mac in self.boards:
                    self.boards[mac].status=status;self.paint()
            elif tag=='result':
                r=vals[0]
                self.job_done += 1
                self.job_good += int(r.config_ok)
                if r.board.mac in self.boards:
                    self.boards[r.board.mac].status=r.status
                    self.boards[r.board.mac].port=r.board.port
                try:
                    append_record(REGISTRY,r)
                    meta=self.batch_meta or {}
                    manifest=OUT/'erack_flash_manifest_v1_6.csv'
                    was_empty=not manifest.exists() or manifest.stat().st_size==0
                    with manifest.open('a',encoding='utf-8-sig' if was_empty else 'utf-8',newline='') as stream:
                        columns=['timestamp','mac','port','erack_id','location_code',
                                 'source_file','source_sha256','wcs_broker','wcs_port','wifi_ssid','status','detail']
                        writer=csv.DictWriter(stream,fieldnames=columns)
                        if was_empty:writer.writeheader()
                        writer.writerow({'timestamp':datetime.now().astimezone().isoformat(timespec='seconds'),
                             'mac':r.board.mac,'port':r.board.port,'erack_id':r.erack_id,
                             'location_code':r.board.location_code,'source_file':meta.get('source',''),
                             'source_sha256':meta.get('sha256',''),
                             'wcs_broker':meta.get('broker',''),'wcs_port':meta.get('broker_port',''), 'wifi_ssid':meta.get('wifi_ssid',''),
                             'status':r.status,'detail':r.detail})
                except Exception as e:self.log(f'CSV 저장 오류: {e}')
                self.paint()
                self.progress.configure(value=self.job_done)
                self.log(f'{r.board.port} / {r.board.mac} / {r.board.location_code} : {r.status} - {r.detail}')
                self.status_line.set(f'진행 {self.job_done}/{self.job_total}, 플래시 검증 성공 {self.job_good}개')
            elif tag=='dep_report':
                self.set_busy(False)
                self.status_line.set('라이브러리 진단 완료. 보고서가 저장되었습니다.')
                self.show_dep_report(vals[0])
            elif tag=='compile_done':
                self.set_busy(False)
                self.status_line.set('컴파일 성공. OTA 버전별 BIN 보관 완료. OTA 관리에서 선택 가능.' if self.enable_ota.get() else '컴파일 성공. OTA 자동 추가를 꺼서 버전별 BIN 보관은 하지 않았습니다.')
            elif tag=='job_done':
                self.set_busy(False)
                self.status_line.set(f'완료: {self.job_good}/{self.job_total}개 플래시 검증. 재부팅 후 동작 확인 필요.')
                messagebox.showinfo('USB 플래시 작업 결과',
                    f'플래시 기록/검증 성공 {self.job_good}/{self.job_total}개\n'
                    f'CSV: {REGISTRY}\n\n'
                    'ESP32-S3 내장 USB 재부팅 오류를 피하기 위해 자동 리셋을 하지 않았습니다.\n'
                    '이제 보드를 재부팅(EN/RESET 또는 전원 재인가)하고 WCS의 online / fwVersion을 확인하세요.\n'
                    '이 결과는 플래시 검증이며 Wi-Fi/MQTT 실제 동작 성공을 의미하지 않습니다.')
            elif tag=='error':
                self.log(vals[0]);self.set_busy(False);self.status_line.set('오류: '+vals[0][:150]);messagebox.showerror('오류',vals[0])
        self.after(130,self.pump)


if __name__=='__main__':
    App().mainloop()
