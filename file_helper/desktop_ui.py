"""桌面端主窗口界面（双栏现代化布局 + 聊天式收发 + 防抖原地更新 + 二维码零位移）与程序入口。"""

import base64
import ctypes
import datetime
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import config as _cfg
from .config import (
    APP_DIR,
    APP_NAME,
    BUSY,
    CANCEL,
    CHAT_BG,
    DEBUG_LOG_FILE,
    DND_FILES,
    DONE,
    DRAFT,
    FAIL,
    INK,
    MISSING,
    MUTED,
    NO,
    PAPER,
    READY,
    RECEIVED,
    SIDEBAR_BG,
    TEAL,
    TEAL_HOVER,
    TRANSPORT_MODES,
    TkinterDnD,
    WAIT,
    dlog,
    local_addresses,
    rate_text,
    set_debug,
    size_text,
    tkwebui,
)
from .transport_lan import Peers
from .tunnel import find_cloudflared
from .web_server import TransferServer
from .win_utils import (
    _attach_unified_chrome,
    _install_crisp_buttons,
    _make_app_icon,
    _make_pill_icon,
    clipboard_formats,
    hotspot_control,
    item_icon,
    reveal_path,
    set_windows_clipboard,
    windows_clipboard,
)


def _format_chat_time(ts):
    dt = datetime.datetime.fromtimestamp(ts)
    now = datetime.datetime.now()
    hm = dt.strftime("%H:%M")
    if dt.date() == now.date():
        return f"今天 {hm}"
    if (now.date() - dt.date()).days == 1:
        return f"昨天 {hm}"
    return dt.strftime("%m/%d %H:%M")


