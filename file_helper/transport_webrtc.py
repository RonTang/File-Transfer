"""内置零依赖 WebRTC DataChannel 引擎（ICE/STUN + OpenSSL DTLS 1.2 + RFC 4960 SCTP/DCEP）。"""

import ctypes
import hashlib
import hmac
import io
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import select
import socket
import struct
import sys
import tempfile
import threading
import time
import zipfile
import zlib

from .config import AUTO_ACCEPT_MAX, BUSY, DONE, READY, WAIT, copy_stream, dlog, local_addresses
from .mini_crypto import LIBCRYPTO, generate_private_key, self_signed_certificate
from .storage import ChunkFileWriter
from .transport_lan import UdpTurbo, stun_discover


def _init_dtls_bindings():
    try:
        dll_dir = Path(sys.executable).parent / "DLLs"
        s_candidates = sorted(dll_dir.glob("libssl*.dll")) if dll_dir.is_dir() else []
        crypto = LIBCRYPTO
        ssl_lib = ctypes.CDLL(str(s_candidates[0])) if s_candidates else ctypes.CDLL("libssl-3.dll")
        pointer, integer, long, char_p = ctypes.c_void_p, ctypes.c_int, ctypes.c_long, ctypes.c_char_p
        ssl_lib.DTLS_server_method.restype = pointer
        ssl_lib.SSL_CTX_new.argtypes = [pointer]; ssl_lib.SSL_CTX_new.restype = pointer
        ssl_lib.SSL_CTX_free.argtypes = [pointer]
        ssl_lib.SSL_CTX_use_certificate_ASN1.argtypes = [pointer, integer, char_p]; ssl_lib.SSL_CTX_use_certificate_ASN1.restype = integer
        ssl_lib.SSL_CTX_use_PrivateKey_ASN1.argtypes = [integer, pointer, char_p, long]; ssl_lib.SSL_CTX_use_PrivateKey_ASN1.restype = integer
        ssl_lib.SSL_CTX_set_tlsext_use_srtp.argtypes = [pointer, char_p]; ssl_lib.SSL_CTX_set_tlsext_use_srtp.restype = integer
        ssl_lib.SSL_new.argtypes = [pointer]; ssl_lib.SSL_new.restype = pointer
        ssl_lib.SSL_free.argtypes = [pointer]
        ssl_lib.SSL_set_bio.argtypes = [pointer, pointer, pointer]
        ssl_lib.SSL_set_accept_state.argtypes = [pointer]
        ssl_lib.SSL_do_handshake.argtypes = [pointer]; ssl_lib.SSL_do_handshake.restype = integer
        ssl_lib.SSL_read.argtypes = [pointer, char_p, integer]; ssl_lib.SSL_read.restype = integer
        ssl_lib.SSL_write.argtypes = [pointer, char_p, integer]; ssl_lib.SSL_write.restype = integer
        ssl_lib.SSL_is_init_finished.argtypes = [pointer]; ssl_lib.SSL_is_init_finished.restype = integer
        ssl_lib.SSL_ctrl.argtypes = [pointer, integer, long, pointer]; ssl_lib.SSL_ctrl.restype = long
        ssl_lib.SSL_set_options.argtypes = [pointer, ctypes.c_uint64]; ssl_lib.SSL_set_options.restype = ctypes.c_uint64
        crypto.BIO_s_mem.restype = pointer
        crypto.BIO_new.argtypes = [pointer]; crypto.BIO_new.restype = pointer
        crypto.BIO_write.argtypes = [pointer, char_p, integer]; crypto.BIO_write.restype = integer
        crypto.BIO_read.argtypes = [pointer, char_p, integer]; crypto.BIO_read.restype = integer
        crypto.BIO_ctrl.argtypes = [pointer, integer, long, pointer]; crypto.BIO_ctrl.restype = long
        return crypto, ssl_lib
    except (OSError, AttributeError, TypeError, ValueError):
        return None, None


_LIBCRYPTO, _LIBSSL = _init_dtls_bindings()


def _make_crc32c_tables():
    t0 = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0x82F63B78 if (crc & 1) else (crc >> 1)
        t0.append(crc)
    t1 = [(t0[c & 0xFF] ^ (c >> 8)) for c in t0]
    t2 = [(t0[c & 0xFF] ^ (c >> 8)) for c in t1]
    t3 = [(t0[c & 0xFF] ^ (c >> 8)) for c in t2]
    return tuple(t0), tuple(t1), tuple(t2), tuple(t3)


_CRC32C_T0, _CRC32C_T1, _CRC32C_T2, _CRC32C_T3 = _make_crc32c_tables()


def _crc32c(data):
    """Fast slicing-by-4 Castagnoli CRC32C for SCTP packets."""
    t0, t1, t2, t3 = _CRC32C_T0, _CRC32C_T1, _CRC32C_T2, _CRC32C_T3
    crc = 0xFFFFFFFF
    n = len(data)
    n4 = n & ~3
    for w, in struct.iter_unpack("<I", memoryview(data)[:n4]):
        crc ^= w
        crc = t3[crc & 0xFF] ^ t2[(crc >> 8) & 0xFF] ^ t1[(crc >> 16) & 0xFF] ^ t0[crc >> 24]
    for b in data[n4:]:
        crc = (crc >> 8) ^ t0[(crc ^ b) & 0xFF]
    return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF


