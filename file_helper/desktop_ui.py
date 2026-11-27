"""pyminiwebview desktop UI and native Windows integration."""

import argparse
import base64
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from urllib.parse import quote

from . import config as _cfg
from .config import (
    APP_DIR,
    APP_NAME,
    BUSY,
    CANCEL,
    DEBUG_LOG_FILE,
    DONE,
    DRAFT,
    FAIL,
    NO,
    READY,
    RECEIVED,
    TRANSPORT_MODES,
    WAIT,
    local_addresses,
    rate_text,
    set_debug,
)
from .storage import check_component
from .transport_lan import Peers
from .tunnel import find_cloudflared, normalize_custom_ssh
from .web_server import TransferServer
from .win_utils import (
    clipboard_formats,
    hotspot_control,
    reveal_path,
    set_windows_clipboard,
    windows_clipboard,
)


def load_html():
    folder = Path(__file__).resolve().parent / "desktop_assets"
    html = (folder / "index.html").read_text(encoding="utf-8")
    css = (folder / "app.css").read_text(encoding="utf-8")
    javascript = (folder / "app.js").read_text(encoding="utf-8")
    return html.replace(
        '<link rel="stylesheet" href="app.css">', f"<style>{css}</style>"
    ).replace('<script src="app.js"></script>', f"<script>{javascript}</script>")


def _make_smoke_image():
    import png

    output = io.BytesIO()
    rows = [
        [255, 0, 0, 255, 0, 255, 0, 255],
        [0, 0, 255, 255, 255, 255, 255, 255],
    ]
    png.Writer(width=2, height=2, greyscale=False, alpha=True).write(output, rows)
    with tempfile.NamedTemporaryFile(prefix="lan-drop-smoke-", suffix=".png", delete=False) as image:
        image.write(output.getvalue())
        return Path(image.name)


def _copy_text(hwnd, text):
    set_windows_clipboard(hwnd, [(13, (text + "\0").encode("utf-16-le"))])


def open_files_dialog(hwnd):
    class OpenFileName(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE), ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPCWSTR), ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD), ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD), ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD), ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR), ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD), ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM),
            ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", ctypes.c_void_p),
            ("pvReserved", ctypes.c_void_p), ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    comdlg = ctypes.WinDLL("comdlg32", use_last_error=True)
    function = comdlg.GetOpenFileNameW
    function.argtypes = [ctypes.POINTER(OpenFileName)]
    function.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(1048576)
    dialog = OpenFileName()
    dialog.lStructSize = ctypes.sizeof(dialog)
    dialog.hwndOwner = hwnd
    dialog.lpstrFilter = "所有文件\0*.*\0\0"
    dialog.lpstrFile = ctypes.cast(buffer, wintypes.LPWSTR)
    dialog.nMaxFile = len(buffer)
    dialog.lpstrTitle = "选择要发送的文件"
    dialog.Flags = 0x00080000 | 0x00001000 | 0x00000800 | 0x00000004 | 0x00000200 | 0x00000008
    if not function(ctypes.byref(dialog)):
        error = comdlg.CommDlgExtendedError()
        if error:
            raise ctypes.WinError(error)
        return []
    raw = ctypes.string_at(ctypes.addressof(buffer), ctypes.sizeof(buffer))
    end = next(
        (offset for offset in range(0, len(raw) - 3, 2) if raw[offset:offset + 4] == b"\0\0\0\0"),
        len(raw),
    )
    parts = [part for part in raw[:end].decode("utf-16-le").split("\0") if part]
    if not parts:
        return []
    if len(parts) == 1:
        return [parts[0]]
    return [str(Path(parts[0]) / name) for name in parts[1:]]


def open_folder_dialog(hwnd):
    class BrowseInfo(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND), ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR), ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", wintypes.UINT), ("lpfn", ctypes.c_void_p),
            ("lParam", wintypes.LPARAM), ("iImage", ctypes.c_int),
        ]

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    shell.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BrowseInfo)]
    shell.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    shell.SHGetPathFromIDListW.restype = wintypes.BOOL
    display = ctypes.create_unicode_buffer(260)
    info = BrowseInfo(
        hwndOwner=hwnd,
        pszDisplayName=ctypes.cast(display, wintypes.LPWSTR),
        lpszTitle="选择要发送的文件夹",
        ulFlags=0x0041,
    )
    pidl = shell.SHBrowseForFolderW(ctypes.byref(info))
    if not pidl:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        return path.value if shell.SHGetPathFromIDListW(pidl, path) else None
    finally:
        ole.CoTaskMemFree(ctypes.c_void_p(pidl))