class Window:
    def __init__(self, root, server):
        self.root, self.server = root, server
        self.nearby, self.book = server.nearby, server.book
        self.url = tk.StringVar()
        self.addr_display = tk.StringVar()
        self.status = tk.StringVar(value="等待设备访问链接或在局域网中出现")
        self.peer_title = tk.StringVar(value=APP_NAME)
        self.qr_mode = "lan"
        self.remote_starting = False
        self.addresses, self.known, self.images = [], {}, {}
        self.selected = None
        root.title(APP_NAME)
        if sys.platform == "win32":
            dpi = ctypes.windll.user32.GetDpiForWindow(root.winfo_id()) or 96
            root.tk.call("tk", "scaling", dpi / 72)
        tkwebui.apply_theme(root, accent=TEAL, accent_hover=TEAL_HOVER)
        root.configure(bg=PAPER)
        self.scale = root.winfo_fpixels("1i") / 96
        px = self.px
        self._app_icons = (_make_app_icon(root, 32), _make_app_icon(root, 16))
        self._title_icon = _make_app_icon(root, px(18), outer_bg=PAPER)
        try:
            root.iconphoto(True, *self._app_icons)
        except tk.TclError:
            pass
        root.geometry(f"{px(980)}x{px(620)}")
        root.minsize(px(820), px(520))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        style = ttk.Style(root)
        _install_crisp_buttons(root, style, px)
        style.configure(
            "Sidebar.Treeview",
            rowheight=px(36),
            background=SIDEBAR_BG,
            fieldbackground=SIDEBAR_BG,
            foreground=INK,
            borderwidth=0,
            relief="flat",
            font=("Microsoft YaHei UI", 10),
        )
        style.layout("Sidebar.Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
        style.map(
            "Sidebar.Treeview",
            background=[("selected", "#d0e6dc")],
            foreground=[("selected", INK)],
        )

        # Unified titlebar
        titlebar, self.chrome = _attach_unified_chrome(root, APP_NAME, PAPER, px, icon_img=self._title_icon)
        titlebar.grid(row=0, column=0, sticky="ew")

        # Main two-column workspace (left mint sidebar + right full-height chat card)
        area = tk.Frame(root, bg=PAPER)
        area.grid(row=1, column=0, sticky="nsew", padx=px(12), pady=(px(4), 0))
        area.columnconfigure(0, minsize=px(244), weight=0)
        area.columnconfigure(1, weight=1)
        area.rowconfigure(0, weight=1)

        # ---- Left Sidebar ----
        left = ttk.Frame(area, style="SidebarCard.TFrame", padding=px(12))
        left.grid(row=0, column=0, sticky="nsew", padx=(0, px(10)))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)

        dev_hdr = tk.Frame(left, bg=SIDEBAR_BG)
        dev_hdr.grid(row=0, column=0, sticky="ew", pady=(0, px(8)))
        tk.Label(dev_hdr, text="设备列表", bg=SIDEBAR_BG, fg=INK, font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        self.tool(dev_hdr, "刷新设备列表", self.refresh_devices, style_name="Side.Icon.TButton").pack(side="right")

        dev_box = tk.Frame(left, bg=SIDEBAR_BG)
        dev_box.grid(row=1, column=0, sticky="nsew")
        dev_box.columnconfigure(0, weight=1)
        dev_box.rowconfigure(0, weight=1)
        self.devices = ttk.Treeview(dev_box, show="tree", height=6, selectmode="browse", style="Sidebar.Treeview")
        self.devices.column("#0", width=px(195), minwidth=px(140))
        self.devices.grid(row=0, column=0, sticky="nsew")
        dev_sb = ttk.Scrollbar(dev_box, orient="vertical", command=self.devices.yview)
        dev_sb.grid(row=0, column=1, sticky="ns")
        self.devices.configure(yscrollcommand=dev_sb.set)
        self.devices.bind("<<TreeviewSelect>>", self.select_device)

        # Hairline separator above bottom connection dock
        tk.Frame(left, bg="#d4e3dc", height=1).grid(row=2, column=0, sticky="ew", pady=(px(10), px(10)))

        # Bottom connection & QR dock inside left sidebar
        dock = tk.Frame(left, bg=SIDEBAR_BG)
        dock.grid(row=3, column=0, sticky="ew")
        dock.columnconfigure(0, weight=1)

        tk.Label(dock, text="连接地址（点击复制）", bg=SIDEBAR_BG, fg="#566e67", font=("Microsoft YaHei UI", 9)).grid(
            row=0, column=0, sticky="w", pady=(0, px(4))
        )

        # Single sleek click-to-copy address box (no dropdown or extra copy button; right-click switches NIC if multiple)
        self._copy_flash_after = None
        self.addr_btn = ttk.Button(
            dock, textvariable=self.addr_display, style="Side.Addr.TButton", command=self.copy, cursor="hand2"
        )
        self.addr_btn.grid(row=1, column=0, sticky="ew", pady=(0, px(8)))
        tkwebui.Tooltip(self.addr_btn, "点击直接复制当前完整链接（多网卡时可右键切换）")
        self.addr_menu = tkwebui.ThemedMenu(root, tearoff=False)
        self.addr_btn.bind("<Button-3>", self._show_addr_menu)

        # Local / Remote toggle buttons
        sw_row = tk.Frame(dock, bg=SIDEBAR_BG)
        sw_row.grid(row=2, column=0, sticky="ew", pady=(0, px(10)))
        sw_row.columnconfigure(0, weight=1, uniform="qrsw")
        sw_row.columnconfigure(1, weight=1, uniform="qrsw")
        self.btn_qr_lan = ttk.Button(
            sw_row, text="本地", style="Side.QrActive.TButton", command=lambda: self.switch_qr_mode("lan")
        )
        self.btn_qr_lan.grid(row=0, column=0, sticky="ew", padx=(0, px(4)))
        self.btn_qr_remote = ttk.Button(
            sw_row, text="远程", style="Side.Qr.TButton", command=lambda: self.switch_qr_mode("remote")
        )
        self.btn_qr_remote.grid(row=0, column=1, sticky="ew", padx=(px(4), 0))
        self.stop_remote_btn = ttk.Button(
            sw_row, text=chr(0xe711) if sys.platform == "win32" else "×", width=2,
            style="Side.CloseRem.TButton", command=self.stop_remote_web,
        )
        tkwebui.Tooltip(self.stop_remote_btn, "关闭远程隧道")

        # QR code on left + [配对] / [热点] stacked pills on right
        qr_area = tk.Frame(dock, bg=SIDEBAR_BG)
        qr_area.grid(row=3, column=0, sticky="ew")
        qr_area.columnconfigure(1, weight=1)

        self.qr_size = px(106)
        qr_box = ttk.Frame(qr_area, style="SideQrBox.TFrame", padding=px(5))
        qr_box.grid(row=0, column=0, sticky="nsw")
        self.qr = tk.Label(qr_box, bg="#ffffff", width=self.qr_size, height=self.qr_size, bd=0, highlightthickness=0)
        self.qr.pack()

        side_pills = tk.Frame(qr_area, bg=SIDEBAR_BG)
        side_pills.grid(row=0, column=1, sticky="nsew", padx=(px(10), 0))
        side_pills.columnconfigure(0, weight=1)
        side_pills.rowconfigure(0, weight=1)
        side_pills.rowconfigure(1, weight=1)
        self._ic_pair = _make_pill_icon(root, "pair", px(15), INK)
        self._ic_hot = _make_pill_icon(root, "hotspot", px(15), INK)
        btn_pair = ttk.Button(
            side_pills, text=" 配对", image=self._ic_pair, compound="left",
            style="Side.Pill.TButton", command=self.pair_dialog,
        )
        btn_pair.grid(row=0, column=0, sticky="ew", pady=(0, px(5)))
        tkwebui.Tooltip(btn_pair, "通过链接与另一台电脑配对")
        if sys.platform == "win32":
            btn_hot = ttk.Button(
                side_pills, text=" 热点", image=self._ic_hot, compound="left",
                style="Side.Pill.TButton", command=self.hotspot,
            )
            btn_hot.grid(row=1, column=0, sticky="ew", pady=(px(5), 0))
            tkwebui.Tooltip(btn_hot, "一键开启本机移动热点直连加速")

        self.refresh()

        # ---- Right Full-Height Chat Card ----
        right = ttk.Frame(area, style="MainCard.TFrame", padding=px(14))
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        hdr = tk.Frame(right, bg="#ffffff")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, px(8)))
        tk.Label(hdr, textvariable=self.peer_title, bg="#ffffff", fg=INK, font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")

        self.chat_bg = CHAT_BG
        self.chat_cards = {}
        self.time_seps = []
        self.thumb_cache = {}
        self.failed_notified = set()
        self._last_scroll_bbox = None
        self._last_ts_rendered = 0.0

        chat_wrap = ttk.Frame(right, style="ChatArea.TFrame", padding=(px(4), px(4), px(3), px(4)))
        chat_wrap.grid(row=1, column=0, sticky="nsew")
        chat_wrap.columnconfigure(0, weight=1)
        chat_wrap.rowconfigure(0, weight=1)

        self.chat_canvas = tk.Canvas(chat_wrap, bg=self.chat_bg, bd=0, highlightthickness=0)
        self.chat_canvas.grid(row=0, column=0, sticky="nsew")
        self.chat_bar = ttk.Scrollbar(chat_wrap, orient="vertical", command=self.chat_canvas.yview)
        self.chat_bar.grid(row=0, column=1, sticky="ns")
        self.chat_canvas.configure(yscrollcommand=self.chat_bar.set)
        self.chat_inner = tk.Frame(self.chat_canvas, bg=self.chat_bg)
        self._chat_win = self.chat_canvas.create_window((0, 0), window=self.chat_inner, anchor="nw")
        self.chat_inner.bind("<Configure>", self._on_chat_inner_config)
        self.chat_canvas.bind("<Configure>", self._on_chat_canvas_config)
        self._bind_chat_wheel(self.chat_canvas)
        self._bind_chat_wheel(self.chat_inner)

        self.empty = tk.Label(
            self.chat_canvas,
            text="选择左侧设备后，输入文字、粘贴图片或拖入文件即可直接发送\n（文字、图片及 ≤10 MB 文件/文件夹将自动接收）",
            bg=self.chat_bg, fg="#748a83", font=("Microsoft YaHei UI", 10), justify="center",
        )
        self.empty.place(relx=0.5, rely=0.5, anchor="center")
        self.item_menu = tkwebui.ThemedMenu(root, tearoff=False)

        # WeChat-style unified rounded composer box
        self.composer_box = ttk.Frame(right, style="Composer.TFrame", padding=(px(11), px(8), px(11), px(8)))
        self.composer_box.grid(row=2, column=0, sticky="ew", pady=(px(10), 0))
        self.composer_box.columnconfigure(0, weight=1)

        self._placeholder = "输入文字或拖入文件…"
        self._placeholder_on = True
        self.chat_input = tk.Text(
            self.composer_box, height=2, wrap="word", font=("Microsoft YaHei UI", 10),
            bg="#ffffff", fg="#94a6a0", insertbackground=INK, relief="flat", bd=0,
            highlightthickness=0, padx=px(2), pady=px(1),
        )
        self.chat_input.grid(row=0, column=0, sticky="ew")
        self.chat_input.insert("1.0", self._placeholder)
        self.chat_input.bind("<FocusIn>", self._input_focus_in)
        self.chat_input.bind("<FocusOut>", self._input_focus_out)
        self.chat_input.bind("<KeyRelease>", self._sync_send_btn)
        self.chat_input.bind("<Return>", self._input_return)
        self.chat_input.bind("<Shift-Return>", lambda _e: None)
        self.chat_input.bind("<<Paste>>", self._input_paste)
        self.chat_input.bind("<Control-KeyPress>", self._input_ctrl_key)

        cbar = tk.Frame(self.composer_box, bg="#ffffff")
        cbar.grid(row=1, column=0, sticky="ew", pady=(px(5), 0))
        for label, action in [("选文件", self.pick_files), ("选文件夹", self.pick_folder), ("粘贴（Ctrl+V）", self.paste)]:
            self.tool(cbar, label, action, style_name="Composer.Icon.TButton").pack(side="left", padx=(0, px(3)))
        self.send_btn = ttk.Button(cbar, text="发送", style="Composer.Send.TButton", command=self.send_chat_text)
        self.send_btn.pack(side="right")
        tkwebui.Tooltip(self.send_btn, "发送文字（Enter）")

        # Bottom Status Bar (right-click status text to toggle/open debug log)
        foot = tk.Frame(root, bg=PAPER)
        foot.grid(row=2, column=0, sticky="ew", padx=px(14), pady=px(8))
        foot.columnconfigure(0, weight=1)
        status_lbl = tk.Label(
            foot, textvariable=self.status, bg=PAPER, fg=MUTED, anchor="w",
            font=("Microsoft YaHei UI", 9), wraplength=px(720),
        )
        status_lbl.grid(row=0, column=0, sticky="ew")
        self.debug_menu = tkwebui.ThemedMenu(root, tearoff=False)
        status_lbl.bind("<Button-3>", self._show_debug_menu)
        self.tool(foot, "打开接收文件夹", self.open_folder, style_name="Foot.Icon.TButton").grid(row=0, column=1)

        root.drop_target_register(DND_FILES)
        root.dnd_bind("<<Drop>>", self.drop)
        root.bind("<<Paste>>", self.paste, add="+")
        root.bind("<Control-KeyPress>", self._ime_paste, add="+")
        self.poll()

    def tool(self, parent, label, command, style_name=None):
        glyphs = {
            "复制地址": (0xe8c8, "⧉"), "刷新设备列表": (0xe72c, "↻"), "链接配对": (0xe71b, "↔"),
            "关闭远程": (0xe711, "×"), "链路测速": (0xe945, "⚡"), "热点设置": (0xe701, "⌁"),
            "选文件": (0xe8a5, "＋"), "选文件夹": (0xe8b7, "📁"), "移除": (0xe74d, "−"),
            "发送": (0xe724, "➤"), "接收": (0xe73e, "✓"), "取消": (0xe711, "×"),
            "打开接收文件夹": (0xe838, "📂"), "粘贴（Ctrl+V）": (0xe77f, "▣"),
        }
        code, symbol = glyphs[label]
        style_use = style_name or ("Icon.Primary.TButton" if label == "发送" else "Icon.TButton")
        button = ttk.Button(
            parent, text=chr(code) if sys.platform == "win32" else symbol,
            width=3, command=command, style=style_use,
        )
        button.action_label = label
        tkwebui.Tooltip(button, label)
        return button

    def _on_chat_inner_config(self, _event=None):
        bbox = self.chat_canvas.bbox("all")
        if bbox != self._last_scroll_bbox:
            self._last_scroll_bbox = bbox
            self.chat_canvas.configure(scrollregion=bbox)

    def _on_chat_canvas_config(self, event):
        self.chat_canvas.itemconfigure(self._chat_win, width=event.width)

    def _bind_chat_wheel(self, widget):
        widget.bind("<MouseWheel>", self._on_chat_wheel, add="+")

    def _on_chat_wheel(self, event):
        first, last = self.chat_canvas.yview()
        if first <= 0.0 and last >= 1.0:
            return
        self.chat_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _sync_send_btn(self, _event=None):
        has_text = (not self._placeholder_on) and bool(self.chat_input.get("1.0", "end-1c").strip())
        want = "Composer.SendActive.TButton" if has_text else "Composer.Send.TButton"
        if str(self.send_btn.cget("style")) != want:
            self.send_btn.configure(style=want)

    def _input_focus_in(self, _event=None):
        self.composer_box.configure(style="ComposerFocus.TFrame")
        if self._placeholder_on:
            self._placeholder_on = False
            self.chat_input.delete("1.0", "end")
            self.chat_input.configure(fg=INK)
        self._sync_send_btn()

    def _input_focus_out(self, _event=None):
        self.composer_box.configure(style="Composer.TFrame")
        if not self.chat_input.get("1.0", "end-1c").strip():
            self._placeholder_on = True
            self.chat_input.delete("1.0", "end")
            self.chat_input.insert("1.0", self._placeholder)
            self.chat_input.configure(fg="#94a6a0")
        self._sync_send_btn()

    def _input_return(self, _event=None):
        self.send_chat_text()
        return "break"

    def _input_ctrl_key(self, event):
        if getattr(event, "keycode", 0) == 86 and getattr(event, "keysym", "").lower() != "v":
            return self._input_paste(event)

    def _input_paste(self, _event=None):
        if sys.platform == "win32":
            try:
                kind, data = windows_clipboard(self.root.winfo_id())
            except (ValueError, OSError):
                return
            if kind in ("paths", "png", "dib"):
                peer = self.selected
                if not peer:
                    self.status.set("请先选择左侧设备，再粘贴发送图片或文件")
                    return "break"
                if kind == "paths":
                    self.add_items(data, peer)
                elif data:
                    self.server.stage_paste(peer, kind, data)
                    self.status.set("正在发送剪贴板图片…")
                return "break"
        return None

    def send_chat_text(self):
        peer = self.selected
        if not peer:
            self.status.set("请先选择左侧设备，再发送消息")
            return
        if self._placeholder_on:
            return
        text = self.chat_input.get("1.0", "end-1c")
        if not text or not text.strip():
            return
        self.chat_input.delete("1.0", "end")
        self._sync_send_btn()
        self.server.stage_paste(peer, "text", text)
        self.status.set("已发送文字消息")

    def _clear_chat(self):
        for info in self.chat_cards.values():
            try:
                info["row"].destroy()
            except tk.TclError:
                pass
        for sep in self.time_seps:
            try:
                sep.destroy()
            except tk.TclError:
                pass
        self.chat_cards.clear()
        self.time_seps.clear()
        self._last_ts_rendered = 0.0
        self._last_scroll_bbox = None
        self.chat_canvas.yview_moveto(0)

    def row_action(self, job, action):
        if action == "发送" and job.state == DRAFT:
            threading.Thread(target=self.book.prepare, args=(job,), daemon=True).start()
        elif action == "接收" and job.state == WAIT and not job.outgoing:
            try:
                self.book.transition(job, [WAIT], READY)
            except ValueError:
                pass
        elif action == "取消":
            if job.state == DRAFT:
                with self.book.lock:
                    self.book.items.pop((job.peer, job.id), None)
            else:
                self.nearby.touch_peer(job.peer)
                self.book.cancel(job)
                self.status.set("已取消 · " + job.name)
        self.nearby.sync_refresh.set()
        self.render()

    def select_device(self, event=None):
        selection = self.devices.selection()
        if selection and selection[0] != self.selected:
            self._clear_chat()
            self.selected = selection[0]
            self.render(force_scroll=True)

    def _get_thumb(self, job):
        if not job.path:
            return None
        key = (job.id, str(job.path))
        if key in self.thumb_cache:
            return self.thumb_cache[key]
        try:
            from PIL import Image, ImageTk
            p = Path(job.path)
            if not p.is_file():
                return None
            with Image.open(p) as im:
                im = im.convert("RGBA")
                im.thumbnail((self.px(210), self.px(150)), Image.Resampling.LANCZOS)
                bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
                bg.alpha_composite(im)
                photo = ImageTk.PhotoImage(bg.convert("RGB"))
            self.thumb_cache[key] = photo
            return photo
        except Exception:
            return None

    def _open_image_dialog(self, job):
        if not job.path or not Path(job.path).is_file():
            return
        try:
            from PIL import Image, ImageTk
            with Image.open(job.path) as im:
                sw = max(360, int(self.root.winfo_screenwidth() * 0.72))
                sh = max(300, int(self.root.winfo_screenheight() * 0.72))
                im = im.convert("RGBA")
                im.thumbnail((sw, sh), Image.Resampling.LANCZOS)
                bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
                bg.alpha_composite(im)
                photo = ImageTk.PhotoImage(bg.convert("RGB"))
        except Exception:
            self.reveal_item(job)
            return
        dlg, frame = self._make_dialog(job.name)
        lbl = tk.Label(frame, image=photo, bg="#ffffff")
        lbl._photo = photo
        lbl.pack()
        bar = ttk.Frame(frame)
        bar.pack(fill="x", pady=(self.px(10), 0))
        self.tool(bar, "复制地址", lambda: self.copy_item(job)).pack(side="left", padx=(0, self.px(6)))
        self.tool(bar, "打开接收文件夹", lambda: self.reveal_item(job)).pack(side="left")
        self._show_centered_dialog(dlg)

    def _job_status_line(self, j):
        st = j.state
        if st == BUSY and j.total:
            if j.route_note == "Wi-Fi Direct":
                via = "直连"
            elif "UDP" in j.route_note:
                via = "UDP"
            elif "WebRTC" in j.route_note:
                via = "P2P"
            elif "路并发" in j.route_note:
                via = j.route_note.split("路")[0] + "路"
            else:
                via = "传输中"
            st = f"{via} {int(j.done * 100 / j.total)}%"
        elif st == READY and j.outgoing and j.peer.startswith("web-"):
            st = "已发送" if j.is_auto_accept() else "待对方保存"
        elif st == DONE:
            st = "已发送" if j.outgoing else ("已自动接收" if j.is_auto_accept() and j.clip_kind == "" else "已接收")
        rate = ""
        if j.state in (BUSY, DONE) and j.speed() and j.clip_kind != "text":
            rate = " · " + ("均速 " if j.state == DONE else "") + rate_text(j.speed())
        err = f" · {j.error}" if j.error else ""
        return st + rate + err

    def _build_bubble(self, j):
        px = self.px
        row = tk.Frame(self.chat_inner, bg=self.chat_bg)
        row.pack(fill="x", padx=px(12), pady=px(5))
        side = "right" if j.outgoing else "left"
        anchor = "e" if j.outgoing else "w"
        holder = tk.Frame(row, bg=self.chat_bg)
        holder.pack(side=side, anchor=anchor)

        has_local = bool(j.path) and (j.outgoing or j.state == DONE)
        text_preview = j.load_preview_text() if j.clip_kind == "text" else ""
        is_text = bool(text_preview)
        thumb = self._get_thumb(j) if (has_local and j.is_image()) else None
        is_img = thumb is not None

        bub_side = "right" if j.outgoing else "left"
        sub_lbl = None
        meta_lbl = None
        sz_prefix = ""

        if is_text:
            bg = "#dff2eb" if j.outgoing else "#ffffff"
            fg = INK
            bstyle = "BubbleSentText.TFrame" if j.outgoing else "BubbleRecv.TFrame"
            bub = ttk.Frame(holder, style=bstyle, padding=(px(13), px(8)))
            bub.pack(side=bub_side, anchor="s")
            shown = text_preview if len(text_preview) <= 600 else (text_preview[:600] + "\n…（右键可复制完整文本）")
            lbl = tk.Label(bub, text=shown, bg=bg, fg=fg, font=("Microsoft YaHei UI", 10),
                           justify="left", anchor="w", wraplength=px(330))
            lbl.pack(anchor="w")
            widgets_bind = (row, holder, bub, lbl)
            lbl.bind("<Double-Button-1>", lambda _e, job=j: self.copy_item(job))
        elif is_img:
            bg = "#dff2eb" if j.outgoing else "#ffffff"
            bstyle = "BubbleSentCard.TFrame" if j.outgoing else "BubbleRecv.TFrame"
            bub = ttk.Frame(holder, style=bstyle, padding=(px(7), px(7)))
            bub.pack(side=bub_side, anchor="s")
            img_lbl = tk.Label(bub, image=thumb, bg=bg, cursor="hand2")
            img_lbl._thumb = thumb
            img_lbl.pack()
            img_lbl.bind("<Button-1>", lambda _e, job=j: self._open_image_dialog(job))
            widgets_bind = (row, holder, bub, img_lbl)
        else:
            bg = "#dff2eb" if j.outgoing else "#ffffff"
            bstyle = "BubbleSentCard.TFrame" if j.outgoing else "BubbleRecv.TFrame"
            bub = ttk.Frame(holder, style=bstyle, padding=(px(12), px(9)))
            bub.pack(side=bub_side, anchor="s")
            icon_key = (str(j.path or ""), j.name, j.folder)
            if icon_key not in self.images:
                png = item_icon(*icon_key, px(26))
                self.images[icon_key] = tk.PhotoImage(data=base64.b64encode(png))
            icon_lbl = tk.Label(bub, image=self.images[icon_key], bg=bg)
            icon_lbl.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, px(9)))
            name_lbl = tk.Label(bub, text=j.name, bg=bg, fg=INK, font=("Microsoft YaHei UI", 10, "bold"),
                                justify="left", anchor="w", wraplength=px(250))
            name_lbl.grid(row=0, column=1, sticky="w")
            sz_prefix = (size_text(j.total) if j.state != DRAFT or not j.folder else "文件夹") + " · "
            sub_lbl = tk.Label(bub, text=sz_prefix + self._job_status_line(j), bg=bg, fg="#566e67",
                               font=("Microsoft YaHei UI", 9), justify="left", anchor="w", wraplength=px(250))
            sub_lbl.grid(row=1, column=1, sticky="w", pady=(px(2), 0))
            widgets_bind = (row, holder, bub, icon_lbl, name_lbl, sub_lbl)
            if has_local:
                for w in (bub, icon_lbl, name_lbl, sub_lbl):
                    w.bind("<Double-Button-1>", lambda _e, job=j: self.reveal_item(job))

        # Inline same-row status & action buttons beside the bubble (no open-folder button since double-click opens it)
        meta = tk.Frame(holder, bg=self.chat_bg)
        actions = []
        if not j.outgoing and j.state == WAIT:
            actions.append((0xe73e, "✓", "接收", lambda job=j: self.row_action(job, "接收"), True))
        if j.state in (DRAFT, "整理中", WAIT, READY, BUSY):
            actions.append((0xe711, "×", "取消", lambda job=j: self.row_action(job, "取消"), False))
        if is_text or is_img:
            actions.append((0xe8c8, "⧉", "复制文本" if is_text else "复制图片", lambda job=j: self.copy_item(job), False))

        def pack_btn(spec):
            glyph_code, fallback, tip, cmd, primary = spec
            b = ttk.Button(
                meta, text=chr(glyph_code) if sys.platform == "win32" else fallback,
                width=2, style="ChatMini.Primary.TButton" if primary else "ChatMini.TButton", command=cmd,
            )
            b.pack(side="left", padx=(px(3), 0))
            tkwebui.Tooltip(b, tip)
            self._bind_chat_wheel(b)
            return b

        def pack_status():
            nonlocal meta_lbl
            mtxt = (size_text(j.total) + " · " if is_img else "") + self._job_status_line(j)
            meta_lbl = tk.Label(meta, text=mtxt, bg=self.chat_bg, fg="#748a83", font=("Microsoft YaHei UI", 9))
            meta_lbl.pack(side="left", padx=(px(5) if not j.outgoing else 0, px(3) if j.outgoing else 0))
            self._bind_chat_wheel(meta_lbl)

        if j.outgoing:
            if is_text or is_img:
                pack_status()
            for spec in actions:
                pack_btn(spec)
        else:
            for spec in actions:
                pack_btn(spec)
            if is_text or is_img:
                pack_status()

        if actions or is_text or is_img:
            pad_x = (0, px(6)) if j.outgoing else (px(6), 0)
            meta.pack(side=bub_side, anchor="s", padx=pad_x, pady=(0, px(2)))

        for w in (*widgets_bind, meta):
            self._bind_chat_wheel(w)
            w.bind("<Button-3>", lambda e, job=j: self.context_menu(e, job))
            w.bind("<Button-1>", lambda _e, job=j: self.details(job), add="+")
        return {
            "row": row,
            "sub_lbl": sub_lbl,
            "meta_lbl": meta_lbl,
            "sz_prefix": sz_prefix,
            "is_img": is_img,
        }

    def render(self, force_scroll=False):
        if not self.selected or self.selected not in self.known:
            return
        name, ip, kind = self.known[self.selected]
        rtc = self.server.rtc_peers.get(self.selected)
        if rtc is not None and rtc.dc_open.is_set():
            addr_label = f"WebRTC P2P 直连 ({ip})"
        elif ip.startswith("192.168.137."):
            addr_label = f"热点点对点 ({ip})"
        elif kind == "电脑":
            addr_label = f"局域网点对点 ({ip})"
        else:
            addr_label = ip
        new_title = f"{name}  ·  {addr_label}"
        if self.peer_title.get() != new_title:
            self.peer_title.set(new_title)

        jobs = self.book.list(self.selected)
        ids = {j.id for j in jobs}
        removed = False
        for jid in list(self.chat_cards):
            if jid not in ids:
                try:
                    self.chat_cards.pop(jid)["row"].destroy()
                except tk.TclError:
                    pass
                removed = True

        _, last_y = self.chat_canvas.yview()
        near_bottom = last_y >= 0.94 or not self.chat_cards
        added_new = False
        rebuilt = False
        for j in jobs:
            if j.state == FAIL and j.id not in self.failed_notified:
                self.failed_notified.add(j.id)
                self.status.set(f"{j.name} · {j.error}")
            has_local = bool(j.path) and (j.outgoing or j.state == DONE)
            has_img = has_local and j.is_image()
            struct_sig = (j.state, has_local, j.clip_kind, bool(j.preview_text), has_img, bool(j.error))
            status_line = self._job_status_line(j)
            prev = self.chat_cards.get(j.id)
            if prev is None:
                # Insert centered timestamp separator if first message or >= 5 min since previous
                ts = getattr(j, "created_wall", 0.0) or time.time()
                if not self._last_ts_rendered or ts - self._last_ts_rendered >= 300:
                    sep = tk.Label(
                        self.chat_inner, text=_format_chat_time(ts), bg=self.chat_bg, fg="#839791",
                        font=("Microsoft YaHei UI", 9),
                    )
                    sep.pack(pady=(self.px(8), self.px(2)))
                    self._bind_chat_wheel(sep)
                    self.time_seps.append(sep)
                    self._last_ts_rendered = ts
                card = self._build_bubble(j)
                card["struct_sig"] = struct_sig
                card["status_line"] = status_line
                self.chat_cards[j.id] = card
                added_new = True
            elif prev["struct_sig"] != struct_sig:
                old_row = prev["row"]
                card = self._build_bubble(j)
                card["struct_sig"] = struct_sig
                card["status_line"] = status_line
                try:
                    card["row"].pack_configure(before=old_row)
                    old_row.destroy()
                except tk.TclError:
                    pass
                self.chat_cards[j.id] = card
                rebuilt = True
            elif prev["status_line"] != status_line:
                prev["status_line"] = status_line
                if prev["sub_lbl"] is not None:
                    prev["sub_lbl"].configure(text=prev["sz_prefix"] + status_line)
                elif prev["meta_lbl"] is not None:
                    mtxt = (size_text(j.total) + " · " if prev["is_img"] else "") + status_line
                    prev["meta_lbl"].configure(text=mtxt)

        if jobs:
            if self.empty.winfo_ismapped():
                self.empty.place_forget()
        else:
            if not self.empty.winfo_ismapped():
                self.empty.place(relx=0.5, rely=0.5, anchor="center")

        if (added_new or force_scroll) and (force_scroll or near_bottom):
            self.chat_canvas.update_idletasks()
            bbox = self.chat_canvas.bbox("all")
            self._last_scroll_bbox = bbox
            self.chat_canvas.configure(scrollregion=bbox)
            self.chat_canvas.yview_moveto(1.0)
        elif rebuilt or removed:
            bbox = self.chat_canvas.bbox("all")
            if bbox != self._last_scroll_bbox:
                self._last_scroll_bbox = bbox
                self.chat_canvas.configure(scrollregion=bbox)

    def context_menu(self, event, job=None):
        if not self.selected or job is None:
            return
        j = job
        has_local = bool(j.path) and (j.outgoing or j.state == DONE)
        can_remote_clip = not j.outgoing and j.clip_kind in ("text", "image") and j.state in (WAIT, READY, BUSY)
        can_accept = not j.outgoing and j.state == WAIT
        if not (has_local or can_remote_clip or can_accept):
            return
        self.item_menu.delete(0, "end")
        if has_local or can_remote_clip:
            clip_k = j.clip_kind or ("image" if j.is_image() else "")
            label = {"text": "复制文本", "image": "复制图片"}.get(clip_k, "复制文件夹" if j.folder else "复制文件")
            if sys.platform != "win32" and clip_k != "text":
                label = "复制路径"
            self.item_menu.add_command(label=label, command=lambda: self.copy_item(j))
        if has_local:
            self.item_menu.add_command(
                label="打开所在文件夹并选中" if sys.platform in ("win32", "darwin") else "打开所在文件夹",
                command=lambda: self.reveal_item(j),
            )
        elif can_accept and not can_remote_clip:
            self.item_menu.add_command(
                label="接收文件夹" if j.folder else "接收文件",
                command=lambda: self.row_action(j, "接收"),
            )
        self.item_menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def copy_item(self, job):
        try:
            if not job.outgoing and job.state != DONE:
                if job.clip_kind not in ("text", "image") or job.state not in (WAIT, READY, BUSY):
                    raise ValueError("该项目尚未接收完成")
                job.auto_copy = True
                if job.state == WAIT:
                    self.book.transition(job, [WAIT], READY)
                    self.nearby.sync_refresh.set()
                    self.render()
                self.status.set("正在接收并自动复制到剪贴板 · " + job.name)
                return
            path = Path(job.path)
            if not path.exists():
                raise FileNotFoundError("该项目已移动或删除")
            eff_kind = job.clip_kind or ("image" if job.is_image() else "")
            if sys.platform == "win32":
                set_windows_clipboard(self.root.winfo_id(), clipboard_formats(path, eff_kind))
            else:
                value = path.read_bytes().decode("utf-8-sig") if eff_kind == "text" else str(path)
                self.root.clipboard_clear()
                self.root.clipboard_append(value)
            self.status.set("已复制 · " + ("文本消息" if eff_kind == "text" else job.name))
        except (OSError, ValueError, MemoryError, tk.TclError) as exc:
            self.status.set("复制失败 · " + str(exc))

    def reveal_item(self, job):
        try:
            reveal_path(job.path)
        except (OSError, ValueError) as exc:
            self.status.set("无法定位 · " + str(exc))

    def details(self, j=None):
        if j is None:
            return
        detail = str(j.path) if j.path else f"{j.name} · {j.count} 个文件 · {size_text(j.total)}"
        if j.clip_kind == "text" and j.load_preview_text():
            preview = j.load_preview_text().replace("\r", " ").replace("\n", " ").strip()
            detail = "文字消息：" + (preview[:80] + "…" if len(preview) > 80 else preview)
        elif j.state == DONE and j.wire_bytes and j.total:
            detail = (
                f"{j.name} · {j.route_note} · 原始 {size_text(j.total)} · 载荷 {size_text(j.wire_bytes)}"
                + (f" · 直连 {size_text(j.direct_bytes)}" if j.direct_bytes else "")
            )
        elif j.state == BUSY and not j.peer.startswith("web-"):
            detail = f"{j.name} · {j.route_note}"
        self.status.set(j.error or detail)

    def _ime_paste(self, event=None):
        if event is not None and getattr(event, "keycode", 0) == 86 and getattr(event, "keysym", "").lower() != "v":
            return self.paste(event)

    def paste(self, event=None):
        if event is not None and event.widget.winfo_class() in ("Entry", "Text", "TEntry", "Spinbox", "TSpinbox", "TCombobox"):
            return
        peer = self.selected
        if not peer:
            self.status.set("请先选择接收剪贴板内容的设备")
            return "break"
        try:
            if sys.platform == "win32":
                kind, data = windows_clipboard(self.root.winfo_id())
            else:
                kind, data = "text", self.root.clipboard_get()
            if kind == "paths":
                self.add_items(data, peer)
            elif data:
                self.server.stage_paste(peer, kind, data)
                self.status.set("正在发送剪贴板内容…")
        except (ValueError, OSError, tk.TclError) as exc:
            self.status.set(str(exc))
        return "break"

    def _auto_send(self, job):
        self.book.prepare(job)
        self.nearby.sync_refresh.set()

    def add_items(self, paths, peer=None, clip_kind=""):
        peer = peer or self.selected
        if not peer:
            self.status.set("请先选择左侧设备，再添加文件或文件夹")
            return
        selected = []
        jobs_to_send = []
        for raw in paths:
            path = Path(raw)
            if path.is_file() or path.is_dir():
                job = self.book.draft(peer, path)
                job.mark_clip(clip_kind)
                if not job.folder:
                    try:
                        job.total = path.stat().st_size
                    except OSError as exc:
                        self.book.fail(job, exc)
                if job.clip_kind == "text":
                    job.load_preview_text()
                selected.append(job.id)
                if job.state == DRAFT:
                    jobs_to_send.append(job)
        for job in jobs_to_send:
            threading.Thread(target=self._auto_send, args=(job,), daemon=True).start()
        self.render(force_scroll=True)
        if selected and self.selected == peer:
            if clip_kind == "text":
                self.status.set("已发送文字消息")
            elif clip_kind == "image":
                self.status.set("已发送图片")
            else:
                self.status.set(f"已发送 {len(selected)} 项（≤10 MB 文件/文件夹将自动接收）")

    def drop(self, event):
        self.add_items(self.root.tk.splitlist(event.data))
        return "copy"

    def pick_files(self):
        self.add_items(filedialog.askopenfilenames(parent=self.root))

    def pick_folder(self):
        path = filedialog.askdirectory(parent=self.root)
        if path:
            self.add_items([path])

    def poll(self):
        while True:
            try:
                event, value = self.server.events.get_nowait()
                if event == "paste":
                    peer, path, kind = value
                    self.add_items([path], peer, kind)
                else:
                    self.status.set(str(value))
            except queue.Empty:
                break
        ready_copy = []
        with self.book.lock:
            for j in self.book.items.values():
                if j.auto_copy and j.state == DONE and j.path:
                    j.auto_copy = False
                    ready_copy.append(j)
                elif j.auto_copy and j.state in (FAIL, CANCEL, NO):
                    j.auto_copy = False
        for j in ready_copy:
            self.copy_item(j)
        self.update_device_list()
        self.root.after(200, self.poll)

    def refresh_devices(self):
        self.nearby.refresh_presence()
        self.update_device_list()
        self.status.set("已重新请求设备广播并检查已配对电脑")

    def update_device_list(self):
        devices = self.server.devices()
        self.known = devices
        for key in self.devices.get_children():
            if key not in devices:
                self.devices.delete(key)
                if key == self.selected:
                    self.selected = None
                    self._clear_chat()
                    self.peer_title.set(APP_NAME)
                    self.empty.place(relx=0.5, rely=0.5, anchor="center")
                    self.status.set("设备已离线")
        for key, (name, ip, kind) in devices.items():
            pending = sum(1 for j in self.book.list(key) if not j.outgoing and j.state == WAIT)
            duplicate = sum(1 for n, _, _ in devices.values() if n == name) > 1
            suffix = " · " + ip if duplicate else ""
            label = (f"({pending}) " if pending else "") + name + suffix
            if not self.devices.exists(key):
                self.devices.insert("", "end", iid=key, text=label)
            elif self.devices.item(key, "text") != label:
                self.devices.item(key, text=label)
        if not self.selected and devices:
            self.devices.selection_set(next(iter(devices)))
            self.select_device()
        self.render()

    def _make_dialog(self, title):
        dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title(title)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(bg="#ffffff")
        bar, chrome = _attach_unified_chrome(dialog, title, "#ffffff", self.px, is_dialog=True, on_close=dialog.destroy)
        bar.pack(fill="x")
        tk.Frame(dialog, bg="#e4ebe8", height=1).pack(fill="x")
        frame = ttk.Frame(dialog, padding=self.px(16))
        frame.pack(fill="both", expand=True)
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        dialog._chrome = chrome
        return dialog, frame

    def _show_centered_dialog(self, dialog):
        if sys.platform == "win32":
            dialog.attributes("-alpha", 0)
        self._center_on_screen(dialog)
        dialog.deiconify()
        dialog.update_idletasks()
        chrome = getattr(dialog, "_chrome", None)
        if chrome is not None:
            chrome.attach()
        self._center_on_screen(dialog)
        if sys.platform == "win32":
            dialog.update()
            dialog.attributes("-alpha", 1)

    def pair_dialog(self):
        dialog, frame = self._make_dialog("链接配对")
        ttk.Label(frame, text="粘贴另一台电脑左下角「连接地址」中复制的完整本地地址").pack(anchor="w")
        entry = ttk.Entry(frame, width=49)
        entry.pack(fill="x", pady=self.px(10))
        status = tk.StringVar(dialog, "配对后，两台电脑都会记住对方的设备名和地址。")
        ttk.Label(frame, textvariable=status, wraplength=self.px(395)).pack(anchor="w")
        results = queue.Queue()

        def check():
            if not dialog.winfo_exists():
                return
            try:
                success, text = results.get_nowait()
            except queue.Empty:
                dialog.after(100, check)
                return
            if success:
                self.status.set("已配对 · " + text)
                dialog.destroy()
            else:
                status.set(text)
                button.state(["!disabled"])

        def connect(event=None):
            if button.instate(["disabled"]):
                return
            address = entry.get()
            button.state(["disabled"])
            status.set("正在连接并核对链接…")

            def worker():
                try:
                    results.put((True, self.nearby.pair(address)))
                except (ValueError, KeyError, TypeError) as exc:
                    results.put((False, str(exc)))
                except OSError:
                    results.put((False, "连接失败。请确认两端已更新，并用这台电脑的浏览器打开同一链接检查连通性。"))

            threading.Thread(target=worker, daemon=True).start()
            dialog.after(100, check)

        button = self.tool(frame, "链接配对", connect)
        button.pack(anchor="e", pady=self.px(8))
        entry.bind("<Return>", connect)
        contacts = self.nearby.contacts
        if contacts:
            box = ttk.Treeview(frame, show="tree", height=min(4, len(contacts)))
            box.pack(fill="x")
            for key, (name, ip, port) in contacts.items():
                box.insert("", "end", iid=key, text=f"{name}  ·  {ip}:{port}")

            def forget():
                try:
                    for key in box.selection():
                        self.nearby.save_contact(key, None)
                        box.delete(key)
                except OSError as exc:
                    status.set(str(exc))

            self.tool(frame, "移除", forget).pack(anchor="e", pady=(self.px(6), 0))
        self._show_centered_dialog(dialog)
        entry.focus_set()

    def px(self, n):
        return round(n * self.scale)

    def _format_addr_display(self, url):
        clean = url.replace("https://", "").replace("http://", "").rstrip("/")
        if len(clean) > 26:
            return clean[:23] + "…"
        return clean

    def _update_addr_display(self):
        self.addr_display.set(self._format_addr_display(self.url.get()))

    def _show_addr_menu(self, event):
        lan_addrs = [a for a in self.addresses if a.startswith("http://")]
        if len(lan_addrs) <= 1 and not self.server.remote.web_url:
            return
        self.addr_menu.delete(0, "end")
        for a in self.addresses:
            tag = "远程 · " if a.startswith("https://") else "本地 · "
            self.addr_menu.add_command(
                label=tag + a.replace("https://", "").replace("http://", "").rstrip("/"),
                command=lambda u=a: (self.url.set(u), self._sync_qr_mode_ui(), self._update_addr_display(), self.draw_qr()),
            )
        self.addr_menu.tk_popup(event.x_root, event.y_root)

    def _show_debug_menu(self, event):
        self.debug_menu.delete(0, "end")
        on = _cfg.DEBUG_LOG
        self.debug_menu.add_command(
            label="关闭调试日志" if on else "开启调试日志（记录到 调试日志.log）",
            command=self._toggle_debug,
        )
        if DEBUG_LOG_FILE.exists():
            self.debug_menu.add_command(label="打开调试日志", command=lambda: reveal_path(DEBUG_LOG_FILE))
        self.debug_menu.tk_popup(event.x_root, event.y_root)

    def _toggle_debug(self):
        new_state = not _cfg.DEBUG_LOG
        set_debug(new_state)
        self.status.set(f"已开启调试日志 -> {DEBUG_LOG_FILE.name}" if new_state else "已关闭调试日志")

    def _sync_qr_mode_ui(self):
        cur = self.url.get()
        is_rem = cur.startswith("https://")
        self.qr_mode = "remote" if is_rem else "lan"
        self._update_addr_display()
        if hasattr(self, "btn_qr_lan"):
            self.btn_qr_lan.configure(style="Side.Qr.TButton" if is_rem else "Side.QrActive.TButton")
            self.btn_qr_remote.configure(
                style="Side.QrActive.TButton" if is_rem else "Side.Qr.TButton",
                text="…" if self.remote_starting else "远程",
            )
        if hasattr(self, "stop_remote_btn"):
            if self.server.remote.web_url:
                if not self.stop_remote_btn.winfo_ismapped():
                    self.stop_remote_btn.grid(row=0, column=2, padx=(self.px(4), 0))
            elif self.stop_remote_btn.winfo_ismapped():
                self.stop_remote_btn.grid_remove()

    def switch_qr_mode(self, mode):
        if mode == "lan":
            self.qr_mode = "lan"
            lan_addrs = [a for a in self.addresses if a.startswith("http://")]
            if lan_addrs:
                self.url.set(lan_addrs[0])
                self._sync_qr_mode_ui()
                self.draw_qr()
            else:
                self.refresh()
            self.status.set("已切换为本地二维码")
            return

        remote_url = self.server.remote.web_url
        if remote_url:
            self.qr_mode = "remote"
            self.refresh(prefer=remote_url)
            self.status.set("已切换为远程二维码（自动 WebRTC 打洞直连）")
            return

        if self.remote_starting:
            return
        self.remote_starting = True
        self.btn_qr_remote.configure(text="…", state="disabled")
        via = "Cloudflare" if find_cloudflared() else "系统内置 SSH"
        self.status.set(f"正在通过 {via} 建立远程链接与二维码（约 3~5 秒）…")

        def worker():
            try:
                url = self.server.remote.start_web_tunnel()
                self.root.after(0, lambda u=url: self._on_remote_started(True, u))
            except Exception as exc:
                self.root.after(0, lambda err=str(exc): self._on_remote_started(False, err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_remote_started(self, ok, val):
        self.remote_starting = False
        self.btn_qr_remote.configure(text="远程", state="!disabled")
        if ok:
            self.qr_mode = "remote"
            self.refresh(prefer=val)
            kind = self.server.remote.tunnel_kind or "公网隧道"
            self.status.set(f"远程二维码已就绪（{kind} + WebRTC P2P），手机或异地电脑扫码即可互传")
        else:
            self._sync_qr_mode_ui()
            self.status.set("开启远程二维码失败：" + val)

    def stop_remote_web(self):
        self.server.remote.stop_web_tunnel()
        self.qr_mode = "lan"
        self.refresh()
        self.status.set("已关闭远程链接，恢复为本地二维码")

    def refresh(self, prefer=None):
        lan_addrs = [f"http://{ip}:{self.server.server_port}{self.server.prefix}/" for ip in local_addresses()]
        remote_url = self.server.remote.web_url
        addresses = ([remote_url] + lan_addrs) if remote_url else list(lan_addrs)
        fresh_lan = [a for a in lan_addrs if a not in self.addresses]
        current = self.url.get()
        if prefer and prefer in addresses:
            self.url.set(prefer)
        elif self.qr_mode == "remote" and remote_url:
            self.url.set(remote_url)
        else:
            cur_lan = current if current in lan_addrs else None
            self.url.set(fresh_lan[0] if fresh_lan else cur_lan if cur_lan else lan_addrs[0])
        self.addresses = addresses
        self._sync_qr_mode_ui()
        self.draw_qr()
        if self.url.get().startswith("http://127."):
            self.status.set("请先连接 Wi-Fi、热点或网线，再刷新地址")

    def draw_qr(self):
        try:
            import qrcode
        except ImportError:
            self.qr.configure(text="在对方浏览器\n输入上方地址")
            return
        size = self.qr_size
        code = qrcode.QRCode(border=1)
        code.add_data(self.url.get())
        code.make(fit=True)
        matrix = code.get_matrix()
        n = len(matrix)
        fg_hex = "#0d574c" if self.url.get().startswith("https://") else "#122b26"
        try:
            from PIL import Image, ImageTk
            fg_rgb = (13, 87, 76) if self.url.get().startswith("https://") else (18, 43, 38)
            im = Image.new("RGB", (n, n), (255, 255, 255))
            pix = im.load()
            for y, row in enumerate(matrix):
                for x, v in enumerate(row):
                    if v:
                        pix[x, y] = fg_rgb
            im = im.resize((size, size), Image.Resampling.NEAREST)
            self.qr_image = ImageTk.PhotoImage(im)
        except Exception:
            scale = max(1, size // max(1, n))
            raw = tk.PhotoImage(width=n, height=n)
            raw.put(" ".join("{" + " ".join(fg_hex if v else "white" for v in row) + "}" for row in matrix))
            zoomed = raw.zoom(scale)
            canvas_img = tk.PhotoImage(width=size, height=size)
            canvas_img.put("white", to=(0, 0, size, size))
            ox = max(0, (size - zoomed.width()) // 2)
            oy = max(0, (size - zoomed.height()) // 2)
            self.root.tk.call(str(canvas_img), "copy", str(zoomed), "-to", ox, oy)
            self.qr_image = canvas_img
        self.qr.configure(image=self.qr_image, width=size, height=size)

    def copy(self):
        cur = self.url.get()
        self.root.clipboard_clear()
        self.root.clipboard_append(cur)
        kind = "远程网页链接" if cur.startswith("https://") else "本地连接链接"
        self.status.set(f"已复制{kind}：{cur}")
        if self._copy_flash_after is not None:
            try:
                self.root.after_cancel(self._copy_flash_after)
            except tk.TclError:
                pass
        self.addr_display.set("已复制 ✓")
        self._copy_flash_after = self.root.after(1200, self._restore_addr_display)

    def _restore_addr_display(self):
        self._copy_flash_after = None
        self._update_addr_display()

    def _center_on_screen(self, dialog):
        dialog.update_idletasks()
        w = dialog.winfo_reqwidth()
        h = dialog.winfo_reqheight()
        if w <= 1 or h <= 1:
            w, h = dialog.winfo_width(), dialog.winfo_height()
        sw = dialog.winfo_screenwidth()
        sh = dialog.winfo_screenheight()
        dialog.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")

    def hotspot(self):
        dialog, frame = self._make_dialog("直连热点加速")
        ttk.Label(frame, text="开启本机热点让对方直接连接，可绕过校园网/路由器限速，大幅提速。", wraplength=self.px(380)).pack(anchor="w")
        state_var = tk.StringVar(dialog, "正在读取本机热点状态…")
        ttk.Label(frame, textvariable=state_var, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(self.px(10), self.px(4)))
        cred_var = tk.StringVar(dialog, "")
        ttk.Label(frame, textvariable=cred_var, font=("Consolas", 10)).pack(anchor="w", pady=(0, self.px(8)))
        qr_lbl = tk.Label(frame, bg="white")
        qr_lbl.pack(pady=(0, self.px(8)))
        btns = ttk.Frame(frame)
        btns.pack(fill="x")
        toggle_btn = ttk.Button(btns, text="一键开启热点", state="disabled")
        toggle_btn.pack(side="left")

        def open_sys():
            try:
                os.startfile("ms-settings:network-mobilehotspot")
                self.status.set("开启 Wi-Fi 热点并让对方加入后，可自动发现设备")
            except OSError as exc:
                messagebox.showerror("打开热点设置失败", str(exc), parent=dialog)

        ttk.Button(btns, text="打开系统热点设置", command=open_sys).pack(side="right")
        self._show_centered_dialog(dialog)
        events = queue.Queue()
        is_on = [False]

        def run_action(act):
            toggle_btn.state(["disabled"])
            state_var.set("正在开启热点…" if act == "start" else "正在关闭热点…" if act == "stop" else "正在读取热点状态…")

            def worker():
                try:
                    events.put(hotspot_control(act))
                except Exception as exc:
                    events.put({"ok": False, "error": str(exc)})

            threading.Thread(target=worker, daemon=True).start()

        toggle_btn.configure(command=lambda: run_action("stop" if is_on[0] else "start"))

        def draw_wifi_qr(ssid, pwd):
            try:
                import qrcode
            except ImportError:
                return
            esc = lambda s: s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")
            code = qrcode.QRCode(border=3)
            code.add_data(f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(pwd)};;")
            code.make(fit=True)
            matrix = code.get_matrix()
            img = tk.PhotoImage(width=len(matrix), height=len(matrix))
            img.put(" ".join("{" + " ".join("#122b26" if v else "white" for v in row) + "}" for row in matrix))
            zoom = max(2, round(self.px(130) / len(matrix)))
            qr_lbl.qr_img = img.zoom(zoom)
            qr_lbl.configure(image=qr_lbl.qr_img)

        def check():
            if not dialog.winfo_exists():
                return
            try:
                res = events.get_nowait()
                if not res.get("ok"):
                    state_var.set(res.get("error", "热点状态不可用"))
                    toggle_btn.state(["!disabled"])
                else:
                    is_on[0] = bool(res.get("on"))
                    ssid = res.get("ssid", "")
                    key = res.get("key", "")
                    clients = res.get("clients", 0)
                    state_var.set(f"热点状态：{'已开启' if is_on[0] else '未开启'}" + (f"（已连接 {clients} 台设备）" if is_on[0] else ""))
                    cred_var.set(f"Wi-Fi 名称：{ssid}\n连接密码：{key}")
                    toggle_btn.configure(text="关闭热点" if is_on[0] else "一键开启热点")
                    toggle_btn.state(["!disabled"])
                    if is_on[0] and ssid:
                        draw_wifi_qr(ssid, key)
                        self._center_on_screen(dialog)
                        self.root.after(1200, self.refresh)
                        self.status.set(f"直连热点已开启（{ssid}），对方连接后即可高速互传")
                    else:
                        qr_lbl.configure(image="")
                        self._center_on_screen(dialog)
            except queue.Empty:
                pass
            dialog.after(120, check)

        run_action("status")
        dialog.after(120, check)

    def open_folder(self):
        try:
            self.server.folder.mkdir(exist_ok=True)
            if sys.platform == "win32":
                os.startfile(self.server.folder)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(self.server.folder)])
        except OSError as exc:
            messagebox.showerror("打开接收目录失败", str(exc), parent=self.root)


def main():
    if MISSING:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "缺少运行组件",
            MISSING + "\n请在运行程序的电脑执行：\npython -m pip install tkwebui tkinterdnd2 cryptography qrcode",
            parent=root,
        )
        root.destroy()
        return
    tkwebui.enable_dpi_awareness()
    root = TkinterDnD.Tk()
    root.withdraw()
    try:
        try:
            server = TransferServer(8765, RECEIVED)
        except OSError:
            server = TransferServer(0, RECEIVED)
    except OSError as exc:
        messagebox.showerror(f"无法启动{APP_NAME}", str(exc), parent=root)
        root.destroy()
        return
    with server:
        try:
            server.nearby = Peers(APP_DIR, server)
        except (ValueError, OSError) as exc:
            messagebox.showerror("无法开启电脑互传", str(exc), parent=root)
            root.destroy()
            return
        threading.Thread(target=server.serve_forever, daemon=True).start()
        win = Window(root, server)

        def close_window():
            root.withdraw()
            root.destroy()

        win.chrome.close_action = close_window
        root.protocol("WM_DELETE_WINDOW", close_window)
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        rw, rh = win.px(980), win.px(620)
        root.geometry(f"{rw}x{rh}+{max(0, (sw - rw) // 2)}+{max(0, (sh - rh) // 2)}")
        if sys.platform == "win32":
            root.attributes("-alpha", 0)
        root.deiconify()
        root.update_idletasks()
        if sys.platform == "win32":
            win.chrome.attach()
            root.update()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x0181)
            ctypes.windll.dwmapi.DwmFlush()
            root.attributes("-alpha", 1)
        try:
            root.mainloop()
        finally:
            server.nearby.close()
            server.shutdown()
