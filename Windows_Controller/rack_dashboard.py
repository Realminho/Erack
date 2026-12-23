# -*- coding: utf-8 -*-
"""Read-only snapshots of controller observations; no MQTT or control mutation."""
from collections import Counter, defaultdict
from tkinter import ttk, Toplevel, StringVar
from rack_layout import board_group, group_parts
from wcs_simulator import scope_contains, ALL_RACKS
from wcs_multi_controller_testable import natural_key

DISPLAY_STATES = ('EMPTY', 'INBOUNDING', 'INBOUND', 'RESERVED', 'DISABLED', 'ERROR')
SENSOR_STATES = ('OFF/OFF', 'ON/ON', 'MIXED', 'UNKNOWN')


def mode_status(app, cell=None):
    """Authorization, not a claim that each board is currently responding."""
    if cell is not None and not scope_contains(ALL_RACKS, cell):
        return '제어 제외'
    scope = app._manual_scope if app.sim.mode == 'Manual' else app.sim.scope
    authorized = scope is not None and (cell is None or scope_contains(scope, cell))
    if authorized and app.connected and app.subscriptions_ready:
        return app.sim.mode + ' 실행'
    preferred = app.sim_mode.get()
    if app._mode_resume or '일시정지' in app.sim_label.get():
        return preferred + ' 일시정지'
    return preferred + ' 대기'


def board_snapshot(app, cell):
    """One address observation, shared by dashboard and alarm recorder."""
    online = app.connected and cell.online is True
    link = 'ONLINE' if online else 'OFFLINE' if app.connected and cell.online is False else 'UNKNOWN'
    a, b = (cell.sensor_logic.sensors[i] if online else None for i in (1, 2))
    pair = 'UNKNOWN' if None in (a,b) else f'{a}/{b}' if a == b else 'MIXED'
    sensor_state = cell.sensor_state(app.connected)
    observed = cell.observed_display if online else None
    display = observed['state'] if observed else 'UNKNOWN'
    display = display if display in DISPLAY_STATES or display == 'UNKNOWN' else 'OTHER'
    # None = insufficient observation, empty string = observed without error.
    conditions = {
        'SENSOR': (cell.sensor_logic.error_code or 'ERROR') if sensor_state == 'ERROR' else '' if sensor_state not in ('UNKNOWN', 'WAIT 3s') else None,
        'DISPLAY': (observed['errorCode'] or 'ERROR') if display == 'ERROR' else '' if observed else None,
        'OTA': (cell.ota_result or cell.ota_reason or 'FAILED') if cell.ota_state == 'FAILED' or any(x in cell.ota_result for x in ('FAILED','TIMEOUT','MISMATCH','NOT MATCHED')) else '',
        'MAC': 'MAC 충돌 기록' if cell.key in app.moves.conflicted else '',
    }
    # No OTA result after restart / in-progress retry is not a successful repair.
    # MAC conflict clearing requires a fresh live, verified address report.
    if not conditions['OTA'] and not (cell.ota_result in ('CONFIG ONLINE','VERSION CONFIRMED','MOVED / CONFIG ONLINE','MOVED / VERSION CONFIRMED')):
        conditions['OTA'] = None
    if not conditions['MAC'] and not (cell.key in app.moves.live and cell.key in app.moves.macs):
        conditions['MAC'] = None
    names = {'SENSOR':'센서: ', 'DISPLAY':'DISPLAY: ', 'OTA':'최근 OTA: ', 'MAC':''}
    errors = [names[k]+v for k,v in conditions.items() if v]
    recovery=getattr(app,'_board_recovery',{}).get(cell.key,{}).get('status','') if online else ''
    return dict(key=cell.key, mode=mode_status(app,cell), link=link, pair=pair, recovery=recovery,
        s1=a or '--',s2=b or '--', sensor=sensor_state, display=display,
        rfid=observed['rfid'] if observed else '', display_at=cell.display_at, error=' / '.join(errors), conditions=conditions,
        blink=('ON' if observed['blink'] else 'OFF') if observed else '--',
        ip=(cell.wifi_ip + (' (실시간)' if online and cell.wifi_ip_live and app.moves.macs.get(cell.key)==cell.board_mac and cell.key not in app.moves.conflicted else ' (미확인)')) if cell.wifi_ip else '미보고',
        fw=cell.fw_version or '--', last=(recovery or cell.last_message or '--'))


