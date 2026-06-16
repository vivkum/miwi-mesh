"""
WSN Monitor GUI — AT14341 Protocol Implementation
Communicates with a WSNDemo coordinator over UART (serial).

Protocol reference: Atmel AT14341 Application Note
  Frame:   [DLM, STX] [escaped payload] [DLM, ETX] [checksum]
  DLM=0x10  STX=0x02  ETX=0x03
  DLM in payload is doubled (byte stuffing).
  Checksum = sum of all frame bytes except checksum itself, truncated to 1 byte.

Commands (embedded → PC):
  0x01  Network Information — periodic node data

Commands (PC → embedded):
  0x10  Identify — blink a node's LED

Dependencies:  pip install pyserial
"""

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import serial
import serial.tools.list_ports
import threading
import struct
from datetime import datetime

# ── Protocol constants ────────────────────────────────────────────────────────
STX = 0x02
ETX = 0x03
DLM = 0x10

CMD_NETWORK_INFO = 0x01
CMD_IDENTIFY     = 0x10

NODE_TYPES = {0: "Coordinator", 1: "Router", 2: "End Device"}

AF_BOARD_TYPE1   = 0x01   # Battery + Temperature + Light (4 bytes each)
AF_PACKET_NUM    = 0x05   # 2 bytes
AF_TIMESTAMP     = 0x06   # 4 bytes
AF_ACTIVE_PERIOD = 0x07   # 4 bytes
AF_NODE_NAME     = 0x20   # null-terminated ASCII


# ── Protocol helpers ──────────────────────────────────────────────────────────

def _escape_dlm(data: bytes) -> bytes:
    """Double any DLM bytes in payload (byte stuffing)."""
    out = bytearray()
    for b in data:
        out.append(b)
        if b == DLM:
            out.append(DLM)
    return bytes(out)


def _unescape_dlm(data: bytes) -> bytes:
    """Remove DLM doubling from a raw payload region."""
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
    """
    Wrap a message (type + payload) in the AT14341 frame envelope.
    Frame layout: [DLM STX] [escaped message] [DLM ETX] [checksum]
    """
    escaped = _escape_dlm(message)
    start   = bytes([DLM, STX])
    end     = bytes([DLM, ETX])
    body    = start + escaped + end
    checksum = sum(body) & 0xFF
    return body + bytes([checksum])


def build_identify_frame(ieee_addr: bytes) -> bytes:
    """
    Identify Command (0x10):
      Command_ID (1 B) | Destination Address (8 B) | Duration (2 B) | Period (2 B)
      Duration = 0x0BB8 (3000 ms), Period = 0x0064 (100 ms)
    """
    payload = bytes([CMD_IDENTIFY]) + ieee_addr + struct.pack('<HH', 0x0BB8, 0x0064)
    return build_frame(payload)


def parse_frame(raw: bytes):
    """
    Validate and decode a raw frame buffer.
    Returns unescaped payload bytes, or None on error.
    raw must be: [DLM STX ... DLM ETX checksum]
    """
    if len(raw) < 5:
        return None
    if raw[0] != DLM or raw[1] != STX:
        return None
    if raw[-3] != DLM or raw[-2] != ETX:
        return None
    expected_cs = sum(raw[:-1]) & 0xFF
    if raw[-1] != expected_cs:
        return None
    return _unescape_dlm(raw[2:-3])


