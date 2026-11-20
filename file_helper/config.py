"""全局常量、网络缓冲调优与基础二进制协议工具。"""

import ctypes
import datetime
import ipaddress
import json
import os
import socket
import struct
import sys
import threading
import zlib
from pathlib import Path

try:
    import tkwebui
    from tkinterdnd2 import DND_FILES, TkinterDnD
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.x509.oid import NameOID
except ImportError as import_error:
    MISSING = str(import_error)
else:
    MISSING = ""


APP_NAME = "文件传输助手"
APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)
RECEIVED = APP_DIR / "收到的文件"
DEBUG_LOG_FILE = APP_DIR / "调试日志.log"
DEBUG_LOG = bool(os.environ.get("FILE_HELPER_DEBUG")) or ("--debug" in sys.argv)
_LOG_LOCK = threading.Lock()


def set_debug(enabled: bool):
    global DEBUG_LOG
    DEBUG_LOG = bool(enabled)
    if DEBUG_LOG:
        dlog("SYS", f"调试日志已开启 -> {DEBUG_LOG_FILE}")


def dlog(tag, msg):
    if not DEBUG_LOG:
        return
    ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"[{ts}] [{tag}] {msg}"
    with _LOG_LOCK:
        try:
            with DEBUG_LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        try:
            print(line, flush=True)
        except Exception:
            pass

# Unified Mint-Teal Color Palette
TEAL = "#12675c"
TEAL_HOVER = "#0c5148"
INK = "#152f30"
MUTED = "#4a6261"
PAPER = "#f1f5f3"
SIDEBAR_BG = "#edf4f1"
CHAT_BG = "#f6faf8"

DISCOVERY_PORT = 43829
DISCOVERY_GROUP = "239.255.43.29"
PROTOCOL = "lan-drop/2"
MAX_METADATA = 16 * 1024 * 1024
MAX_ENTRIES = 60000
BLOCK = 256 * 1024
DATA_BLOCK = 1024 * 1024
CHUNK_SIZE = 256 * 1024
PACKED = "deflate-blocks-1"
PARALLEL_CODEC = "parallel-blocks-1"
UDP_CODEC = "udp-turbo-1"
PARALLEL_MIN = 1024 * 1024
PARALLEL_LANES = 3
UDP_PAYLOAD = 1360
UDP_WIN = 1024
SOCK_BUF = 2 * 1024 * 1024
LAN_SNDBUF = 96 * 1024
AUTO_ACCEPT_MAX = 10 * 1024 * 1024

WAIT = "等待接收"
READY = "已同意"
BUSY = "传输中"
DONE = "已完成"
NO = "已拒绝"
FAIL = "失败"
CANCEL = "已取消"
DRAFT = "待发送"

INCOMPRESSIBLE_EXTS = frozenset({
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst", ".lz4", ".cab", ".jar", ".apk", ".ipa",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts",
    ".mp3", ".aac", ".flac", ".ogg", ".opus", ".m4a", ".wma",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".pdf",
    ".iso", ".dmg", ".woff", ".woff2", ".br", ".whl",
})

IMAGE_EXTS = (".png", ".bmp", ".jpg", ".jpeg", ".gif", ".webp")

TRANSPORT_MODES = (
    ("auto", "自动加速（并发 TCP / UDP）"),
    ("parallel", "多路并发 TCP"),
    ("udp", "UDP 加密高速"),
    ("direct", "优先 Wi-Fi 直连"),
    ("single", "单路兼容"),
)


def is_image_name(name):
    return Path(str(name or "")).suffix.lower() in IMAGE_EXTS


