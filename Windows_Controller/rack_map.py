# -*- coding: utf-8 -*-
"""All registered physical racks on a scrollable, responsive read-only canvas."""
import time
import tkinter as tk
from tkinter import font as tkfont
from wcs_multi_core import lcd_visual
from rack_lcd import rfid_ppm
from tkinter import ttk
from rack_layout import group_parts, physical_slots


SCALES = {'작게': 0.85, '기본': 1.0, '크게': 1.25, '매우 크게': 1.5}
MAX_COLUMNS = 8
COLUMN_CHOICES = ['자동'] + [str(n) for n in range(1, MAX_COLUMNS + 1)]

def column_text(columns):
    return str(columns) if columns else '자동'

def cell_metrics(cw):
    # Scale padding, gaps and labels along with the rack, even in dense layouts.
    pad = max(2, min(8, int(cw / 45)))
    gap = max(2, min(8, int(cw / 55)))
    cellw = (cw - 2*pad - 3*gap) / 4
    fs = max(6, min(14, int(cellw / 8)))
    lh = fs + 3
    compact = cellw < 48
    header = 32 if cw < 220 else 49
    # Dense cells retain the actual 4:1 LCD and diagnostic border.
    labels = 0 if cellw < 22 else 1 if compact else 4
    cellh = max(12, (cellw - 4)/4 + labels*lh + 10)
    return pad, gap, cellw, fs, lh, header, labels, cellh



def normalize_map_prefs(raw):
    raw=raw if isinstance(raw,dict) else {}
    order=raw.get('order',[]);sizes=raw.get('sizes',{});columns=raw.get('columns',0)
    return dict(dark=raw.get('dark',True) is not False,
                order=list(dict.fromkeys(g for g in order if isinstance(g,str) and group_parts(g))) if isinstance(order,list) else [],
                sizes={g:v for g,v in sizes.items() if isinstance(g,str) and group_parts(g) and isinstance(v,str) and v in SCALES} if isinstance(sizes,dict) else {},
                columns=columns if type(columns) is int and 0<=columns<=MAX_COLUMNS else 0)


def layout_rows(data, order=()):
    result=[]
    for group, row in data.items():
        if not group_parts(group): continue
        by_key={c['key']:c for c in row['cells']}
        result.append((group,row,physical_slots(group,by_key)))
    rank={g:i for i,g in enumerate(order)}
    return sorted(result,key=lambda item:rank.get(item[0],len(rank)))