def parse_network_info(payload: bytes) -> dict:
    """
    Parse a Network Information Command (0x01) payload.
    Returns a dict of node fields, or None if payload is too short.
    """
    MIN_SIZE = 27  # 1+1+8+2+4+4+2+1+2+1+1
    if len(payload) < MIN_SIZE:
        return None

    off = 0
    def u8():  nonlocal off; v = payload[off]; off += 1; return v
    def u16(): nonlocal off; v = struct.unpack_from('<H', payload, off)[0]; off += 2; return v
    def u32(): nonlocal off; v = struct.unpack_from('<I', payload, off)[0]; off += 4; return v
    def i32(): nonlocal off; v = struct.unpack_from('<i', payload, off)[0]; off += 4; return v

    cmd_id          = u8()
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
    # RSSI is signed in practice (dBm)
    rssi            = rssi_raw if rssi_raw < 128 else rssi_raw - 256

    node = {
        'ieee_addr': ieee_addr,
        'node_type': node_type,
        'short_addr': short_addr,
        'sw_version': sw_version,
        'channel_mask': channel_mask,
        'panid': panid,
        'working_channel': working_channel,
        'parent_addr': parent_addr,
        'lqi': lqi,
        'rssi': rssi,
        # Additional fields (populated below)
        'battery': None, 'temperature': None, 'light': None,
        'packet_num': None, 'timestamp': None,
        'active_period': None, 'node_name': None,
    }

    # Parse additional TLV fields
    while off + 2 <= len(payload):
        ftype = payload[off];     off += 1
        fsize = payload[off];     off += 1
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


# ── GUI ───────────────────────────────────────────────────────────────────────