def size_text(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def rate_text(bps):
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1000 or unit == "GB/s":
            return f"{bps:.0f} {unit}" if unit == "B/s" else f"{bps:.1f} {unit}"
        bps /= 1000


def local_addresses(broadcasts=False):
    candidates = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            candidates.append(probe.getsockname()[0])
        except OSError:
            pass
    try:
        candidates.extend(row[4][0] for row in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    targets = ["255.255.255.255"]
    if sys.platform == "win32":
        class IpRow(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint32) for n in ("address", "index", "mask", "broadcast", "reasm")] + [
                ("unused", ctypes.c_ushort), ("kind", ctypes.c_ushort)]

        length = ctypes.c_ulong()
        get_table = ctypes.windll.iphlpapi.GetIpAddrTable
        if get_table(None, ctypes.byref(length), False) == 122:
            buf = ctypes.create_string_buffer(length.value)
            if get_table(buf, ctypes.byref(length), False) == 0:
                count = ctypes.c_uint32.from_buffer(buf).value
                for row in (IpRow * count).from_buffer(buf, 4):
                    ip = socket.inet_ntoa(bytes(row)[:4])
                    candidates.append(ip)
                    mask = int.from_bytes(bytes(row)[8:12], "big")
                    if mask and mask < 0xfffffffe and not ip.startswith("127."):
                        targets.append(str(ipaddress.IPv4Address(int(ipaddress.IPv4Address(ip)) | (0xffffffff ^ mask))))
    if broadcasts:
        return list(dict.fromkeys(targets))
    return list(dict.fromkeys(ip for ip in candidates if ip != "0.0.0.0" and not ipaddress.ip_address(ip).is_loopback)) or ["127.0.0.1"]


def tune_socket(sock, buf_size=SOCK_BUF):
    opts = [
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    ]
    if buf_size:
        opts.append((socket.SOL_SOCKET, socket.SO_SNDBUF, buf_size))
    for level, opt, val in opts:
        try:
            sock.setsockopt(level, opt, val)
        except OSError:
            pass


def tune_peer_socket(sock):
    """Use Wi-Fi BDP-matched SO_SNDBUF (96 KB) on LAN to prevent AP bufferbloat while preserving Windows RCVBUF auto-tuning."""
    try:
        private = ipaddress.ip_address(sock.getpeername()[0]).is_private
    except OSError:
        return
    if not private:
        tune_socket(sock)
        return
    tune_socket(sock, buf_size=LAN_SNDBUF)


def should_try_compress(name, size):
    if size < 4096:
        return False
    return Path(name).suffix.lower() not in INCOMPRESSIBLE_EXTS


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read_exact(conn, size):
    data = bytearray()
    while len(data) < size:
        part = conn.recv(min(BLOCK, size - len(data)))
        if not part:
            raise ConnectionError("对方已断开连接")
        data.extend(part)
    return bytes(data)


def write_packet(conn, value):
    data = encode_json(value)
    if len(data) > MAX_METADATA:
        raise ValueError("清单过大，请分批发送")
    conn.sendall(struct.pack("!I", len(data)) + data)


def read_packet(conn, limit=8192):
    return read_message(lambda n: read_exact(conn, n), limit)


def read_message(read, limit=8192):
    header = read(4)
    if len(header) != 4:
        raise ConnectionError("对方已断开连接")
    length, = struct.unpack("!I", header)
    if not 0 < length <= limit:
        raise ValueError("消息格式无效")
    body = read(length)
    if len(body) != length:
        raise ConnectionError("消息传输中断")
    value = json.loads(body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("消息格式无效")
    return value


def compress_chunk(block, allow_compress=True):
    if not allow_compress or len(block) < 4096:
        return block
    sample = memoryview(block)[:32768]
    if len(zlib.compress(sample, 1)) < len(sample) * 0.85:
        packed = zlib.compress(block, 1)
        if len(packed) < len(block) * 0.90:
            return packed
    return block


def decompress_chunk(payload, logical):
    if len(payload) == logical:
        return payload
    decoder = zlib.decompressobj()
    try:
        out = decoder.decompress(payload, logical + 1)
    except zlib.error as exc:
        raise ValueError("压缩数据无效") from exc
    if len(out) != logical or not decoder.eof or decoder.unused_data:
        raise ValueError("数据块校验失败")
    return out