class DesktopApp:
    def __init__(self, server):
        self.server = server
        self.book = server.book
        self.window = None
        self.hwnd = None
        self.selected = None
        self.status = "正在发现附近设备…"
        self.addresses = []
        self.current_url = ""
        self.addresses_updated = 0.0
        self.qr_cache = {}
        self.hotspot = None
        self.hotspot_running = False
        self.remote_starting = False
        self.remote_stopping = False
        self.pair_running = False
        self.closed = threading.Event()
        self.failed_notified = set()
        self.ssh_file = APP_DIR / "本机设置" / "自有SSH.json"
        self.ssh_settings = {"host": "", "username": "landrop", "ssh_port": 22, "remote_port": 18080, "key_path": ""}
        try:
            if self.ssh_file.exists():
                saved = json.loads(self.ssh_file.read_text("utf-8"))
                if isinstance(saved, dict):
                    self.ssh_settings.update({key: saved[key] for key in self.ssh_settings if key in saved})
        except (OSError, ValueError):
            self.status = "自有 SSH 设置读取失败，请重新保存"

    def attach(self, window):
        self.window = window
        self.hwnd = window.hwnd
        bindings = {
            "get_state": self.get_state,
            "select_device": self.select_device,
            "refresh_devices": self.refresh_devices,
            "pick_files": self.pick_files,
            "pick_folder": self.pick_folder,
            "send_text": self.send_text,
            "paste_clipboard": self.paste_clipboard,
            "copy_address": self.copy_address,
            "set_address": self.set_address,
            "start_remote": self.start_remote,
            "stop_remote": self.stop_remote,
            "save_ssh_settings": self.save_ssh_settings,
            "start_pair": self.start_pair,
            "forget_contact": self.forget_contact,
            "hotspot_action": self.hotspot_action,
            "open_hotspot_settings": self.open_hotspot_settings,
            "job_action": self.job_action,
            "copy_job": self.copy_job,
            "copy_png_data": self.copy_png_data,
            "reveal_job": self.reveal_job,
            "get_job_image": self.get_job_image,
            "open_received_folder": self.open_received_folder,
            "set_transport_mode": self.set_transport_mode,
            "toggle_debug": self.toggle_debug,
            "open_debug_log": self.open_debug_log,
            "begin_drop": self.begin_drop,
            "finish_drop": self.finish_drop,
            "cancel_drop": self.cancel_drop,
        }
        for name, function in bindings.items():
            window.bridge.expose(function, name=name)

    def _background(self, function, *args):
        def work():
            if self.closed.is_set():
                return
            try:
                function(*args)
            except Exception as exc:
                self.status = str(exc)

        threading.Thread(target=work, daemon=True).start()

    def _require_peer(self, peer=None):
        peer = peer or self.selected
        if not peer:
            raise ValueError("请先选择一台设备")
        return peer

    def _job(self, peer, job_id):
        if not isinstance(job_id, str):
            raise ValueError("传输编号无效")
        return self.book.get(self._require_peer(peer), job_id)

    def _refresh_addresses(self, force=False):
        remote = self.server.remote.web_url
        now = time.monotonic()
        remote_unchanged = remote in self.addresses if remote else not any(
            url.startswith("https://") for url in self.addresses
        )
        if not force and self.addresses and now - self.addresses_updated < 5 and remote_unchanged:
            return
        lan = [f"http://{ip}:{self.server.server_port}{self.server.prefix}/" for ip in local_addresses()]
        addresses = ([remote] if remote else []) + lan
        if self.current_url not in addresses or (remote and self.current_url.startswith("https://") and not force):
            self.current_url = remote or (lan[0] if lan else "")
        elif not self.current_url:
            self.current_url = addresses[0] if addresses else ""
        self.addresses = addresses
        self.addresses_updated = now

    def _qr(self, value, wifi=False):
        key = ("wifi" if wifi else "url", value)
        if key in self.qr_cache:
            return self.qr_cache[key]
        if not value:
            return ""
        from qrcode import make
        from qrcode.image.pure import PyPNGImage

        image = make(value, image_factory=PyPNGImage, border=2)
        output = io.BytesIO()
        image.save(output)
        result = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        if len(self.qr_cache) > 24:
            self.qr_cache.clear()
        self.qr_cache[key] = result
        return result

    # noinspection PyUnusedLocal
    def get_job_image(self, peer, job_id, full=False):
        job = self._job(peer, job_id)
        if not job.path or not job.is_image() or not Path(job.path).is_file():
            raise ValueError("该项目没有可预览的图片")
        url = (
            f"http://127.0.0.1:{self.server.server_port}{self.server.prefix}/desktop-image/"
            f"{quote(job.peer, safe='')}/{job.id}"
        )
        return {"data": url, "name": job.name}

    @staticmethod
    def _job_status(job, progress=None):
        state = job.state
        if state == BUSY and job.total:
            if job.route_note == "Wi-Fi Direct":
                via = "热点直连"
            elif "UDP" in job.route_note:
                via = "UDP"
            elif "WebRTC" in job.route_note:
                via = "P2P"
            elif "路并发" in job.route_note:
                via = job.route_note.split("路")[0] + " 路并发"
            else:
                via = "传输中"
            percent = int(job.show_done() * 100 / job.total) if progress is None else int(progress + 0.5)
            state = f"{via} · {min(100, percent)}%"
        elif state == READY and job.outgoing and job.peer.startswith("web-"):
            state = "已发送" if job.is_auto_accept() else "等待对方保存"
        elif state == DONE:
            state = "已发送" if job.outgoing else ("已自动接收" if job.is_auto_accept() and not job.clip_kind else "已接收")
        if job.state in (BUSY, DONE) and job.speed() and job.clip_kind != "text":
            state += " · " + ("均速 " if job.state == DONE else "") + rate_text(job.speed())
        if job.error:
            state += " · " + job.error
        return state

    def _job_view(self, job):
        with self.book.lock:
            data = job.view()
            has_local = bool(job.path) and (job.outgoing or job.state == DONE)
            has_thumb = has_local and job.is_image() and Path(job.path).is_file()
            progress = min(100, round(data["done"] * 100 / job.total, 1)) if job.total else (100 if job.state == DONE else 0)
            data.update(
                status=self._job_status(job, progress),
                route=job.route_note,
                progress=progress,
                can_open=has_local,
                has_thumb=has_thumb,
                wire_bytes=job.wire_bytes,
            )
            return data

    def _drain_events(self):
        while True:
            try:
                event, value = self.server.events.get_nowait()
            except queue.Empty:
                return
            if event == "paste":
                peer, path, kind = value
                try:
                    self.add_items([path], peer, kind)
                except (OSError, ValueError) as exc:
                    self.status = str(exc)
            else:
                self.status = str(value)

    def _auto_copy_ready(self):
        ready = []
        with self.book.lock:
            for job in self.book.items.values():
                if job.auto_copy and job.state == DONE and job.path:
                    job.auto_copy = False
                    ready.append(job)
                elif job.auto_copy and job.state in (FAIL, CANCEL, NO):
                    job.auto_copy = False
        for job in ready:
            try:
                self._copy_job_now(job)
            except (OSError, ValueError) as exc:
                self.status = "自动复制失败：" + str(exc)

    def get_state(self, _requested_peer=""):
        self._drain_events()
        self._auto_copy_ready()
        devices = self.server.devices()
        if self.selected not in devices:
            self.selected = next(iter(devices), None)
        rows = []
        for key, (name, ip, kind) in devices.items():
            jobs = self.book.list(key)
            pending = sum(not job.outgoing and job.state == WAIT for job in jobs)
            active = sum(job.state == BUSY for job in jobs)
            rows.append({"id": key, "name": name, "ip": ip, "kind": kind, "pending": pending, "active": active})
        jobs = []
        if self.selected:
            for job in self.book.list(self.selected):
                if job.state == FAIL and job.id not in self.failed_notified:
                    self.failed_notified.add(job.id)
                    self.status = f"{job.name} · {job.error}"
                jobs.append(self._job_view(job))
        self._refresh_addresses()
        selected = devices.get(self.selected)
        rtc = self.server.rtc_peers.get(self.selected) if self.selected else None
        route = ""
        if selected:
            if rtc is not None and rtc.dc_open.is_set():
                route = "WebRTC P2P 直连"
            elif selected[1].startswith("192.168.137."):
                route = "热点点对点"
            elif selected[2] == "电脑":
                route = "局域网 TLS 加密"
            else:
                route = "浏览器网页连接"
        return {
            "devices": rows,
            "selected": self.selected,
            "selected_info": {"name": selected[0], "ip": selected[1], "kind": selected[2], "route": route} if selected else None,
            "jobs": jobs,
            "status": self.status,
            "addresses": self.addresses,
            "current_url": self.current_url,
            "qr": self._qr(self.current_url),
            "remote_active": bool(self.server.remote.web_url),
            "remote_starting": self.remote_starting,
            "remote_stopping": self.remote_stopping,
            "tunnel_kind": self.server.remote.tunnel_kind or "",
            "custom_ssh": self.ssh_settings,
            "pair_running": self.pair_running,
            "contacts": [
                {"id": key, "name": value[0], "endpoint": f"{value[1]}:{value[2]}"}
                for key, value in self.server.nearby.contacts.items()
            ],
            "hotspot": self.hotspot,
            "hotspot_running": self.hotspot_running,
            "debug": _cfg.DEBUG_LOG,
            "debug_file": DEBUG_LOG_FILE.name,
            "debug_exists": DEBUG_LOG_FILE.exists(),
            "received_folder": str(self.server.folder),
            "transport_mode": self.server.nearby.transport_mode,
            "transport_modes": [{"id": key, "name": name} for key, name in TRANSPORT_MODES],
        }

    def select_device(self, peer):
        if peer not in self.server.devices():
            raise ValueError("设备已离线")
        self.selected = peer
        return True

    def refresh_devices(self):
        self.server.nearby.refresh_presence()
        self._refresh_addresses(force=True)
        self.status = "已重新请求设备广播并检查已配对电脑"
        return True

    def add_items(self, paths, peer=None, clip_kind=""):
        peer = self._require_peer(peer)
        jobs = []
        for raw in paths:
            path = Path(raw)
            if not path.is_file() and not path.is_dir():
                continue
            job = self.book.draft(peer, path)
            job.mark_clip(clip_kind)
            if not job.folder:
                try:
                    job.total = path.stat().st_size
                except OSError as exc:
                    self.book.fail(job, exc)
                    continue
            jobs.append(job)
        for job in jobs:
            self._background(self._prepare, job)
        if jobs:
            self.status = f"已加入 {len(jobs)} 个发送项目"
        return len(jobs)

    def _prepare(self, job):
        self.book.prepare(job)
        self.server.nearby.sync_refresh.set()

    def pick_files(self):
        self._require_peer()
        return self.add_items(open_files_dialog(self.hwnd))

    def pick_folder(self):
        self._require_peer()
        path = open_folder_dialog(self.hwnd)
        return self.add_items([path]) if path else 0

    def send_text(self, text):
        if not isinstance(text, str) or not text.strip():
            return False
        self.server.stage_paste(self._require_peer(), "text", text)
        self.status = "正在发送文字消息…"
        return True

    def paste_clipboard(self):
        peer = self._require_peer()
        kind, data = windows_clipboard(self.hwnd)
        if kind == "paths":
            return self.add_items(data, peer)
        self.server.stage_paste(peer, kind, data)
        self.status = "正在发送剪贴板内容…"
        return 1

    def copy_address(self, url):
        if url not in self.addresses:
            raise ValueError("连接地址已更新，请重试")
        _copy_text(self.hwnd, url)
        self.status = "已复制连接地址"
        return True

    def set_address(self, url):
        self._refresh_addresses(force=True)
        if url not in self.addresses:
            raise ValueError("连接地址无效")
        self.current_url = url
        self.status = "已切换远程连接" if url.startswith("https://") else "已切换本地连接"
        return True

    def save_ssh_settings(self, settings):
        if self.server.remote.web_url or self.remote_starting:
            raise ValueError("请先关闭远程连接，再修改 SSH 设置")
        normalized = normalize_custom_ssh(settings)
        self.ssh_file.parent.mkdir(exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.ssh_file.parent, encoding="utf-8", delete=False) as output:
                json.dump(normalized, output, ensure_ascii=False, indent=2)
                temp = Path(output.name)
            temp.replace(self.ssh_file)
        finally:
            if temp:
                temp.unlink(missing_ok=True)
        self.ssh_settings = normalized
        self.status = "已保存自有 SSH 设置" if normalized["host"] else "已恢复默认 Pinggy 远程连接"
        return True

    def start_remote(self):
        if self.server.remote.web_url:
            self.current_url = self.server.remote.web_url
            return True
        if self.remote_starting:
            return False
        self.remote_starting = True
        custom_ssh = self.ssh_settings if self.ssh_settings.get("host") else None
        via = "自有 SSH" if custom_ssh else ("Cloudflare" if find_cloudflared() else "Pinggy / OpenSSH")
        self.status = f"正在通过 {via} 建立远程链接…"

        def work():
            try:
                url = self.server.remote.start_web_tunnel(custom_ssh=custom_ssh)
                self.current_url = url
                self._refresh_addresses(force=True)
                self.status = f"远程链接已就绪（{self.server.remote.tunnel_kind or '公网隧道'}）"
            finally:
                self.remote_starting = False

        self._background(work)
        return True

    def stop_remote(self):
        if self.remote_stopping:
            return False
        self.remote_stopping = True
        self.status = "正在关闭远程链接…"

        def work():
            try:
                self.server.remote.stop_web_tunnel()
                self.current_url = next((url for url in self.addresses if url.startswith("http://")), "")
                self._refresh_addresses(force=True)
                self.status = "已关闭远程链接"
            finally:
                self.remote_stopping = False

        self._background(work)
        return True

    def start_pair(self, address):
        if self.pair_running:
            return False
        if not isinstance(address, str) or not address.strip():
            raise ValueError("请粘贴对方的完整连接地址")
        self.pair_running = True
        self.status = "正在连接并核对配对信息…"

        def work():
            try:
                name = self.server.nearby.pair(address)
                self.status = "配对成功 · " + name
                self.server.nearby.refresh_presence()
            finally:
                self.pair_running = False

        self._background(work)
        return True

    def forget_contact(self, key):
        self.server.nearby.save_contact(key, None)
        self.status = "已移除配对设备"
        return True

    def hotspot_action(self, action):
        if action not in ("status", "start", "stop"):
            raise ValueError("热点操作无效")
        if self.hotspot_running:
            return False
        self.hotspot_running = True

        def work():
            try:
                result = hotspot_control(action)
                if result.get("ssid"):
                    password = result.get("key", "")
                    escape = lambda value: value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")
                    result["qr"] = self._qr(f"WIFI:T:WPA;S:{escape(result['ssid'])};P:{escape(password)};;", wifi=True)
                self.hotspot = result
                if result.get("ok"):
                    self.status = "热点已开启，对方连接后即可互传" if result.get("on") else "热点当前未开启"
                    self._refresh_addresses(force=True)
                else:
                    self.status = result.get("error", "热点状态不可用")
            finally:
                self.hotspot_running = False

        self._background(work)
        return True

    @staticmethod
    def open_hotspot_settings():
        os.startfile("ms-settings:network-mobilehotspot")
        return True

    def job_action(self, peer, job_id, action):
        job = self._job(peer, job_id)
        if action == "accept" and not job.outgoing and job.state == WAIT:
            self.book.transition(job, [WAIT], READY)
        elif action == "cancel":
            if job.state == DRAFT:
                with self.book.lock:
                    self.book.items.pop((job.peer, job.id), None)
            else:
                self.server.nearby.touch_peer(job.peer)
                self.book.cancel(job)
            self.status = "已取消 · " + job.name
        else:
            raise ValueError("当前状态不支持此操作")
        self.server.nearby.sync_refresh.set()
        return True

    def _copy_job_now(self, job):
        path = Path(job.path)
        if not path.exists():
            raise FileNotFoundError("该项目已移动或删除")
        kind = job.clip_kind or ("image" if job.is_image() else "")
        set_windows_clipboard(self.hwnd, clipboard_formats(path, kind))
        self.status = "已复制 · " + ("文本消息" if kind == "text" else job.name)

    def copy_job(self, peer, job_id):
        job = self._job(peer, job_id)
        if not job.outgoing and job.state != DONE:
            if job.clip_kind not in ("text", "image") or job.state not in (WAIT, READY, BUSY):
                raise ValueError("该项目尚未接收完成")
            job.auto_copy = True
            if job.state == WAIT:
                self.book.transition(job, [WAIT], READY)
                self.server.nearby.sync_refresh.set()
            self.status = "接收完成后将自动复制 · " + job.name
            return True
        self._copy_job_now(job)
        return True

    def copy_png_data(self, data_url):
        prefix = "data:image/png;base64,"
        if not isinstance(data_url, str) or not data_url.startswith(prefix):
            raise ValueError("图片转换结果无效")
        data = base64.b64decode(data_url[len(prefix):], validate=True)
        if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) > 128 * 1024 * 1024:
            raise ValueError("图片转换结果无效或过大")
        png_format = ctypes.windll.user32.RegisterClipboardFormatW("PNG")
        set_windows_clipboard(self.hwnd, [(png_format, data)])
        self.status = "已复制图片"
        return True

    def reveal_job(self, peer, job_id):
        reveal_path(self._job(peer, job_id).path)
        return True

    def open_received_folder(self):
        self.server.folder.mkdir(exist_ok=True)
        os.startfile(self.server.folder)
        return True

    def set_transport_mode(self, mode):
        if mode not in dict(TRANSPORT_MODES):
            raise ValueError("传输模式无效")
        self.server.nearby.transport_mode = mode
        self.status = "传输模式已切换 · " + dict(TRANSPORT_MODES)[mode]
        return True

    def toggle_debug(self):
        set_debug(not _cfg.DEBUG_LOG)
        self.status = f"调试日志已{'开启' if _cfg.DEBUG_LOG else '关闭'}"
        return _cfg.DEBUG_LOG

    @staticmethod
    def open_debug_log():
        if not DEBUG_LOG_FILE.exists():
            raise ValueError("调试日志尚未创建")
        reveal_path(DEBUG_LOG_FILE)
        return True

    def begin_drop(self, peer, name, folder):
        peer = self._require_peer(peer)
        if not isinstance(name, str) or type(folder) is not bool:
            raise ValueError("拖放项目信息无效")
        check_component(name)
        return self.server.begin_desktop_drop(peer, name, folder)

    def finish_drop(self, token):
        peer, path = self.server.finish_desktop_drop(token)
        return self.add_items([path], peer)

    def cancel_drop(self, token):
        self.server.cancel_desktop_drop(token)
        return True

    def close(self):
        self.closed.set()


