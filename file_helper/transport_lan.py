"""局域网电脑间传输引擎：UDP 广播发现、TLS 身份校验、多路并发 TCP、UDP 加密高速通道与 Wi-Fi Direct。"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hmac
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

from .config import (
    AESGCM,
    BUSY,
    CANCEL,
    CHUNK_SIZE,
    DATA_BLOCK,
    DISCOVERY_GROUP,
    DISCOVERY_PORT,
    DONE,
    FAIL,
    InvalidSignature,
    MAX_METADATA,
    NO,
    PACKED,
    PARALLEL_CODEC,
    PARALLEL_LANES,
    PARALLEL_MIN,
    PROTOCOL,
    READY,
    UDP_CODEC,
    UDP_PAYLOAD,
    UDP_WIN,
    WAIT,
    compress_chunk,
    decompress_chunk,
    dlog,
    ec,
    encode_json,
    hashes,
    local_addresses,
    read_exact,
    read_message,
    read_packet,
    serialization,
    should_try_compress,
    tune_peer_socket,
    tune_socket,
    write_packet,
    x509,
)
from .storage import BlockReader, BlockWriter, Identity, Item, device_id, public_bytes
from .win_utils import close_radio, open_radio, radio_endpoints, wifi_macs

NEARBY_MIN = 32 * 1024 * 1024
PROBE_BYTES = 512 * 1024

STUN_SERVERS = (
    ("stun.hitv.com", 3478),
    ("stun.miwifi.com", 3478),
    ("stun.chat.bilibili.com", 3478),
    ("stun.l.google.com", 19302),
)


def stun_discover(sock, timeout=0.80):
    """Query public STUN servers on `sock` to discover NAT mapped (ip, port)."""
    txid = secrets.token_bytes(12)
    req = struct.pack("!HHI12s", 0x0001, 0, 0x2112A442, txid)
    targets = []
    for host, port in STUN_SERVERS:
        try:
            for row in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM):
                targets.append(row[4])
                break
        except OSError:
            continue
    if not targets:
        return None
    for t in targets:
        try:
            sock.sendto(req, t)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    old_to = sock.gettimeout()
    sock.settimeout(0.12)
    try:
        while time.monotonic() < deadline:
            try:
                pkt, _ = sock.recvfrom(2048)
            except OSError:
                continue
            if len(pkt) < 20:
                continue
            mtype, _, cookie = struct.unpack_from("!HHI", pkt, 0)
            if mtype != 0x0101 or cookie != 0x2112A442 or pkt[8:20] != txid:
                continue
            pos = 20
            while pos + 4 <= len(pkt):
                atype, alen = struct.unpack_from("!HH", pkt, pos)
                aval = pkt[pos + 4 : pos + 4 + alen]
                pos += 4 + ((alen + 3) & ~3)
                if atype == 0x0020 and len(aval) >= 8 and aval[1] == 1:
                    xport, xip = struct.unpack_from("!HI", aval, 2)
                    return socket.inet_ntoa(struct.pack("!I", xip ^ 0x2112A442)), xport ^ 0x2112
                if atype == 0x0001 and len(aval) >= 8 and aval[1] == 1:
                    port, ip_int = struct.unpack_from("!HI", aval, 2)
                    return socket.inet_ntoa(struct.pack("!I", ip_int)), port
    finally:
        try:
            sock.settimeout(old_to)
        except OSError:
            pass
    return None


class NearbyLane:
    """Optional Wi-Fi Direct data path; the original TLS stream always owns block order and commit."""
    def __init__(self, peers, job, ticket, caller, port, remote_macs):
        self.peers, self.job = peers, job
        self.ticket, self.caller, self.port = ticket, caller, port
        self.remote_macs = remote_macs
        self.stop = threading.Event()
        self.address_known = threading.Event()
        self.local = self.remote = None
        self.conn = None
        self.ready = False
        self.blocks = queue.Queue(maxsize=12)
        self.sequence = 0
        self.baseline = 0
        self.slow = 0
        self.lock = threading.Lock()

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop_io(self):
        self.stop.set()
        self.ready = False
        with self.lock:
            if self.conn:
                try:
                    self.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def bind_socket(self, conn):
        with self.lock:
            if self.stop.is_set() or self.conn is not None:
                return False
            tune_socket(conn)
            self.conn = conn
            return True

    def run(self):
        helper = None
        try:
            if self.stop.wait(0.8) or self.job.state != BUSY:
                return
            helper = open_radio("connect" if self.caller else "listen", self.ticket, self.remote_macs)
            self.local, self.remote = radio_endpoints(helper, self.stop)
            self.address_known.set()
            if self.caller:
                self.connect_direct()
            else:
                deadline = time.monotonic() + 9
                while not self.stop.wait(0.2):
                    if self.conn is None and time.monotonic() > deadline:
                        raise TimeoutError("直连对端未连接")
                    if helper.poll() is not None:
                        raise ConnectionError("无线会话已结束")
        except (OSError, ValueError, EOFError, KeyError, subprocess.SubprocessError) as exc:
            if not self.stop.is_set():
                msg = str(exc)[:90]
                if "seen=0" in msg:
                    msg = "未发现直连设备（Win11 请开启位置权限或使用热点直连）"
                self.job.route_note = "局域网 · 直连未就绪（" + msg + "）"
                with self.peers.lock:
                    self.peers.radio_retry[self.job.peer] = time.monotonic() + 90
        finally:
            self.stop_io()
            self.address_known.set()
            try:
                close_radio(helper)
            finally:
                self.peers.radio_slot.release()

    def connect_direct(self):
        deadline = time.monotonic() + 6
        with ExitStack() as sessions:
            while True:
                try:
                    conn, _, _, auth = sessions.enter_context(
                        self.peers.connect(self.remote, self.port, self.job.peer, source=(self.local, 0), timeout=2)
                    )
                    break
                except OSError:
                    if time.monotonic() >= deadline or self.stop.wait(0.25):
                        raise
            if not self.bind_socket(conn):
                return
            write_packet(conn, dict(auth, action="nearby-data", id=self.job.id, ticket=self.ticket, port=self.peers.port))
            if not read_packet(conn).get("probe"):
                raise ValueError("直连验证失败")
            test = os.urandom(PROBE_BYTES)
            speeds = []
            for size in (32768, PROBE_BYTES, PROBE_BYTES):
                t = time.monotonic()
                conn.sendall(memoryview(test)[:size])
                if read_exact(conn, 1) != b"P":
                    raise ValueError("直连测速确认无效")
                if size == PROBE_BYTES:
                    speeds.append(size / max(0.000001, time.monotonic() - t))
            job = self.job
            self.baseline = job.wire_bytes / max(0.001, time.monotonic() - job.started) if job.started else 0
            if not self.baseline or min(speeds) < self.baseline * 1.20:
                job.route_note = "局域网 · 直连测速无明显优势"
                return
            conn.settimeout(2.5)
            self.ready = True
            self.stop.wait()

    def serve(self, conn, ticket):
        if (
            self.caller
            or not isinstance(ticket, str)
            or not hmac.compare_digest(self.ticket, ticket)
            or not self.address_known.wait(2)
            or self.stop.is_set()
            or conn.getsockname()[0] != self.local
            or conn.getpeername()[0] != self.remote
            or not self.bind_socket(conn)
        ):
            raise ValueError("直连会话不匹配")
        try:
            conn.settimeout(4)
            write_packet(conn, {"probe": True})
            for size in (32768, PROBE_BYTES, PROBE_BYTES):
                read_exact(conn, size)
                conn.sendall(b"P")
            conn.settimeout(45)
            seq = 0
            while not self.stop.is_set():
                hdr = read_exact(conn, 8)
                number, length = struct.unpack("!II", hdr)
                if number != seq or not 0 < length <= DATA_BLOCK:
                    raise ValueError("直连块序号或大小无效")
                data = read_exact(conn, length)
                self.blocks.put((number, data), timeout=2)
                conn.sendall(struct.pack("!I", number))
                seq += 1
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            self.stop_io()

    def try_block(self, payload):
        if not self.ready or self.stop.is_set():
            return None
        seq = self.sequence
        t = time.monotonic()
        try:
            self.conn.sendall(struct.pack("!II", seq, len(payload)) + payload)
            if read_exact(self.conn, 4) != struct.pack("!I", seq):
                raise ValueError("直连块未确认")
        except (OSError, ValueError):
            self.stop_io()
            self.job.route_note = "局域网 · 直连中断，已续传"
            return None
        self.sequence += 1
        self.job.direct_bytes += len(payload)
        if seq == 0:
            self.peers.events.put(("status", self.job.name + " · 已切换到 Wi-Fi Direct"))
        self.job.route_note = "Wi-Fi Direct"
        rate = len(payload) / max(0.000001, time.monotonic() - t)
        if len(payload) >= 65536:
            self.slow = self.slow + 1 if rate < self.baseline * 0.85 else 0
        if self.slow >= 3:
            self.stop_io()
            self.job.route_note = "局域网 · 直连降速，已切回"
        return seq

    def take(self, seq, size):
        try:
            number, payload = self.blocks.get_nowait()
        except queue.Empty as exc:
            raise ValueError("缺少已确认的直连数据块") from exc
        if seq != number or len(payload) != size:
            raise ValueError("直连数据块不匹配")
        self.job.direct_bytes += size
        if seq == 0:
            self.peers.events.put(("status", self.job.name + " · 正在通过 Wi-Fi Direct 接收"))
        self.job.route_note = "Wi-Fi Direct"
        return payload


class ParallelSendSession:
    """Streams linear chunks from disk across N parallel TLS connections."""
    def __init__(self, job, ticket, lanes, chunk_size=CHUNK_SIZE, *, receipts=False):
        self.job = job
        self.ticket = ticket
        self.lanes = max(1, min(8, lanes))
        self.chunk_size = chunk_size
        self.total_chunks = (job.total + chunk_size - 1) // chunk_size if job.total else 0
        self.work = queue.Queue(maxsize=self.lanes * 4)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.lanes_cond = threading.Condition(self.lock)
        self.conns = set()
        self.error = None
        self.active_lanes = 0
        self.allow_compress = should_try_compress(job.name, job.total) or job.folder
        self.producer_done = threading.Event()
        self.retry_blocks = []
        self.receipts = receipts
        self.peak_lanes = 0
        self.producer = None

    def finish_helpers(self, conn):
        with self.lanes_cond:
            while self.active_lanes > 1 and not self.stop.is_set():
                self.job.check()
                self.lanes_cond.wait(0.2)
            if self.error is not None:
                raise self.error
            blocks = self.retry_blocks
            self.retry_blocks = []
        for block in blocks:
            self.job.check()
            self.send_block(conn, *block)
            self.confirm(conn, block)

    @staticmethod
    def send_block(conn, seq, logical, payload):
        hdr = struct.pack("!III", seq, logical, len(payload))
        view = memoryview(payload)
        first = min(len(view), 65536 - 12)
        conn.sendall(hdr + bytes(view[:first]))
        for pos in range(first, len(view), 65536):
            conn.sendall(view[pos : pos + 65536])

    def confirm(self, conn, block):
        seq, logical, payload = block
        if self.receipts and read_exact(conn, 4) != struct.pack("!I", seq):
            raise ConnectionError("并发通道的接收确认无效")
        with self.lock:
            self.job.done += logical
            self.job.wire_bytes += 12 + len(payload)
            self.job.advance(logical)

    def start_producer(self):
        self.job.start_meter()
        self.producer = threading.Thread(target=self._produce, daemon=True)
        self.producer.start()

    def _produce(self):
        try:
            seq = 0
            pending = bytearray()
            for (name, size), path in zip(self.job.rows, self.job.sources):
                if self.stop.is_set():
                    return
                self.job.check()
                if size is None or size == 0:
                    continue
                with path.open("rb") as stream:
                    if os.fstat(stream.fileno()).st_size != size:
                        raise ValueError("文件大小已改变：" + name)
                    remaining = size
                    while remaining:
                        if self.stop.is_set():
                            return
                        self.job.check()
                        need = min(remaining, self.chunk_size - len(pending))
                        part = stream.read(need)
                        if not part:
                            raise ConnectionError("文件读取中断：" + name)
                        remaining -= len(part)
                        if not pending and len(part) == self.chunk_size:
                            self._enqueue((seq, part))
                            seq += 1
                        else:
                            pending.extend(part)
                            if len(pending) == self.chunk_size:
                                self._enqueue((seq, bytes(pending)))
                                pending.clear()
                                seq += 1
            if pending and not self.stop.is_set():
                self._enqueue((seq, bytes(pending)))
                pending.clear()
        except Exception as exc:
            self.fail(exc)
        finally:
            self.producer_done.set()

    def _enqueue(self, item):
        while not self.stop.is_set():
            try:
                self.work.put(item, timeout=0.2)
                return
            except queue.Full:
                self.job.check()

    def fail(self, exc):
        with self.lock:
            if self.error is None:
                self.error = exc
        self.abort()

    def abort(self):
        self.stop.set()
        with self.lock:
            conns = list(self.conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve_conn(self, conn, primary=False):
        with self.lock:
            if self.stop.is_set():
                return
            self.conns.add(conn)
            self.active_lanes += 1
            self.peak_lanes = max(self.peak_lanes, self.active_lanes)
            self.job.route_note = f"{self.peak_lanes}路并发 TCP" if self.peak_lanes > 1 else "局域网 TCP"
        tune_peer_socket(conn)
        if not primary:
            try:
                conn.settimeout(18)
            except OSError:
                pass
        pending = deque()
        skip_compress = 0 if self.allow_compress else 10**9
        win = 2
        last_stat = time.monotonic()
        try:
            while not self.stop.is_set():
                self.job.check()
                try:
                    item = self.work.get_nowait() if self.producer_done.is_set() else self.work.get(timeout=0.05)
                except queue.Empty:
                    if self.producer_done.is_set() and self.work.empty():
                        break
                    continue
                seq, block = item
                if skip_compress:
                    skip_compress -= 1
                    payload = block
                else:
                    payload = compress_chunk(block, True)
                    if payload is block and len(block) >= 4096:
                        skip_compress = 7
                item = (seq, len(block), payload)
                t_blk = time.monotonic()
                pending.append(item)
                self.send_block(conn, *item)
                if not self.receipts or len(pending) >= win:
                    self.confirm(conn, pending[0])
                    pending.popleft()
                dt_blk = time.monotonic() - t_blk
                if self.receipts:
                    if dt_blk > 1.0:
                        win = 1
                    elif dt_blk < 0.35:
                        win = 2
                if not primary and dt_blk > 10.0 and self.active_lanes > 1:
                    dlog("LAN-TX", f"eject slow helper lane ({dt_blk:.1f}s/chunk) name={self.job.name!r}")
                    raise TimeoutError("辅助通道拥塞降级")
                if primary and time.monotonic() - last_stat >= 2.0:
                    last_stat = time.monotonic()
                    dlog(
                        "LAN-STAT",
                        f"TX name={self.job.name!r} lanes={self.active_lanes} win={win} "
                        f"done={self.job.done/1e6:.1f}/{self.job.total/1e6:.1f}MB "
                        f"rate={self.job.speed()/1e6:.2f}MB/s chunk_ms={dt_blk*1000:.0f}",
                    )
            while pending and not self.stop.is_set():
                self.confirm(conn, pending[0])
                pending.popleft()
            if primary:
                self.finish_helpers(conn)
            if not self.stop.is_set():
                conn.sendall(struct.pack("!III", 0xFFFFFFFF, 0, 0))
        except Exception as exc:
            if primary or not isinstance(exc, OSError):
                self.fail(exc)
            elif not self.stop.is_set():
                with self.lock:
                    self.retry_blocks.extend(pending)
        finally:
            with self.lanes_cond:
                self.conns.discard(conn)
                self.active_lanes = max(0, self.active_lanes - 1)
                self.lanes_cond.notify_all()


class ParallelRecvSession:
    """Receives striped chunks over N parallel TLS connections into a ChunkFileWriter."""
    def __init__(self, job, writer, ticket, lanes, chunk_size=CHUNK_SIZE, *, receipts=False):
        self.receipts = receipts
        self.job = job
        self.writer = writer
        self.ticket = ticket
        self.lanes = max(1, min(8, lanes))
        self.chunk_size = chunk_size
        self.total_chunks = (job.total + chunk_size - 1) // chunk_size if job.total else 0
        self.seen = set()
        self.completed = 0
        self.lock = threading.Lock()
        self.done_event = threading.Event()
        if self.total_chunks == 0:
            self.done_event.set()
        self.stop = threading.Event()
        self.conns = set()
        self.error = None
        self.active_lanes = 0
        self.job.start_meter()

    def fail(self, exc):
        with self.lock:
            if self.error is None:
                self.error = exc
        self.abort()

    def abort(self):
        self.stop.set()
        self.done_event.set()
        with self.lock:
            conns = list(self.conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve_conn(self, conn, primary=False, stream=None):
        with self.lock:
            if self.stop.is_set():
                return
            self.conns.add(conn)
            self.active_lanes += 1
            lanes_now = self.active_lanes
        self.job.route_note = f"{lanes_now}路并发 TCP" if lanes_now > 1 else "局域网 TCP"
        tune_peer_socket(conn)
        if not primary:
            try:
                conn.settimeout(25)
            except OSError:
                pass
        last_stat = time.monotonic()
        try:
            with ExitStack() as stack:
                reader = stream if stream is not None else stack.enter_context(conn.makefile("rb", buffering=131072))
                while not self.stop.is_set():
                    self.job.check()
                    hdr = reader.read(12)
                    if len(hdr) != 12:
                        if self.done_event.is_set():
                            return
                        raise ConnectionError("接收通道已断开")
                    seq, logical, length = struct.unpack("!III", hdr)
                    if seq == 0xFFFFFFFF and logical == 0 and length == 0:
                        return
                    if seq >= self.total_chunks or not 0 < length <= logical <= self.chunk_size:
                        raise ValueError("并行数据块大小或序号无效")
                    expected_len = min(self.chunk_size, self.job.total - seq * self.chunk_size)
                    if logical != expected_len:
                        raise ValueError("数据块长度与文件偏移不匹配")
                    payload = reader.read(length)
                    if len(payload) != length:
                        raise ConnectionError("并行数据块不完整")
                    raw = decompress_chunk(payload, logical)
                    with self.lock:
                        fresh = seq not in self.seen
                        if fresh:
                            self.seen.add(seq)
                    if fresh:
                        try:
                            self.writer.write_at(seq * self.chunk_size, raw)
                        except OSError as exc:
                            raise RuntimeError(f"写入接收文件失败：{exc}") from exc
                        with self.lock:
                            self.completed += 1
                            self.job.done += logical
                            self.job.wire_bytes += 12 + length
                            self.job.advance(logical)
                            if self.completed == self.total_chunks:
                                self.done_event.set()
                    if self.receipts:
                        try:
                            conn.sendall(struct.pack("!I", seq))
                        except OSError:
                            if primary:
                                raise
                            return
                    if primary and time.monotonic() - last_stat >= 2.0:
                        last_stat = time.monotonic()
                        dlog(
                            "LAN-STAT",
                            f"RX name={self.job.name!r} lanes={self.active_lanes} "
                            f"done={self.job.done/1e6:.1f}/{self.job.total/1e6:.1f}MB "
                            f"rate={self.job.speed()/1e6:.2f}MB/s",
                        )
        except Exception as exc:
            if primary or not isinstance(exc, OSError):
                self.fail(exc)
        finally:
            with self.lock:
                self.conns.discard(conn)
                self.active_lanes = max(0, self.active_lanes - 1)

    def wait_complete(self, idle_timeout=45):
        last_done = self.job.done
        last_progress = time.monotonic()
        while not self.done_event.wait(0.2):
            self.job.check()
            if self.error is not None:
                raise self.error
            if self.job.done != last_done:
                last_done = self.job.done
                last_progress = time.monotonic()
            elif time.monotonic() - last_progress > idle_timeout:
                raise TimeoutError("等待并行数据块超时")
        if self.error is not None:
            raise self.error
        if self.completed != self.total_chunks or self.writer.written_bytes != self.job.total:
            raise ConnectionError("并行接收不完整")


class UdpTurbo:
    """Reliable AES-128-GCM encrypted UDP transport with AIMD cwnd & SACK sliding window."""
    DATA, SACK, HELLO, HELLO_ACK, DONE_PKT, DONE_ACK = 1, 2, 3, 4, 5, 6

    @staticmethod
    def _socket():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, 8 * 1024 * 1024)
            except OSError:
                pass
        return s

    @classmethod
    def gather_candidates(cls, sock, include_stun=True):
        try:
            uport = sock.getsockname()[1]
        except OSError:
            uport = 0
        if not uport:
            sock.bind(("", 0))
            uport = sock.getsockname()[1]
        cands = []
        for ip in local_addresses():
            if ip and ip != "127.0.0.1":
                pair = [ip, uport]
                if pair not in cands:
                    cands.append(pair)
        if include_stun:
            srflx = stun_discover(sock)
            if srflx:
                pair = [srflx[0], int(srflx[1])]
                if pair not in cands:
                    cands.append(pair)
        return uport, cands

    @staticmethod
    def _norm_targets(target, extra_cands=None):
        out = []
        if isinstance(target, (list, tuple)) and len(target) == 2 and isinstance(target[0], str):
            out.append((target[0], int(target[1])))
        for row in (extra_cands or ()):
            if isinstance(row, (list, tuple)) and len(row) == 2:
                ip, pt = str(row[0]), int(row[1])
                if ip and 0 < pt < 65536 and (ip, pt) not in out:
                    out.append((ip, pt))
        return out

    @staticmethod
    def _seal(aead, ptype, sid, seq, payload):
        hdr = struct.pack("!BII", ptype, sid, seq)
        nonce = struct.pack("!III", sid, seq, ptype)
        return hdr + aead.encrypt(nonce, payload, hdr)

    @staticmethod
    def _open(aead, pkt, expected_sid):
        if len(pkt) < 9 + 16:
            return None
        ptype, sid, seq = struct.unpack_from("!BII", pkt, 0)
        if sid != expected_sid:
            return None
        hdr = pkt[:9]
        nonce = struct.pack("!III", sid, seq, ptype)
        try:
            plain = aead.decrypt(nonce, pkt[9:], hdr)
        except Exception:
            return None
        return ptype, seq, plain

    @classmethod
    def handshake_client(cls, sock, target, sid, key, timeout=0.9, peer_cands=None):
        targets = cls._norm_targets(target, peer_cands)
        if not targets:
            return None
        aead = AESGCM(key)
        hello = cls._seal(aead, cls.HELLO, sid, 0, b"HELLO")
        deadline = time.monotonic() + timeout
        sock.settimeout(0.06)
        while time.monotonic() < deadline:
            for t in targets:
                try:
                    sock.sendto(hello, t)
                except OSError:
                    pass
            try:
                pkt, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return None
            parsed = cls._open(aead, pkt, sid)
            if not parsed:
                continue
            if parsed[0] == cls.HELLO:
                try:
                    sock.sendto(hello, addr)
                except OSError:
                    pass
                if addr not in targets:
                    targets.insert(0, addr)
            elif parsed[0] == cls.HELLO_ACK:
                return addr
        return None

    @classmethod
    def handshake_server(cls, sock, sid, key, timeout=1.3, peer_cands=None):
        targets = cls._norm_targets(None, peer_cands)
        aead = AESGCM(key)
        hello = cls._seal(aead, cls.HELLO, sid, 0, b"HELLO")
        deadline = time.monotonic() + timeout
        sock.settimeout(0.06)
        while time.monotonic() < deadline:
            for t in targets:
                try:
                    sock.sendto(hello, t)
                except OSError:
                    pass
            try:
                pkt, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return None
            parsed = cls._open(aead, pkt, sid)
            if parsed and parsed[0] in (cls.HELLO, cls.HELLO_ACK):
                ack = cls._seal(aead, cls.HELLO_ACK, sid, 0, b"ACK")
                for _ in range(4):
                    try:
                        sock.sendto(ack, addr)
                    except OSError:
                        pass
                return addr
        return None

    @classmethod
    def send_stream(cls, sock, target, sid, key, job, data_iter):
        aead = AESGCM(key)
        job.start_meter()
        try:
            is_pub = not ipaddress.ip_address(target[0]).is_private
        except ValueError:
            is_pub = False
        job.route_note = f"UDP 打洞直连 ({target[0]})" if is_pub else "UDP 加密高速"
        total_pkts = (job.total + UDP_PAYLOAD - 1) // UDP_PAYLOAD if job.total else 0
        inflight = {}
        base_seq = 0
        next_seq = 0
        max_acked = -1
        ack_lock = threading.Lock()
        ack_ev = threading.Event()
        done_ack = threading.Event()
        stop = threading.Event()
        err = [None]
        srtt = [0.02]
        cwnd = [256.0]

        def ack_loop():
            nonlocal base_seq, max_acked
            sock.settimeout(0.05)
            while not stop.is_set() and not done_ack.is_set():
                try:
                    pkt, _ = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if not stop.is_set():
                        err[0] = exc
                        ack_ev.set()
                    return
                parsed = cls._open(aead, pkt, sid)
                if not parsed:
                    continue
                ptype, seq, plain = parsed
                if ptype == cls.DONE_ACK:
                    done_ack.set()
                    ack_ev.set()
                    return
                if ptype == cls.SACK and len(plain) == 132:
                    sack_base, = struct.unpack_from("!I", plain, 0)
                    bitmap = plain[4:]
                    now = time.monotonic()
                    newly_acked_bytes = 0
                    with ack_lock:
                        if sack_base > base_seq:
                            for s in range(base_seq, sack_base):
                                entry = inflight.pop(s, None)
                                if entry:
                                    newly_acked_bytes += entry[1]
                                    if entry[3] == 0:
                                        sample = max(0.001, now - entry[2])
                                        srtt[0] = 0.85 * srtt[0] + 0.15 * sample
                            base_seq = sack_base
                        for byte_i, bval in enumerate(bitmap):
                            if not bval:
                                continue
                            bit_base = sack_base + byte_i * 8
                            for bit in range(8):
                                if bval & (1 << bit):
                                    s = bit_base + bit
                                    if s > max_acked:
                                        max_acked = s
                                    entry = inflight.pop(s, None)
                                    if entry:
                                        newly_acked_bytes += entry[1]
                        if newly_acked_bytes:
                            cwnd[0] = min(float(UDP_WIN), cwnd[0] + max(2.0, newly_acked_bytes / UDP_PAYLOAD * 0.25))
                    if newly_acked_bytes:
                        job.done += newly_acked_bytes
                        job.advance(newly_acked_bytes)
                        ack_ev.set()

        rx = threading.Thread(target=ack_loop, daemon=True)
        rx.start()
        try:
            it = iter(data_iter)
            exhausted = total_pkts == 0
            fin_pkt = None
            last_progress = time.monotonic()
            last_done = 0
            while not done_ack.is_set():
                job.check()
                if err[0] is not None:
                    raise err[0]
                now = time.monotonic()
                if job.done != last_done:
                    last_done = job.done
                    last_progress = now
                elif now - last_progress > 20:
                    raise TimeoutError("UDP 通道无响应")

                rto = max(0.025, min(0.5, srtt[0] * 2.2))
                to_resend = []
                with ack_lock:
                    cur_max = max_acked
                    for s, entry in inflight.items():
                        if now - entry[2] >= rto or (s < cur_max and now - entry[2] >= max(0.012, srtt[0])):
                            to_resend.append((s, entry))
                            if len(to_resend) >= 96:
                                break
                    if len(to_resend) > 24:
                        cwnd[0] = max(64.0, cwnd[0] * 0.78)
                if to_resend:
                    for s, entry in to_resend:
                        sock.sendto(entry[0], target)
                        entry[2] = now
                        entry[3] += 1
                        job.wire_bytes += len(entry[0])

                sent_batch = 0
                while not exhausted and sent_batch < 96:
                    with ack_lock:
                        in_win = next_seq - base_seq
                        win_lim = min(UDP_WIN, int(cwnd[0]))
                    if in_win >= win_lim:
                        break
                    chunk = next(it, None)
                    if chunk is None:
                        exhausted = True
                        break
                    pkt = cls._seal(aead, cls.DATA, sid, next_seq, chunk)
                    t_now = time.monotonic()
                    with ack_lock:
                        inflight[next_seq] = [pkt, len(chunk), t_now, 0]
                        next_seq += 1
                    sock.sendto(pkt, target)
                    job.wire_bytes += len(pkt)
                    sent_batch += 1

                if exhausted:
                    with ack_lock:
                        all_acked = base_seq >= total_pkts and not inflight
                    if all_acked:
                        if fin_pkt is None:
                            fin_pkt = cls._seal(aead, cls.DONE_PKT, sid, total_pkts, b"FIN")
                        sock.sendto(fin_pkt, target)
                        if done_ack.wait(0.05):
                            break
                        continue
                if sent_batch == 0 and not to_resend:
                    ack_ev.wait(0.004)
                    ack_ev.clear()
        finally:
            stop.set()
            rx.join(1.0)

    @classmethod
    def recv_stream(cls, sock, peer_addr, sid, key, job, writer):
        aead = AESGCM(key)
        job.start_meter()
        try:
            is_pub = not ipaddress.ip_address(peer_addr[0]).is_private
        except ValueError:
            is_pub = False
        job.route_note = f"UDP 打洞直连 ({peer_addr[0]})" if is_pub else "UDP 加密高速"
        total_pkts = (job.total + UDP_PAYLOAD - 1) // UDP_PAYLOAD if job.total else 0
        base_seq = 0
        received = {}
        ack_seq = 0
        last_ack = time.monotonic()
        last_rx = time.monotonic()
        since_ack = 0
        hello_ack = cls._seal(aead, cls.HELLO_ACK, sid, 0, b"ACK")
        done_ack = cls._seal(aead, cls.DONE_ACK, sid, total_pkts, b"OK")
        sock.settimeout(0.015)

        write_q = queue.Queue(maxsize=32)
        write_err = [None]

        def disk_worker():
            try:
                while True:
                    item = write_q.get()
                    if item is None:
                        return
                    writer.write_at(item[0], item[1])
            except Exception as exc:
                write_err[0] = exc

        dw = threading.Thread(target=disk_worker, daemon=True)
        dw.start()

        coalesce_off = 0
        coalesce_buf = bytearray()

        def flush_buf(force=False):
            nonlocal coalesce_off
            if coalesce_buf and (force or len(coalesce_buf) >= 256 * 1024):
                item = (coalesce_off, bytes(coalesce_buf))
                while True:
                    job.check()
                    if write_err[0] is not None:
                        raise write_err[0]
                    try:
                        write_q.put(item, timeout=0.2)
                        break
                    except queue.Full:
                        continue
                coalesce_off += len(coalesce_buf)
                coalesce_buf.clear()

        def send_sack():
            nonlocal ack_seq, last_ack, since_ack
            bitmap = bytearray(128)
            for s in received:
                delta = s - base_seq
                if 0 <= delta < 1024:
                    bitmap[delta >> 3] |= 1 << (delta & 7)
            pkt = cls._seal(aead, cls.SACK, sid, ack_seq, struct.pack("!I", base_seq) + bytes(bitmap))
            try:
                sock.sendto(pkt, peer_addr)
            except OSError:
                pass
            ack_seq += 1
            last_ack = time.monotonic()
            since_ack = 0

        try:
            while True:
                job.check()
                if write_err[0] is not None:
                    raise write_err[0]
                now = time.monotonic()
                if now - last_rx > 20:
                    raise TimeoutError("UDP 接收超时")
                try:
                    pkt, addr = sock.recvfrom(4096)
                except socket.timeout:
                    if since_ack or (received and now - last_ack >= 0.012):
                        send_sack()
                    continue
                parsed = cls._open(aead, pkt, sid)
                if not parsed:
                    continue
                peer_addr = addr
                last_rx = now
                ptype, seq, plain = parsed
                if ptype == cls.HELLO:
                    sock.sendto(hello_ack, addr)
                    continue
                if ptype == cls.DATA:
                    if seq >= total_pkts:
                        continue
                    if seq >= base_seq and seq not in received:
                        expected = min(UDP_PAYLOAD, job.total - seq * UDP_PAYLOAD)
                        if len(plain) != expected:
                            continue
                        received[seq] = plain
                        job.done += len(plain)
                        job.wire_bytes += len(pkt)
                        job.advance(len(plain))
                        while base_seq in received:
                            coalesce_buf.extend(received.pop(base_seq))
                            base_seq += 1
                        if len(coalesce_buf) >= 256 * 1024:
                            flush_buf()
                    since_ack += 1
                    if since_ack >= 32 or (now - last_ack) >= 0.010:
                        send_sack()
                elif ptype == cls.DONE_PKT:
                    if base_seq >= total_pkts:
                        flush_buf(force=True)
                        for _ in range(4):
                            try:
                                sock.sendto(done_ack, addr)
                            except OSError:
                                pass
                        return
                    send_sack()
        finally:
            while dw.is_alive():
                try:
                    write_q.put(None, timeout=0.2)
                    break
                except queue.Full:
                    continue
            dw.join()
            if write_err[0] is not None:
                raise write_err[0]


def iter_job_udp_chunks(job, chunk_size=UDP_PAYLOAD):
    pending = bytearray()
    for (name, size), path in zip(job.rows, job.sources):
        job.check()
        if size is None or size == 0:
            continue
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != size:
                raise ValueError("文件大小已改变：" + name)
            remaining = size
            while remaining:
                job.check()
                block = stream.read(min(remaining, 256 * 1024))
                if not block:
                    raise ConnectionError("文件读取中断：" + name)
                remaining -= len(block)
                pending.extend(block)
                pos = 0
                end = len(pending)
                while end - pos >= chunk_size:
                    yield bytes(pending[pos : pos + chunk_size])
                    pos += chunk_size
                if pos:
                    del pending[:pos]
    if pending:
        yield bytes(pending)


class Peers:
    def __init__(self, base, server):
        self.book = server.book
        self.remote = server.remote
        self.syncing = set()
        self.active_jobs = set()
        self.bulk_peers = set()
        self.last_inbound = {}
        self.outbound_retry = {}
        self.identity = Identity(base / "本机设置")
        self.folder, self.events = server.folder, server.events
        self.port = server.server_port
        self.link_secret = server.prefix.strip("/").encode("ascii")
        self.contact_file = base / "本机设置" / "已配对设备.json"
        self.contacts = json.loads(self.contact_file.read_text("utf8")) if self.contact_file.exists() else {}
        if not isinstance(self.contacts, dict):
            raise ValueError("已配对设备配置格式无效")
        self.name = socket.gethostname()[:80]
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.finished = threading.Condition(self.lock)
        self.discovery_refresh = threading.Event()
        self.sync_refresh = threading.Event()
        self.peers = {}
        self.connections = set()
        self.slots = threading.BoundedSemaphore(48)
        self.radio_slot = threading.BoundedSemaphore(1)
        self.radio_retry = {}
        self.transport_mode = "auto"
        self.parallel_lanes = PARALLEL_LANES
        self.best_transport = {}
        threading.Thread(target=self.discover, daemon=True).start()
        threading.Thread(target=self.synchronize, daemon=True).start()

    def touch_peer(self, key):
        now = time.monotonic()
        with self.lock:
            p = self.peers.get(key)
            if p is not None:
                self.peers[key] = (p[0], p[1], p[2], now)

    def devices(self, online_only=False):
        now = time.monotonic()
        with self.book.lock:
            recent = {
                j.peer for j in self.book.items.values()
                if (j.last_byte and now - j.last_byte < 18) or (j.state == BUSY and j.started and now - j.started < 18)
            }
        with self.lock:
            self.peers = {k: p for k, p in self.peers.items() if now - p[3] < 12 or k in recent}
            devices = dict(self.contacts) if not online_only else {}
            devices.update({k: p[:3] for k, p in self.peers.items()})
            return devices

    def refresh_presence(self):
        self.discovery_refresh.set()
        self.sync_refresh.set()

    def save_contact(self, key, endpoint):
        with self.lock:
            contacts = self.contacts.copy()
            if endpoint is None:
                contacts.pop(key, None)
            else:
                contacts[key] = list(endpoint)
            if contacts == self.contacts:
                return
            with tempfile.NamedTemporaryFile(dir=self.contact_file.parent, delete=False) as f:
                temp = Path(f.name)
                f.write(encode_json(contacts))
            try:
                temp.replace(self.contact_file)
                self.contacts = contacts
            finally:
                temp.unlink(missing_ok=True)

    def discover(self):
        announcement = encode_json(dict(app=PROTOCOL, key=self.identity.id, name=self.name, port=self.port))
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                udp.bind(("", DISCOVERY_PORT))
                udp.settimeout(0.5)
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                interfaces = set()
                refresh_interfaces = 0
                warned_duplicate = False
                next_send = 0
                while not self.stop.is_set():
                    requested = self.discovery_refresh.is_set()
                    if requested:
                        self.discovery_refresh.clear()
                        refresh_interfaces = next_send = 0
                    if time.monotonic() >= next_send:
                        packet = announcement
                        if requested:
                            packet = encode_json(dict(app=PROTOCOL, key=self.identity.id, name=self.name, port=self.port, refresh=True))
                        if time.monotonic() >= refresh_interfaces:
                            addresses = local_addresses(broadcasts=True)
                            active = set(local_addresses())
                            for ip in active - interfaces:
                                try:
                                    udp.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(DISCOVERY_GROUP) + socket.inet_aton(ip))
                                except OSError:
                                    pass
                            interfaces = active
                            refresh_interfaces = time.monotonic() + 10
                        for ip in interfaces:
                            try:
                                udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                                udp.sendto(packet, (DISCOVERY_GROUP, DISCOVERY_PORT))
                            except OSError:
                                pass
                        for target in addresses:
                            try:
                                udp.sendto(packet, (target, DISCOVERY_PORT))
                            except OSError:
                                pass
                        next_send = time.monotonic() + 2
                    try:
                        raw, (ip, _) = udp.recvfrom(2048)
                    except socket.timeout:
                        continue
                    try:
                        p = json.loads(raw.decode("utf-8"))
                        key, name, port = p["key"], p["name"], p["port"]
                        if key == self.identity.id:
                            if not warned_duplicate and ip not in local_addresses():
                                warned_duplicate = True
                                self.events.put(("status", "两台电脑身份相同：请在另一台的新文件夹里仅放入脚本再启动"))
                            continue
                        if (
                            p["app"] != PROTOCOL
                            or not re.fullmatch("[a-f0-9]{64}", key)
                            or not isinstance(name, str)
                            or not name.isprintable()
                            or not 0 < len(name) <= 80
                            or type(port) is not int
                            or not 0 < port < 65536
                        ):
                            continue
                    except (KeyError, TypeError, ValueError, UnicodeError):
                        continue
                    with self.lock:
                        self.peers[key] = (name, ip, port, time.monotonic())
                    if p.get("refresh") is True:
                        next_send = 0
        except OSError as exc:
            self.events.put(("status", f"自动发现不可用：{exc}"))

    def close(self):
        self.stop.set()
        self.sync_refresh.set()
        with self.finished:
            for conn in self.connections:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.finished.wait_for(lambda: not self.connections, timeout=8)

    def receive(self, raw, ip):
        try:
            with raw:
                tune_peer_socket(raw)
                raw.settimeout(25)
                with self.identity.context.wrap_socket(raw, server_side=True) as conn:
                    with self.lock:
                        if self.stop.is_set():
                            return
                        self.connections.add(conn)
                    try:
                        self.receive_offer(conn, ip)
                    except InterruptedError:
                        pass
                    except (ValueError, OSError, KeyError, TypeError, InvalidSignature) as exc:
                        if not self.stop.is_set():
                            try:
                                write_packet(conn, {"error": str(exc)[:220] or "设备验证失败"})
                            except OSError:
                                pass
                            self.events.put(("status", "接收未完成 · " + (str(exc)[:100] or "身份验证失败")))
                    finally:
                        with self.finished:
                            self.connections.discard(conn)
                            self.finished.notify_all()
        except OSError:
            pass
        finally:
            self.slots.release()

    def receive_offer(self, conn, ip):
        nonce = secrets.token_hex(32)
        proof = hmac.digest(self.link_secret, ("host:" + self.identity.id + nonce).encode(), "sha256").hex()
        write_packet(conn, {"nonce": nonce, "proof": proof, "protocol": PROTOCOL})
        offer = read_packet(conn, MAX_METADATA)
        pub = serialization.load_der_public_key(bytes.fromhex(offer["public"]))
        if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
            raise ValueError("未知设备身份")
        pub.verify(bytes.fromhex(offer["signature"]), (self.identity.id + nonce).encode(), ec.ECDSA(hashes.SHA256()))
        key, name = device_id(pub), offer["name"]
        if not isinstance(name, str) or not name.isprintable() or not 0 < len(name) <= 80:
            raise ValueError("设备名称无效")
        if offer.get("action") == "pair":
            port = offer.get("port")
            expected = hmac.digest(self.link_secret, ("guest:" + key + nonce).encode(), "sha256").hex()
            if type(port) is not int or not 0 < port < 65536 or not hmac.compare_digest(expected, offer.get("proof", "")):
                raise ValueError("链接验证失败，请复制本次启动显示的完整链接")
            if key == self.identity.id:
                raise ValueError("两端身份相同，请检查是否复制了本机设置")
            self.save_contact(key, (name, ip, port))
            with self.lock:
                self.peers[key] = (name, ip, port, time.monotonic())
            write_packet(conn, {"paired": self.name})
            self.events.put(("status", f"已与 {name} 配对，拖入文件即可发送"))
            return
        with self.lock:
            self.last_inbound[key] = time.monotonic()
        self.message(key, name, ip, offer, conn)

    @contextmanager
    def connect(self, ip, port, expected_key=None, *, source=None, timeout=8):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((ip, port), timeout=timeout, source_address=source)
        with raw:
            tune_peer_socket(raw)
            with context.wrap_socket(raw) as conn:
                cert = x509.load_der_x509_certificate(conn.getpeercert(binary_form=True))
                peer = device_id(cert.public_key())
                if expected_key is not None and peer != expected_key:
                    raise ValueError("接收设备身份不匹配，请刷新附近设备")
                hello = read_packet(conn)
                if hello.get("protocol") != PROTOCOL:
                    raise ValueError("请两台电脑都更新并重启程序")
                signature = self.identity.key.sign((peer + hello["nonce"]).encode(), ec.ECDSA(hashes.SHA256()))
                identity = dict(name=self.name, public=public_bytes(self.identity.key.public_key()).hex(), signature=signature.hex())
                with self.finished:
                    if self.stop.is_set():
                        raise ConnectionError("主机已关闭")
                    self.connections.add(conn)
                try:
                    yield conn, peer, hello, identity
                finally:
                    with self.finished:
                        self.connections.discard(conn)
                        self.finished.notify_all()

    def pair(self, link):
        url = urlsplit(link.strip())
        token = url.path.strip("/")
        if (
            url.scheme != "http"
            or not url.hostname
            or url.username is not None
            or not re.fullmatch("[a-z2-9]{10}", token)
            or not url.port
            or url.query
            or url.fragment
        ):
            raise ValueError("请粘贴对方「连接地址」中复制的完整本地地址")
        with self.connect(url.hostname, url.port) as (conn, peer, hello, identity):
            nonce = hello["nonce"]
            secret = token.encode("ascii")
            expected = hmac.digest(secret, ("host:" + peer + nonce).encode(), "sha256").hex()
            if not hmac.compare_digest(hello.get("proof", ""), expected):
                raise ValueError("链接已过期或对方版本较旧，请两端更新后重新复制地址")
            if peer == self.identity.id:
                raise ValueError("两端身份相同。请使用对方链接；若复制过整份目录，在另一台电脑的新文件夹中仅放入脚本再启动")
            proof = hmac.digest(secret, ("guest:" + self.identity.id + nonce).encode(), "sha256").hex()
            write_packet(conn, dict(identity, action="pair", port=self.port, proof=proof))
            reply = read_packet(conn)
            if "paired" not in reply:
                raise ValueError(reply.get("error", "配对失败"))
            name = reply["paired"]
            self.save_contact(peer, (name, url.hostname, url.port))
            with self.lock:
                self.peers[peer] = (name, url.hostname, url.port, time.monotonic())
            self.sync_refresh.set()
            return name

    def message(self, key, name, ip, offer, conn):
        action = offer.get("action")
        port = offer.get("port")
        if type(port) is not int or not 0 < port < 65536:
            raise ValueError("请两台电脑都运行新版程序")
        if action == "nearby-data":
            job = self.book.get(key, offer.get("id"))
            lane = job.lane
            if job.outgoing or job.state != BUSY or lane is None:
                raise ValueError("没有已获同意的直连任务")
            lane.serve(conn, offer.get("ticket"))
            return
        if action == "parallel-data":
            job = self.book.get(key, offer.get("id"))
            sess = job.parallel_recv
            ticket = offer.get("ticket")
            if job.outgoing or job.state != BUSY or sess is None or not isinstance(ticket, str) or not hmac.compare_digest(sess.ticket, ticket):
                raise ValueError("没有匹配的并行接收任务")
            conn.settimeout(90)
            write_packet(conn, {"ok": True})
            sess.serve_conn(conn, primary=False)
            return
        if action == "parallel-pull":
            job = self.book.get(key, offer.get("id"))
            sess = job.parallel_send
            ticket = offer.get("ticket")
            if not job.outgoing or job.state != BUSY or sess is None or not isinstance(ticket, str) or not hmac.compare_digest(sess.ticket, ticket):
                raise ValueError("没有匹配的并行发送任务")
            conn.settimeout(90)
            write_packet(conn, {"ok": True})
            sess.serve_conn(conn, primary=False)
            return
        if action == "bench":
            self._serve_bench(conn, offer)
            return
        with self.lock:
            self.peers[key] = (name, ip, port, time.monotonic())
        if action == "sync":
            self.merge(key, offer, "push")
            write_packet(conn, self.snapshot(key))
            return
        job = self.book.get(key, offer.get("id"))
        conn.settimeout(90)
        if action == "push" and not job.outgoing and job.mode == "push":
            self.book.transition(job, [READY], BUSY)
            self.read_content(conn, job, offer["rows"], offer.get("codec"), offer, client_endpoint=None)
        elif action == "pull" and job.outgoing:
            self.book.transition(job, [WAIT], BUSY)
            self.send_content(conn, job, offer)
        else:
            raise ValueError("项目未获同意或方向不匹配")

    def _serve_bench(self, conn, offer):
        kind = offer.get("kind")
        size = int(offer.get("size", 0))
        if not 0 < size <= 32 * 1024 * 1024:
            raise ValueError("测速大小无效")
        conn.settimeout(30)
        if kind == "tcp":
            write_packet(conn, {"ok": True})
            left = size
            while left > 0:
                chunk = conn.recv(min(left, DATA_BLOCK))
                if not chunk:
                    raise ConnectionError("测速中断")
                left -= len(chunk)
            write_packet(conn, {"done": True})
        elif kind == "udp":
            sid = secrets.randbits(32)
            ukey = secrets.token_bytes(16)
            usock = UdpTurbo._socket()
            try:
                usock.bind(("", 0))
                uport = usock.getsockname()[1]
                write_packet(conn, {"ok": True, "port": uport, "sid": sid, "key": ukey.hex()})
                peer_addr = UdpTurbo.handshake_server(usock, sid, ukey, timeout=1.5)
                if not peer_addr:
                    return

                class NullSink:
                    def write_at(self, offset, data):
                        pass

                dummy = Item(peer="", id="bench", name="bench", folder=False, outgoing=False, state=BUSY, total=size)
                UdpTurbo.recv_stream(usock, peer_addr, sid, ukey, dummy, NullSink())
                write_packet(conn, {"done": True})
            finally:
                usock.close()
        else:
            raise ValueError("未知测速方式")

    def _tcp_rate(self, key, ip, port, lanes, size):
        payload = memoryview(os.urandom(256 * 1024))
        barrier = threading.Barrier(lanes, timeout=6)

        def measure(_):
            try:
                with self.connect(ip, port, key, timeout=6) as (conn, _, _, auth):
                    conn.settimeout(20)
                    write_packet(conn, dict(auth, action="bench", port=self.port, kind="tcp", size=size))
                    if not read_packet(conn).get("ok"):
                        raise ValueError("对端未接受 TCP 测速")
                    barrier.wait()
                    start = time.monotonic()
                    left = size
                    while left:
                        part = payload[:left]
                        conn.sendall(part)
                        left -= len(part)
                    if not read_packet(conn).get("done"):
                        raise ValueError("未收到测速完成确认")
                    return start, time.monotonic()
            except Exception:
                barrier.abort()
                raise

        with ThreadPoolExecutor(max_workers=lanes) as pool:
            times = list(pool.map(measure, range(lanes)))
        elapsed = max(end for _, end in times) - min(start for start, _ in times)
        return size * lanes / max(0.001, elapsed) / 1e6

    def _udp_rate(self, key, ip, port, size):
        with self.connect(ip, port, key, timeout=6) as (conn, _, _, auth):
            conn.settimeout(30)
            write_packet(conn, dict(auth, action="bench", port=self.port, kind="udp", size=size))
            info = read_packet(conn)
            if not info.get("ok"):
                raise ValueError("对端未接受 UDP 测速")
            with UdpTurbo._socket() as sock:
                sid, secret = int(info["sid"]), bytes.fromhex(info["key"])
                peer = UdpTurbo.handshake_client(sock, (ip, int(info["port"])), sid, secret, timeout=0.9)
                if not peer:
                    raise ConnectionError("UDP 握手超时")
                probe = Item(peer=key, id="bench", name="bench", folder=False, outgoing=True, state=BUSY, total=size)
                block = os.urandom(UDP_PAYLOAD)
                packets = (block[:min(UDP_PAYLOAD, size - pos)] for pos in range(0, size, UDP_PAYLOAD))
                start = time.monotonic()
                UdpTurbo.send_stream(sock, peer, sid, secret, probe, packets)
                if not read_packet(conn).get("done"):
                    raise ValueError("未收到测速完成确认")
                return size / max(0.001, time.monotonic() - start) / 1e6

    def _transport_rates(self, key, ip, port, *, quick, report):
        mib = 1024 * 1024
        tests = [
            ("parallel", "并发 TCP", self._tcp_rate, (self.parallel_lanes, mib if quick else 4 * mib)),
            ("udp", "加密 UDP", self._udp_rate, (4 * mib if quick else 8 * mib,)),
        ]
        if not quick:
            tests.insert(0, ("single", "单路 TCP", self._tcp_rate, (1, 8 * mib)))
        rates = {}
        for mode, label, measure, args in tests:
            report(f"正在测试{label}…")
            try:
                rates[mode] = measure(key, ip, port, *args)
            except (OSError, ValueError, KeyError, threading.BrokenBarrierError):
                rates[mode] = None
        return rates

    def benchmark(self, key, report=lambda msg: None):
        device = self.devices().get(key)
        if device is None:
            raise ValueError("设备当前不在线")
        _, ip, port = device
        return self._transport_rates(key, ip, port, quick=False, report=report)

    def _quick_probe(self, key, ip, port):
        rates = self._transport_rates(key, ip, port, quick=True, report=lambda _m: None)
        par_mbps = rates.get("parallel") or 0.0
        udp_mbps = rates.get("udp") or 0.0
        if udp_mbps > 0 and (par_mbps == 0 or udp_mbps >= par_mbps * 1.25):
            chosen = "udp"
            self.events.put(("status", f"已自动优选 UDP 加密高速（测速 {udp_mbps:.1f} MB/s，并发 TCP {par_mbps:.1f} MB/s）"))
        else:
            chosen = "parallel"
            if par_mbps > 0:
                extra = f"，UDP {udp_mbps:.1f} MB/s" if udp_mbps > 0 else ""
                self.events.put(("status", f"已自动优选 {self.parallel_lanes}路并发 TCP（测速 {par_mbps:.1f} MB/s{extra}）"))
        return chosen

    def _select_auto_mode(self, key, ip, port, total):
        if self.transport_mode != "auto":
            return self.transport_mode
        # Start immediately with BDP-tuned multi-lane TCP (avoids 15-20s UDP probe stalls on throttled campus Wi-Fi).
        return "parallel"

    def _offer_caps(self, mode_override=None, lanes_override=None):
        return {
            "codecs": [PARALLEL_CODEC, UDP_CODEC, PACKED],
            "lanes": lanes_override or self.parallel_lanes,
            "mode": mode_override or self.transport_mode,
            "block_receipts": True,
        }

    def _choose_codec(self, job, offer):
        peer_codecs = offer.get("codecs") if isinstance(offer, dict) else None
        if not isinstance(peer_codecs, list):
            c = offer.get("codec") if isinstance(offer, dict) else None
            peer_codecs = [c] if c else []
        peer_mode = offer.get("mode") if isinstance(offer, dict) else None
        effective = peer_mode if (self.transport_mode == "auto" and peer_mode in ("udp", "direct", "single", "parallel")) else self.transport_mode
        if effective == "single" or job.total < PARALLEL_MIN:
            return PACKED if PACKED in peer_codecs else "raw"
        if effective == "direct":
            return PACKED if PACKED in peer_codecs else "raw"
        if effective == "udp" and UDP_CODEC in peer_codecs:
            return UDP_CODEC
        if effective in ("auto", "parallel") and PARALLEL_CODEC in peer_codecs:
            return PARALLEL_CODEC
        return PACKED if PACKED in peer_codecs else "raw"

    def can_try_nearby(self, conn, job):
        min_size = PARALLEL_MIN if self.transport_mode == "direct" else NEARBY_MIN
        peer_ip = conn.getpeername()[0]
        return (
            sys.platform == "win32"
            and job.total >= min_size
            and conn.getsockname()[0] != peer_ip
            and not ipaddress.ip_address(peer_ip).is_loopback
            and self.radio_retry.get(job.peer, 0) <= time.monotonic()
        )

    def nearby_capability(self, conn, job):
        return {"nearby": True, "wfd_addrs": wifi_macs()} if self.can_try_nearby(conn, job) else {}

    def start_lane(self, job, conn, ticket, caller, port, macs):
        if not self.can_try_nearby(conn, job) or not self.radio_slot.acquire(False):
            return None
        lane = NearbyLane(self, job, ticket, caller, port, macs)
        job.lane = lane
        job.route_note = "局域网 · 正在尝试附近直连"
        lane.start()
        return lane

    def _spawn_parallel_helpers(self, endpoint, peer_key, job, action, ticket, count, serve_fn):
        ip, port = endpoint
        threads = []

        def worker():
            try:
                with self.connect(ip, port, peer_key, timeout=8) as (c, _, _, auth):
                    c.settimeout(90)
                    write_packet(c, dict(auth, action=action, id=job.id, port=self.port, ticket=ticket))
                    if not read_packet(c).get("ok"):
                        return
                    serve_fn(c)
            except Exception:
                pass

        for _ in range(max(0, count)):
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            threads.append(t)
        return threads

    def read_content(self, conn, job, rows, codec=None, offer=None, client_endpoint=None):
        lane = None
        try:
            with self.book.stream(job, conn), conn.makefile("rb", buffering=DATA_BLOCK) as stream:
                self.book.verify_rows(job, rows)
                chosen = self._choose_codec(job, offer or {"codec": codec})
                peer_lanes = int((offer or {}).get("lanes", PARALLEL_LANES))
                lanes = max(1, min(self.parallel_lanes, peer_lanes))

                def finish():
                    if read_message(stream.read).get("finish") != job.id:
                        raise ValueError("未收到文件结束确认")

                if chosen == UDP_CODEC:
                    ticket = secrets.token_hex(24)
                    try:
                        peer_private = ipaddress.ip_address(conn.getpeername()[0]).is_private
                    except Exception:
                        peer_private = True
                    if client_endpoint is None:
                        usock = UdpTurbo._socket()
                        try:
                            uport, rcands = UdpTurbo.gather_candidates(usock, include_stun=not peer_private)
                            sid = secrets.randbits(32)
                            ukey = secrets.token_bytes(16)
                            write_packet(
                                conn,
                                {
                                    "ready": True,
                                    "codec": UDP_CODEC,
                                    "udp": {"port": uport, "cands": rcands, "sid": sid, "key": ukey.hex()},
                                    "fallback_parallel": {"ticket": ticket, "lanes": lanes},
                                },
                            )
                            first_msg = read_message(stream.read)
                            if "udp_punch" in first_msg:
                                peer_addr = UdpTurbo.handshake_server(usock, sid, ukey, timeout=1.3, peer_cands=first_msg.get("udp_punch"))
                                ack = read_message(stream.read)
                            else:
                                peer_addr = UdpTurbo.handshake_server(usock, sid, ukey, timeout=1.2)
                                ack = first_msg
                            if ack.get("udp_ok") and peer_addr:
                                self.book.save_with_writer(
                                    job, rows, lambda w: UdpTurbo.recv_stream(usock, peer_addr, sid, ukey, job, w), finish, verified=True
                                )
                                write_packet(conn, {"saved": True})
                                return
                        finally:
                            usock.close()

                        def recv_fb(writer):
                            sess = ParallelRecvSession(job, writer, ticket, lanes)
                            job.parallel_recv = sess
                            try:
                                write_packet(conn, {"fallback_ready": True})
                                sess.serve_conn(conn, primary=True, stream=stream)
                                sess.wait_complete()
                            finally:
                                sess.abort()
                                job.parallel_recv = None

                        self.book.save_with_writer(job, rows, recv_fb, finish, verified=True)
                        write_packet(conn, {"saved": True})
                        return
                    else:
                        usock = UdpTurbo._socket()
                        try:
                            _, rcands = UdpTurbo.gather_candidates(usock, include_stun=not peer_private)
                            write_packet(
                                conn,
                                {
                                    "ready": True,
                                    "codec": UDP_CODEC,
                                    "udp_punch": rcands,
                                    "fallback_parallel": {"ticket": ticket, "lanes": lanes},
                                },
                            )
                            uinfo = read_message(stream.read).get("udp") or {}
                            sid, ukey = int(uinfo["sid"]), bytes.fromhex(uinfo["key"])
                            target = UdpTurbo.handshake_client(
                                usock, (client_endpoint[0], int(uinfo["port"])), sid, ukey, timeout=1.1, peer_cands=uinfo.get("cands")
                            )
                            write_packet(conn, {"udp_ok": bool(target)})
                            if target:
                                self.book.save_with_writer(
                                    job, rows, lambda w: UdpTurbo.recv_stream(usock, target, sid, ukey, job, w), finish, verified=True
                                )
                                write_packet(conn, {"saved": True})
                                return
                        finally:
                            usock.close()
                        if not read_message(stream.read).get("ready_lanes"):
                            raise ValueError("回退并行通道失败")

                        def recv_fb_pull(writer):
                            sess = ParallelRecvSession(job, writer, ticket, lanes)
                            job.parallel_recv = sess
                            helpers = self._spawn_parallel_helpers(
                                client_endpoint, job.peer, job, "parallel-pull", ticket, lanes - 1, lambda c: sess.serve_conn(c, primary=False)
                            )
                            try:
                                sess.serve_conn(conn, primary=True, stream=stream)
                                sess.wait_complete()
                            finally:
                                sess.abort()
                                for t in helpers:
                                    t.join(2)
                                job.parallel_recv = None

                        self.book.save_with_writer(job, rows, recv_fb_pull, finish, verified=True)
                        write_packet(conn, {"saved": True})
                        return

                if chosen == PARALLEL_CODEC:
                    ticket = secrets.token_hex(24)
                    chunk_sz = CHUNK_SIZE
                    receipts = (offer or {}).get("block_receipts") is True
                    dlog("LAN-RX", f"start name={job.name!r} total={job.total} lanes={lanes} chunk={chunk_sz} receipts={receipts} pull={bool(client_endpoint)}")
                    parallel = {"ticket": ticket, "lanes": lanes, "chunk": chunk_sz, "block_receipts": receipts, "auto_lanes": False}
                    if client_endpoint is None:
                        def recv_push(writer):
                            sess = ParallelRecvSession(job, writer, ticket, lanes, chunk_size=chunk_sz, receipts=receipts)
                            job.parallel_recv = sess
                            try:
                                write_packet(conn, {"ready": True, "codec": PARALLEL_CODEC, "parallel": dict(parallel, port=self.port)})
                                sess.serve_conn(conn, primary=True, stream=stream)
                                sess.wait_complete()
                            finally:
                                sess.abort()
                                job.parallel_recv = None

                        self.book.save_with_writer(job, rows, recv_push, finish, verified=True)
                        write_packet(conn, {"saved": True})
                        return
                    else:
                        write_packet(conn, {"ready": True, "codec": PARALLEL_CODEC, "parallel": parallel})
                        if not read_message(stream.read).get("ready_lanes"):
                            raise ValueError("对端并行通道未就绪")

                        def recv_pull(writer):
                            sess = ParallelRecvSession(job, writer, ticket, lanes, chunk_size=chunk_sz, receipts=receipts)
                            job.parallel_recv = sess
                            helpers = self._spawn_parallel_helpers(
                                client_endpoint, job.peer, job, "parallel-pull", ticket, lanes - 1, lambda c: sess.serve_conn(c, primary=False)
                            )
                            try:
                                sess.serve_conn(conn, primary=True, stream=stream)
                                sess.wait_complete()
                            finally:
                                sess.abort()
                                for t in helpers:
                                    t.join(2)
                                job.parallel_recv = None

                        self.book.save_with_writer(job, rows, recv_pull, finish, verified=True)
                        write_packet(conn, {"saved": True})
                        return

                packed = chosen == PACKED
                ready = {"ready": True, "codec": PACKED if packed else "raw"}
                if packed and offer and offer.get("nearby") is True:
                    ticket = secrets.token_hex(24)
                    lane = self.start_lane(job, conn, ticket, False, self.port, offer.get("wfd_addrs", []))
                    if lane:
                        ready["nearby"] = {"ticket": ticket, "port": self.port, "wfd_addrs": wifi_macs()}
                write_packet(conn, ready)
                read = BlockReader(stream, job).read if packed else stream.read
                self.book.save(job, rows, read, finish, verified=True)
                write_packet(conn, {"saved": True})
        except Exception as exc:
            self.book.fail(job, exc)
            job.check()
            raise
        finally:
            self.touch_peer(job.peer)
            if lane:
                lane.stop_io()
                job.lane = None

    def send_content(self, conn, job, offer=None):
        try:
            with self.book.stream(job, conn):
                write_packet(conn, dict(rows=job.rows, codec=PACKED, **self._offer_caps(), **self.nearby_capability(conn, job)))
                self.write_content(conn, job, client_endpoint=None)
        except Exception as exc:
            self.book.fail(job, exc)
            job.check()
            raise

    def write_content(self, conn, job, client_endpoint=None):
        try:
            self._write_content_body(conn, job, client_endpoint)
        finally:
            self.touch_peer(job.peer)

    def _write_content_body(self, conn, job, client_endpoint=None):
        with self.book.stream(job, conn):
            reply = read_packet(conn)
            if not reply.get("ready"):
                raise ValueError(reply.get("error", "对方尚未同意"))
            codec = reply.get("codec")

            if codec == UDP_CODEC:
                fb = reply.get("fallback_parallel") or {}
                try:
                    peer_private = ipaddress.ip_address(conn.getpeername()[0]).is_private
                except Exception:
                    peer_private = True
                if client_endpoint is not None:
                    uinfo = reply.get("udp") or {}
                    usock = UdpTurbo._socket()
                    used_udp = False
                    try:
                        _, scands = UdpTurbo.gather_candidates(usock, include_stun=not peer_private)
                        if "cands" in uinfo:
                            write_packet(conn, {"udp_punch": scands})
                        sid, ukey = int(uinfo["sid"]), bytes.fromhex(uinfo["key"])
                        target = UdpTurbo.handshake_client(
                            usock, (client_endpoint[0], int(uinfo["port"])), sid, ukey, timeout=1.1, peer_cands=uinfo.get("cands")
                        )
                        write_packet(conn, {"udp_ok": bool(target)})
                        if target:
                            UdpTurbo.send_stream(usock, target, sid, ukey, job, iter_job_udp_chunks(job))
                            used_udp = True
                    finally:
                        usock.close()
                    if not used_udp:
                        if not read_packet(conn).get("fallback_ready"):
                            raise ValueError("回退并行通道失败")
                        self._send_parallel(conn, job, fb["ticket"], int(fb.get("lanes", self.parallel_lanes)), client_endpoint)
                else:
                    usock = UdpTurbo._socket()
                    used_udp = False
                    try:
                        uport, scands = UdpTurbo.gather_candidates(usock, include_stun=not peer_private)
                        sid = secrets.randbits(32)
                        ukey = secrets.token_bytes(16)
                        write_packet(conn, {"udp": {"port": uport, "cands": scands, "sid": sid, "key": ukey.hex()}})
                        peer_addr = UdpTurbo.handshake_server(usock, sid, ukey, timeout=1.3, peer_cands=reply.get("udp_punch"))
                        ack = read_packet(conn)
                        if ack.get("udp_ok") and peer_addr:
                            UdpTurbo.send_stream(usock, peer_addr, sid, ukey, job, iter_job_udp_chunks(job))
                            used_udp = True
                    finally:
                        usock.close()
                    if not used_udp:
                        self._send_parallel(conn, job, fb["ticket"], int(fb.get("lanes", self.parallel_lanes)), None)
            elif codec == PARALLEL_CODEC:
                pinfo = reply.get("parallel") or {}
                ticket = pinfo.get("ticket", "")
                if not isinstance(ticket, str) or not re.fullmatch("[0-9a-f]{48}", ticket):
                    raise ValueError("并行通道票据无效")
                lanes = max(1, min(8, int(pinfo.get("lanes", self.parallel_lanes))))
                chunk_sz = max(65536, min(DATA_BLOCK, int(pinfo.get("chunk", CHUNK_SIZE))))
                dlog("LAN-TX", f"start name={job.name!r} total={job.total} lanes={lanes} chunk={chunk_sz} receipts={pinfo.get('block_receipts') is True} push={bool(client_endpoint)}")
                self._send_parallel(
                    conn, job, ticket, lanes, client_endpoint, chunk_size=chunk_sz, receipts=pinfo.get("block_receipts") is True
                )
            else:
                write = BlockWriter(conn, job).write if codec == PACKED else conn.sendall
                lane = None
                info = reply.get("nearby")
                if (
                    codec == PACKED
                    and isinstance(info, dict)
                    and isinstance(info.get("ticket"), str)
                    and re.fullmatch("[0-9a-f]{48}", info["ticket"])
                    and type(info.get("port")) is int
                    and 0 < info["port"] < 65536
                ):
                    lane = self.start_lane(job, conn, info["ticket"], True, info["port"], info.get("wfd_addrs", []))
                try:
                    self.book.write_files(job, write, DATA_BLOCK)
                finally:
                    if lane:
                        lane.stop_io()
                        job.lane = None

            job.check()
            write_packet(conn, {"finish": job.id})
            reply = read_packet(conn)
            if not reply.get("saved"):
                raise ValueError(reply.get("error", "未收到保存确认"))
            job.last_byte = time.monotonic()
            job.state = DONE
            dlog("LAN-TX", f"done name={job.name!r} total={job.total} route={job.route_note!r} speed={job.speed()/1e6:.2f} MB/s")

    def _send_parallel(self, conn, job, ticket, lanes, client_endpoint, chunk_size=CHUNK_SIZE, *, receipts=False):
        sess = ParallelSendSession(job, ticket, lanes, chunk_size=chunk_size, receipts=receipts)
        job.parallel_send = sess
        helpers = []
        try:
            sess.start_producer()
            if client_endpoint is not None:
                helpers = self._spawn_parallel_helpers(
                    client_endpoint, job.peer, job, "parallel-data", ticket, lanes - 1, lambda c: sess.serve_conn(c, primary=False)
                )
            else:
                write_packet(conn, {"ready_lanes": True})
            sess.serve_conn(conn, primary=True)
            if sess.error is not None:
                raise sess.error
            if job.done != job.total:
                raise ConnectionError("文件发送不完整")
            for t in helpers:
                t.join(5)
        finally:
            sess.abort()
            for t in helpers:
                t.join(2)
            job.parallel_send = None

    def snapshot(self, key):
        jobs = self.book.list(key)
        texts = {}
        for j in jobs:
            if j.outgoing and j.state == WAIT and j.clip_kind == "text" and j.total <= 65536:
                txt = j.load_preview_text()
                if txt and len(txt.encode("utf-8")) == j.total:
                    texts[j.id] = txt
        return dict(
            offers=[j.summary() for j in jobs if j.outgoing and j.state == WAIT],
            clips={j.id: j.clip_kind for j in jobs if j.outgoing and j.state == WAIT and j.clip_kind},
            texts=texts,
            cancelled=[j.id for j in jobs if j.state == CANCEL and j.digest],
            decisions={
                j.id: [j.state, j.mode, j.error[:200]]
                for j in jobs
                if not j.outgoing and j.state in (READY, NO, DONE, FAIL)
            },
        )

    def merge(self, key, packet, mode):
        inline_texts = packet.get("texts") if isinstance(packet.get("texts"), dict) else {}
        for info in packet["offers"]:
            j = self.book.incoming(key, info, mode)
            j.mark_clip(packet.get("clips", {}).get(j.id))
            raw_text = inline_texts.get(j.id)
            if j.state == WAIT and j.clip_kind == "text" and isinstance(raw_text, str):
                raw_bytes = raw_text.encode("utf-8")
                if len(raw_bytes) == j.total <= 65536:
                    try:
                        self.book.folder.mkdir(exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=self.book.folder, prefix=".receiving-") as temp:
                            (Path(temp) / j.name).write_bytes(raw_bytes)
                            j.start_meter()
                            j.done = len(raw_bytes)
                            j.advance(len(raw_bytes))
                            j.preview_text = raw_text[:4096]
                            j.route_note = "即时文字消息"
                            self.book.publish_temp(j, temp)
                        self.sync_refresh.set()
                        dlog("LAN-TXT", f"inline recv name={j.name!r} len={len(raw_bytes)}")
                        continue
                    except OSError:
                        pass
            if j.state == WAIT and j.is_auto_accept():
                try:
                    self.book.transition(j, [WAIT], READY)
                    self.sync_refresh.set()
                except ValueError:
                    pass
        decisions = packet["decisions"]
        cancelled = set(packet.get("cancelled", []))
        for job in self.book.list(key):
            if job.id in cancelled:
                self.book.cancel(job)
            if not job.outgoing or job.id not in decisions:
                continue
            state, route, reason = decisions[job.id]
            with self.book.lock:
                if job.state == WAIT and state in (NO, FAIL):
                    job.state, job.error = state, str(reason)[:200]
                elif job.state == WAIT and state == READY and route == "push":
                    job.mode = "push"
                elif state == DONE and job.state in (WAIT, BUSY, FAIL, CANCEL):
                    if not job.started:
                        job.start_meter()
                        job.advance(job.total)
                    job.state, job.done, job.error = DONE, job.total, ""

    def _run_transfer(self, key, ip, port, job, push, is_bulk):
        try:
            self.book.transition(job, [WAIT if push else READY], BUSY)
        except ValueError:
            with self.lock:
                self.active_jobs.discard((key, job.id))
                if is_bulk:
                    self.bulk_peers.discard(key)
            return
        try:
            mode_now = self._select_auto_mode(key, ip, port, job.total)
            job.check()
            lanes_now = self.parallel_lanes
            with self.connect(ip, port, key) as (conn, _, _, auth), self.book.stream(job, conn):
                conn.settimeout(90)
                request = dict(auth, id=job.id, port=self.port)
                if push:
                    write_packet(
                        conn,
                        dict(
                            request,
                            action="push",
                            rows=job.rows,
                            codec=PACKED,
                            **self._offer_caps(mode_now, lanes_now),
                            **self.nearby_capability(conn, job),
                        ),
                    )
                    self.write_content(conn, job, client_endpoint=(ip, port))
                else:
                    write_packet(conn, dict(request, action="pull", **self._offer_caps(mode_now, lanes_now)))
                    response = read_packet(conn, MAX_METADATA)
                    if "rows" not in response:
                        raise ValueError(response.get("error", "对方无法读取文件"))
                    response["mode"] = mode_now
                    response["lanes"] = min(lanes_now, int(response.get("lanes", lanes_now)))
                    self.read_content(conn, job, response["rows"], response.get("codec"), response, client_endpoint=(ip, port))
        except Exception as exc:
            dlog("LAN-ERR", f"transfer failed name={job.name!r} ip={ip}: {exc}")
            self.book.fail(job, exc)
        finally:
            with self.lock:
                self.active_jobs.discard((key, job.id))
                if is_bulk:
                    self.bulk_peers.discard(key)
            self.sync_refresh.set()

    def _dispatch_transfers(self, key, ip, port):
        for job in self.book.list(key):
            push = job.outgoing and job.state == WAIT and job.mode == "push"
            pull = not job.outgoing and job.state == READY and job.mode == "pull"
            if not (push or pull):
                continue
            is_bulk = not job.is_auto_accept()
            with self.lock:
                if (key, job.id) in self.active_jobs:
                    continue
                if is_bulk and key in self.bulk_peers:
                    continue
                self.active_jobs.add((key, job.id))
                if is_bulk:
                    self.bulk_peers.add(key)
            threading.Thread(
                target=self._run_transfer,
                args=(key, ip, port, job, push, is_bulk),
                daemon=True,
            ).start()

    def sync_one(self, key, endpoint):
        try:
            name, ip, port = endpoint
            with ExitStack() as sockets:
                try:
                    session = sockets.enter_context(self.connect(ip, port, key))
                except (OSError, ValueError):
                    with self.lock:
                        live = self.peers.get(key)
                    if not live or live[1:3] == (ip, port) or time.monotonic() - live[3] >= 12:
                        raise
                    name, ip, port = live[:3]
                    session = sockets.enter_context(self.connect(ip, port, key))
                conn, _, _, auth = session
                write_packet(conn, dict(auth, action="sync", port=self.port, **self.snapshot(key)))
                reply = read_packet(conn, MAX_METADATA)
                if "offers" not in reply:
                    raise ValueError(reply.get("error", "请两端都使用新版"))
                self.merge(key, reply, "pull")
                with self.lock:
                    self.peers[key] = (name, ip, port, time.monotonic())
            self._dispatch_transfers(key, ip, port)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Back off outbound SYN attempts to peers whose firewall blocks inbound (while their inbound sync is active).
            with self.lock:
                seen = self.last_inbound.get(key, 0)
                if seen and time.monotonic() - seen < 20:
                    self.outbound_retry[key] = time.monotonic() + 30
            for job in self.book.list(key):
                if job.outgoing and job.state == WAIT and time.monotonic() - max(job.created, seen) > 70:
                    self.book.fail(job, f"连接失败，请核对双方版本及配对地址：{exc}")
        finally:
            with self.lock:
                self.syncing.discard(key)

    def synchronize(self):
        while not self.stop.is_set():
            self.sync_refresh.wait(1.4)
            self.sync_refresh.clear()
            if self.stop.is_set():
                return
            devices = self.devices()
            with self.book.lock:
                now = time.monotonic()
                active = {j.peer for j in self.book.items.values() if j.state in (WAIT, READY, BUSY) or j.reconcile_until > now}
            active.update(self.contacts)
            for key in active:
                if key.startswith("web-"):
                    continue
                if key not in devices:
                    for job in self.book.list(key):
                        if job.state == WAIT and job.outgoing and time.monotonic() - job.created > 70:
                            self.book.fail(job, "设备已离线，请重新连接后发送")
                    continue
                with self.lock:
                    if key in self.syncing:
                        continue
                    if time.monotonic() < self.outbound_retry.get(key, 0) and time.monotonic() - self.last_inbound.get(key, 0) < 20:
                        continue
                    self.syncing.add(key)
                threading.Thread(target=self.sync_one, args=(key, devices[key]), daemon=True).start()
