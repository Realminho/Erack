"""Whole-window Tk scrolling; independent from per-widget Treeview/Text scrolling.

A Canvas hosts the full page so settings and bottom actions stay reachable on a
small Windows laptop screen. Window-level wheel bindings are deliberately scoped
and skip widgets that have their own vertical scrolling.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk


class ScrollablePage(ttk.Frame):
    """Packable scrollable page with vertical and horizontal scrollbar axes."""

    _OWN_SCROLL_CLASSES = frozenset({
        'Text', 'Treeview', 'Listbox', 'Canvas', 'TCombobox', 'Scrollbar', 'TScrollbar',
    })

    def __init__(self, owner, *, padding=0):
        super().__init__(owner)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                takefocus=True)
        self.vertical = ttk.Scrollbar(self, orient='vertical', command=self.canvas.yview)
        self.horizontal = ttk.Scrollbar(self, orient='horizontal', command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vertical.set, xscrollcommand=self.horizontal.set)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.canvas.grid(row=0, column=0, sticky='nsew')
        self.vertical.grid(row=0, column=1, sticky='ns')
        self.horizontal.grid(row=1, column=0, sticky='ew')
        self.page = ttk.Frame(self.canvas, padding=padding)
        self.page_window = self.canvas.create_window(0, 0, window=self.page, anchor='nw')
        self.page.bind('<Configure>', self._on_content_configure, add='+')
        self.canvas.bind('<Configure>', self._on_viewport_configure, add='+')
        # A Tk Toplevel belongs to the bindtags of its descendants; this applies
        # to nested labels/frames/buttons without using process-global bind_all.
        owner.bind('<MouseWheel>', self._on_mousewheel, add='+')
        owner.bind('<Shift-MouseWheel>', self._on_shift_mousewheel, add='+')
        owner.bind('<Button-4>', self._on_linux_wheel, add='+')
        owner.bind('<Button-5>', self._on_linux_wheel, add='+')

    def _update_extent(self):
        if not self.canvas.winfo_exists():
            return
        requested_width = self.page.winfo_reqwidth()
        requested_height = self.page.winfo_reqheight()
        viewport_width = self.canvas.winfo_width()
        viewport_height = self.canvas.winfo_height()
        # Do not shrink content to the viewport; retain horizontal overflow so
        # long FQBN fields and OTA controls are accessible on narrow screens.
        needed_width = max(requested_width, viewport_width, 1)
        needed_height = max(requested_height, viewport_height, 1)
        self.canvas.itemconfigure(self.page_window, width=needed_width, height=needed_height)
        self.canvas.configure(scrollregion=(0, 0, needed_width, needed_height))

    def _on_content_configure(self, _event=None):
        self._update_extent()

    def _on_viewport_configure(self, _event=None):
        self._update_extent()

    def _page_owns_event(self, event):
        if not self.winfo_exists():
            return False
        widget = event.widget
        try:
            if widget.winfo_toplevel() != self.winfo_toplevel():
                return False
            if widget.winfo_class() in self._OWN_SCROLL_CLASSES:
                return False
            # Do not hijack scrollbars in popup dialogs or nested custom controls.
            node = widget
            while node != self.winfo_toplevel():
                if node == self:
                    return True
                parent = node.winfo_parent()
                if not parent:
                    break
                node = node.nametowidget(parent)
        except (tk.TclError, KeyError):
            return False
        return False

    def _wheel_steps(self, event):
        delta = getattr(event, 'delta', 0)
        if not delta:
            return 0
        return -max(1, int(abs(delta) / 120)) if delta > 0 else max(1, int(abs(delta) / 120))

    def _on_mousewheel(self, event):
        if not self._page_owns_event(event):
            return
        steps = self._wheel_steps(event)
        if steps:
            # On some Tk builds a Shift+wheel event fires both bindings.
            if getattr(event, 'state', 0) & 0x0001:
                self.canvas.xview_scroll(steps, 'units')
            else:
                self.canvas.yview_scroll(steps, 'units')
            return 'break'

    def _on_shift_mousewheel(self, event):
        if not self._page_owns_event(event):
            return
        steps = self._wheel_steps(event)
        if steps:
            self.canvas.xview_scroll(steps, 'units')
            return 'break'

    def _on_linux_wheel(self, event):
        if not self._page_owns_event(event):
            return
        if event.num in (4, 5):
            direction = -1 if event.num == 4 else 1
            if getattr(event, 'state', 0) & 0x0001:
                self.canvas.xview_scroll(direction * 3, 'units')
            else:
                self.canvas.yview_scroll(direction * 3, 'units')
            return 'break'