def card_positions(rows,width,height,fullscreen,prefs):
    """Responsive row packing, individual card dimensions, no horizontal overflow."""
    gap=12
    if prefs['columns']:
        # A fixed column count is a grid, not an upper limit. Ignore per-rack
        # overrides until Auto is selected again. Even an incomplete final row
        # uses the same width as the preceding rows.
        cols=prefs['columns']
        gap=max(4,min(12,int(width/(cols*30))))
        cw=(width-gap*(cols+1))/cols
        pad,cellgap,_,_,_,header,_,cellh=cell_metrics(cw)
        ch=header+3*cellh+2*cellgap+pad
        positions=[(gap+(i%cols)*(cw+gap),gap+(i//cols)*(ch+gap),cw,ch)
                   for i in range(len(rows))]
        rowcount=(len(rows)+cols-1)//cols
        return positions,max(height,gap+rowcount*(ch+gap))
    cols=max(1,min(len(rows) or 1,4,width//(435 if fullscreen else 480)))
    base=(width-gap*(cols+1))/cols
    rowcount=max(1,(len(rows)+cols-1)//cols)
    bh=max(286,min(440,(height-gap*(rowcount+1))/rowcount)) if fullscreen else 286
    x=y=gap;rowheight=0;count=0;result=[]
    for group,_,_ in rows:
        scale=SCALES[prefs['sizes'].get(group,'기본')]
        cw=min(width-2*gap,max(425,base*scale))
        cellw=(cw-42)/4;lh=max(9,min(14,int(cellw/11)))+3
        ch=max(350,bh*scale,76+3*(cellw/4+4*lh+10))
        if count>=cols or (x>gap and x+cw>width-gap+0.01):
            x=gap;y+=rowheight+gap;rowheight=0;count=0
        result.append((x,y,cw,ch));x+=cw+gap;rowheight=max(rowheight,ch);count+=1
    return result,max(height,y+rowheight+gap)


class RackMap:
    def __init__(self, dashboard):
        self.dashboard=dashboard; self.data={}; self.last_signature=None; self.fullscreen=False
        self.win=tk.Toplevel(dashboard.win); self.win.title('E-Rack | 전체 랙 실제 배치 (조회 전용)')
        self.win.geometry('1320x780'); self.win.minsize(510,350)
        self.win.protocol('WM_DELETE_WINDOW', self.close)
        self.prefs=dashboard.app.rack_map_prefs
        self.editor=None
        panel=tk.Frame(self.win,padx=8,pady=8);panel.pack(fill='both',expand=True)
        self.panel=panel;self.chrome=[panel]
        self.summary=tk.StringVar(master=self.win);self.summary_label=tk.Label(panel,textvariable=self.summary,font=('Segoe UI',11,'bold'),anchor='w',justify='left');self.summary_label.pack(fill='x');self.chrome.append(self.summary_label)
        alertbar=tk.Frame(panel);alertbar.pack(fill='x',pady=2);self.chrome.append(alertbar)
        self.buttons=[]
        def button(label,command,side='left'):
            b=tk.Button(alertbar,text=label,command=command,relief='flat',padx=9,pady=4);b.pack(side=side,padx=(0,6));self.buttons.append(b);return b
        self.full_button=button('전체 화면 (F11)',self.toggle_fullscreen,'right')
        self.theme_button=button('라이트 모드',self.toggle_theme,'right')
        button('배치 / 크기 설정',self.open_layout_editor,'right')
        self.win.bind('<F11>',self.toggle_fullscreen);self.win.bind('<Escape>',self.exit_fullscreen)
        button('오류 이력',self.open_alerts)
        columns_bar=tk.Frame(panel);columns_bar.pack(fill='x',pady=2);self.chrome.append(columns_bar)
        col_label=tk.Label(columns_bar,text='가로 배치 열 수');col_label.pack(side='left');self.chrome.append(col_label)
        self.column_var=tk.StringVar(master=self.win,value=column_text(self.prefs['columns']))
        self.column_combo=ttk.Combobox(columns_bar,textvariable=self.column_var,values=COLUMN_CHOICES,state='readonly',width=6)
        self.column_combo.pack(side='left',padx=6)
        self.column_combo.bind('<<ComboboxSelected>>',self.change_columns)
        self.column_hint=tk.Label(columns_bar,text='지정 열 수: 동일 크기 자동 맞춤 / 자동: 개별 크기 설정',anchor='w');self.column_hint.pack(side='left',fill='x',expand=True);self.chrome.append(self.column_hint)
        self.alert_text=tk.Label(panel,textvariable=dashboard.app.alert_label,anchor='w');self.alert_text.pack(fill='x')
        self.legend=tk.Label(panel,text='WCS LCD 재현 (MQTT 수신 기준) · 흰 EMPTY / 파랑 INBOUNDING / 초록 INBOUND / 빨강 ERROR / 노랑 RESERVED / 검정 DISABLED 또는 미확인 · BLINK ON: 0.5초 상태색/검정 교대 · 테두리: 연결/오류 상태 · 점선 미등록 · 더블 클릭: 상세',anchor='w',justify='left',wraplength=1050);self.legend.pack(fill='x',pady=5);self.chrome.append(self.legend)
        frame=tk.Frame(panel);frame.pack(fill='both',expand=True);frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1);self.chrome.append(frame)
        self.canvas=tk.Canvas(frame,highlightthickness=0);self.canvas.grid(row=0,column=0,sticky='nsew')
        scroll=ttk.Scrollbar(frame,orient='vertical',command=self.canvas.yview);scroll.grid(row=0,column=1,sticky='ns');self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.bind('<Configure>',lambda e:self.draw());self.canvas.bind('<MouseWheel>',lambda e:self.canvas.yview_scroll(-int(e.delta/120) or (-1 if e.delta>0 else 1),'units'))
        self.canvas.bind('<Button-4>',lambda e:self.canvas.yview_scroll(-3,'units'));self.canvas.bind('<Button-5>',lambda e:self.canvas.yview_scroll(3,'units'))
        self.canvas.bind('<Double-1>',self.select)
        self.hit=[];self._lcd_items={};self._lcd_data={};self.apply_theme()
        self._blink_job=self.win.after(100,self._animate)
    def apply_theme(self):
        dark=self.prefs['dark'];bg,fg,button=('#0f172a','#e2e8f0','#334155') if dark else ('#e9eef5','#172554','#ffffff')
        self.win.configure(bg=bg)
        for w in self.chrome:
            w.configure(bg=bg)
            if isinstance(w,tk.Label):w.configure(fg=fg)
        for w in self.buttons:w.configure(bg=button,fg=fg,activebackground='#475569' if dark else '#dbeafe',activeforeground=fg,highlightthickness=0)
        self.alert_text.configure(bg=bg,fg='#fca5a5' if dark else '#b91c1c')
        self.canvas.configure(bg=bg);self.theme_button.configure(text='라이트 모드' if dark else '다크 모드')
    def toggle_theme(self):
        self.prefs['dark']=not self.prefs['dark'];self.apply_theme();self.save_layout()
    def change_columns(self,event=None):
        if self.column_var.get() not in COLUMN_CHOICES:return
        self.prefs['columns']=0 if self.column_var.get()=='자동' else int(self.column_var.get())
        self.save_layout()
    def save_layout(self):
        self.column_var.set(column_text(self.prefs['columns']))
        self.dashboard.app._save();self.last_signature=None;self.draw()
    def open_layout_editor(self):
        if self.editor is not None and self.editor.winfo_exists():self.editor.lift();return
        if self.fullscreen:self.set_fullscreen(False)
        win=self.editor=tk.Toplevel(self.win);win.title('랙 배치 순서 / 크기 설정');win.geometry('580x470');win.minsize(480,390);win.transient(self.win)
        dark=self.prefs['dark'];bg,fg=('#0f172a','#e2e8f0') if dark else ('#f1f5f9','#172554')
        win.configure(bg=bg)
        panel=tk.Frame(win,bg=bg,padx=12,pady=12);panel.pack(fill='both',expand=True)
        tk.Label(panel,text='화면 표시 순서 및 카드 크기 (실제 위치 / MQTT 변경 없음)\n지정 열 수는 동일 크기로 자동 맞춤, 개별 크기는 자동 배치에서 적용',bg=bg,fg=fg,wraplength=510,justify='left').pack(anchor='w')
        visible=[g for g,_,_ in layout_rows(self.data,self.prefs['order'])];order=visible+[g for g in self.prefs['order'] if g not in visible];sizes=dict(self.prefs['sizes'])
        listframe=ttk.Frame(panel);listframe.pack(fill='both',expand=True,pady=8)
        tree=ttk.Treeview(listframe,columns=('rack','size'),show='headings',selectmode='browse');tree.heading('rack',text='ERX / Rack');tree.heading('size',text='크기');tree.column('rack',width=270);tree.column('size',width=110);tree.pack(side='left',fill='both',expand=True)
        scroll=ttk.Scrollbar(listframe,command=tree.yview);scroll.pack(side='right',fill='y');tree.configure(yscrollcommand=scroll.set)
        size=tk.StringVar(master=win,value='기본');col=tk.StringVar(master=win,value='자동' if not self.prefs['columns'] else str(self.prefs['columns']))
        def render(selected=None):
            tree.delete(*tree.get_children());
            for g in order:tree.insert('','end',iid=g,values=(g,sizes.get(g,'기본')))
            if selected in order:tree.selection_set(selected);tree.see(selected)
        def move(delta):
            if not tree.selection():return
            g=tree.selection()[0];i=order.index(g);j=i+delta
            if 0<=j<len(order):order[i],order[j]=order[j],order[i];render(g)
        def selected(event=None):
            if tree.selection():size.set(sizes.get(tree.selection()[0],'기본'))
        def resize(event=None):
            if tree.selection():g=tree.selection()[0];sizes[g]=size.get();render(g)
        tree.bind('<<TreeviewSelect>>',selected)
        tools=ttk.Frame(panel);tools.pack(fill='x',pady=3)
        ttk.Button(tools,text='▲ 위로',command=lambda:move(-1)).pack(side='left');ttk.Button(tools,text='▼ 아래로',command=lambda:move(1)).pack(side='left',padx=4)
        ttk.Label(tools,text='선택 랙 크기').pack(side='left',padx=(8,4));combo=ttk.Combobox(tools,textvariable=size,values=list(SCALES),state='readonly',width=10);combo.pack(side='left');combo.bind('<<ComboboxSelected>>',resize)
        lower=ttk.Frame(panel);lower.pack(fill='x',pady=4);ttk.Label(lower,text='가로 배치 열').pack(side='left');ttk.Combobox(lower,textvariable=col,values=COLUMN_CHOICES,state='readonly',width=6).pack(side='left',padx=4)
        def reset():
            order[:]=[g for g,_,_ in layout_rows(self.data)];sizes.clear();col.set('자동');render(order[0] if order else None)
        def save():
            self.prefs.update(order=list(order),sizes=dict(sizes),columns=0 if col.get()=='자동' else int(col.get()));self.save_layout();win.destroy();self.editor=None
        ttk.Button(lower,text='기본 배치',command=reset).pack(side='right');ttk.Button(lower,text='저장 / 적용',command=save).pack(side='right',padx=6);ttk.Button(lower,text='취소',command=win.destroy).pack(side='right')
        render(order[0] if order else None)
    def open_alerts(self):
        if self.fullscreen:self.set_fullscreen(False)
        self.dashboard.app.open_alert_history()
    def set_fullscreen(self, enabled):
        self.fullscreen=bool(enabled)
        self.win.attributes('-fullscreen',self.fullscreen)
        self.full_button.configure(text='전체 화면 해제 (Esc)' if self.fullscreen else '전체 화면 (F11)')
        self.last_signature=None;self.draw()
    def toggle_fullscreen(self, event=None):
        self.set_fullscreen(not self.fullscreen);return 'break'
    def exit_fullscreen(self, event=None):
        if self.fullscreen:self.set_fullscreen(False)
        return 'break'
    def close(self):
        self.win.after_cancel(self._blink_job)
        self.dashboard.map=None;self.win.destroy()
    def refresh(self,data):
        self.data=data;self.draw()
    def select(self,event):
        x=self.canvas.canvasx(event.x);y=self.canvas.canvasy(event.y)
        for x1,y1,x2,y2,group in self.hit:
            if x1<=x<=x2 and y1<=y<=y2 and self.dashboard.racks.exists(group):
                if self.fullscreen:self.set_fullscreen(False)
                self.dashboard.racks.selection_set(group);self.dashboard.racks.see(group);self.dashboard.render_details();self.dashboard.win.lift();break
    def _animate(self):
        # Independent of the dashboard's 0.5 s summary refresh; no MQTT writes.
        if any(b['blink']=='ON' for b in self._lcd_data.values()):
            self._update_lcds(time.monotonic())
        self._blink_job=self.win.after(100,self._animate)
    @staticmethod
    def screen(b,now):
        if b is None or b['link']!='ONLINE' or b['display']=='UNKNOWN':return ('#000000','')
        return lcd_visual(dict(state=b['display'],rfid=b['rfid'],blink=b['blink']=='ON'),b['display_at'],now)
    def _update_lcds(self,now):
        # Change just the screen pixels on BLINK; do not rebuild rack cards or scroll.
        for key,item in self._lcd_items.items():
            b=self._lcd_data.get(key)
            visual=self.screen(b,now)
            if item['last']==visual:continue
            color,rfid=visual
            self.canvas.itemconfigure(item['rect'],fill=color)
            if rfid:
                if item['rfid']!=rfid:
                    item['photo']=tk.PhotoImage(master=self.win,data=rfid_ppm(rfid,item['w'],item['h']),format='PPM')
                    item['rfid']=rfid
                self.canvas.itemconfigure(item['image'],image=item['photo'])
            else:
                self.canvas.itemconfigure(item['image'],image='')
                if not b or b['display']!='INBOUND':item['photo']=None;item['rfid']=''
            item['last']=visual
    def draw(self):
        c=self.canvas; width=max(1,c.winfo_width())
        if width<100:return
        if int(self.legend.cget('wraplength'))!=max(100,width-10):self.legend.configure(wraplength=max(100,width-10))
        width=max(100,width); rows=layout_rows(self.data,self.prefs['order']);now=time.monotonic()
        self._lcd_data={b['key']:b for _,_,slots in rows for _,b in slots if b is not None}
        # Redraw only on visible state or width change; scroll position stays stable.
        signature=(width,c.winfo_height(),self.fullscreen,self.prefs['dark'],self.prefs['columns'],tuple(self.prefs['sizes'].items()),tuple((g,r['mode'],r['total'],tuple((loc,None if b is None else (b['link'],b['sensor'],b['s1'],b['s2'],b['display'],b['error'],b['blink'],b.get('recovery',''))) for loc,b in slots)) for g,r,slots in rows),len(self.data),self.dashboard.app.connected)
        if signature==self.last_signature:
            self._update_lcds(now);return
        self.last_signature=signature;top=c.yview()[0];c.delete('all');self.hit=[];self._lcd_items={};fonts={}
        positions,height=card_positions(rows,width,c.winfo_height(),self.fullscreen,self.prefs)
        dark=self.prefs['dark'];card,edge,heading_fg,secondary=('#1e293b','#475569','#f8fafc','#cbd5e1') if dark else ('#ffffff','#94a3b8','#172554','#334155')
        blink_count=sum(b['link']=='ONLINE' and b['blink']=='ON' for _,r,_ in rows for b in r['cells'])
        self.summary.set(f"BLINK ON {blink_count}대 · 실제 배치 {len(rows)}개 랙 · 등록 {sum(r['total'] for _,r,_ in rows)}대 · 복구 대기 {sum(bool(b.get('recovery')) for _,r,_ in rows for b in r['cells'])}대 · 비정규 주소 그룹 {len(self.data)-len(rows)}개 (집계 표에서 조회) · Broker {'연결' if self.dashboard.app.connected else '미연결'}")
        def text(x,y,value,**kw):c.create_text(x,y,text=value,anchor='nw',font=('Segoe UI',font_size),**kw)
        font_size=9
        def fit(value,size,available):
            for n in range(size,5,-1):
                if n not in fonts:fonts[n]=tkfont.Font(root=self.win,family='Segoe UI',size=-n)
                if fonts[n].measure(value)<=available:return value,n
            f=fonts[6]
            if f.measure('…')>available:return '',6
            while value and f.measure(value+'…')>available:value=value[:-1]
            return value+'…',6
        for (group,r,slots),(x,y,cw,ch) in zip(rows,positions):
            font_size=max(7,min(13,int(min(cw/49,ch/29))))
            pad,cellgap,cellw,fs,lh,header,labels,natural=cell_metrics(cw)
            cellh=(ch-header-2*cellgap-pad)/3
            c.create_rectangle(x,y,x+cw,y+ch,fill=card,outline=edge);self.hit.append((x,y,x+cw,y+ch,group))
            def heading(value,dy,color):
                value,n=fit(value,max(8,min(15,int(cw/24))),cw-2*pad)
                c.create_text(x+pad,y+dy,text=value,anchor='nw',font=('Segoe UI',-n),fill=color)
            heading(group,4,heading_fg)
            status=f"{r['mode']} | ONLINE {r['link']['ONLINE']}/{r['total']} | 오류 {r['errors']}"
            if cw<220:status=f"ON {r['link']['ONLINE']}/{r['total']} · E {r['errors']}"
            heading(status,17 if header==32 else 25,secondary)
            for k,(loc,b) in enumerate(slots):
                row,col=divmod(k,4);xx=x+pad+col*(cellw+cellgap);yy=y+header+row*(cellh+cellgap)
                # Board frame conveys diagnostics. The inner 4:1 panel is exclusively LCD content.
                if b is None:
                    bg,fg,outline=('#334155','#cbd5e1','#64748b') if dark else ('#e2e8f0','#475569','#94a3b8')
                    c.create_rectangle(xx,yy,xx+cellw,yy+cellh,fill=bg,outline=outline,dash=(3,3))
                    if labels==4:
                        text(xx+4,yy+3,f'F{3-row}-C{col+1}',fill=fg)
                    if labels:
                        value,n=fit('미등록',fs,cellw-4)
                        c.create_text(xx+cellw/2,yy+cellh/2,text=value,font=('Segoe UI',-n),fill=fg)
                    continue
                link=b['link'];error=bool(b['error']);recovering=link=='ONLINE' and bool(b.get('recovery'))
                bg,fg=('#283548','#e2e8f0') if dark else ('#eef2f7','#334155')
                outline=('#f87171' if dark else '#dc2626') if error or link=='OFFLINE' else ('#fbbf24' if dark else '#d97706') if recovering else ('#4ade80' if dark else '#16a34a') if link=='ONLINE' else '#94a3b8'
                c.create_rectangle(xx,yy,xx+cellw,yy+cellh,fill=bg,outline=outline,width=2 if error or recovering or link=='OFFLINE' else 1)
                # Use pixel fonts to keep labels outside the panel at narrow widths / high DPI.
                def label(value,ypos,color=fg):
                    value,size=fit(value,fs,cellw-4)
                    c.create_text(xx+2,ypos,text=value,anchor='nw',font=('Segoe UI',-size),fill=color)
                blinking=link=='ONLINE' and b['blink']=='ON'
                blink_fg=('#fbbf24' if dark else '#92400e') if blinking else fg
                if labels:
                    title=f'F{3-row}-C{col+1} '+('!' if error else '')+(' BLINK ON' if blinking else '')
                    if labels==1:title='BLINK' if blinking else f'F{3-row}C{col+1}'
                    label(title,yy+2,blink_fg)
                if blinking and labels<4:
                    c.create_rectangle(xx+1,yy+1,xx+cellw-1,yy+cellh-1,outline=blink_fg,width=1)
                sw=max(4,int(min(cellw-4,(cellh-labels*lh-8)*4)));sw=sw//4*4;sh=sw//4
                sx=round(xx+(cellw-sw)/2);sy=round(yy+(lh+4 if labels else (cellh-sh)/2))
                rect=c.create_rectangle(sx,sy,sx+sw,sy+sh,fill='#000000',outline='',tags=('lcd',))
                image=c.create_image(sx,sy,anchor='nw',tags=('lcd-rfid',))
                self._lcd_items[b['key']]=dict(rect=rect,image=image,w=sw,h=sh,last=None,rfid='',photo=None)
                if labels==4:
                    label('복구 대기' if recovering else link,sy+sh+2,outline)
                    label(f"S:{b['s1']}/{b['s2']}",sy+sh+2+lh)
                    label(b['display'],sy+sh+2+2*lh)
        self._update_lcds(now)
        if not rows:text(15,18,'등록된 정규 랙이 없습니다.',fill=secondary)
        c.configure(scrollregion=(0,0,width,height));c.yview_moveto(top)