def snapshot(app):
    groups = defaultdict(list)
    for cell in app.engine.cells.values():
        group = board_group(cell) or f'{cell.erack_id} / {cell.location} (비정규)'
        groups[group].append(board_snapshot(app,cell))
    result = {}
    for group in sorted(groups, key=natural_key):
        cells = sorted(groups[group], key=lambda r: natural_key(r['key'][1]))
        modes = {r['mode'] for r in cells}
        result[group] = dict(cells=cells, total=len(cells), mode=next(iter(modes)) if len(modes)==1 else '혼합',
            link=Counter(r['link'] for r in cells), sensor=Counter(r['pair'] for r in cells),
            display=Counter(r['display'] for r in cells), errors=sum(bool(r['error']) for r in cells))
    return result


def filter_summary(app, data):
    group = app.group_filter.get()
    rows = list(data.values()) if group == '전체' else [data[group]] if group in data else []
    mode = mode_status(app) if group == '전체' else rows[0]['mode'] if rows else '미등록'
    return f"{mode}  |  ONLINE {sum(r['link']['ONLINE'] for r in rows)}/{sum(r['total'] for r in rows)}"


def _table(parent, columns, height):
    frame = ttk.Frame(parent); frame.pack(fill='both',expand=True)
    frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1)
    tree=ttk.Treeview(frame,columns=[x[0] for x in columns],show='headings',height=height,selectmode='browse')
    for key,title,width in columns:
        tree.heading(key,text=title);tree.column(key,width=width,minwidth=55,stretch=False,anchor='w' if key in ('rack','location','mode','error','last') else 'center')
    y=ttk.Scrollbar(frame,orient='vertical',command=tree.yview);x=ttk.Scrollbar(frame,orient='horizontal',command=tree.xview)
    tree.configure(yscrollcommand=y.set,xscrollcommand=x.set)
    tree.grid(row=0,column=0,sticky='nsew');y.grid(row=0,column=1,sticky='ns');x.grid(row=1,column=0,sticky='ew')
    tree.tag_configure('error',foreground='#b91c1c');tree.tag_configure('unknown',foreground='#64748b');tree.tag_configure('online',foreground='#166534')
    return tree


def _update(tree, rows):
    """Incremental update keeps scroll and selection; stable IDs by identity."""
    old=set(tree.get_children());new=set()
    for i,(iid,values,tag) in enumerate(rows):
        new.add(iid)
        if iid not in old: tree.insert('',i,iid=iid,values=values,tags=(tag,))
        else:
            if tuple(map(str,tree.item(iid,'values'))) != tuple(map(str,values)) or tree.item(iid,'tags') != (tag,):
                tree.item(iid,values=values,tags=(tag,))
            if tree.index(iid)!=i:tree.move(iid,'',i)
    for iid in old-new:tree.delete(iid)


