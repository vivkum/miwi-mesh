"""
WSN Monitor GUI — AT14341 Protocol + Network Topology View
Implements the Atmel AT14341 communication protocol over UART.

Layout
------
  ┌──── Toolbar (port / baud / connect) ────────────────────────┐
  │  Topology canvas (left)  │  Node table + Serial log (right) │
  └─────────────────────────────────────────────────────────────┘

Node symbols
  ⬡  Hexagon  — Coordinator   (yellow)
  ◉  Circle   — Router         (blue)    with antenna lines
  ◇  Diamond  — End Device     (green)

Links are coloured by LQI: green (good) → yellow → red (poor).
Hover any node for a full-detail tooltip.
Double-click or press "⚡ Identify" to blink a node's LED.

Dependency:  pip install pyserial
"""

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import serial
import serial.tools.list_ports
import threading
import struct
import math
from collections import deque
from datetime import datetime

# ── Protocol constants ────────────────────────────────────────────────────────
STX = 0x02
ETX = 0x03
DLM = 0x10

CMD_NETWORK_INFO = 0x01
CMD_IDENTIFY     = 0x10

NODE_TYPES = {0: "Coordinator", 1: "Router", 2: "End Device"}

AF_BOARD_TYPE1   = 0x01
AF_PACKET_NUM    = 0x05
AF_TIMESTAMP     = 0x06
AF_ACTIVE_PERIOD = 0x07
AF_NODE_NAME     = 0x20

# ── Colour palette ────────────────────────────────────────────────────────────
C_BG      = '#1e1e2e'
C_SURFACE = '#181825'
C_OVERLAY = '#313244'
C_TEXT    = '#cdd6f4'
C_GREEN   = '#a6e3a1'
C_RED     = '#f38ba8'
C_BLUE    = '#89b4fa'
C_YELLOW  = '#f9e2af'
C_ORANGE  = '#fab387'
C_SUBTEXT = '#6c7086'

# fill, outline per node type
NODE_COLORS = {
    0: ('#f9e2af', '#c8a500'),   # Coordinator — gold
    1: ('#89b4fa', '#3a7bd5'),   # Router      — blue
    2: ('#a6e3a1', '#2ea043'),   # End Device  — green
}


# ── Protocol helpers ──────────────────────────────────────────────────────────

