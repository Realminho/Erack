import csv, ipaddress, os, subprocess, threading, tkinter as tk
from tkinter import ttk
from pathlib import Path
from datetime import datetime

def ip_value(value):
    try:
        ip=ipaddress.IPv4Address(str(value).split()[0])
        return str(ip) if not (ip.is_unspecified or ip.is_multicast or ip.is_loopback) else ''
    except (ValueError, IndexError): return ''

def bind_ping(tree):
    def click(event):
        row=tree.identify_row(event.y)
        col=tree.identify_column(event.x)
        if not row or not col or tree['columns'][int(col[1:])-1]!='ip': return
        ip=ip_value(tree.set(row,'ip'))
        if not ip:return 'break'
        win=tk.Toplevel(tree);win.title('Ping '+ip)
        text=tk.StringVar(value='Ping 실행 중: '+ip)
        ttk.Label(win,textvariable=text,justify='left',wraplength=650,padding=15).pack(fill='both',expand=True)
        result=[]
        def run():
            try:
                args=['ping','-n','4','-w','1000',ip] if os.name=='nt' else ['ping','-c','4','-W','1',ip]
                p=subprocess.run(args,capture_output=True,timeout=15,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                result.append(('Ping 응답 / 종료 코드 '+str(p.returncode)+'\n'+(p.stdout+p.stderr).decode('mbcs' if os.name=='nt' else 'utf-8',errors='replace')))
            except Exception as e:result.append(str(e))
        def poll():
            if result:text.set(result[0])
            else:win.after(100,poll)
        threading.Thread(target=run,daemon=True).start();poll();return 'break'
    tree.bind('<Double-1>',click,add='+')

class IPHistory:
    def __init__(self,app):
        self.app=app;self.last={};self.active={};self.conflicts=set()
        self.path=Path.home()/'Documents'/'ERackUploader_Results'/'board_ip_history.csv'
    def observe(self,endpoint,rows):
        current={}; changes=[]
        for mac,location,ip in rows:
            ip=ip_value(ip)
            if not mac or not ip:continue
            key=(str(endpoint),mac);old=self.last.get(key)
            if old and old!=ip:changes.append(('IP 변경',mac,location,old,ip))
            self.last[key]=ip;current[mac]=(location,ip)
        groups={}
        for mac,(loc,ip) in current.items():groups.setdefault(ip,[]).append(mac)
        conflicts={(ip,tuple(sorted(macs))) for ip,macs in groups.items() if len(macs)>1}
        for ip,macs in conflicts-self.conflicts:changes.append(('IP 중복 의심', ' / '.join(macs),' / '.join(current[m][0] for m in macs),'',ip))
        self.conflicts=conflicts
        if changes:
            try:
                self.path.parent.mkdir(parents=True,exist_ok=True)
                with self.path.open('a',encoding='utf-8-sig',newline='') as f:
                    w=csv.writer(f)
                    if f.tell()==0:w.writerow(['time','broker','event','mac','location','old_ip','new_ip'])
                    for row in changes:w.writerow([datetime.now().isoformat(timespec='seconds'),str(endpoint),*row])
            except OSError as e:changes.append(('저장 실패','','','',str(e)))
            root=getattr(self.app,'root',self.app)
            win=tk.Toplevel(root);win.title('보드 IP 변경 / 중복 감지')
            ttk.Label(win,text='\n'.join(' | '.join(x) for x in changes)+'\n이력: '+str(self.path),wraplength=850,padding=12).pack()