def webrtc_available():
    return bool(_LIBCRYPTO and _LIBSSL)


def _global_ipv6_addresses():
    addresses = []
    try:
        rows = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6, socket.SOCK_DGRAM)
    except OSError:
        return addresses
    for row in rows:
        try:
            ip = ipaddress.ip_address(row[4][0].split("%", 1)[0])
        except ValueError:
            continue
        if ip.is_global and str(ip) not in addresses:
            addresses.append(str(ip))
    return addresses[:4]


class WebRTCPeer:
    """Zero-dependency WebRTC DataChannel peer (ICE/STUN + OpenSSL DTLS 1.2 + SCTP/DCEP) for browser UDP hole punching."""
    SCTP_MTU = 1160
    SCTP_ARWND = 1024 * 1024  # 1 MB receive window: sustains 5-10+ MB/s over 5G/WAN (80-150ms RTT) without overflowing 8 MB UDP SO_RCVBUF
    SCTP_MAX_RETRANSMITS = 8

    def __init__(self, server, peer_token, need_stun=True):
        if not _LIBCRYPTO or not _LIBSSL:
            raise OSError("当前环境不支持内置 DTLS")
        self.server = server
        self.peer_token = peer_token
        self.diag_id = secrets.token_hex(4)
        self.diag_events = []
        self._diag_keys = set()
        self.diag_started = time.monotonic()
        self._diag("创建 UDP socket")
        self.sock = UdpTurbo.create_socket()
        self.sock.bind(("0.0.0.0", 0))
        self.local_port = self.sock.getsockname()[1]
        self._diag(f"PC UDP 端口 {self.local_port}")
        self.ipv6_addresses = _global_ipv6_addresses()
        self.sock6 = None
        self.local_port6 = 0
        if self.ipv6_addresses:
            try:
                self.sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
                    try:
                        self.sock6.setsockopt(socket.SOL_SOCKET, option, 8 * 1024 * 1024)
                    except OSError:
                        pass
                try:
                    self.sock6.bind(("::", self.local_port))
                except OSError:
                    self.sock6.bind(("::", 0))
                self.local_port6 = self.sock6.getsockname()[1]
                self.sockets = [self.sock, self.sock6]
                self._diag(f"PC IPv6 UDP 端口 {self.local_port6}，{len(self.ipv6_addresses)} 个公网候选")
            except OSError:
                if self.sock6:
                    self.sock6.close()
                self.sock6 = None
                self.sockets = [self.sock]
        else:
            self.sockets = [self.sock]
        self.srflx = stun_discover(self.sock, timeout=0.65) if need_stun else None
        self._diag(f"STUN 公网映射成功 {self.srflx[0]}:{self.srflx[1]}" if self.srflx else "STUN 未获得公网映射")
        self.local_ufrag = secrets.token_hex(4)
        self.local_pwd = secrets.token_hex(12)
        self.remote_ufrag = ""
        self.remote_pwd = ""
        self.remote_candidates = []
        self._stun_checks = {}
        self.peer_addr = None
        self.dtls_started = False
        self.closed = False
        self._failure = None

        key = generate_private_key()
        cert_der = self_signed_certificate(key, "landrop-webrtc", 30)
        key_der = key.private_bytes()
        self.fingerprint = ":".join(f"{b:02X}" for b in hashlib.sha256(cert_der).digest())

        self.ctx = _LIBSSL.SSL_CTX_new(_LIBSSL.DTLS_server_method())
        _LIBSSL.SSL_CTX_use_certificate_ASN1(self.ctx, len(cert_der), cert_der)
        _LIBSSL.SSL_CTX_use_PrivateKey_ASN1(408, self.ctx, key_der, len(key_der))
        _LIBSSL.SSL_CTX_set_tlsext_use_srtp(self.ctx, b"SRTP_AES128_CM_SHA1_80")
        self.ssl = _LIBSSL.SSL_new(self.ctx)
        _LIBSSL.SSL_set_options(self.ssl, 0x00001000)
        _LIBSSL.SSL_ctrl(self.ssl, 17, 1220, None)
        self.rbio = _LIBCRYPTO.BIO_new(_LIBCRYPTO.BIO_s_mem())
        self.wbio = _LIBCRYPTO.BIO_new(_LIBCRYPTO.BIO_s_mem())
        _LIBSSL.SSL_set_bio(self.ssl, self.rbio, self.wbio)
        _LIBSSL.SSL_set_accept_state(self.ssl)

        self.lock = threading.Lock()
        self._tx_msg_lock = threading.Lock()
        self._wbuf = ctypes.create_string_buffer(65536)
        self.local_vtag = secrets.randbits(31) or 1
        self.peer_vtag = 0
        self.local_tsn = secrets.randbits(31)
        self.peer_cum_tsn = 0
        self.ooo_tsns: dict[int, tuple[int, int, int, int, bytes]] = {}
        self.frag_buf = bytearray()
        self.src_port = 5000
        self.dst_port = 5000
        self.dc_sid = 0
        self.tx_sseq = 0
        self.inflight = {}
        self.peer_arwnd = 256 * 1024
        self.cwnd = 16.0
        self.ssthresh = 160.0
        self._last_cc_drop = 0.0
        self.srtt = 0.03
        self._unacked_data = 0
        self._dup_tsns = []
        self._down_cancel = set()
        self._write_q = queue.Queue()
        self.tx_cond = threading.Condition(self.lock)
        self.dc_open = threading.Event()
        self.created_at = time.monotonic()
        self.last_active = self.created_at
        threading.Thread(target=self._disk_loop, daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()

    def _diag(self, message, key=None):
        if key is not None:
            if key in self._diag_keys:
                return
            self._diag_keys.add(key)
        event = f"PC {self.diag_id} +{time.monotonic() - self.diag_started:.2f}s {message}"
        self.diag_events.append(event)
        if len(self.diag_events) > 160:
            del self.diag_events[:80]
        dlog("WEBRTC-DIAG", event)

    def _disk_loop(self):
        while True:
            item = self._write_q.get()
            try:
                if item is None:
                    return
                job, writer, offset, payload = item
                if job.state != BUSY or job.web_writer is not writer:
                    continue
                writer.write_at(offset, payload)
                book = self.server.book
                with book.lock:
                    if offset not in job.web_chunks:
                        job.web_chunks.add(offset)
                        job.done += len(payload)
                        job.advance(len(payload))
            except Exception as exc:
                # noinspection PyBroadException
                try:
                    self.server.book.fail(item[0], exc)
                except Exception:
                    pass
            finally:
                self._write_q.task_done()

    def add_candidate(self, cand_str):
        match = re.search(r"candidate:\S+\s+\d+\s+udp\s+\d+\s+([0-9A-Fa-f:.]+)\s+(\d+)", cand_str, re.I)
        if match:
            try:
                ip = ipaddress.ip_address(match.group(1))
                port = int(match.group(2))
            except ValueError:
                ip = None
                port = 0
            if ip is not None and not ip.is_link_local and 0 < port < 65536:
                addr = (str(ip), port)
                with self.lock:
                    if addr not in self.remote_candidates:
                        self.remote_candidates.append(addr)
                        self._diag(f"手机候选 {cand_str[:240]}", key=("candidate", addr))
                self._send_stun_check(addr)
                return
        self._diag(f"未支持的手机候选格式 {cand_str[:240]}", key=("unsupported-candidate", cand_str))

    def handle_offer(self, offer_sdp):
        m_u = re.search(r"a=ice-ufrag:(\S+)", offer_sdp)
        m_p = re.search(r"a=ice-pwd:(\S+)", offer_sdp)
        if m_u:
            self.remote_ufrag = m_u.group(1)
        if m_p:
            self.remote_pwd = m_p.group(1)
        for line in offer_sdp.splitlines():
            if "candidate:" in line:
                self.add_candidate(line)
        m_mid = re.search(r"a=mid:(\S+)", offer_sdp)
        mid = m_mid.group(1) if m_mid else "0"

        ips = [ip for ip in local_addresses() if ip and ip != "127.0.0.1"]
        if not ips:
            ips = ["127.0.0.1"]
        cands = []
        for idx, ip in enumerate(ips, 1):
            cands.append(f"a=candidate:{idx} 1 UDP {2122260223 - idx} {ip} {self.local_port} typ host")
        for idx, ip in enumerate(self.ipv6_addresses, len(cands) + 1):
            cands.append(f"a=candidate:{idx} 1 UDP {2122260223 - idx} {ip} {self.local_port6} typ host")
        if self.srflx:
            sip, sport = self.srflx
            cands.append(f"a=candidate:99 1 UDP 1686052607 {sip} {sport} typ srflx raddr 0.0.0.0 rport {self.local_port}")

        lines = [
            "v=0",
            "o=- 1 1 IN IP4 127.0.0.1",
            "s=-",
            "t=0 0",
            f"a=group:BUNDLE {mid}",
            "m=application 9 UDP/DTLS/SCTP webrtc-datachannel",
            "c=IN IP4 0.0.0.0",
            f"a=mid:{mid}",
            f"a=ice-ufrag:{self.local_ufrag}",
            f"a=ice-pwd:{self.local_pwd}",
            f"a=fingerprint:sha-256 {self.fingerprint}",
            "a=setup:passive",
            "a=sctp-port:5000",
            "a=max-message-size:262144",
            *cands,
            "a=end-of-candidates",
            "",
        ]
        return "\r\n".join(lines)

    def _send_packet(self, packet, addr):
        sock = self.sock6 if ipaddress.ip_address(addr[0]).version == 6 else self.sock
        if sock is None:
            raise OSError("本机没有可用的 IPv6 socket")
        sock.sendto(packet, addr)

    def _send_stun_check(self, addr):
        if self.closed or not self.remote_ufrag or not self.remote_pwd:
            return
        txid = secrets.token_bytes(12)
        uname = f"{self.remote_ufrag}:{self.local_ufrag}".encode("utf-8")
        upad = uname + b"\x00" * ((-len(uname)) % 4)
        attr_user = struct.pack("!HH", 0x0006, len(uname)) + upad
        attr_prio = struct.pack("!HHI", 0x0024, 4, 1853824767)
        attr_ctrl = struct.pack("!HHQ", 0x8029, 8, 0x123456789ABCDEF0)
        body = attr_user + attr_prio + attr_ctrl
        hdr_hmac = struct.pack("!HHI12s", 0x0001, len(body) + 24, 0x2112A442, txid)
        mac = hmac.new(self.remote_pwd.encode("utf-8"), hdr_hmac + body, hashlib.sha1).digest()
        attr_mi = struct.pack("!HH20s", 0x0008, 20, mac)
        hdr_fp = struct.pack("!HHI12s", 0x0001, len(body) + 32, 0x2112A442, txid)
        fp = (zlib.crc32(hdr_fp + body + attr_mi) & 0xFFFFFFFF) ^ 0x5354554E
        attr_fp = struct.pack("!HHI", 0x8028, 4, fp)
        self._stun_checks[txid] = addr
        if len(self._stun_checks) > 768:
            for old_txid in list(self._stun_checks)[:256]:
                self._stun_checks.pop(old_txid, None)
        try:
            self._send_packet(hdr_fp + body + attr_mi + attr_fp, addr)
        except OSError:
            pass

    def _reply_stun(self, pkt, addr):
        msg_type, _, cookie = struct.unpack_from("!HHI", pkt, 0)
        if cookie != 0x2112A442:
            return
        ip, port = addr
        if msg_type == 0x0101:
            expected = self._stun_checks.pop(pkt[8:20], None)
            if expected != addr:
                self._diag(f"忽略非 ICE 的 STUN 响应 {ip}:{port}", key=("ignored-stun-response", addr))
                return
            self._diag(f"收到手机 STUN 成功响应 {ip}:{port}，UDP 出方向可达", key=("stun-response", addr))
            if not self.peer_addr:
                self.peer_addr = addr
            return
        if msg_type != 0x0001:
            return
        txid = pkt[8:20]
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.version == 6:
            packed = socket.inet_pton(socket.AF_INET6, ip)
            mask = struct.pack("!I", 0x2112A442) + txid
            ip_int = bytes(left ^ right for left, right in zip(packed, mask))
            attr_xor = struct.pack("!HHBBH", 0x0020, 20, 0, 2, port ^ 0x2112) + ip_int
        else:
            ip_int = struct.unpack("!I", socket.inet_aton(ip))[0]
            attr_xor = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, port ^ 0x2112, ip_int ^ 0x2112A442)
        hdr_hmac = struct.pack("!HHI12s", 0x0101, len(attr_xor) + 24, 0x2112A442, txid)
        mac = hmac.new(self.local_pwd.encode("utf-8"), hdr_hmac + attr_xor, hashlib.sha1).digest()
        attr_mi = struct.pack("!HH20s", 0x0008, 20, mac)
        hdr_fp = struct.pack("!HHI12s", 0x0101, len(attr_xor) + 32, 0x2112A442, txid)
        fp = (zlib.crc32(hdr_fp + attr_xor + attr_mi) & 0xFFFFFFFF) ^ 0x5354554E
        attr_fp = struct.pack("!HHI", 0x8028, 4, fp)
        try:
            self._send_packet(hdr_fp + attr_xor + attr_mi + attr_fp, addr)
            self._diag(f"收到手机 STUN Binding 请求 {ip}:{port}，UDP 入方向可达", key=("stun-request", addr))
        except OSError:
            pass
        if not self.dtls_started:
            self.peer_addr = addr
        if addr not in self.remote_candidates:
            with self.lock:
                if addr not in self.remote_candidates:
                    self.remote_candidates.append(addr)

    def _flush_wbio_locked(self):
        if self.closed or not self.peer_addr or not self.wbio:
            return
        buf = self._wbuf
        while True:
            pending = _LIBCRYPTO.BIO_ctrl(self.wbio, 10, 0, None)
            if pending <= 0:
                break
            n = _LIBCRYPTO.BIO_read(self.wbio, buf, min(65536, pending))
            if n <= 0:
                break
            raw = buf.raw[:n]
            pos = 0
            batch = bytearray()
            while pos + 13 <= len(raw):
                rlen = struct.unpack_from("!H", raw, pos + 11)[0]
                rec = raw[pos : pos + 13 + rlen]
                pos += 13 + rlen
                if batch and len(batch) + len(rec) > 1280:
                    try:
                        self._send_packet(bytes(batch), self.peer_addr)
                    except OSError:
                        pass
                    batch.clear()
                batch.extend(rec)
            if pos < len(raw):
                batch.extend(raw[pos:])
            if batch:
                try:
                    self._send_packet(bytes(batch), self.peer_addr)
                except OSError:
                    pass

    def _send_sctp_locked(self, chunks):
        if self.closed or not self.ssl:
            return
        hdr0 = struct.pack("!HHII", self.src_port, self.dst_port, self.peer_vtag, 0) + chunks
        c = _crc32c(hdr0)
        pkt = struct.pack("!HHI", self.src_port, self.dst_port, self.peer_vtag) + struct.pack("<I", c) + chunks
        _LIBSSL.SSL_write(self.ssl, pkt, len(pkt))
        self._flush_wbio_locked()

    @staticmethod
    def _make_chunk(ctype, cflags, body):
        clen = 4 + len(body)
        pad = b"\x00" * ((-clen) % 4)
        return struct.pack("!BBH", ctype, cflags, clen) + body + pad

    def _build_sack_locked(self):
        gaps = []
        if self.ooo_tsns:
            offsets = sorted(((t - self.peer_cum_tsn) & 0xFFFFFFFF) for t in self.ooo_tsns)
            offsets = [o for o in offsets if 0 < o < 65536]
            for o in offsets:
                if not gaps or o > gaps[-1][1] + 1:
                    gaps.append([o, o])
                else:
                    gaps[-1][1] = o
                if len(gaps) >= 240:
                    break
        dups = self._dup_tsns[:16]
        self._dup_tsns.clear()
        gap_bytes = b"".join(struct.pack("!HH", s, e) for s, e in gaps)
        dup_bytes = b"".join(struct.pack("!I", d) for d in dups)
        sack_body = struct.pack("!IIHH", self.peer_cum_tsn, self.SCTP_ARWND, len(gaps), len(dups)) + gap_bytes + dup_bytes
        return self._make_chunk(3, 0, sack_body)

    def _deliver_ordered_locked(self, sid, _sseq, ppid, cflags, udata):
        if ppid == 50 and udata and udata[0] == 0x03:
            self.dc_sid = sid
            tsn = self.local_tsn
            self.local_tsn = (self.local_tsn + 1) & 0xFFFFFFFF
            seq0 = self.tx_sseq
            self.tx_sseq = (self.tx_sseq + 1) & 0xFFFF
            dbody = struct.pack("!IHHI", tsn, sid, seq0, 50) + b"\x02"
            dc_ack = self._make_chunk(0, 0x03, dbody)
            self.inflight[tsn] = [dc_ack, time.monotonic(), 0, False, 0]
            self._unacked_data = 0
            self._send_sctp_locked(self._build_sack_locked() + dc_ack)
            self.dc_open.set()
            self._diag("DataChannel 已打开，P2P 可用")
            dlog("WEBRTC", f"dc_open peer={self.peer_token[:12]} addr={self.peer_addr}")
            return

        if cflags & 0x02:
            self.frag_buf.clear()
        self.frag_buf.extend(udata)
        if cflags & 0x01:
            full = bytes(self.frag_buf)
            self.frag_buf.clear()
            if ppid in (51, 56):
                self._dispatch_json_msg(full.decode("utf-8", "replace"))
            elif ppid in (53, 57):
                self._handle_binary_msg(full)

    def _handle_binary_msg(self, full):
        if len(full) <= 24:
            return
        job_id = full[:16].hex()
        offset, = struct.unpack_from("!Q", full, 16)
        payload = full[24:]
        book = self.server.book
        with book.lock:
            job = book.items.get((self.peer_token, job_id))
            if not job or job.state != BUSY or job.web_writer is None or job.route_note != "网页 WebRTC P2P 直连":
                return
            writer = job.web_writer
        self._write_q.put((job, writer, offset, payload))

    def cancel_download(self, job_id):
        self._down_cancel.add(job_id)

    def _dispatch_json_msg(self, text):
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            return
        if msg.get("cmd") == "up_start":
            self._handle_json_msg(text, send_locked=True)
        else:
            threading.Thread(target=self._handle_json_msg, args=(text, False), daemon=True).start()

    def _handle_json_msg(self, text, send_locked=False):
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            return
        cmd = msg.get("cmd")
        job_id = str(msg.get("id", ""))
        book = self.server.book
        try:
            job = book.get(self.peer_token, job_id)
        except ValueError:
            return
        if cmd == "up_start" and not job.outgoing:
            try:
                with book.lock:
                    if job.state in (WAIT, READY):
                        book.verify_rows(job, job.rows)
                        job.state = BUSY
                        job.route_note = "网页 WebRTC P2P 直连"
                        job.start_meter()
                        job.web_temp = tempfile.TemporaryDirectory(dir=book.folder, prefix=".receiving-")
                        job.web_writer = ChunkFileWriter(job.web_temp.name, job.rows, job.total)
                        job.web_chunks = set()
                if not send_locked:
                    self.send_json({"ev": "up_ready", "id": job_id})
                else:
                    threading.Thread(target=self.send_json, args=({"ev": "up_ready", "id": job_id},), daemon=True).start()
            except Exception as exc:
                dlog("WEBRTC", f"up_start err job={job_id[:8]}: {exc}")
                book.fail(job, exc)
                threading.Thread(target=self.send_json, args=({"ev": "up_error", "id": job_id, "error": str(exc)},), daemon=True).start()
        elif cmd == "up_finish" and not job.outgoing and job.route_note == "网页 WebRTC P2P 直连":
            try:
                self._write_q.join()
                with book.lock:
                    if job.state != BUSY or job.web_writer is None or job.web_temp is None:
                        raise ValueError("上传状态无效")
                    writer, temp = job.web_writer, job.web_temp
                    if writer.written_bytes != job.total:
                        raise ConnectionError("WebRTC 分片不完整")
                writer.close()
                book.publish_temp(job, temp.name)
                dlog("WEBRTC", f"up_done name={job.name!r} total={job.total} speed={job.speed()/1e6:.2f} MB/s")
                self.send_json({"ev": "up_done", "id": job_id})
            except Exception as exc:
                dlog("WEBRTC", f"up_finish err name={job.name!r}: {exc}")
                self._diag(f"P2P 上传未完成，准备回退：{exc}")
                if isinstance(exc, (ConnectionError, ValueError)):
                    book.reset_web_upload(job)
                else:
                    book.fail(job, exc)
                self.send_json({"ev": "up_error", "id": job_id, "error": str(exc)})
            finally:
                with book.lock:
                    book.cleanup_web(job)
        elif cmd == "down_cancel" and job.outgoing:
            self._down_cancel.add(job.id)
        elif cmd == "down_start" and job.outgoing and (not job.folder or job.total <= AUTO_ACCEPT_MAX):
            self._down_cancel.discard(job.id)
            try:
                allowed = [WAIT, READY, DONE]
                book.transition(job, allowed, BUSY)
                job.route_note = "网页 WebRTC P2P 直连"
                job.start_meter()
                jid_bytes = bytes.fromhex(job.id)
                offset = 0
                if job.folder:
                    zbuf = io.BytesIO()
                    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_STORED) as archive:
                        for (relative, size), path in zip(job.rows, job.sources):
                            job.check()
                            if size is None:
                                archive.writestr(relative + "/", b"")
                                continue
                            info = zipfile.ZipInfo.from_file(path, relative, strict_timestamps=False)
                            if info.file_size != size:
                                raise ValueError("文件大小已改变：" + relative)
                            with path.open("rb") as fsrc, archive.open(info, "w") as fdst:
                                copy_stream(fsrc, fdst)
                    zraw = zbuf.getvalue()
                    zlen = len(zraw)
                    while offset < zlen and not self.closed and job.id not in self._down_cancel:
                        job.check()
                        block = zraw[offset : offset + 32768]
                        self.send_message(jid_bytes + struct.pack("!Q", offset) + block, binary=True)
                        offset += len(block)
                        job.done = min(job.total, int(job.total * offset / max(zlen, 1)))
                        job.advance(len(block))
                else:
                    with job.path.open("rb") as src:
                        if os.fstat(src.fileno()).st_size != job.total:
                            raise ValueError("文件大小已改变")
                        while offset < job.total and not self.closed and job.id not in self._down_cancel:
                            job.check()
                            block = src.read(min(32768, job.total - offset))
                            if not block:
                                raise ConnectionError("读取文件中断")
                            self.send_message(jid_bytes + struct.pack("!Q", offset) + block, binary=True)
                            offset += len(block)
                            job.done = offset
                            job.advance(len(block))
                if job.id in self._down_cancel:
                    self._down_cancel.discard(job.id)
                    with book.lock:
                        if job.state == BUSY:
                            job.state = READY
                            job.progress_floor = max(job.progress_floor, job.done)
                            job.done = 0
                    dlog("WEBRTC", f"down_fallback name={job.name!r} -> HTTP")
                    return
                self.flush_outbound(20)
                book.transition(job, [BUSY], DONE)
                dlog("WEBRTC", f"down_done name={job.name!r} total={job.total} speed={job.speed()/1e6:.2f} MB/s")
                self.send_json({"ev": "down_done", "id": job.id, "name": job.name})
            except Exception as exc:
                dlog("WEBRTC", f"down_err name={job.name!r}: {exc}")
                book.fail(job, exc)
                self.send_json({"ev": "down_error", "id": job.id, "error": str(exc)})

    def _on_sctp_locked(self, pkt):
        if len(pkt) < 12:
            return
        src_p, dst_p, _ = struct.unpack_from("!HHI", pkt, 0)
        self.dst_port = src_p
        self.src_port = dst_p
        pos = 12
        saw_data = False
        while pos + 4 <= len(pkt):
            ctype, cflags, clen = struct.unpack_from("!BBH", pkt, pos)
            if clen < 4 or pos + clen > len(pkt):
                break
            body = pkt[pos + 4 : pos + clen]
            pos += (clen + 3) & ~3

            if ctype == 1 and len(body) >= 16:  # INIT
                init_tag, peer_arwnd, _, _, init_tsn = struct.unpack_from("!IIHHI", body, 0)
                self.peer_vtag = init_tag
                self.peer_arwnd = max(16384, peer_arwnd)
                self.peer_cum_tsn = (init_tsn - 1) & 0xFFFFFFFF
                cookie_param = struct.pack("!HH8s", 7, 12, b"WEBRTC01")
                ack_body = struct.pack("!IIHHI", self.local_vtag, self.SCTP_ARWND, 16, 16, self.local_tsn) + cookie_param
                self._send_sctp_locked(self._make_chunk(2, 0, ack_body))
            elif ctype == 10:  # COOKIE_ECHO
                self._send_sctp_locked(self._make_chunk(11, 0, b""))
            elif ctype == 4:  # HEARTBEAT
                self._send_sctp_locked(self._make_chunk(5, 0, body))
            elif ctype == 0 and len(body) >= 12:  # DATA
                saw_data = True
                tsn, sid, sseq, ppid = struct.unpack_from("!IHHI", body, 0)
                udata = body[12:]
                diff = (tsn - self.peer_cum_tsn) & 0xFFFFFFFF
                if diff == 1:
                    self.peer_cum_tsn = tsn
                    self._deliver_ordered_locked(sid, sseq, ppid, cflags, udata)
                    while True:
                        nxt = (self.peer_cum_tsn + 1) & 0xFFFFFFFF
                        item = self.ooo_tsns.pop(nxt, None)
                        if item is None:
                            break
                        self.peer_cum_tsn = nxt
                        self._deliver_ordered_locked(*item)
                elif 0 < diff < 0x80000000:
                    if tsn not in self.ooo_tsns:
                        self.ooo_tsns[tsn] = (sid, sseq, ppid, cflags, udata)
                    elif len(self._dup_tsns) < 16:
                        self._dup_tsns.append(tsn)
                elif len(self._dup_tsns) < 16:
                    self._dup_tsns.append(tsn)
            elif ctype == 3 and len(body) >= 12:  # SACK
                cum_ack, peer_arwnd, ngaps, _ = struct.unpack_from("!IIHH", body, 0)
                self.peer_arwnd = peer_arwnd
                now = time.monotonic()
                acked = [t for t in self.inflight if ((cum_ack - t) & 0xFFFFFFFF) < 0x80000000]
                for t in acked:
                    entry = self.inflight.pop(t, None)
                    if entry and entry[2] == 0:
                        sample = max(0.005, min(1.0, now - entry[1]))
                        self.srtt = 0.85 * self.srtt + 0.15 * sample
                    if self.cwnd < self.ssthresh:
                        self.cwnd = min(768.0, self.cwnd + 1.0)
                    else:
                        self.cwnd = min(768.0, self.cwnd + 1.0 / max(1.0, self.cwnd))
                for entry in self.inflight.values():
                    entry[3] = False
                if ngaps > 0 and self.inflight:
                    gpos = 12
                    max_gap_end = 0
                    gap_ranges = []
                    for _ in range(ngaps):
                        if gpos + 4 <= len(body):
                            gs, ge = struct.unpack_from("!HH", body, gpos)
                            gpos += 4
                            gap_ranges.append((gs, ge))
                            if ge > max_gap_end:
                                max_gap_end = ge
                    fast_min = max(0.025, self.srtt * 0.7)
                    resent = 0
                    for t, entry in list(self.inflight.items()):
                        off = (t - cum_ack) & 0xFFFFFFFF
                        if 0 < off <= max_gap_end:
                            in_gap = any(gs <= off <= ge for gs, ge in gap_ranges)
                            entry[3] = in_gap
                            if not in_gap:
                                entry[4] += 1
                                if (entry[4] >= 2 or now - entry[1] >= fast_min) and resent < 16:
                                    entry[1] = now
                                    entry[2] += 1
                                    entry[4] = 0
                                    self._send_sctp_locked(entry[0])
                                    resent += 1
                    if resent > 0 and now - self._last_cc_drop >= max(0.08, self.srtt):
                        self._last_cc_drop = now
                        self.ssthresh = max(12.0, self.cwnd * 0.65)
                        self.cwnd = max(8.0, self.ssthresh)
                self.tx_cond.notify_all()
        if saw_data:
            self._unacked_data += 1
            if self._unacked_data >= 4 or self._dup_tsns or self.ooo_tsns:
                self._unacked_data = 0
                self._send_sctp_locked(self._build_sack_locked())

    def send_json(self, obj):
        self.send_message(json.dumps(obj, ensure_ascii=False), binary=False)

    def send_message(self, data, binary=True):
        raw = data if isinstance(data, (bytes, bytearray, memoryview)) else str(data).encode("utf-8")
        ppid = 53 if binary else 51
        if not raw:
            raw = b"\x00"
            ppid = 57 if binary else 56
        n = len(raw)
        mtu = self.SCTP_MTU
        parts = [bytes(raw[i : i + mtu]) for i in range(0, n, mtu)]
        with self._tx_msg_lock:
            with self.lock:
                sseq = self.tx_sseq
                self.tx_sseq = (self.tx_sseq + 1) & 0xFFFF
                for idx, part in enumerate(parts):
                    while not self.closed and self._failure is None:
                        win = max(6, min(int(self.cwnd), (self.peer_arwnd // mtu) - 4))
                        if len(self.inflight) < win:
                            break
                        self._retransmit_expired_locked()
                        self.tx_cond.wait(0.005)
                    if self.closed or self._failure is not None:
                        return
                    cflags = (0x02 if idx == 0 else 0) | (0x01 if idx == len(parts) - 1 else 0)
                    tsn = self.local_tsn
                    self.local_tsn = (self.local_tsn + 1) & 0xFFFFFFFF
                    dbody = struct.pack("!IHHI", tsn, self.dc_sid, sseq, ppid) + part
                    chunk = self._make_chunk(0, cflags, dbody)
                    self.inflight[tsn] = [chunk, time.monotonic(), 0, False, 0]
                    self._send_sctp_locked(chunk)

    def flush_outbound(self, timeout=15):
        deadline = time.monotonic() + timeout
        with self.lock:
            while self.inflight and time.monotonic() < deadline and not self.closed and self._failure is None:
                self._retransmit_expired_locked()
                self.tx_cond.wait(0.01)
            if self._failure is not None:
                raise ConnectionError(str(self._failure))
            if self.inflight:
                if self.closed:
                    raise ConnectionError("WebRTC 连接已关闭，数据尚未全部确认")
                raise TimeoutError("WebRTC 数据发送确认超时")

    def _retransmit_expired_locked(self):
        now = time.monotonic()
        rto = max(0.15, min(1.0, self.srtt * 2.2))
        renege_rto = max(0.9, rto * 3.0)
        resent = 0
        for tsn, entry in list(self.inflight.items()):
            if entry[2] >= self.SCTP_MAX_RETRANSMITS:
                self._failure = ConnectionError(f"WebRTC 对端无响应，TSN {tsn} 已超过 {self.SCTP_MAX_RETRANSMITS} 次重传上限")
                self.inflight.clear()
                self.tx_cond.notify_all()
                threading.Thread(target=self.close, daemon=True).start()
                return
            age = now - entry[1]
            if (not entry[3] and age >= rto) or (entry[3] and age >= renege_rto):
                entry[1] = now
                entry[2] += 1
                entry[3] = False
                entry[4] = 0
                self._send_sctp_locked(entry[0])
                resent += 1
                if resent >= 16:
                    break
        if resent > 0 and now - self._last_cc_drop >= max(0.15, self.srtt):
            self._last_cc_drop = now
            self.ssthresh = max(10.0, self.cwnd * 0.5)
            self.cwnd = max(6.0, self.ssthresh)

    def _loop(self):
        for sock in self.sockets:
            sock.setblocking(False)
        rbuf = ctypes.create_string_buffer(65536)
        last_punch = 0.0
        last_dtls_to = 0.0
        spray_round = 0
        while not self.closed:
            try:
                rlist, _, _ = select.select(self.sockets, [], [], 0.01)
            except (OSError, ValueError):
                break
            for active_socket in rlist:
                while not self.closed:
                    try:
                        pkt, addr = active_socket.recvfrom(65536)
                        addr = addr[:2]
                    except BlockingIOError:
                        break
                    except OSError:
                        return
                    if not pkt:
                        continue
                    self.last_active = time.monotonic()
                    b0 = pkt[0]
                    if b0 in (0, 1) and len(pkt) >= 20:
                        self._reply_stun(pkt, addr)
                    elif 20 <= b0 <= 63:
                        if not self.dtls_started:
                            self._diag(f"收到 DTLS 数据包 {addr[0]}:{addr[1]}，开始加密握手")
                        self.dtls_started = True
                        with self.lock:
                            if self.closed or not self.ssl:
                                return
                            self.peer_addr = addr
                            _LIBCRYPTO.BIO_write(self.rbio, pkt, len(pkt))
                            if not _LIBSSL.SSL_is_init_finished(self.ssl):
                                _LIBSSL.SSL_do_handshake(self.ssl)
                                if _LIBSSL.SSL_is_init_finished(self.ssl):
                                    self._diag("DTLS 加密握手完成")
                                self._flush_wbio_locked()
                            while _LIBSSL.SSL_is_init_finished(self.ssl):
                                n = _LIBSSL.SSL_read(self.ssl, rbuf, 65536)
                                if n <= 0:
                                    break
                                self._on_sctp_locked(rbuf.raw[:n])
                            self._flush_wbio_locked()
            if self._unacked_data > 0 and not self.closed:
                with self.lock:
                    if self._unacked_data > 0 and not self.closed and self.ssl:
                        self._unacked_data = 0
                        self._send_sctp_locked(self._build_sack_locked())
            now = time.monotonic()
            if not self.dtls_started and now - last_punch >= 0.14:
                last_punch = now
                with self.lock:
                    cands = list(self.remote_candidates)
                for c in cands:
                    self._send_stun_check(c)
                if now - self.created_at >= 0.45 and spray_round < 16:
                    spray_round += 1
                    deltas = (1, -1, 2, -2, 3, -3, 4, -4, 5, 6, 7, 8)
                    for cip, cpt in cands:
                        try:
                            if ipaddress.ip_address(cip).version == 4 and not ipaddress.ip_address(cip).is_private:
                                for d in deltas:
                                    np = cpt + d
                                    if 1024 <= np < 65536:
                                        self._send_stun_check((cip, np))
                        except ValueError:
                            pass
            elif self.dtls_started and now - last_dtls_to >= 0.50:
                last_dtls_to = now
                with self.lock:
                    if not self.closed and self.ssl and not _LIBSSL.SSL_is_init_finished(self.ssl) and now - self.last_active >= 0.55:
                        _LIBSSL.SSL_ctrl(self.ssl, 74, 0, None)
                        self._flush_wbio_locked()
            with self.lock:
                if self.inflight:
                    self._retransmit_expired_locked()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.tx_cond.notify_all()
            ssl_ptr, ctx_ptr = self.ssl, self.ctx
            self.ssl = self.ctx = self.rbio = self.wbio = None
        self._write_q.put(None)
        for sock in self.sockets:
            try:
                sock.close()
            except OSError:
                pass
        if ssl_ptr and _LIBSSL:
            _LIBSSL.SSL_free(ssl_ptr)
        if ctx_ptr and _LIBSSL:
            _LIBSSL.SSL_CTX_free(ctx_ptr)