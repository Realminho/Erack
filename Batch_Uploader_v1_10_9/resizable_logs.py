"""Shared scrollable/resizable log widgets for the E-Rack Windows GUI.

Tk widgets must only be updated from their owning GUI thread.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk


class FollowTailText(tk.Text):
    """Tail log until the user deliberately scrolls away from the latest line."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.follow_tail = True
        # Tk class bindings for mouse wheel run after widget bindings.
        for event in ('<MouseWheel>', '<Button-4>', '<Button-5>', '<Prior>', '<Next>', '<Up>', '<Down>'):
            self.bind(event, lambda _e: self.after_idle(self._update_follow_tail), add='+')

    def _update_follow_tail(self):
        if self.winfo_exists():
            self.follow_tail = self.yview()[1] >= 0.995

    def yview(self, *args):
        out = super().yview(*args)
        if args:
            self.follow_tail = super().yview()[1] >= 0.995
        return out

    def yview_moveto(self, fraction):
        super().yview_moveto(fraction)
        self.follow_tail = super().yview()[1] >= 0.995

    def yview_scroll(self, number, what):
        super().yview_scroll(number, what)
        self.follow_tail = super().yview()[1] >= 0.995


def create_scrollable_log(parent, *, font=None, height=6) -> tk.Text:
    """Build a Text with both scrollbar axes; parent determines its size."""
    holder = ttk.Frame(parent)
    holder.pack(fill='both', expand=True)
    holder.grid_rowconfigure(0, weight=1)
    holder.grid_columnconfigure(0, weight=1)
    opts = {'wrap': 'none', 'state': 'disabled', 'height': height,
            'undo': False, 'exportselection': True, 'takefocus': True}
    if font is not None:
        opts['font'] = font
    text = FollowTailText(holder, **opts)
    yscroll = ttk.Scrollbar(holder, orient='vertical', command=text.yview)
    xscroll = ttk.Scrollbar(holder, orient='horizontal', command=text.xview)
    text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
    text.grid(row=0, column=0, sticky='nsew')
    yscroll.grid(row=0, column=1, sticky='ns')
    xscroll.grid(row=1, column=0, sticky='ew')
    return text


def append_log_line(text: tk.Text, line: str) -> None:
    """Append log while preserving position if operator is reading old messages."""
    if not text.winfo_exists():
        return
    # Do not mistake the tiny, not-yet-laid-out log widget at startup for
    # intentional manual scrolling. The initial state follows new messages.
    at_bottom = getattr(text, 'follow_tail', True) or text.yview()[1] >= 0.995
    text.configure(state='normal')
    text.insert('end', line.rstrip('\n') + '\n')
    if at_bottom:
        text.see('end')
    text.configure(state='disabled')
    if hasattr(text, 'follow_tail'):
        text.follow_tail = at_bottom


class FloatingLog(tk.Toplevel):
    """Independent OS-resizable, live-mirrored log window."""

    def __init__(self, owner, source: tk.Text, *, title: str):
        super().__init__(owner)
        self.title(title)
        self.geometry('1100x580')
        self.minsize(500, 260)
        frame = ttk.Frame(self, padding=8)
        frame.pack(fill='both', expand=True)
        header = ttk.Frame(frame)
        header.pack(fill='x', pady=(0, 5))
        ttk.Label(header, text='마우스로 창 크기 조절 · 세로/가로 스크롤 지원').pack(side='left')
        ttk.Button(header, text='전체 로그 복사', command=self.copy_log).pack(side='right')
        self.text = create_scrollable_log(frame, font=source.cget('font'), height=18)
        initial = source.get('1.0', 'end-1c')
        if initial:
            self.text.configure(state='normal')
            self.text.insert('end', initial)
            self.text.configure(state='disabled')
            self.text.see('end')

    def append(self, line: str) -> None:
        if self.winfo_exists():
            append_log_line(self.text, line)

    def copy_log(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.text.get('1.0', 'end-1c'))


def position_initial_log_sash(split: ttk.Panedwindow, top_fraction: float = 0.56) -> None:
    """Give the log pane a usable initial height, without blocking sash dragging."""
    if not split.winfo_exists():
        return
    height = split.winfo_height()
    if height <= 2:
        return
    target = round(height * top_fraction)
    if height >= 280:
        target = min(max(target, 155), height - 120)
    else:
        target = max(1, min(target, height - 1))
    split.sashpos(0, target)