def _escape_dlm(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        out.append(b)
        if b == DLM:
            out.append(DLM)
    return bytes(out)


def _unescape_dlm(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == DLM and i + 1 < len(data) and data[i + 1] == DLM:
            out.append(DLM)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def build_frame(message: bytes) -> bytes:
    escaped = _escape_dlm(message)
    body = bytes([DLM, STX]) + escaped + bytes([DLM, ETX])
    return body + bytes([sum(body) & 0xFF])


def build_identify_frame(ieee_addr: bytes) -> bytes:
    payload = bytes([CMD_IDENTIFY]) + ieee_addr + struct.pack('<HH', 0x0BB8, 0x0064)
    return build_frame(payload)


def parse_frame(raw: bytes):
    if len(raw) < 5:
        return None
    if raw[0] != DLM or raw[1] != STX:
        return None
    if raw[-3] != DLM or raw[-2] != ETX:
        return None
    if raw[-1] != (sum(raw[:-1]) & 0xFF):
        return None
    return _unescape_dlm(raw[2:-3])


def parse_network_info(payload: bytes):
    if len(payload) < 27:
        return None
    off = 0

    def u8():
        nonlocal off
        v = payload[off]; off += 1; return v

    def u16():
        nonlocal off
        v = struct.unpack_from('<H', payload, off)[0]; off += 2; return v

    def u32():
        nonlocal off
        v = struct.unpack_from('<I', payload, off)[0]; off += 4; return v

    u8()                                    # cmd_id (already known = 0x01)
    node_type       = u8()
    ieee_addr       = payload[off:off+8]; off += 8
    short_addr      = u16()
    sw_version      = u32()
    channel_mask    = u32()
    panid           = u16()
    working_channel = u8()
    parent_addr     = u16()
    lqi             = u8()
    rssi_raw        = u8()
    rssi            = rssi_raw if rssi_raw < 128 else rssi_raw - 256

    node = {
        'ieee_addr': ieee_addr,   'node_type': node_type,
        'short_addr': short_addr, 'sw_version': sw_version,
        'channel_mask': channel_mask, 'panid': panid,
        'working_channel': working_channel, 'parent_addr': parent_addr,
        'lqi': lqi, 'rssi': rssi,
        'battery': None, 'temperature': None, 'light': None,
        'packet_num': None, 'timestamp': None,
        'active_period': None, 'node_name': None,
    }

    while off + 2 <= len(payload):
        ftype = payload[off]; off += 1
        fsize = payload[off]; off += 1
        fdata = payload[off:off+fsize]; off += fsize

        if ftype == AF_BOARD_TYPE1 and len(fdata) >= 12:
            node['battery']     = struct.unpack_from('<I', fdata, 0)[0]
            node['temperature'] = struct.unpack_from('<i', fdata, 4)[0] / 100.0
            node['light']       = struct.unpack_from('<I', fdata, 8)[0]
        elif ftype == AF_PACKET_NUM and len(fdata) >= 2:
            node['packet_num'] = struct.unpack_from('<H', fdata, 0)[0]
        elif ftype == AF_TIMESTAMP and len(fdata) >= 4:
            node['timestamp'] = struct.unpack_from('<I', fdata, 0)[0]
        elif ftype == AF_ACTIVE_PERIOD and len(fdata) >= 4:
            node['active_period'] = struct.unpack_from('<I', fdata, 0)[0]
        elif ftype == AF_NODE_NAME:
            null_pos = fdata.find(0)
            raw_str  = fdata[:null_pos] if null_pos >= 0 else fdata
            node['node_name'] = raw_str.decode('ascii', errors='replace')

    return node


# ── Topology Canvas ───────────────────────────────────────────────────────────

class TopologyCanvas(ttk.Frame):
    """
    Draws the WSN as a rooted tree.
    - Auto-lays out via BFS from the Coordinator.
    - Nodes are draggable; ⟳ Layout resets positions.
    - Links are colour-coded by LQI.
    - Hover shows a detail tooltip; double-click sends Identify.
    """

    NODE_R  = 22     # symbol radius (px)
    LEVEL_H = 140    # vertical distance between tree levels (px)

    def __init__(self, parent, app: 'WSNMonitorApp'):
        super().__init__(parent)
        self.app = app
        self._positions: dict[str, list] = {}   # ieee_hex → [x, y]
        self._selected: str | None = None
        self._drag_ieee: str | None = None
        self._drag_dx: float = 0.0
        self._drag_dy: float = 0.0
        self._tooltip: tk.Toplevel | None = None
        self._build()

    # ── Build ──────────────────────────────────────────────────────────────────

    def _build(self):
        # Header bar
        hdr = tk.Frame(self, bg=C_BG)
        hdr.pack(fill=tk.X, padx=4, pady=(4, 0))

        tk.Label(hdr, text="Network Topology", bg=C_BG, fg=C_TEXT,
                 font=('Segoe UI', 9, 'bold')).pack(side=tk.LEFT)

        for txt, cmd in [("Fit", self._fit), ("⟳ Layout", self.relayout)]:
            tk.Button(hdr, text=txt, bg=C_OVERLAY, fg=C_TEXT,
                      relief='flat', bd=0, padx=8, pady=2,
                      activebackground='#45475a', activeforeground=C_TEXT,
                      font=('Segoe UI', 8), command=cmd).pack(side=tk.RIGHT, padx=2)

        # Legend
        leg = tk.Frame(self, bg=C_BG)
        leg.pack(fill=tk.X, padx=8, pady=2)

        legend_items = [
            ("Coordinator",  NODE_COLORS[0][0], NODE_COLORS[0][1], 'hex'),
            ("Router",       NODE_COLORS[1][0], NODE_COLORS[1][1], 'circle'),
            ("End Device",   NODE_COLORS[2][0], NODE_COLORS[2][1], 'diamond'),
        ]
        for label, fill, outline, shape in legend_items:
            f = tk.Frame(leg, bg=C_BG)
            f.pack(side=tk.LEFT, padx=(0, 16))
            ic = tk.Canvas(f, bg=C_BG, width=20, height=20,
                           highlightthickness=0)
            ic.pack(side=tk.LEFT, padx=(0, 4))
            self._draw_mini_symbol(ic, 10, 10, 7, fill, outline, shape)
            tk.Label(f, text=label, bg=C_BG, fg=C_TEXT,
                     font=('Segoe UI', 8)).pack(side=tk.LEFT)

        # LQI legend
        lqi_f = tk.Frame(leg, bg=C_BG)
        lqi_f.pack(side=tk.RIGHT)
        tk.Label(lqi_f, text="Link quality:  ", bg=C_BG, fg=C_SUBTEXT,
                 font=('Segoe UI', 8)).pack(side=tk.LEFT)
        for txt, col in [("Good", C_GREEN), ("Mid", C_YELLOW), ("Poor", C_RED)]:
            tk.Label(lqi_f, text=f"── {txt}", bg=C_BG, fg=col,
                     font=('Segoe UI', 8)).pack(side=tk.LEFT, padx=2)

        # Canvas + scrollbars
        cf = tk.Frame(self, bg=C_SURFACE)
        cf.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(cf, bg=C_SURFACE, cursor='hand2',
                                highlightthickness=0)
        vsb = ttk.Scrollbar(cf, orient=tk.VERTICAL,   command=self.canvas.yview)
        hsb = ttk.Scrollbar(cf, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        vsb.pack(side=tk.RIGHT,  fill=tk.Y)
        hsb.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.canvas.bind('<ButtonPress-1>',   self._on_press)
        self.canvas.bind('<B1-Motion>',       self._on_drag)
        self.canvas.bind('<ButtonRelease-1>', self._on_release)
        self.canvas.bind('<Double-Button-1>', self._on_dbl_click)
        self.canvas.bind('<Motion>',          self._on_motion)
        self.canvas.bind('<Leave>',           lambda _e: self._hide_tooltip())
        self.canvas.bind('<Configure>',       self._on_resize)

    # ── Layout ─────────────────────────────────────────────────────────────────

    def relayout(self):
        self._positions.clear()
        self._do_layout()
        self.redraw()

    def _do_layout(self):
        """BFS tree layout rooted at the Coordinator."""
        nodes = self.app._nodes
        if not nodes:
            return

        W = max(self.canvas.winfo_width(), 520)
        short_to_ieee = {n['short_addr']: k for k, n in nodes.items()}

        # ── Find root(s) ──────────────────────────────────────────────────────
        roots = [k for k, n in nodes.items() if n['node_type'] == 0]
        if not roots:
            # Fallback: nodes whose parent is absent in the known list
            roots = [k for k, n in nodes.items()
                     if short_to_ieee.get(n['parent_addr']) is None
                     or short_to_ieee.get(n['parent_addr']) == k]
        if not roots:
            roots = [next(iter(nodes))]

        # ── Build children adjacency ──────────────────────────────────────────
        children: dict[str, list] = {k: [] for k in nodes}
        for ieee, n in nodes.items():
            p = short_to_ieee.get(n['parent_addr'])
            if p and p != ieee and p in children:
                if ieee not in children[p]:
                    children[p].append(ieee)

        # ── BFS level assignment ──────────────────────────────────────────────
        levels: dict[int, list] = {}
        visited: set = set()
        q = deque((r, 0) for r in roots)
        while q:
            ieee, depth = q.popleft()
            if ieee in visited:
                continue
            visited.add(ieee)
            levels.setdefault(depth, []).append(ieee)
            for ch in children.get(ieee, []):
                if ch not in visited:
                    q.append((ch, depth + 1))

        # Orphaned nodes
        orphans = [k for k in nodes if k not in visited]
        if orphans:
            max_d = max(levels) + 1
            levels[max_d] = orphans

        # ── Assign (x, y) ────────────────────────────────────────────────────
        for depth, ieee_list in sorted(levels.items()):
            n = len(ieee_list)
            y = 80 + depth * self.LEVEL_H
            for i, ieee in enumerate(ieee_list):
                x = W * (i + 1) / (n + 1)
                self._positions[ieee] = [float(x), float(y)]

    # ── Redraw ─────────────────────────────────────────────────────────────────

    def redraw(self):
        self.canvas.delete('all')
        nodes = self.app._nodes

        if not nodes:
            self.canvas.create_text(
                200, 100, text="Waiting for nodes…",
                fill=C_SUBTEXT, font=('Segoe UI', 12), anchor='w')
            return

        # Ensure every node has a position
        missing = [k for k in nodes if k not in self._positions]
        if missing:
            self._do_layout()

        short_to_ieee = {n['short_addr']: k for k, n in nodes.items()}

        # ── Draw links first (behind nodes) ───────────────────────────────────
        for ieee, node in nodes.items():
            pos = self._positions.get(ieee)
            if not pos:
                continue
            p_ieee = short_to_ieee.get(node['parent_addr'])
            if p_ieee and p_ieee != ieee:
                ppos = self._positions.get(p_ieee)
                if ppos:
                    self._draw_link(ppos, pos, node)

        # ── Draw nodes ─────────────────────────────────────────────────────────
        for ieee, node in nodes.items():
            pos = self._positions.get(ieee)
            if pos:
                self._draw_node(ieee, node, pos[0], pos[1])

        # Update scroll region to fit content
        self._fit_scroll()

    def _draw_link(self, p_pos, c_pos, child_node):
        """Dashed arrow from parent to child, coloured by LQI."""
        x1, y1 = p_pos
        x2, y2 = c_pos
        lqi = child_node.get('lqi', 0)
        if lqi > 180:
            lc = C_GREEN
        elif lqi > 100:
            lc = C_YELLOW
        else:
            lc = C_RED

        self.canvas.create_line(
            x1, y1, x2, y2,
            fill=lc, width=2, dash=(7, 4),
            arrow=tk.LAST, arrowshape=(10, 12, 4),
            tags=('link',), smooth=False)

        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        rssi = child_node.get('rssi', '—')
        self.canvas.create_text(
            mx + 6, my - 8,
            text=f"LQI:{lqi}  {rssi}dBm",
            fill=C_SUBTEXT, font=('Consolas', 7),
            tags=('link_label',))

    def _draw_node(self, ieee: str, node: dict, cx: float, cy: float):
        ntype  = node['node_type']
        fill, outline = NODE_COLORS.get(ntype, ('#cdd6f4', '#888'))
        r = self.NODE_R
        tag = f'node_{ieee}'
        sel = (ieee == self._selected)

        ring_color = C_ORANGE if sel else outline

        if ntype == 0:
            self._sym_hexagon(cx, cy, r, fill, ring_color, tag)
        elif ntype == 1:
            self._sym_router(cx, cy, r, fill, ring_color, tag)
        else:
            self._sym_diamond(cx, cy, r, fill, ring_color, tag)

        # Selection halo
        if sel:
            self.canvas.create_oval(
                cx - r - 5, cy - r - 5, cx + r + 5, cy + r + 5,
                outline=C_ORANGE, width=2, dash=(4, 3), tags=(tag,))

        # Short address
        short_str = f"0x{node['short_addr']:04X}"
        self.canvas.create_text(
            cx, cy + r + 14,
            text=short_str, fill=fill,
            font=('Consolas', 8, 'bold'), tags=(tag, 'node_label'))

        # Node name (if set)
        if node.get('node_name'):
            self.canvas.create_text(
                cx, cy + r + 26,
                text=node['node_name'],
                fill=C_SUBTEXT, font=('Segoe UI', 7), tags=(tag,))

        # Sensor mini-readout inside symbol
        if node.get('temperature') is not None:
            self.canvas.create_text(
                cx, cy,
                text=f"{node['temperature']:.1f}°",
                fill='#1e1e2e', font=('Consolas', 7, 'bold'),
                tags=(tag,))

    # ── Node symbols ───────────────────────────────────────────────────────────

    def _sym_hexagon(self, cx, cy, r, fill, outline, tag):
        pts = []
        for i in range(6):
            a = math.pi / 6 + i * math.pi / 3
            pts += [cx + r * math.cos(a), cy + r * math.sin(a)]
        self.canvas.create_polygon(
            pts, fill=fill, outline=outline, width=2.5, tags=(tag, 'shape'))
        # Centre pip
        self.canvas.create_oval(
            cx - 4, cy - 4, cx + 4, cy + 4,
            fill='#1e1e2e', outline='', tags=(tag,))

    def _sym_router(self, cx, cy, r, fill, outline, tag):
        self.canvas.create_oval(
            cx - r, cy - r, cx + r, cy + r,
            fill=fill, outline=outline, width=2.5, tags=(tag, 'shape'))
        # Antenna mast
        ax, ay = cx, cy - r
        self.canvas.create_line(ax, ay, ax, ay - 13,
                                fill=outline, width=2, tags=(tag,))
        # Antenna arms
        self.canvas.create_line(ax, ay - 13, ax - 9, ay - 6,
                                fill=outline, width=2, tags=(tag,))
        self.canvas.create_line(ax, ay - 13, ax + 9, ay - 6,
                                fill=outline, width=2, tags=(tag,))
        # Antenna tip
        self.canvas.create_oval(ax - 3, ay - 16, ax + 3, ay - 10,
                                fill=outline, outline='', tags=(tag,))

    def _sym_diamond(self, cx, cy, r, fill, outline, tag):
        pts = [cx, cy - r,  cx + r, cy,  cx, cy + r,  cx - r, cy]
        self.canvas.create_polygon(
            pts, fill=fill, outline=outline, width=2.5, tags=(tag, 'shape'))

    def _draw_mini_symbol(self, canvas, cx, cy, r, fill, outline, shape):
        if shape == 'hex':
            pts = []
            for i in range(6):
                a = math.pi / 6 + i * math.pi / 3
                pts += [cx + r * math.cos(a), cy + r * math.sin(a)]
            canvas.create_polygon(pts, fill=fill, outline=outline, width=1.5)
        elif shape == 'circle':
            canvas.create_oval(cx - r, cy - r, cx + r, cy + r,
                               fill=fill, outline=outline, width=1.5)
        else:
            pts = [cx, cy - r, cx + r, cy, cx, cy + r, cx - r, cy]
            canvas.create_polygon(pts, fill=fill, outline=outline, width=1.5)

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _node_at(self, x, y) -> 'str | None':
        """Return ieee_hex of the node shape under canvas point (x, y)."""
        items = self.canvas.find_overlapping(x - 3, y - 3, x + 3, y + 3)
        for item in reversed(items):
            for tag in self.canvas.gettags(item):
                if tag.startswith('node_') and tag != 'node_label':
                    return tag[5:]
        return None

    def _fit_scroll(self):
        if not self._positions:
            return
        xs = [p[0] for p in self._positions.values()]
        ys = [p[1] for p in self._positions.values()]
        pad = 60
        self.canvas.configure(
            scrollregion=(min(xs) - pad, min(ys) - pad,
                          max(xs) + pad, max(ys) + pad + 30))

    def _fit(self):
        self._fit_scroll()
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)

    # ── Events ─────────────────────────────────────────────────────────────────

    def _on_press(self, event):
        cx = self.canvas.canvasx(event.x)
        cy = self.canvas.canvasy(event.y)
        ieee = self._node_at(cx, cy)
        if ieee:
            self._selected   = ieee
            self._drag_ieee  = ieee
            pos = self._positions.get(ieee, [cx, cy])
            self._drag_dx = cx - pos[0]
            self._drag_dy = cy - pos[1]
            self.app._select_node_in_table(ieee)
            self.redraw()
        else:
            if self._selected:
                self._selected = None
                self.app._id_btn.config(state=tk.DISABLED)
                self.redraw()

    def _on_drag(self, event):
        if self._drag_ieee:
            cx = self.canvas.canvasx(event.x)
            cy = self.canvas.canvasy(event.y)
            pos = self._positions.get(self._drag_ieee)
            if pos:
                pos[0] = cx - self._drag_dx
                pos[1] = cy - self._drag_dy
                self.redraw()

    def _on_release(self, _event):
        self._drag_ieee = None

    def _on_dbl_click(self, event):
        cx = self.canvas.canvasx(event.x)
        cy = self.canvas.canvasy(event.y)
        ieee = self._node_at(cx, cy)
        if ieee:
            self.app._send_identify_for(ieee)

    def _on_motion(self, event):
        cx = self.canvas.canvasx(event.x)
        cy = self.canvas.canvasy(event.y)
        ieee = self._node_at(cx, cy)
        if ieee:
            self._show_tooltip(ieee, event)
        else:
            self._hide_tooltip()

    def _on_resize(self, _event):
        if self._positions:
            self.redraw()
        else:
            self._do_layout()
            self.redraw()

    # ── Tooltip ────────────────────────────────────────────────────────────────

    def _show_tooltip(self, ieee: str, event):
        # Don't recreate if same node
        if self._tooltip and getattr(self._tooltip, '_ieee', None) == ieee:
            return
        self._hide_tooltip()

        node = self.app._nodes.get(ieee)
        if not node:
            return

        lines = [
            f"  IEEE    {node['ieee_addr'].hex(':').upper()}",
            f"  Short   0x{node['short_addr']:04X}",
            f"  Type    {NODE_TYPES.get(node['node_type'], '?')}",
            f"  Parent  0x{node['parent_addr']:04X}",
            f"  PANID   0x{node['panid']:04X}",
            f"  Channel {node['working_channel']}",
            f"  LQI     {node['lqi']}",
            f"  RSSI    {node['rssi']} dBm",
        ]
        if node['temperature'] is not None:
            lines.append(f"  Temp    {node['temperature']:.2f} °C")
        if node['light'] is not None:
            lines.append(f"  Light   {node['light']}")
        if node['battery'] is not None:
            lines.append(f"  Battery {node['battery']}")
        if node.get('node_name'):
            lines.append(f"  Name    {node['node_name']}")

        tw = tk.Toplevel(self.canvas)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{event.x_root + 18}+{event.y_root - 12}")
        tw._ieee = ieee  # type: ignore

        fr = tk.Frame(tw, bg=C_OVERLAY, bd=1, relief='solid',
                      highlightbackground=C_SUBTEXT, highlightthickness=1)
        fr.pack()
        fill = NODE_COLORS.get(node['node_type'], (C_TEXT,))[0]
        tk.Label(fr, text=f" {NODE_TYPES.get(node['node_type'],'Node')} ",
                 bg=fill, fg='#1e1e2e',
                 font=('Segoe UI', 8, 'bold'), pady=2).pack(fill=tk.X)
        for line in lines:
            tk.Label(fr, text=line, bg=C_OVERLAY, fg=C_TEXT,
                     font=('Consolas', 8), anchor='w', padx=4, pady=1).pack(fill=tk.X)
        tk.Label(fr, text=" Double-click to Identify",
                 bg=C_OVERLAY, fg=C_SUBTEXT,
                 font=('Segoe UI', 7, 'italic'), pady=2).pack(fill=tk.X)

        self._tooltip = tw

    def _hide_tooltip(self):
        if self._tooltip:
            try:
                self._tooltip.destroy()
            except Exception:
                pass
            self._tooltip = None


# ── Main application ──────────────────────────────────────────────────────────

class WSNMonitorApp:

    BAUDRATES = ['9600', '19200', '38400', '57600', '115200']

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("WSN Monitor — AT14341")
        self.root.geometry("1280x760")
        self.root.configure(bg=C_BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._serial: serial.Serial | None = None
        self._running  = False
        self._rx_buf   = bytearray()
        self._lock     = threading.Lock()
        self._nodes: dict[str, dict] = {}   # ieee_hex → node dict

        self._build_styles()
        self._build_ui()
        self._refresh_ports()

    # ── Styles ────────────────────────────────────────────────────────────────

    def _build_styles(self):
        s = ttk.Style()
        s.theme_use('clam')
        s.configure('TFrame',    background=C_BG)
        s.configure('TLabel',    background=C_BG, foreground=C_TEXT,
                    font=('Segoe UI', 9))
        s.configure('TCheckbutton', background=C_BG, foreground=C_TEXT)
        s.configure('TCombobox',
                    fieldbackground=C_OVERLAY, foreground=C_TEXT,
                    background=C_OVERLAY, selectbackground=C_OVERLAY,
                    arrowcolor=C_TEXT)
        s.map('TCombobox', fieldbackground=[('readonly', C_OVERLAY)])
        s.configure('TPanedwindow', background=C_OVERLAY)
        s.configure('Sash', sashthickness=5)

        for name, bg, fg in [
            ('Def.TButton',        C_OVERLAY, C_TEXT),
            ('Connect.TButton',    C_GREEN,   '#1e1e2e'),
            ('Disconnect.TButton', C_RED,     '#1e1e2e'),
            ('Identify.TButton',   C_ORANGE,  '#1e1e2e'),
        ]:
            s.configure(name, background=bg, foreground=fg,
                        borderwidth=0, relief='flat', font=('Segoe UI', 9))
            s.map(name, background=[('active', C_OVERLAY),
                                     ('disabled', '#2a2a3c')])

        s.configure('Treeview',
                    background=C_SURFACE, foreground=C_TEXT,
                    fieldbackground=C_SURFACE, rowheight=24,
                    font=('Consolas', 9))
        s.configure('Treeview.Heading',
                    background=C_OVERLAY, foreground=C_BLUE,
                    font=('Segoe UI', 9, 'bold'))
        s.map('Treeview', background=[('selected', C_OVERLAY)])

    # ── UI layout ─────────────────────────────────────────────────────────────

    def _build_ui(self):
        # ── Toolbar ───────────────────────────────────────────────────────────
        bar = tk.Frame(self.root, bg=C_BG)
        bar.pack(side=tk.TOP, fill=tk.X, padx=8, pady=(6, 0))

        tk.Label(bar, text="Port:", bg=C_BG, fg=C_TEXT,
                 font=('Segoe UI', 9)).pack(side=tk.LEFT)
        self._port_var = tk.StringVar()
        self._port_cb  = ttk.Combobox(bar, textvariable=self._port_var,
                                       width=11, state='readonly')
        self._port_cb.pack(side=tk.LEFT, padx=(3, 2))
        tk.Button(bar, text="⟳", bg=C_OVERLAY, fg=C_TEXT, relief='flat',
                  bd=0, padx=6, font=('Segoe UI', 9),
                  activebackground='#45475a', activeforeground=C_TEXT,
                  command=self._refresh_ports).pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(bar, text="Baud:", bg=C_BG, fg=C_TEXT,
                 font=('Segoe UI', 9)).pack(side=tk.LEFT)
        self._baud_var = tk.StringVar(value='38400')
        ttk.Combobox(bar, textvariable=self._baud_var,
                     values=self.BAUDRATES, width=8,
                     state='readonly').pack(side=tk.LEFT, padx=(3, 10))

        self._conn_btn = ttk.Button(bar, text="Connect",
                                    style='Connect.TButton', width=9,
                                    command=self._connect)
        self._conn_btn.pack(side=tk.LEFT, padx=(0, 3))

        self._disc_btn = ttk.Button(bar, text="Disconnect",
                                    style='Disconnect.TButton', width=10,
                                    command=self._disconnect, state=tk.DISABLED)
        self._disc_btn.pack(side=tk.LEFT, padx=(0, 14))

        self._status_var = tk.StringVar(value="● Disconnected")
        self._status_lbl = tk.Label(bar, textvariable=self._status_var,
                                     bg=C_BG, fg=C_RED,
                                     font=('Segoe UI', 9, 'bold'))
        self._status_lbl.pack(side=tk.LEFT)

        ttk.Button(bar, text="Clear All", style='Def.TButton',
                   command=self._clear_nodes).pack(side=tk.RIGHT, padx=(4, 0))
        self._id_btn = ttk.Button(bar, text="⚡ Identify",
                                   style='Identify.TButton',
                                   command=self._send_identify,
                                   state=tk.DISABLED)
        self._id_btn.pack(side=tk.RIGHT, padx=(4, 0))

        ttk.Separator(self.root, orient='horizontal').pack(fill=tk.X,
                                                            padx=8, pady=4)

        # ── Horizontal split: topology (left) | table+log (right) ─────────────
        hpane = tk.PanedWindow(self.root, orient=tk.HORIZONTAL,
                                bg=C_OVERLAY, sashwidth=5,
                                sashrelief='flat', bd=0)
        hpane.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        # Left — topology
        self.topology = TopologyCanvas(hpane, self)
        hpane.add(self.topology, minsize=320, width=520)

        # Right — vertical split: node table + log
        vpane = tk.PanedWindow(hpane, orient=tk.VERTICAL,
                                bg=C_OVERLAY, sashwidth=5,
                                sashrelief='flat', bd=0)
        hpane.add(vpane, minsize=280)

        tbl_frame = ttk.Frame(vpane)
        vpane.add(tbl_frame, minsize=180)
        self._build_node_table(tbl_frame)

        log_frame = ttk.Frame(vpane)
        vpane.add(log_frame, minsize=100)
        self._build_log(log_frame)

    def _build_node_table(self, parent):
        cols = ('ieee', 'short', 'type', 'parent', 'pan', 'ch',
                'lqi', 'rssi', 'temp', 'light', 'battery', 'pkt', 'name', 'seen')
        self._tree = ttk.Treeview(parent, columns=cols,
                                   show='headings', selectmode='browse')
        specs = [
            ('ieee',    'IEEE Address',   148, 'w'),
            ('short',   'Short',          70,  'center'),
            ('type',    'Type',           85,  'center'),
            ('parent',  'Parent',         70,  'center'),
            ('pan',     'PANID',          60,  'center'),
            ('ch',      'CH',             35,  'center'),
            ('lqi',     'LQI',            40,  'center'),
            ('rssi',    'RSSI dBm',       68,  'center'),
            ('temp',    'Temp °C',        68,  'center'),
            ('light',   'Light',          55,  'center'),
            ('battery', 'Battery',        65,  'center'),
            ('pkt',     'Pkt#',           45,  'center'),
            ('name',    'Name',           90,  'w'),
            ('seen',    'Last Seen',      68,  'center'),
        ]
        for col, heading, width, anchor in specs:
            self._tree.heading(col, text=heading,
                               command=lambda c=col: self._sort_col(c))
            self._tree.column(col, width=width, anchor=anchor, minwidth=28)

        vsb = ttk.Scrollbar(parent, orient=tk.VERTICAL,   command=self._tree.yview)
        hsb = ttk.Scrollbar(parent, orient=tk.HORIZONTAL, command=self._tree.xview)
        self._tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        hsb.pack(side=tk.BOTTOM, fill=tk.X)
        self._tree.pack(fill=tk.BOTH, expand=True)

        self._tree.tag_configure('coordinator', foreground=C_YELLOW)
        self._tree.tag_configure('router',      foreground=C_BLUE)
        self._tree.tag_configure('enddevice',   foreground=C_GREEN)
        self._tree.bind('<<TreeviewSelect>>', self._on_table_select)

    def _build_log(self, parent):
        hdr = tk.Frame(parent, bg=C_BG)
        hdr.pack(fill=tk.X, padx=4, pady=(2, 0))
        tk.Label(hdr, text="Serial Log", bg=C_BG, fg=C_TEXT,
                 font=('Segoe UI', 9, 'bold')).pack(side=tk.LEFT)
        tk.Button(hdr, text="Clear", bg=C_OVERLAY, fg=C_TEXT,
                  relief='flat', bd=0, padx=8,
                  activebackground='#45475a', activeforeground=C_TEXT,
                  font=('Segoe UI', 8),
                  command=self._clear_log).pack(side=tk.RIGHT)
        self._hex_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(hdr, text="Raw hex", variable=self._hex_var,
                        style='TCheckbutton').pack(side=tk.RIGHT, padx=6)

        self._log = scrolledtext.ScrolledText(
            parent, height=6, state=tk.DISABLED,
            bg=C_SURFACE, fg=C_GREEN,
            font=('Consolas', 9), insertbackground=C_TEXT,
            relief='flat', borderwidth=0)
        self._log.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self._log.tag_configure('rx',   foreground=C_GREEN)
        self._log.tag_configure('tx',   foreground=C_BLUE)
        self._log.tag_configure('err',  foreground=C_RED)
        self._log.tag_configure('info', foreground=C_YELLOW)

    # ── Port / connect ────────────────────────────────────────────────────────

    def _refresh_ports(self):
        ports = [p.device for p in serial.tools.list_ports.comports()]
        self._port_cb['values'] = ports
        if ports and self._port_var.get() not in ports:
            self._port_var.set(ports[0])
        if not ports:
            self._port_var.set('')

    def _connect(self):
        port = self._port_var.get()
        if not port:
            messagebox.showerror("WSN Monitor",
                                  "No COM port selected.\nClick ⟳ to refresh.")
            return
        baud = int(self._baud_var.get())
        try:
            self._serial = serial.Serial(port, baud, bytesize=8, parity='N',
                                          stopbits=1, timeout=0.05)
            self._running = True
            self._rx_buf  = bytearray()
            threading.Thread(target=self._read_loop, daemon=True).start()
            self._conn_btn.config(state=tk.DISABLED)
            self._disc_btn.config(state=tk.NORMAL)
            self._status_var.set(f"● {port}  @  {baud} baud")
            self._status_lbl.config(fg=C_GREEN)
            self._log_msg(f"Connected → {port} @ {baud}", 'info')
        except serial.SerialException as exc:
            messagebox.showerror("WSN Monitor", f"Cannot open {port}:\n{exc}")

    def _disconnect(self):
        self._running = False
        try:
            if self._serial and self._serial.is_open:
                self._serial.close()
        except Exception:
            pass
        self._serial = None
        self._conn_btn.config(state=tk.NORMAL)
        self._disc_btn.config(state=tk.DISABLED)
        self._id_btn.config(state=tk.DISABLED)
        self._status_var.set("● Disconnected")
        self._status_lbl.config(fg=C_RED)
        self._log_msg("Disconnected", 'info')

    # ── Serial read loop ──────────────────────────────────────────────────────

    def _read_loop(self):
        while self._running:
            try:
                chunk = self._serial.read(256)
            except Exception as exc:
                if self._running:
                    self.root.after(0, self._log_msg, f"Read error: {exc}", 'err')
                    self.root.after(0, self._disconnect)
                break
            if chunk:
                with self._lock:
                    self._rx_buf.extend(chunk)
                self.root.after(0, self._process_buffer)

    def _process_buffer(self):
        with self._lock:
            buf = bytearray(self._rx_buf)

        pos = 0
        while pos < len(buf) - 1:
            if buf[pos] != DLM or buf[pos + 1] != STX:
                pos += 1
                continue

            # Scan for DLM ETX, skipping DLM DLM pairs
            i = pos + 2
            frame_end = -1
            while i < len(buf) - 1:
                if buf[i] == DLM:
                    if buf[i + 1] == DLM:
                        i += 2
                        continue
                    elif buf[i + 1] == ETX:
                        frame_end = i
                        break
                i += 1

            if frame_end == -1:
                break

            total_end = frame_end + 3   # DLM + ETX + checksum
            if total_end > len(buf):
                break

            raw = bytes(buf[pos:total_end])

            if self._hex_var.get():
                self._log_msg(f"RX  {raw.hex(' ').upper()}", 'rx')

            payload = parse_frame(raw)
            if payload is None:
                self._log_msg("Frame error (checksum/framing)", 'err')
            elif payload:
                cmd = payload[0]
                if cmd == CMD_NETWORK_INFO:
                    node = parse_network_info(payload)
                    if node:
                        self._update_node(node)
                    else:
                        self._log_msg("Malformed Network Info payload", 'err')
                else:
                    self._log_msg(f"Unknown command 0x{cmd:02X}", 'info')

            pos = total_end

        with self._lock:
            self._rx_buf = bytearray(buf[pos:])

    # ── Node management ───────────────────────────────────────────────────────

    def _update_node(self, node: dict):
        ieee_hex   = node['ieee_addr'].hex(':').upper()
        short_str  = f"0x{node['short_addr']:04X}"
        parent_str = f"0x{node['parent_addr']:04X}"
        pan_str    = f"0x{node['panid']:04X}"
        type_str   = NODE_TYPES.get(node['node_type'], f"?{node['node_type']}")
        temp_str   = f"{node['temperature']:.2f}" if node['temperature'] is not None else "—"
        light_str  = str(node['light'])   if node['light']       is not None else "—"
        bat_str    = str(node['battery']) if node['battery']      is not None else "—"
        pkt_str    = str(node['packet_num']) if node['packet_num'] is not None else "—"
        name_str   = node.get('node_name') or "—"
        seen_str   = datetime.now().strftime('%H:%M:%S')
        tag        = {0: 'coordinator', 1: 'router', 2: 'enddevice'}.get(
                        node['node_type'], '')

        values = (ieee_hex, short_str, type_str, parent_str, pan_str,
                  str(node['working_channel']),
                  str(node['lqi']), str(node['rssi']),
                  temp_str, light_str, bat_str, pkt_str, name_str, seen_str)

        is_new = ieee_hex not in self._nodes
        self._nodes[ieee_hex] = node

        # Update table row
        for item in self._tree.get_children():
            if self._tree.item(item, 'values')[0] == ieee_hex:
                self._tree.item(item, values=values, tags=(tag,))
                break
        else:
            self._tree.insert('', tk.END, values=values, tags=(tag,))

        # Update topology
        self.topology.redraw()

        if is_new:
            self._log_msg(
                f"New node: {short_str} ({type_str})  IEEE={ieee_hex}", 'info')
        else:
            self._log_msg(
                f"Node {short_str} ({type_str})  "
                f"T={temp_str}°C  L={light_str}  B={bat_str}  "
                f"LQI={node['lqi']}  RSSI={node['rssi']}dBm", 'rx')

    def _select_node_in_table(self, ieee_hex: str):
        """Called by TopologyCanvas when a node is clicked."""
        for item in self._tree.get_children():
            if self._tree.item(item, 'values')[0] == ieee_hex:
                self._tree.selection_set(item)
                self._tree.see(item)
                break
        self._id_btn.config(
            state=tk.NORMAL if self._serial and self._serial.is_open
            else tk.DISABLED)

    def _on_table_select(self, _event=None):
        sel = self._tree.selection()
        if sel:
            ieee = self._tree.item(sel[0], 'values')[0]
            self.topology._selected = ieee
            self.topology.redraw()
            self._id_btn.config(
                state=tk.NORMAL if self._serial and self._serial.is_open
                else tk.DISABLED)
        else:
            self._id_btn.config(state=tk.DISABLED)

    def _send_identify(self):
        """Send Identify for the currently selected node (toolbar button)."""
        sel = self._tree.selection()
        if not sel:
            return
        ieee_hex = self._tree.item(sel[0], 'values')[0]
        self._send_identify_for(ieee_hex)

    def _send_identify_for(self, ieee_hex: str):
        """Send Identify command to a specific node (also called from topology)."""
        if not self._serial or not self._serial.is_open:
            return
        node = self._nodes.get(ieee_hex)
        if not node:
            return
        try:
            frame = build_identify_frame(node['ieee_addr'])
            self._serial.write(frame)
            self._log_msg(
                f"TX Identify → {ieee_hex}  [{frame.hex(' ').upper()}]", 'tx')
        except serial.SerialException as exc:
            self._log_msg(f"TX error: {exc}", 'err')

    def _clear_nodes(self):
        for item in self._tree.get_children():
            self._tree.delete(item)
        self._nodes.clear()
        self.topology._positions.clear()
        self.topology._selected = None
        self.topology.redraw()
        self._id_btn.config(state=tk.DISABLED)

    def _sort_col(self, col):
        items = [(self._tree.set(k, col), k) for k in self._tree.get_children('')]
        items.sort(key=lambda t: t[0].lower())
        for idx, (_, k) in enumerate(items):
            self._tree.move(k, '', idx)

    # ── Log ───────────────────────────────────────────────────────────────────

    def _log_msg(self, msg: str, tag: str = 'info'):
        ts = datetime.now().strftime('%H:%M:%S.%f')[:-3]
        self._log.config(state=tk.NORMAL)
        self._log.insert(tk.END, f"[{ts}]  {msg}\n", tag)
        self._log.see(tk.END)
        self._log.config(state=tk.DISABLED)

    def _clear_log(self):
        self._log.config(state=tk.NORMAL)
        self._log.delete('1.0', tk.END)
        self._log.config(state=tk.DISABLED)

    def _on_close(self):
        self._running = False
        try:
            if self._serial and self._serial.is_open:
                self._serial.close()
        except Exception:
            pass
        self.root.destroy()


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    root = tk.Tk()
    WSNMonitorApp(root)
    root.mainloop()