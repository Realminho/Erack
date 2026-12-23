# -*- coding: utf-8 -*-
"""Read-only, edge-triggered alarms with durable local JSONL history.
UNKNOWN never clears an active alarm. History is address-based, not MAC-based.
"""
import json
import csv
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import Toplevel, StringVar, ttk, filedialog, messagebox
from rack_dashboard import _table, _update


class RackAlerts:
    def __init__(self, path, clock=None):
        self.path = Path(path)
        self.clock = clock or (lambda: datetime.now().astimezone().isoformat(timespec='seconds'))
        self.active = {}
        self.recent = deque(maxlen=500)
        self.pending = deque()
        self.unread = 0
        self.latest = None
        self.failure = ''
        self.revision = 0
        self._load()

    def _load(self):
        if not self.path.exists(): return
        try:
            for event in self.read_events():
                self.recent.append(event)
                key = (event['broker'], event['erx'], event['location'], event['kind'])
                if event['event'] == 'CLEAR': self.active.pop(key, None)
                else: self.active[key] = event['detail']
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.failure = f'이력 읽기 실패: {exc}'

    def read_events(self):
        if not self.path.exists(): return
        with self.path.open(encoding='utf-8') as stream:
            for line in stream:
                if line.strip():
                    event = json.loads(line)
                    if not isinstance(event, dict) or not all(isinstance(event.get(k),str) for k in ('time','broker','erx','location','kind','event','detail')) or event['event'] not in ('ALARM','UPDATE','CLEAR'):
                        raise ValueError('잘못된 알림 이력 형식')
                    yield event

    def observe(self, broker, row, source='관측'):
        if not broker: return
        erx, location = row['key']
        # A board may be offline during planned reboot/OTA. Record observations,
        # not a claim that the hardware is broken. No changes to control state.
        conditions = {'OFFLINE': 'MQTT status offline' if row['link']=='OFFLINE' else '' if row['link']=='ONLINE' else None, **row['conditions']}
        for kind, detail in conditions.items():
            if detail is None: continue
            key = (broker, erx, location, kind)
            old = self.active.get(key)
            if detail == (old or ''): continue
            if detail:
                event_type = 'UPDATE' if old else 'ALARM'
                self.active[key] = detail
            else:
                event_type = 'CLEAR'
                self.active.pop(key, None)
            event = dict(time=self.clock(), broker=broker, erx=erx, location=location,
                         kind=kind, event=event_type, detail=detail or old, source=source)
            self.recent.append(event); self.pending.append(event); self.revision += 1
            if event_type != 'CLEAR':
                self.unread += 1; self.latest = event

    def flush(self):
        if not self.pending: return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # One append per event, so completed rows are not replayed on retry.
            with self.path.open('a', encoding='utf-8') as stream:
                while self.pending:
                    stream.write(json.dumps(self.pending[0], ensure_ascii=False)+'\n')
                    stream.flush()
                    self.pending.popleft()
            if self.failure.startswith('이력 저장 실패'): self.failure = ''
        except OSError as exc:
            self.failure = f'이력 저장 실패 (메모리 대기 {len(self.pending)}건): {exc}'

    def acknowledge(self):
        self.unread = 0

    def summary(self, broker):
        count = sum(key[0]==broker for key in self.active) if broker else 0
        latest = self.latest
        detail = f" | 최근 {latest['erx']}/{latest['location']} {latest['kind']}" if latest else ''
        return f'알림 미확인 {self.unread}건 · 미해제 {count}건{detail}'


class AlertWindow:
    def __init__(self, app):
        self.app=app; self.store=app.rack_alerts; self.win=Toplevel(app.root)
        self.win.title('E-Rack | 오류 / OFFLINE 알림 이력'); self.win.geometry('1170x560'); self.win.minsize(700,350)
        self.win.protocol('WM_DELETE_WINDOW', self.close)
        self.status=StringVar(master=self.win); self.filter=StringVar(master=self.win,value='전체')
        panel=ttk.Frame(self.win,padding=10); panel.pack(fill='both',expand=True)
        ttk.Label(panel,textvariable=self.status,wraplength=1000).pack(anchor='w',pady=4)
        bar=ttk.Frame(panel); bar.pack(fill='x',pady=4)
        combo=ttk.Combobox(bar,textvariable=self.filter,state='readonly',values=('전체','발생 / 변경','해제','OFFLINE','SENSOR','DISPLAY','OTA','MAC'),width=17); combo.pack(side='left')
        combo.bind('<<ComboboxSelected>>',lambda e:self.refresh(force=True))
        ttk.Button(bar,text='알림 확인 (미확인 초기화)',command=self.ack).pack(side='left',padx=6)
        ttk.Button(bar,text='전체 저장 이력 CSV 내보내기',command=self.export).pack(side='left')
        self.tree=_table(panel,[('time','관측 시각',195),('broker','Broker',145),('erx','ERX',90),('location','Location',140),('kind','종류',95),('event','이벤트',90),('error','내용',320),('source','출처',120)],15)
        ttk.Label(panel,text='최근 500건 · 최신순 · 미확인은 현재 실행 중 발생 알림 / 미해제는 관측 기반 기록. Broker 단절은 UNKNOWN, 자동 해제 아님. OTA/재부팅 중에도 OFFLINE이 기록될 수 있음.',wraplength=1000).pack(anchor='w',pady=4)
        self.rev=-1; self.refresh()
    def close(self):
        self.app._alert_window=None; self.win.destroy()
    def ack(self):
        self.store.acknowledge(); self.app._render_alert_status(); self.refresh(force=True)
    def refresh(self, force=False):
        self.status.set(self.store.summary(self.app._alert_endpoint()) + '\n' + (self.store.failure or str(self.store.path)))
        if not force and self.rev==self.store.revision:return
        self.rev=self.store.revision; f=self.filter.get(); rows=[]
        for i,e in enumerate(reversed(self.store.recent)):
            if f=='발생 / 변경' and e['event']=='CLEAR':continue
            if f=='해제' and e['event']!='CLEAR':continue
            if f in ('OFFLINE','SENSOR','DISPLAY','OTA','MAC') and f!=e['kind']:continue
            rows.append((str(self.rev-i),(e['time'],e['broker'],e['erx'],e['location'],e['kind'],{'ALARM':'발생','UPDATE':'변경','CLEAR':'해제'}[e['event']],e['detail'],e.get('source','')), 'online' if e['event']=='CLEAR' else 'error'))
        _update(self.tree,rows)
    def export(self):
        self.store.flush()
        if self.store.pending or self.store.failure:
            messagebox.showerror('이력 저장 확인',self.store.failure,parent=self.win);return
        target=filedialog.asksaveasfilename(parent=self.win,defaultextension='.csv',filetypes=[('CSV','*.csv')],initialfile='rack_alert_history.csv')
        if not target:return
        if Path(target).resolve()==self.store.path.resolve():
            messagebox.showerror('내보내기 실패','원본 이력 파일을 덮어쓸 수 없습니다.',parent=self.win);return
        fields=('time','broker','erx','location','kind','event','detail','source')
        try:
            with open(target,'w',encoding='utf-8-sig',newline='') as out:
                writer=csv.DictWriter(out,fieldnames=fields,extrasaction='ignore');writer.writeheader()
                for e in self.store.read_events():
                    # Prevent formula execution on opening CSV in Excel.
                    writer.writerow({k:"'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for k,v in e.items()})
        except (OSError,ValueError) as exc:messagebox.showerror('내보내기 실패',str(exc),parent=self.win)