def _show_error(title, message):
    try:
        ctypes.windll.user32.MessageBoxW(None, str(message), title, 0x10)
    except (AttributeError, OSError):
        print(f"{title}: {message}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--debug", action="store_true", help="记录详细传输日志")
    parser.add_argument("--smoke-test", action="store_true", help="验证真实窗口与 Bridge 后退出")
    args = parser.parse_args()
    if sys.platform != "win32":
        raise SystemExit("桌面界面目前支持 Windows 10/11；其他平台可使用网页端")
    try:
        from pyminiwebview_helpers import call_js
        from pyminiwebview_win32 import FramelessWindow
    except ImportError as exc:
        _show_error("缺少 pyminiwebview", str(exc) + "\n请执行：python -m pip install -r requirements.txt")
        return
    try:
        server = TransferServer(8765, RECEIVED)
    except OSError:
        try:
            server = TransferServer(0, RECEIVED)
        except OSError as exc:
            _show_error(f"无法启动{APP_NAME}", exc)
            return
    with server:
        try:
            server.nearby = Peers(APP_DIR, server)
        except (ValueError, OSError) as exc:
            _show_error("无法开启电脑互传", exc)
            return
        threading.Thread(target=server.serve_forever, daemon=True).start()
        app = DesktopApp(server)
        smoke_results = []
        smoke_path = None
        watchdog = None
        try:
            with FramelessWindow(
                title=APP_NAME,
                width=1000,
                height=700,
                min_width=800,
                min_height=600,
                app_name="lan-drop",
                frame="normal",
                dark_mode=False,
                bgcolor=0x00F7F5F2,
                clipboard_permission="deny",
            ) as window:
                app.attach(window)
                window.on_maximize_change = lambda maximized: call_js(window.view, "app.setMaximized", maximized)
                if args.smoke_test:
                    def smoke_finish(smoke_result):
                        smoke_results.append(smoke_result)
                        window.close_window()

                    window.bridge.expose(smoke_finish, name="__smoke_finish")
                    smoke_path = _make_smoke_image()
                    smoke_image = server.book.draft("smoke-peer", smoke_path)
                    smoke_image.total = smoke_path.stat().st_size
                    smoke_script = """
                        document.addEventListener('DOMContentLoaded', async () => {
                          try {
                          const state = await get_state('');
                          for (let i = 0; i < 50 && document.getElementById('transport-menu').children.length < state.transport_modes.length; i++) {
                            await new Promise(resolve => setTimeout(resolve, 50));
                          }
                          document.getElementById('transport-button').click();
                          const transportMenu = !document.getElementById('transport-menu').hidden &&
                            document.getElementById('transport-menu').children.length === state.transport_modes.length;
                          closeTransportMenu();
                          remoteView = false;
                          const localConnectionState = {...state, current_url: 'http://192.168.1.20:8765/local/', remote_active: true, remote_starting: false};
                          renderConnection(localConnectionState);
                          const localModeOK = !document.getElementById('connect-actions').hidden &&
                            document.getElementById('remote-stop').hidden && !document.getElementById('qr').hidden;
                          renderConnection({...localConnectionState, current_url: 'https://remote.example.com/token/'});
                          const remoteModeOK = document.getElementById('connect-actions').hidden &&
                            !document.getElementById('remote-stop').hidden && document.getElementById('remote-config').hidden;
                          renderConnection({...localConnectionState, remote_active: false});
                          const remoteEmptyOK = document.getElementById('qr').hidden &&
                            !document.getElementById('qr-pending').hidden && document.getElementById('address').disabled &&
                            document.getElementById('address-text').textContent === '远程链接尚未生成';
                          renderConnection({...localConnectionState, current_url: 'https://remote.example.com/token/', remote_active: false});
                          const remoteConfigVisible = !document.getElementById('remote-config').hidden &&
                            !document.getElementById('remote-start').hidden;
                          document.getElementById('remote-config').click();
                          await new Promise(resolve => setTimeout(resolve, 50));
                          const sshDialogOK = document.getElementById('ssh-modal').open &&
                            document.getElementById('ssh-username').value === state.custom_ssh.username;
                          document.getElementById('ssh-modal').close();
                          renderConnection({...localConnectionState, remote_active: false, remote_starting: true});
                          const remoteStartingOK = document.getElementById('connect-actions').hidden &&
                            document.getElementById('remote-stop').hidden && document.getElementById('address').disabled &&
                            document.getElementById('qr-pending').classList.contains('starting') &&
                            document.getElementById('mode-remote').classList.contains('active');
                          remoteView = false;
                          renderConnection(state);
                          const connectionModes = localModeOK && remoteModeOK && remoteStartingOK && remoteConfigVisible && sshDialogOK && remoteEmptyOK;
                          const smokeJobs = jobState => Array.from({length: 24}, (_, index) => ({
                            id: `smoke-${index}`, state: jobState, outgoing: true, clip: '', text: '',
                            is_image: false, can_open: true, has_thumb: false, folder: false,
                            name: `test-${index}.txt`, total: 1024, count: 1,
                            status: jobState, progress: jobState === '传输中' ? 50 : 100, ts: 1
                          }));
                          const chat = document.getElementById('chat');
                          chat.style.scrollBehavior = 'auto';
                          renderChat({selected: 'smoke-peer', jobs: smokeJobs('传输中')}, false);
                          const firstMessage = chat.querySelector('[data-id="smoke-0"]');
                          await new Promise(resolve => setTimeout(resolve, 300));
                          chat.scrollTop = chat.scrollHeight - chat.clientHeight - 40;
                          const scrollBefore = chat.scrollTop;
                          renderChat({selected: 'smoke-peer', jobs: smokeJobs('已完成')}, false);
                          await new Promise(requestAnimationFrame);
                          await new Promise(requestAnimationFrame);
                          const stableChatDetails = {
                            node: firstMessage === chat.querySelector('[data-id="smoke-0"]'),
                            scroll: Math.abs(chat.scrollTop - scrollBefore) < 1,
                            status: firstMessage._status.textContent === '已完成',
                            actions: !Array.from(firstMessage._actions.children).some(button => button.textContent === '取消'),
                            before: scrollBefore, after: chat.scrollTop
                          };
                          const stableChat = Object.values(stableChatDetails).slice(0, 4).every(Boolean);
                          chat.scrollTop = chat.scrollHeight;
                          const incomingJob = {
                            id: 'incoming-new', state: '等待接收', outgoing: false, clip: 'text', text: '新消息',
                            is_image: false, can_open: false, has_thumb: false, folder: false,
                            name: 'message.txt', total: 3, count: 1, status: '等待接收', progress: 0, ts: 2
                          };
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), incomingJob]}, false);
                          const incomingNode = chat.querySelector('[data-id="incoming-new"]');
                          const incomingAnimates = incomingNode.classList.contains('new');
                          const incomingPreserves = firstMessage === chat.querySelector('[data-id="smoke-0"]');
                          const completedIncoming = {...incomingJob, state: '已完成', can_open: true, status: '已接收', progress: 100};
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), completedIncoming]}, false);
                          const incomingKept = incomingNode === chat.querySelector('[data-id="incoming-new"]') && incomingNode.classList.contains('new');
                          await new Promise(resolve => setTimeout(resolve, 500));
                          const secondIncoming = {...completedIncoming, id: 'incoming-second', text: '第二条新消息', ts: 3};
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), completedIncoming, secondIncoming]}, false);
                          const secondAnimates = chat.querySelector('[data-id="incoming-second"]').classList.contains('new');
                          await new Promise(resolve => setTimeout(resolve, 500));
                          const incomingAtBottom = Math.abs(chat.scrollHeight - chat.scrollTop - chat.clientHeight) < 2;
                          const incomingChat = incomingAnimates && incomingPreserves && incomingKept && secondAnimates && incomingAtBottom;
                          selected = 'smoke-peer';
                          const pendingImage = {
                            id: '__JOB__', state: '等待接收', outgoing: false, clip: '', text: '',                            is_image: true, can_open: false, has_thumb: false, folder: false,
                            name: 'a-very-long-image-name-that-must-not-flash.jpg', total: 4 * 1024 * 1024,
                            count: 1, status: '等待接收', progress: 0, ts: 4
                          };
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), pendingImage]}, false);
                          const imageEntry = chat.querySelector('[data-id="__JOB__"]').parentElement;
                          const pendingImageMessage = imageEntry._message;
                          const imageStartsAsPreview = !!pendingImageMessage._imagePlaceholder &&
                            !pendingImageMessage.querySelector('.file-name') && pendingImageMessage._imageButton.disabled;
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), {...pendingImage, state: '传输中', status: '传输中', progress: 37}]}, false);
                          const imageProgressStable = pendingImageMessage === imageEntry._message &&
                            pendingImageMessage._imagePlaceholderText.textContent.includes('37%');
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), {...pendingImage, state: '已完成', can_open: true, has_thumb: true, status: '已接收', progress: 100}]}, false);
                          await new Promise(resolve => setTimeout(resolve, 50));
                          const completedImageMessage = imageEntry._message;
                          const imageAppearsDirectly = !!completedImageMessage.querySelector('.chat-image') &&
                            !completedImageMessage.querySelector('.file-name');
                          const largeFile = {
                            id: 'large-file', state: '等待接收', outgoing: false, clip: '', text: '',
                            is_image: false, can_open: false, has_thumb: false, folder: false,
                            name: 'archive.zip', total: 100 * 1024 * 1024, count: 1,
                            status: '等待接收', progress: 0, ts: 5
                          };
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), largeFile]}, false);
                          const largeMessage = chat.querySelector('[data-id="large-file"]');
                          const largeFileCard = largeMessage._fileCard;
                          const fileWaitsWithQuestion = !largeFileCard._question.hidden && largeFileCard._question.textContent === '?' &&
                            largeFileCard._dial.hidden && largeFileCard.querySelector('.file-detail').textContent.includes('ZIP 压缩包');
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), {...largeFile, state: '传输中', status: '传输中', progress: 12}]}, false);
                          const fileProgressStarts = largeMessage === chat.querySelector('[data-id="large-file"]') &&
                            largeFileCard === largeMessage._fileCard && largeFileCard._question.hidden &&
                            !largeFileCard._dial.hidden && largeFileCard._dialValue.textContent === '12%';
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), {...largeFile, state: '传输中', status: '传输中', progress: 68}]}, false);
                          const fileProgressUpdates = largeFileCard._dialValue.textContent === '68%' &&
                            largeFileCard._dialProgress.style.strokeDashoffset === '32';
                          renderChat({selected: 'smoke-peer', jobs: [...smokeJobs('已完成'), {...largeFile, state: '已完成', can_open: true, status: '已接收', progress: 100}]}, false);
                          const fileCompletesCleanly = largeFileCard._dial.hidden && largeFileCard._question.hidden;
                          const transferCards = imageStartsAsPreview && imageProgressStable && imageAppearsDirectly &&
                            fileWaitsWithQuestion && fileProgressStarts && fileProgressUpdates && fileCompletesCleanly;
                          window.__smokeChatResult = {stableChat, incomingChat, incomingAnimates, incomingPreserves, incomingKept, secondAnimates, incomingAtBottom,
                            transferCards, imageStartsAsPreview, imageProgressStable, imageAppearsDirectly,
                            fileWaitsWithQuestion, fileProgressStarts, fileProgressUpdates, fileCompletesCleanly};
                          const image = await get_job_image('__PEER__', '__JOB__', true);
                          const imageResponse = await fetch(image.data);
                          const bitmap = await createImageBitmap(await imageResponse.blob());
                          const imageSizeOK = bitmap.width === 2 && bitmap.height === 2;
                          const canvas = document.createElement('canvas');
                          canvas.width = bitmap.width;
                          canvas.height = bitmap.height;
                          canvas.getContext('2d').drawImage(bitmap, 0, 0);
                          bitmap.close();
                          const converted = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
                          const imageOK = imageSizeOK && !!converted && converted.type === 'image/png' && converted.size > 0;
                          const drop = await begin_drop('smoke-peer', 'smoke.txt', false);
                          const response = await fetch(drop.url, {
                            method: 'POST',
                            headers: {'Content-Type': 'text/plain'},
                            body: new Blob(['webview drop'], {type: 'text/plain'})
                          });
                          const dropOK = response.ok;
                          await cancel_drop(drop.token);
                          await __smoke_finish({
                            bridge: Array.isArray(state.devices) && Array.isArray(state.jobs),
                            title: document.title,
                            transportModes: state.transport_modes.length,
                            hasAddress: state.addresses.length > 0,
                            drop: dropOK,
                            image: imageOK,
                            transportMenu: transportMenu,
                            connectionModes: connectionModes,
                            connectionModeDetails: {localModeOK, remoteModeOK, remoteStartingOK, remoteConfigVisible, sshDialogOK, remoteEmptyOK},
                            stableChat: stableChat,
                            stableChatDetails: stableChatDetails,
                            incomingChat: incomingChat,
                            transferCards: transferCards,
                            transferCardDetails: {imageStartsAsPreview, imageProgressStable, imageAppearsDirectly,
                              fileWaitsWithQuestion, fileProgressStarts, fileProgressUpdates, fileCompletesCleanly},
                            incomingChatDetails: {animates: incomingAnimates, preserves: incomingPreserves, kept: incomingKept, secondAnimates, atBottom: incomingAtBottom}
                          });
                          } catch (error) {
                            await __smoke_finish({error: String(error), stack: error.stack, chat: window.__smokeChatResult});
                          }
                        });
                        """.replace("__PEER__", smoke_image.peer).replace("__JOB__", smoke_image.id)
                    window.view.js_init(smoke_script)
                    watchdog = threading.Timer(15, window.view.terminate)
                    watchdog.start()
                window.view.set_html(load_html())
                window.run()
        except Exception as exc:
            _show_error(f"无法启动{APP_NAME}", exc)
            raise
        finally:
            if watchdog:
                watchdog.cancel()
            if smoke_path:
                smoke_path.unlink(missing_ok=True)
            app.close()
            server.nearby.close()
            server.shutdown()
    if args.smoke_test:
        if len(smoke_results) != 1:
            raise RuntimeError("桌面页面未完成真实 Bridge 调用")
        result = smoke_results[0]
        if result.get("error"):
            raise RuntimeError(f"桌面页面自检异常：{result}\n{result.get('stack', '')}")
        if not all(result.get(key) for key in ("bridge", "hasAddress", "drop", "image", "transportMenu", "connectionModes", "stableChat", "incomingChat", "transferCards")) or result.get("title") != APP_NAME:
            raise RuntimeError(f"桌面冒烟验证失败：{result}")
        print("pyminiwebview desktop smoke test: bridge, streamed drop, WebView image decode/canvas and clean exit OK")
