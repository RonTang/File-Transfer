"""HTTP / TLS 复用服务器与网页端收发接口。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import gzip
import http.cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
from socketserver import TCPServer
import tempfile
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit
import zipfile

from .config import (
    AUTO_ACCEPT_MAX,
    BLOCK,
    BUSY,
    DATA_BLOCK,
    DONE,
    MAX_ENTRIES,
    MAX_METADATA,
    NO,
    READY,
    WAIT,
    copy_stream,
    dlog,
    encode_json,
    local_addresses,
    tune_socket,
)
from .storage import Transfers, check_component, manifest_info, normalize_manifest
from .transport_webrtc import WebRTCPeer, webrtc_available
from .tunnel import RemoteBridge
from .web_ui import PAGE
from .win_utils import item_icon, save_paste


WEB_IO_BLOCK = 32768


class TransferServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 32

    def __init__(self, port, folder):
        self.folder = folder
        self.book = Transfers(folder)
        self.prefix = "/" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))
        self.events = queue.Queue()
        self.visitors = {}
        self.pages = {}
        self.rtc_peers: dict[str, WebRTCPeer] = {}
        self.public_ip = ""
        self.lan_warned = set()
        self.web_lock = threading.Lock()
        self.requests = set()
        self.stopping = threading.Event()
        self.paste_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clipboard")
        self.paste_cache = None
        self.drop_cache = None
        self.desktop_drops = {}
        self.remote = RemoteBridge(self)
        self.nearby = None
        self.server_name = ""
        self.server_port = 0
        # noinspection PyTypeChecker
        super().__init__(("0.0.0.0", port), Handler)

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def stage_paste(self, peer, kind, data):
        def work():
            try:
                if self.paste_cache is None:
                    self.paste_cache = tempfile.TemporaryDirectory(prefix="lan-paste-", ignore_cleanup_errors=True)
                path = save_paste(Path(self.paste_cache.name), kind, data)
                self.events.put(("paste", (peer, path, "text" if kind == "text" else "image")))
            except (OSError, ValueError) as exc:
                self.events.put(("status", "无法准备剪贴板内容：" + str(exc)))

        self.paste_pool.submit(work)

    def begin_desktop_drop(self, peer, name, folder):
        check_component(name)
        with self.web_lock:
            if len(self.desktop_drops) >= 32:
                raise ValueError("同时拖入的项目过多，请稍后重试")
            if self.drop_cache is None:
                self.drop_cache = tempfile.TemporaryDirectory(prefix="lan-drop-", ignore_cleanup_errors=True)
            token = secrets.token_urlsafe(24)
            root = Path(self.drop_cache.name) / token / name
            root.parent.mkdir()
            if folder:
                root.mkdir()
            else:
                root.touch()
            self.desktop_drops[token] = {
                "peer": peer, "name": name, "folder": bool(folder), "root": root,
                "uploads": set(), "complete": bool(folder),
            }
        url = f"http://127.0.0.1:{self.server_port}{self.prefix}/desktop-drop/{token}"
        return {"token": token, "url": url}

    def write_desktop_drop(self, token, relative, length, read, directory=False):
        with self.web_lock:
            session = self.desktop_drops.get(token)
        if session is None:
            raise ValueError("拖放会话不存在或已结束")
        if length < 0:
            raise ValueError("拖放文件大小无效")
        root = session["root"]
        if session["folder"]:
            if not relative or len(session["uploads"]) >= MAX_ENTRIES:
                raise ValueError("拖放路径无效或条目过多")
            parts = relative.split("/")
            for part in parts:
                check_component(part)
            target = root.joinpath(*parts)
        else:
            if relative not in ("", session["name"]) or session["uploads"]:
                raise ValueError("单个文件的拖放路径无效")
            target = root
        if target in session["uploads"]:
            raise ValueError("拖放清单包含重复文件")
        target.parent.mkdir(parents=True, exist_ok=True)
        if directory:
            if not session["folder"] or length:
                raise ValueError("拖放目录信息无效")
            target.mkdir()
        else:
            if length > shutil.disk_usage(target.parent).free:
                raise OSError("暂存磁盘空间不足")
            try:
                mode = "xb" if session["folder"] else "wb"
                with target.open(mode) as output:
                    remaining = length
                    while remaining:
                        block = read(min(DATA_BLOCK, remaining))
                        if not block:
                            raise ConnectionError("拖放上传中断")
                        output.write(block)
                        remaining -= len(block)
            except Exception:
                target.unlink(missing_ok=True)
                raise
        with self.web_lock:
            session["uploads"].add(target)
            if not session["folder"]:
                session["complete"] = True

    def finish_desktop_drop(self, token):
        with self.web_lock:
            session = self.desktop_drops.pop(token, None)
        if session is None or not session["complete"]:
            raise ValueError("拖放内容尚未上传完成")
        return session["peer"], session["root"]

    def cancel_desktop_drop(self, token):
        with self.web_lock:
            session = self.desktop_drops.pop(token, None)
        if session:
            shutil.rmtree(session["root"].parent, ignore_errors=True)

    def server_close(self):
        with self.web_lock:
            rtcs = list(self.rtc_peers.values())
            self.rtc_peers.clear()
        for rtc in rtcs:
            rtc.close()
        self.remote.close()
        super().server_close()
        self.paste_pool.shutdown(wait=True, cancel_futures=True)
        if self.paste_cache:
            self.paste_cache.cleanup()
        if self.drop_cache:
            self.drop_cache.cleanup()

    def finish_request(self, request, address):
        with self.web_lock:
            if self.stopping.is_set():
                return
            self.requests.add(request)
        try:
            self.dispatch_socket(request, address)
        finally:
            with self.web_lock:
                self.requests.discard(request)

    def shutdown(self):
        self.stopping.set()
        with self.web_lock:
            for request in self.requests:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().shutdown()

    def dispatch_socket(self, request, address):
        tune_socket(request, buf_size=0)
        request.settimeout(8)
        try:
            marker = request.recv(1, socket.MSG_PEEK)
        except (TimeoutError, ConnectionError):
            return
        if marker == b"\x16":
            if self.nearby and self.nearby.slots.acquire(blocking=False):
                self.nearby.receive(request, address[0])
        elif marker:
            super().finish_request(request, address)

    def visitor(self, token, agent, ip, create):
        with self.web_lock:
            if token in self.visitors:
                name = self.visitors[token][0]
            else:
                if not create:
                    raise PermissionError("请重新打开主机链接")
                token = "web-" + secrets.token_urlsafe(24)
                platform = next((x for x in ("iPhone", "iPad", "Android", "Windows", "Mac", "Linux") if x in agent), "网页")
                base = platform + " 浏览器"
                name = base
                names = {row[0] for row in self.visitors.values()}
                index = 1
                while name in names:
                    index += 1
                    name = f"{base} {index}"
            self.visitors[token] = (name, ip, time.monotonic())
            return token

    def devices(self):
        native = self.nearby.devices(online_only=True) if self.nearby else {}
        data = {k: (v[0], v[1], "电脑") for k, v in native.items()}
        now = time.monotonic()
        with self.book.lock:
            transferring = {j.peer for j in self.book.items.values() if j.state == BUSY and j.last_byte and now - j.last_byte < 35}
        with self.web_lock:
            for k, (name, ip, seen) in self.visitors.items():
                if k in self.pages:
                    tabs = self.pages[k]
                    for tab in [tab for tab, ts in tabs.items() if now - ts >= 35]:
                        del tabs[tab]
                    online = bool(tabs)
                else:
                    online = now - seen < 35
                if online or k in transferring:
                    data[k] = (name, ip, "网页")
        return data


class Handler(BaseHTTPRequestHandler):
    server: TransferServer

    protocol_version = "HTTP/1.1"
    timeout = 90
    close_connection = False
    rbufsize = BLOCK
    wbufsize = BLOCK

    def log_message(self, *args):
        pass

    # noinspection PyUnusedLocal
    def send_error(self, code, message=None, explain=None):
        """Always send an exact Content-Length plain response so HTTP/1.1 keep-alive tunnels (cloudflared) never desync."""
        body = (message or f"HTTP {code}").encode("utf-8", "replace")
        try:
            self.respond(code, body, "text/plain; charset=utf-8")
        except OSError:
            self.close_connection = True

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError, OSError):
            pass

    def respond(self, code, data, mime, cookie=None, extra_headers=None):
        gzipped = False
        if len(data) >= 1024 and mime.startswith(("text/", "application/json")) and "gzip" in self.headers.get("Accept-Encoding", "").lower():
            data = gzip.compress(data, compresslevel=6)
            gzipped = True
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", f"visitor={cookie}; Path={self.server.prefix}; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    def json_reply(self, data, code=200, extra_headers=None):
        self.respond(code, encode_json(data), "application/json; charset=utf-8", extra_headers=extra_headers)

    def payload(self):
        n = int(self.headers.get("Content-Length", "-1"))
        if n < 0 or n > MAX_METADATA:
            raise ValueError("请求大小无效")
        return json.loads(self.rfile.read(n))

    def drain_body(self):
        cl = self.headers.get("Content-Length")
        if cl:
            try:
                n = int(cl)
            except ValueError:
                self.close_connection = True
                return
            if 0 < n <= MAX_METADATA:
                self.rfile.read(n)
            elif n > MAX_METADATA:
                self.close_connection = True
        elif self.headers.get("Transfer-Encoding"):
            self.close_connection = True

    # noinspection PyPep8Naming
    def do_GET(self):
        self.process("GET")

    # noinspection PyPep8Naming
    def do_POST(self):
        self.process("POST")

    def process(self, method):
        try:
            self.dispatch(method)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.close_connection = True
            dlog("HTTP-ERR", f"{method} {self.path} -> {type(exc).__name__}: {exc}")
            try:
                self.json_reply({"error": str(exc)}, 403 if isinstance(exc, PermissionError) else 400)
            except ConnectionError:
                pass

    def dispatch(self, method):
        base = self.server.prefix
        path = urlsplit(self.path).path
        if path != base and not path.startswith(base + "/"):
            if method == "POST":
                self.close_connection = True
            self.send_error(404)
            return
        route = path[len(base):].strip("/")
        if method == "GET" and route == "health":
            self.json_reply({"ok": True})
            return
        if method == "POST" and route.startswith("desktop-drop/"):
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                raise PermissionError("桌面拖放接口仅允许本机访问")
            token = route[len("desktop-drop/"):]
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            relative = params.get("path", [""])[0]
            length = int(self.headers.get("Content-Length", "-1"))
            directory = params.get("dir") == ["1"]
            self.server.write_desktop_drop(token, relative, length, self.rfile.read, directory)
            self.json_reply({"ok": True}, extra_headers={"Access-Control-Allow-Origin": "*"})
            return
        if method == "GET" and route.startswith("desktop-image/"):
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                raise PermissionError("桌面图片接口仅允许本机访问")
            peer, sep, item = route[len("desktop-image/"):].partition("/")
            if not sep:
                self.send_error(404)
                return
            job = self.server.book.get(unquote(peer), item)
            if not job.path or not job.is_image() or not (job.outgoing or job.state == DONE):
                raise PermissionError("图片尚未就绪")
            self.serve_desktop_image(job)
            return
        home = method == "GET" and not route
        cookies = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        token = cookies["visitor"].value if "visitor" in cookies else ""
        remote_ip = (self.headers.get("X-Forwarded-For", "").split(",")[0] or self.headers.get("CF-Connecting-IP") or "").strip()
        client_ip = (remote_ip + " (远程)") if remote_ip else self.client_address[0]
        peer = self.server.visitor(token, self.headers.get("User-Agent", ""), client_ip, home)
        book = self.server.book
        if home:
            tab = secrets.token_hex(12)
            with self.server.web_lock:
                self.server.pages.setdefault(peer, {})[tab] = time.monotonic()
            self.respond(200, PAGE.replace("__BASE__", base).replace("__TAB__", tab).encode(), "text/html; charset=utf-8", peer)
        elif method == "GET" and route == "state":
            tab = parse_qs(urlsplit(self.path).query).get("tab", [""])[0]
            if re.fullmatch("[0-9a-f]{24}", tab):
                with self.server.web_lock:
                    self.server.pages.setdefault(peer, {})[tab] = time.monotonic()
            extra = None
            if remote_ip:
                same_lan = bool(self.server.public_ip and remote_ip == self.server.public_ip)
                if not same_lan:
                    with self.server.web_lock:
                        rtc = self.server.rtc_peers.get(peer)
                    if rtc and rtc.peer_addr:
                        rip = rtc.peer_addr[0]
                        if self.server.public_ip and rip == self.server.public_ip:
                            same_lan = True
                if same_lan:
                    lan_ip = local_addresses()[0]
                    if lan_ip != "127.0.0.1":
                        extra = {"X-Same-Lan": "1", "X-Lan-Url": f"http://{lan_ip}:{self.server.server_port}{base}/"}
                    else:
                        extra = {"X-Same-Lan": "1"}
                    with self.server.web_lock:
                        if peer not in self.server.lan_warned:
                            self.server.lan_warned.add(peer)
                            pname = self.server.visitors.get(peer, ("对方设备",))[0]
                            self.server.events.put(("status", f"检测到 {pname} 与本机在同一局域网却使用了远程链接，建议改用本地局域网连接"))
            self.json_reply([j.view() for j in book.list(peer) if not j.outgoing or j.digest], extra_headers=extra)
        elif method == "POST" and route.startswith("leave/"):
            self.drain_body()
            with self.server.web_lock:
                self.server.pages.get(peer, {}).pop(route[6:], None)
            self.respond(204, b"", "text/plain")
        elif method == "GET" and route == "type-icon":
            params = parse_qs(urlsplit(self.path).query)
            name = params.get("name", ["file"])[0][:240]
            self.respond(200, item_icon("", name, params.get("dir") == ["1"]), "image/png")
        elif method == "POST" and route == "offer":
            data = self.payload()
            rows = normalize_manifest(data["rows"])
            job = book.incoming(peer, dict(manifest_info(rows), id=data["id"]), "web", rows)
            job.mark_clip(data.get("clip"))
            inline_text = data.get("text")
            if job.clip_kind == "text" and isinstance(inline_text, str) and job.state == WAIT:
                raw_bytes = inline_text.encode("utf-8")
                if len(raw_bytes) == job.total <= 65536:
                    book.folder.mkdir(exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=book.folder, prefix=".receiving-") as temp:
                        (Path(temp) / job.name).write_bytes(raw_bytes)
                        job.start_meter()
                        job.done = len(raw_bytes)
                        job.advance(len(raw_bytes))
                        job.preview_text = inline_text[:4096]
                        job.route_note = "即时文字消息"
                        book.publish_temp(job, temp)
            if job.state == WAIT and job.is_auto_accept():
                book.transition(job, [WAIT], READY)
            self.json_reply(job.view())
        elif method == "POST" and route == "webrtc-offer":
            data = self.payload()
            sdp = str(data.get("sdp", ""))
            if not sdp or not webrtc_available():
                self.json_reply({"sdp": ""})
                return
            need_stun = bool(remote_ip) or (self.client_address[0] == "127.0.0.1" and bool(self.server.remote.web_url))
            rtc = WebRTCPeer(self.server, peer, need_stun=need_stun)
            if rtc.srflx and rtc.srflx[0] and not self.server.public_ip:
                self.server.public_ip = rtc.srflx[0]
            ans = rtc.handle_offer(sdp)
            with self.server.web_lock:
                old = self.server.rtc_peers.pop(peer, None)
                self.server.rtc_peers[peer] = rtc
            if old is not None:
                old.close()
            self.json_reply({"sdp": ans, "diagnostics": rtc.diag_events})
        elif method == "GET" and route == "webrtc-diagnostics":
            with self.server.web_lock:
                rtc = self.server.rtc_peers.get(peer)
            self.json_reply({"diagnostics": list(rtc.diag_events) if rtc else []})
        elif method == "POST" and route == "webrtc-ice":
            data = self.payload()
            cand = str(data.get("candidate", ""))
            with self.server.web_lock:
                rtc = self.server.rtc_peers.get(peer)
            if rtc and cand:
                rtc.add_candidate(cand)
            self.json_reply({"ok": True, "diagnostics": list(rtc.diag_events) if rtc else []})
        else:
            action, sep, item = route.partition("/")
            if not sep:
                self.send_error(404)
                return
            job = book.get(peer, item)
            if method == "GET" and action == "icon":
                icon = item_icon(str(job.path or ""), job.name, job.folder)
                self.respond(200, icon, "image/png")
            elif method == "GET" and action == "preview":
                if job.folder or not job.path:
                    self.send_error(404)
                    return
                if not ((job.outgoing and job.state in (WAIT, READY, BUSY, DONE)) or (not job.outgoing and job.state == DONE)):
                    raise PermissionError("该项目尚未就绪")
                p = Path(job.path)
                if not p.is_file():
                    self.send_error(404)
                    return
                if job.outgoing and job.state in (WAIT, READY) and (job.clip_kind in ("text", "image") or job.is_image()):
                    with book.lock:
                        if job.state in (WAIT, READY):
                            job.start_meter()
                            job.done = job.total
                            job.advance(job.total)
                            job.state = DONE
                with p.open("rb") as src:
                    sz = os.fstat(src.fileno()).st_size
                    self.send_response(200)
                    self.send_header("Content-Length", str(sz))
                    self.send_header("Content-Type", self.clip_mime(job) if (job.clip_kind in ("text", "image") or job.is_image()) else "application/octet-stream")
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    copy_stream(src, self.wfile)
            elif method == "POST" and action == "ack-inline" and job.outgoing:
                self.drain_body()
                if job.state in (WAIT, READY) and job.is_auto_accept():
                    with book.lock:
                        if job.state in (WAIT, READY):
                            job.start_meter()
                            job.done = job.total
                            job.advance(job.total)
                            job.state = DONE
                self.json_reply(job.view())
            elif method == "POST" and action in ("accept", "reject") and job.outgoing:
                self.drain_body()
                book.transition(job, [WAIT], READY if action == "accept" else NO)
                self.json_reply(job.view())
            elif method == "POST" and action == "cancel":
                self.drain_body()
                book.cancel(job)
                self.json_reply(job.view())
            elif method == "POST" and action == "abandon" and not job.outgoing:
                self.drain_body()
                with book.lock:
                    if job.state in (WAIT, READY) or (job.state == BUSY and job.web_chunk_size):
                        book.fail(job, "发送页面已刷新，请重新选择文件")
                self.json_reply(job.view())
            elif method == "POST" and action == "upload-reset" and not job.outgoing:
                self.drain_body()
                book.reset_web_upload(job)
                self.json_reply(job.view())
            elif method == "POST" and action == "upload" and not job.outgoing:
                if int(self.headers.get("Content-Length", "-1")) != job.total:
                    raise ValueError("上传大小和清单不一致")
                if job.state == BUSY and job.web_writer is not None and not job.web_chunk_size:
                    book.reset_web_upload(job)
                book.transition(job, [READY], BUSY)
                job.route_note = "公网 HTTPS 直传" if remote_ip else "局域网高速上传"
                t0 = time.monotonic()
                dlog("HTTP-UP", f"start single upload name={job.name!r} total={job.total} client={client_ip}")
                try:
                    with book.stream(job, self.connection):
                        book.save(job, job.rows, lambda size: self.rfile.read(min(size, WEB_IO_BLOCK)))
                except Exception as exc:
                    dlog("HTTP-UP", f"fail single upload name={job.name!r}: {exc}")
                    book.fail(job, exc)
                    raise
                dt = max(0.001, time.monotonic() - t0)
                dlog("HTTP-UP", f"done single upload name={job.name!r} {job.total/1e6:.2f}MB in {dt:.2f}s ({job.total/dt/1e6:.2f} MB/s)")
                self.json_reply(job.view())
            elif method == "POST" and action == "upload-start" and not job.outgoing:
                book.open_chunks(job, int(self.payload()["chunk"]), bool(remote_ip))
                self.json_reply({"ok": True})
            elif method == "POST" and action == "upload-chunk" and not job.outgoing:
                params = parse_qs(urlsplit(self.path).query)
                seq = int(params.get("seq", ["-1"])[0])
                count = int(params.get("total", ["0"])[0])
                offset = int(params.get("offset", ["-1"])[0])
                length = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= seq < count or not 0 < length <= DATA_BLOCK * 2:
                    raise ValueError("分片参数无效")
                width = offset // seq if seq else length
                if width <= 0 or count != (job.total + width - 1) // width or offset != seq * width or length != min(width, job.total - offset):
                    raise ValueError("分片范围与清单不一致")
                book.open_chunks(job, width, bool(remote_ip))
                buf = bytearray()
                rem = length
                received = 0
                while rem > 0:
                    job.check()
                    part = self.rfile.read(min(WEB_IO_BLOCK, rem))
                    if not part:
                        raise ConnectionError("分片上传中断")
                    buf.extend(part)
                    rem -= len(part)
                    with book.lock:
                        if seq not in job.web_chunks:
                            received += len(part)
                            previous = job.web_partial.get(seq, 0)
                            if received > previous:
                                job.done += received - previous
                                job.web_partial[seq] = received
                            job.advance(len(part))
                book.commit_chunk(job, seq, bytes(buf), streamed=True)
                self.json_reply({"ok": True})
            elif method == "POST" and action == "upload-finish" and not job.outgoing:
                self.drain_body()
                book.finish_chunks(job)
                dlog("HTTP-UP", f"done chunked upload name={job.name!r} total={job.total} speed={job.speed()/1e6:.2f} MB/s client={client_ip}")
                self.json_reply(job.view())
            elif method == "POST" and action == "copy" and job.outgoing and (job.clip_kind in ("text", "image") or job.is_image()):
                self.drain_body()
                if job.state == DONE:
                    with job.path.open("rb") as src:
                        if os.fstat(src.fileno()).st_size != job.total:
                            raise ValueError("剪贴板快照已失效")
                        self.send_response(200)
                        self.send_header("Content-Length", str(job.total))
                        self.send_header("Content-Type", self.clip_mime(job))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        copy_stream(src, self.wfile)
                else:
                    book.transition(job, [WAIT, READY], BUSY)
                    with book.stream(job, self.connection):
                        self.download(job, copy=True)
            elif method == "GET" and action == "save" and job.outgoing and not job.folder:
                self.download_file(job)
            elif method == "POST" and action == "save" and job.outgoing:
                self.drain_body()
                if job.state == BUSY and job.route_note == "网页 WebRTC P2P 直连":
                    with self.server.web_lock:
                        rtc = self.server.rtc_peers.get(peer)
                    if rtc:
                        rtc.cancel_download(job.id)
                    for _ in range(20):
                        if job.state != BUSY:
                            break
                        time.sleep(0.05)
                if job.state == DONE:
                    if job.folder:
                        if job.total <= AUTO_ACCEPT_MAX:
                            zdata = self._build_small_zip(job)
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(zdata)))
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(job.name + '.zip', safe='')}")
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                            self.wfile.write(zdata)
                            self.wfile.flush()
                        else:
                            book.transition(job, [DONE], BUSY)
                            with book.stream(job, self.connection):
                                self.download(job)
                    elif job.path:
                        with job.path.open("rb") as src:
                            sz = os.fstat(src.fileno()).st_size
                            self.send_response(200)
                            self.send_header("Content-Length", str(sz))
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(job.name, safe='')}")
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                            copy_stream(src, self.wfile)
                            self.wfile.flush()
                            dlog("HTTP-DN", f"re-save name={job.name!r} total={sz} client={client_ip}")
                else:
                    book.transition(job, [READY], BUSY)
                    with book.stream(job, self.connection):
                        self.download(job)
                        dlog("HTTP-DN", f"done save name={job.name!r} total={job.total} speed={job.speed()/1e6:.2f} MB/s client={client_ip}")
            else:
                raise PermissionError("请先确认此传输")

    def serve_desktop_image(self, job):
        path = Path(job.path)
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Type", self.clip_mime(job))
            self.send_header("Cache-Control", "private, max-age=300")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            copy_stream(source, self.wfile)

    @staticmethod
    def clip_mime(job):
        if job.clip_kind == "text":
            return "text/plain; charset=utf-8"
        return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".bmp": "image/bmp", ".gif": "image/gif", ".webp": "image/webp"}.get(
            job.path.suffix.lower(), "image/png"
        )

    def download_file(self, job):
        book = self.server.book
        with job.path.open("rb") as src:
            st = os.fstat(src.fileno())
            stamp = (st.st_size, st.st_mtime_ns)
            tag = f'"{job.id}-{st.st_size:x}-{st.st_mtime_ns:x}"'
            with book.lock:
                if job.state not in (READY, DONE):
                    raise ValueError("请先确认接收文件")
                if job.total != st.st_size or (job.download_stamp and job.download_stamp != stamp):
                    raise ValueError("源文件已改变，请重新发送")
                start, end, partial = 0, job.total - 1, False
                requested = self.headers.get("Range")
                if requested and self.headers.get("If-Range", tag) == tag:
                    m = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
                    if m and any(m.groups()):
                        lo, hi = m.groups()
                        start = int(lo) if lo else max(0, job.total - int(hi))
                        end = min(end, int(hi)) if lo and hi else end
                        partial = True
                    if not partial or start > end or start >= job.total:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{job.total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                previous = job.state
                job.download_stamp = stamp
                job.state = BUSY
                if not partial or not job.started:
                    job.done = job.transferred = 0
                    job.start_meter()
            try:
                with book.stream(job, self.connection):
                    self.send_response(206 if partial else 200)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("ETag", tag)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(job.name, safe=""))
                    self.send_header("Content-Length", str(end - start + 1))
                    if partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{job.total}")
                    self.end_headers()
                    src.seek(start)
                    pos = start
                    while pos <= end:
                        job.check()
                        data = src.read(min(WEB_IO_BLOCK, end - pos + 1))
                        if not data:
                            raise ValueError("源文件读取中断")
                        self.wfile.write(data)
                        pos += len(data)
                        if start <= job.done:
                            job.done = max(job.done, pos)
                        job.advance(len(data))
                    self.wfile.flush()
                book.transition(job, [BUSY], DONE if job.done == job.total else previous)
            except (ConnectionError, TimeoutError, InterruptedError):
                with book.lock:
                    if job.state == BUSY:
                        job.state = previous
            except Exception as exc:
                book.fail(job, exc)

    @staticmethod
    def _build_small_zip(job):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
            for (relative, size), path in zip(job.rows, job.sources):
                job.check()
                if size is None:
                    archive.writestr(relative + "/", b"")
                    continue
                info = zipfile.ZipInfo.from_file(path, relative, strict_timestamps=False)
                if info.file_size != size:
                    raise ValueError("文件大小已改变：" + relative)
                with path.open("rb") as src, archive.open(info, "w") as dst:
                    copy_stream(src, dst)
        return buf.getvalue()

    def download(self, job, copy=False):
        sent_headers = False
        try:
            with ExitStack() as stack:
                name = job.name
                small_zip = None
                if job.folder and job.total <= AUTO_ACCEPT_MAX:
                    name += ".zip"
                    small_zip = self._build_small_zip(job)
                    length = len(small_zip)
                    chunked = False
                elif job.folder:
                    name += ".zip"
                    length = None
                    chunked = self.request_version == "HTTP/1.1"
                else:
                    stream = stack.enter_context(job.path.open("rb"))
                    length = os.fstat(stream.fileno()).st_size
                    if length != job.total:
                        raise ValueError("文件大小已改变，请重新发送")
                    chunked = False
                if chunked:
                    self.protocol_version = "HTTP/1.1"
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", self.clip_mime(job) if copy else "application/octet-stream")
                if not copy:
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
                if length is not None:
                    self.send_header("Content-Length", str(length))
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                sent_headers = True
                sent = 0
                job.start_meter()
                if small_zip is not None:
                    view = memoryview(small_zip)
                    while sent < length:
                        job.check()
                        block = view[sent : sent + WEB_IO_BLOCK]
                        self.wfile.write(block)
                        sent += len(block)
                        job.advance(len(block))
                        job.done = int(job.total * sent / max(length, 1))
                elif job.folder:
                    self.stream_archive(job, chunked)
                else:
                    while sent < length:
                        job.check()
                        block = stream.read(min(WEB_IO_BLOCK, length - sent))
                        if not block:
                            raise ConnectionError("文件读取中断")
                        self.wfile.write(block)
                        sent += len(block)
                        job.advance(len(block))
                        job.done = int(job.total * sent / max(length, 1))
                self.wfile.flush()
                self.server.book.transition(job, [BUSY], DONE)
        except Exception as exc:
            self.server.book.fail(job, exc)
            if not sent_headers:
                raise

    def stream_archive(self, job, chunked):
        handler = self

        class ZipOutput(io.RawIOBase):
            # noinspection PyMethodMayBeStatic
            def writable(self):
                return True

            # noinspection PyMethodMayBeStatic
            def write(self, block):
                job.check()
                if not block:
                    return 0
                if chunked:
                    handler.wfile.write(f"{len(block):x}\r\n".encode())
                handler.wfile.write(block)
                if chunked:
                    handler.wfile.write(b"\r\n")
                job.advance(len(block))
                return len(block)

        with io.BufferedWriter(ZipOutput(), buffer_size=WEB_IO_BLOCK) as output:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
                for (relative, size), path in zip(job.rows, job.sources):
                    job.check()
                    if self.server.stopping.is_set():
                        raise ConnectionError("主机已关闭")
                    if size is None:
                        archive.writestr(relative + "/", b"")
                        continue
                    info = zipfile.ZipInfo.from_file(path, relative, strict_timestamps=False)
                    if info.file_size != size:
                        raise ValueError("文件大小已改变：" + relative)
                    with path.open("rb") as source, archive.open(info, "w") as target:
                        left = size
                        while left:
                            job.check()
                            data = source.read(min(WEB_IO_BLOCK, left))
                            if not data:
                                raise ConnectionError("文件读取中断")
                            target.write(data)
                            left -= len(data)
                            job.done += len(data)
        if chunked:
            job.check()
            self.wfile.write(b"0\r\n\r\n")