class RackDashboard:
    def __init__(self, app):
        self.app=app;self.data={};self.map=None
        self.win=Toplevel(app.root);self.win.title('E-Rack | 전체 랙 통합 대시보드 (조회 전용)')
        self.win.geometry('1230x720');self.win.minsize(780,480)
        self.win.protocol('WM_DELETE_WINDOW',self.close)
        self.summary=StringVar(master=self.win);self.detail_title=StringVar(master=self.win,value='전체 보드')
        self.filter=StringVar(master=self.win,value='전체')
        panel=ttk.Frame(self.win,padding=10);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text='전체 랙 실시간 상태',font=('Segoe UI',15,'bold')).pack(anchor='w')
        ttk.Label(panel,textvariable=self.summary,font=('Segoe UI',10,'bold'),wraplength=1050).pack(anchor='w',pady=6)
        ttk.Label(panel,textvariable=app.sim_label,wraplength=1050).pack(anchor='w')
        ttk.Label(panel,textvariable=app.alert_label,foreground='#b91c1c',wraplength=1050).pack(anchor='w')
        bar=ttk.Frame(panel);bar.pack(fill='x',pady=(0,4))
        ttk.Label(bar,text='보기:').pack(side='left')
        combo=ttk.Combobox(bar,textvariable=self.filter,state='readonly',values=('전체','오류 보드','OFFLINE / UNKNOWN'),width=21);combo.pack(side='left',padx=5)
        combo.bind('<<ComboboxSelected>>',lambda e:self.render_details())
        ttk.Button(bar,text='전체 보드 보기',command=self.clear_selection).pack(side='left',padx=4)
        ttk.Button(bar,text='선택 랙 메인 화면 열기',command=self.open_rack).pack(side='left',padx=4)
        ttk.Button(bar,text='전체 랙 실제 배치',command=self.open_map).pack(side='left',padx=4)
        ttk.Button(bar,text='오류 이력',command=app.open_alert_history).pack(side='left',padx=4)
        ttk.Label(bar,text='자동 갱신 0.5초').pack(side='right')
        pane=ttk.Panedwindow(panel,orient='vertical');pane.pack(fill='both',expand=True)
        top=ttk.LabelFrame(pane,text='랙별 집계 (등록 보드 기준)',padding=4);bottom=ttk.LabelFrame(pane,text='보드별 상세',padding=4)
        pane.add(top,weight=2);pane.add(bottom,weight=3)
        self.racks=_table(top,[('rack','ERX / Rack',155),('mode','모드',115),('total','등록',58),('on','ONLINE',70),('off','OFFLINE',70),('unknown','UNKNOWN',82),('empty','S OFF/OFF',85),('full','S ON/ON',85),('mix','S 혼합',68),('sunknown','S 미확인',80),('error','오류 보드',80),('display','DISPLAY 상태별 수',340)],7)
        self.racks.bind('<<TreeviewSelect>>',lambda e:self.render_details())
        self.racks.bind('<Double-1>',lambda e:self.open_rack() if self.racks.identify_row(e.y) else None)
        ttk.Label(bottom,textvariable=self.detail_title).pack(anchor='w')
        self.boards=_table(bottom,[('erx','ERX',85),('location','Location',145),('mode','모드',115),('link','연결',80),('s1','S1',50),('s2','S2',50),('sensor','센서 판정',105),('display','DISPLAY',110),('blink','BLINK',60),('rfid','RFID',165),('error','오류 / 최근 유지보수',300),('fw','FW',90),('ip','Wi-Fi IP',185),('last','최근 이벤트',230)],10)
        from board_ip_tools import bind_ping
        bind_ping(self.boards)
        ttk.Label(panel,text='DISPLAY = MQTT에서 받은 명령 (실물 LCD ACK 아님). 오류 = 센서 판정 오류 / DISPLAY ERROR / 최근 OTA 실패 / MAC 충돌 기록. 숨김 랙·임시 주소도 집계.',wraplength=1050).pack(anchor='w',pady=(6,0))
    def open_map(self):
        if self.map is None:
            from rack_map import RackMap
            self.map=RackMap(self)
        self.map.win.lift();self.map.refresh(self.data)
    def close(self):
        if self.map is not None:self.map.close()
        self.app._rack_dashboard=None;self.win.destroy()
    def clear_selection(self):
        self.racks.selection_remove(*self.racks.selection());self.render_details()
    def open_rack(self):
        selected=self.racks.selection()
        if not selected:return
        group=selected[0]
        if not group_parts(group) or group in self.app._hidden_groups:return
        self.app._set_rack_filter(group);self.app.root.lift()
    def refresh(self,data):
        self.data=data;allrows=list(data.values());cells=[c for r in allrows for c in r['cells']]
        self.summary.set(f"{mode_status(self.app)}  |  Broker {'연결' if self.app.connected else '연결 안 됨'}  |  랙/주소 그룹 {len(data)}  ·  등록 {len(cells)}  ·  ONLINE {sum(c['link']=='ONLINE' for c in cells)}  ·  OFFLINE {sum(c['link']=='OFFLINE' for c in cells)}  ·  UNKNOWN {sum(c['link']=='UNKNOWN' for c in cells)}  ·  오류 {sum(bool(c['error']) for c in cells)}")
        rows=[]
        for group,r in data.items():
            d=r['display'];display='  '.join(f'{k}:{d[k]}' for k in (*DISPLAY_STATES,'UNKNOWN','OTHER') if d[k])
            rows.append((group,(group,r['mode'],r['total'],r['link']['ONLINE'],r['link']['OFFLINE'],r['link']['UNKNOWN'],*(r['sensor'][s] for s in SENSOR_STATES),r['errors'],display), 'error' if r['errors'] else 'online' if r['link']['ONLINE']==r['total'] else 'unknown'))
        _update(self.racks,rows);self.render_details()
        if self.map is not None:self.map.refresh(data)
    def render_details(self):
        selected=self.racks.selection();group=selected[0] if selected and selected[0] in self.data else None
        cells=self.data[group]['cells'] if group else [c for r in self.data.values() for c in r['cells']]
        if self.filter.get()=='오류 보드':cells=[c for c in cells if c['error']]
        elif self.filter.get()=='OFFLINE / UNKNOWN':cells=[c for c in cells if c['link']!='ONLINE']
        self.detail_title.set(f"{group or '전체 보드'} · {len(cells)}대 · {self.filter.get()}")
        _update(self.boards,[('/'.join(c['key']),(*c['key'],c['mode'],c['link'],c['s1'],c['s2'],c['sensor'],c['display'],c['blink'],c['rfid'],c['error'],c['fw'],c['ip'],c['last']), 'error' if c['error'] else 'online' if c['link']=='ONLINE' else 'unknown') for c in cells])