class WSNMonitorApp:

    # ── Colour palette (Catppuccin-Mocha-ish) ─────────────────────────────────
    C_BG      = '#1e1e2e'
    C_SURFACE = '#181825'
    C_OVERLAY = '#313244'
    C_TEXT    = '#cdd6f4'
    C_GREEN   = '#a6e3a1'
    C_RED     = '#f38ba8'
    C_BLUE    = '#89b4fa'
    C_YELLOW  = '#f9e2af'
    C_ORANGE  = '#fab387'

    BAUDRATES = ['9600', '19200', '38400', '57600', '115200']

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("WSN Monitor — AT14341")
        self.root.geometry("1150x720")
        self.root.configure(bg=self.C_BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._serial: serial.Serial | None = None
        self._running  = False
        self._rx_buf   = bytearray()
        self._nodes: dict[str, dict] = {}   # ieee_hex → node dict
        self._lock = threading.Lock()

        self._build_styles()
        self._build_ui()
        self._refresh_ports()

    # ── Style ─────────────────────────────────────────────────────────────────

    def _build_styles(self):
        s = ttk.Style()
        s.theme_use('clam')

        s.configure('TFrame',    background=self.C_BG)
        s.configure('TLabel',    background=self.C_BG,      foreground=self.C_TEXT, font=('Segoe UI', 9))
        s.configure('TCheckbutton', background=self.C_BG,   foreground=self.C_TEXT)
        s.configure('TCombobox', fieldbackground=self.C_OVERLAY, foreground=self.C_TEXT,
                    background=self.C_OVERLAY, selectbackground=self.C_OVERLAY,
                    arrowcolor=self.C_TEXT)
        s.map('TCombobox', fieldbackground=[('readonly', self.C_OVERLAY)])

        for name, bg, fg in [
            ('Def.TButton',     self.C_OVERLAY, self.C_TEXT),
            ('Connect.TButton', self.C_GREEN,   '#1e1e2e'),
            ('Disconnect.TButton', self.C_RED,  '#1e1e2e'),
            ('Identify.TButton',   self.C_ORANGE,'#1e1e2e'),
            ('Warn.TButton',    self.C_YELLOW,  '#1e1e2e'),
        ]:
            s.configure(name, background=bg, foreground=fg, borderwidth=0,
                        relief='flat', font=('Segoe UI', 9))
            s.map(name, background=[('active', self.C_OVERLAY)])

        s.configure('Treeview',
                    background=self.C_SURFACE, foreground=self.C_TEXT,
                    fieldbackground=self.C_SURFACE, rowheight=24,
                    font=('Consolas', 9))
        s.configure('Treeview.Heading',
                    background=self.C_OVERLAY, foreground=self.C_BLUE,
                    font=('Segoe UI', 9, 'bold'))
        s.map('Treeview', background=[('selected', self.C_OVERLAY)])

    # ── UI layout ─────────────────────────────────────────────────────────────

    def _build_ui(self):
        # ── Toolbar ──────────────────────────────────────────────────────────
        bar = ttk.Frame(self.root)
        bar.pack(side=tk.TOP, fill=tk.X, padx=8, pady=(6, 0))

        ttk.Label(bar, text="Port:").pack(side=tk.LEFT)
        self._port_var = tk.StringVar()
        self._port_cb  = ttk.Combobox(bar, textvariable=self._port_var,
                                       width=11, state='readonly')
        self._port_cb.pack(side=tk.LEFT, padx=(3, 2))

        ttk.Button(bar, text="⟳", width=3, style='Def.TButton',
                   command=self._refresh_ports).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(bar, text="Baud:").pack(side=tk.LEFT)
        self._baud_var = tk.StringVar(value='38400')
        ttk.Combobox(bar, textvariable=self._baud_var, values=self.BAUDRATES,
                     width=8, state='readonly').pack(side=tk.LEFT, padx=(3, 10))

        self._conn_btn = ttk.Button(bar, text="Connect", style='Connect.TButton',
                                    width=9, command=self._connect)
        self._conn_btn.pack(side=tk.LEFT, padx=(0, 3))
        self._disc_btn = ttk.Button(bar, text="Disconnect", style='Disconnect.TButton',
                                    width=10, command=self._disconnect, state=tk.DISABLED)
        self._disc_btn.pack(side=tk.LEFT, padx=(0, 14))

        self._status_var = tk.StringVar(value="● Disconnected")
        self._status_lbl = ttk.Label(bar, textvariable=self._status_var,
                                      foreground=self.C_RED, font=('Segoe UI', 9, 'bold'))
        self._status_lbl.pack(side=tk.LEFT)

        # Right-side buttons
        ttk.Button(bar, text="Clear Nodes", style='Def.TButton',
                   command=self._clear_nodes).pack(side=tk.RIGHT, padx=(4, 0))
        self._id_btn = ttk.Button(bar, text="⚡ Identify Node", style='Identify.TButton',
                                   command=self._send_identify, state=tk.DISABLED)
        self._id_btn.pack(side=tk.RIGHT, padx=(4, 0))

        # ── Separator ─────────────────────────────────────────────────────────
        ttk.Separator(self.root, orient='horizontal').pack(fill=tk.X, padx=8, pady=4)

        # ── Paned: node table (top) + log (bottom) ────────────────────────────
        pw = tk.PanedWindow(self.root, orient=tk.VERTICAL,
                             bg=self.C_OVERLAY, sashwidth=5, sashrelief='flat')
        pw.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        # Node table
        tbl = ttk.Frame(pw)
        pw.add(tbl, minsize=220)
        self._build_node_table(tbl)

        # Log
        log_frame = ttk.Frame(pw)
        pw.add(log_frame, minsize=110)
        self._build_log(log_frame)

    def _build_node_table(self, parent):
        cols = ('ieee', 'short', 'type', 'parent', 'pan', 'ch',
                'lqi', 'rssi', 'temp', 'light', 'battery', 'pkt', 'name', 'seen')
        self._tree = ttk.Treeview(parent, columns=cols, show='headings', selectmode='browse')

        specs = [
            ('ieee',    'IEEE Address',  150, tk.W),
            ('short',   'Short Addr',     80, tk.CENTER),
            ('type',    'Type',           90, tk.CENTER),
            ('parent',  'Parent',         80, tk.CENTER),
            ('pan',     'PANID',          65, tk.CENTER),
            ('ch',      'CH',             40, tk.CENTER),
            ('lqi',     'LQI',            45, tk.CENTER),
            ('rssi',    'RSSI (dBm)',      75, tk.CENTER),
            ('temp',    'Temp (°C)',       80, tk.CENTER),
            ('light',   'Light',          65, tk.CENTER),
            ('battery', 'Battery',        70, tk.CENTER),
            ('pkt',     'Pkt #',          55, tk.CENTER),
            ('name',    'Name',           100, tk.W),
            ('seen',    'Last Seen',       75, tk.CENTER),
        ]
        for col, heading, width, anchor in specs:
            self._tree.heading(col, text=heading,
                               command=lambda c=col: self._sort_column(c))
            self._tree.column(col, width=width, anchor=anchor, minwidth=30)

        vsb = ttk.Scrollbar(parent, orient=tk.VERTICAL,   command=self._tree.yview)
        hsb = ttk.Scrollbar(parent, orient=tk.HORIZONTAL, command=self._tree.xview)
        self._tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        vsb.pack(side=tk.RIGHT,  fill=tk.Y)
        hsb.pack(side=tk.BOTTOM, fill=tk.X)
        self._tree.pack(fill=tk.BOTH, expand=True)

        self._tree.bind('<<TreeviewSelect>>', self._on_node_select)
        self._tree.tag_configure('coordinator', foreground=self.C_YELLOW)
        self._tree.tag_configure('router',      foreground=self.C_BLUE)
        self._tree.tag_configure('enddevice',   foreground=self.C_GREEN)

    def _build_log(self, parent):
        hdr = ttk.Frame(parent)
        hdr.pack(fill=tk.X, padx=4, pady=(2, 0))
        ttk.Label(hdr, text="Serial Log", font=('Segoe UI', 9, 'bold')).pack(side=tk.LEFT)
        ttk.Button(hdr, text="Clear", style='Def.TButton',
                   command=self._clear_log).pack(side=tk.RIGHT)
        self._hex_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(hdr, text="Show raw hex", variable=self._hex_var,
                        style='TCheckbutton').pack(side=tk.RIGHT, padx=8)

        self._log = scrolledtext.ScrolledText(
            parent, height=7, state=tk.DISABLED,
            bg=self.C_SURFACE, fg=self.C_GREEN,
            font=('Consolas', 9), insertbackground=self.C_TEXT,
            relief='flat', borderwidth=0)
        self._log.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self._log.tag_configure('rx',   foreground=self.C_GREEN)
        self._log.tag_configure('tx',   foreground=self.C_BLUE)
        self._log.tag_configure('err',  foreground=self.C_RED)
        self._log.tag_configure('info', foreground=self.C_YELLOW)

    # ── Port management ───────────────────────────────────────────────────────

    def _refresh_ports(self):
        ports = [p.device for p in serial.tools.list_ports.comports()]
        self._port_cb['values'] = ports
        if ports and self._port_var.get() not in ports:
            self._port_var.set(ports[0])
        if not ports:
            self._port_var.set('')

    # ── Connection ────────────────────────────────────────────────────────────

    def _connect(self):
        port = self._port_var.get()
        if not port:
            messagebox.showerror("WSN Monitor", "No COM port selected.\nClick ⟳ to refresh the list.")
            return
        baud = int(self._baud_var.get())
        try:
            self._serial = serial.Serial(
                port, baud, bytesize=8, parity='N', stopbits=1,
                timeout=0.05, xonxoff=False, rtscts=False)
            self._running = True
            self._rx_buf  = bytearray()
            threading.Thread(target=self._read_loop, daemon=True).start()
            self._conn_btn.config(state=tk.DISABLED)
            self._disc_btn.config(state=tk.NORMAL)
            self._status_var.set(f"● {port}  @  {baud} baud")
            self._status_lbl.config(foreground=self.C_GREEN)
            self._log_msg(f"Connected → {port} @ {baud}", 'info')
        except serial.SerialException as exc:
            messagebox.showerror("WSN Monitor", f"Could not open {port}:\n{exc}")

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
        self._status_lbl.config(foreground=self.C_RED)
        self._log_msg("Disconnected", 'info')

    # ── Serial read loop (background thread) ──────────────────────────────────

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
        """Called on main thread; scan buffer for complete frames."""
        with self._lock:
            buf = bytearray(self._rx_buf)

        pos = 0
        while pos < len(buf) - 1:
            # Locate frame start
            if buf[pos] != DLM or buf[pos + 1] != STX:
                pos += 1
                continue

            # Scan for DLM ETX (skipping escaped DLM DLM pairs)
            i = pos + 2
            frame_end = -1
            while i < len(buf) - 1:
                if buf[i] == DLM:
                    nxt = buf[i + 1]
                    if nxt == DLM:
                        i += 2          # escaped DLM in payload — skip both
                        continue
                    elif nxt == ETX:
                        frame_end = i   # DLM ETX starts here
                        break
                i += 1

            if frame_end == -1:
                break                   # frame not yet complete

            # +2 = DLM ETX, +1 = checksum
            frame_total_end = frame_end + 3
            if frame_total_end > len(buf):
                break                   # checksum byte not received yet

            raw = bytes(buf[pos:frame_total_end])

            if self._hex_var.get():
                self.root.after(0, self._log_msg,
                                f"RX  {raw.hex(' ').upper()}", 'rx')

            payload = parse_frame(raw)
            if payload is None:
                self._log_msg("Frame error (bad checksum or framing)", 'err')
            elif len(payload) > 0:
                cmd = payload[0]
                if cmd == CMD_NETWORK_INFO:
                    node = parse_network_info(payload)
                    if node:
                        self._update_node(node)
                    else:
                        self._log_msg("Malformed Network Info payload", 'err')
                else:
                    self._log_msg(f"Unknown command 0x{cmd:02X}", 'info')

            pos = frame_total_end

        with self._lock:
            self._rx_buf = bytearray(buf[pos:])

    # ── Node table update ─────────────────────────────────────────────────────

    def _update_node(self, node: dict):
        ieee_hex  = node['ieee_addr'].hex(':').upper()
        short_str = f"0x{node['short_addr']:04X}"
        parent_str= f"0x{node['parent_addr']:04X}"
        pan_str   = f"0x{node['panid']:04X}"
        type_str  = NODE_TYPES.get(node['node_type'], f"?{node['node_type']}")
        temp_str  = (f"{node['temperature']:.2f}" if node['temperature'] is not None else "—")
        light_str = (str(node['light'])            if node['light']       is not None else "—")
        bat_str   = (str(node['battery'])          if node['battery']     is not None else "—")
        pkt_str   = (str(node['packet_num'])       if node['packet_num']  is not None else "—")
        name_str  = node['node_name'] or "—"
        seen_str  = datetime.now().strftime('%H:%M:%S')

        tag = {0: 'coordinator', 1: 'router', 2: 'enddevice'}.get(node['node_type'], '')

        values = (ieee_hex, short_str, type_str, parent_str, pan_str,
                  str(node['working_channel']),
                  str(node['lqi']), str(node['rssi']),
                  temp_str, light_str, bat_str, pkt_str, name_str, seen_str)

        self._nodes[ieee_hex] = node

        for item in self._tree.get_children():
            if self._tree.item(item, 'values')[0] == ieee_hex:
                self._tree.item(item, values=values, tags=(tag,))
                self._log_msg(
                    f"Node {short_str} ({type_str})  "
                    f"T={temp_str}°C  L={light_str}  B={bat_str}  "
                    f"LQI={node['lqi']}  RSSI={node['rssi']}dBm", 'rx')
                return

        self._tree.insert('', tk.END, values=values, tags=(tag,))
        self._log_msg(f"New node: {short_str} ({type_str})  IEEE={ieee_hex}", 'info')

    # ── Identify command ──────────────────────────────────────────────────────

    def _send_identify(self):
        sel = self._tree.selection()
        if not sel or not self._serial:
            return
        ieee_hex = self._tree.item(sel[0], 'values')[0]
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

    # ── Node table helpers ────────────────────────────────────────────────────

    def _on_node_select(self, _event=None):
        sel = self._tree.selection()
        state = tk.NORMAL if sel and self._serial and self._serial.is_open else tk.DISABLED
        self._id_btn.config(state=state)

    def _clear_nodes(self):
        for item in self._tree.get_children():
            self._tree.delete(item)
        self._nodes.clear()
        self._id_btn.config(state=tk.DISABLED)

    def _sort_column(self, col):
        """Click column header to sort."""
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

    # ── Window close ──────────────────────────────────────────────────────────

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