"""内置零依赖 WebRTC DataChannel 引擎（ICE/STUN + OpenSSL DTLS 1.2 + RFC 4960 SCTP/DCEP）。"""

import ctypes
import datetime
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
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import zipfile
import zlib

from .config import AUTO_ACCEPT_MAX, BLOCK, BUSY, DONE, READY, WAIT, dlog, ec, hashes, local_addresses, serialization, x509
from .storage import ChunkFileWriter
from .transport_lan import UdpTurbo, stun_discover


def _init_dtls_bindings():
    try:
        dll_dir = Path(sys.executable).parent / "DLLs"
        c_candidates = sorted(dll_dir.glob("libcrypto*.dll")) if dll_dir.is_dir() else []
        s_candidates = sorted(dll_dir.glob("libssl*.dll")) if dll_dir.is_dir() else []
        crypto = ctypes.CDLL(str(c_candidates[0])) if c_candidates else ctypes.CDLL("libcrypto-3.dll")
        ssl_lib = ctypes.CDLL(str(s_candidates[0])) if s_candidates else ctypes.CDLL("libssl-3.dll")
        P, I, L, C = ctypes.c_void_p, ctypes.c_int, ctypes.c_long, ctypes.c_char_p
        ssl_lib.DTLS_server_method.restype = P
        ssl_lib.SSL_CTX_new.argtypes = [P]; ssl_lib.SSL_CTX_new.restype = P
        ssl_lib.SSL_CTX_free.argtypes = [P]
        ssl_lib.SSL_CTX_use_certificate_ASN1.argtypes = [P, I, C]; ssl_lib.SSL_CTX_use_certificate_ASN1.restype = I
        ssl_lib.SSL_CTX_use_PrivateKey_ASN1.argtypes = [I, P, C, L]; ssl_lib.SSL_CTX_use_PrivateKey_ASN1.restype = I
        ssl_lib.SSL_CTX_set_tlsext_use_srtp.argtypes = [P, C]; ssl_lib.SSL_CTX_set_tlsext_use_srtp.restype = I
        ssl_lib.SSL_new.argtypes = [P]; ssl_lib.SSL_new.restype = P
        ssl_lib.SSL_free.argtypes = [P]
        ssl_lib.SSL_set_bio.argtypes = [P, P, P]
        ssl_lib.SSL_set_accept_state.argtypes = [P]
        ssl_lib.SSL_do_handshake.argtypes = [P]; ssl_lib.SSL_do_handshake.restype = I
        ssl_lib.SSL_read.argtypes = [P, C, I]; ssl_lib.SSL_read.restype = I
        ssl_lib.SSL_write.argtypes = [P, C, I]; ssl_lib.SSL_write.restype = I
        ssl_lib.SSL_is_init_finished.argtypes = [P]; ssl_lib.SSL_is_init_finished.restype = I
        ssl_lib.SSL_ctrl.argtypes = [P, I, L, P]; ssl_lib.SSL_ctrl.restype = L
        ssl_lib.SSL_set_options.argtypes = [P, ctypes.c_uint64]; ssl_lib.SSL_set_options.restype = ctypes.c_uint64
        crypto.BIO_s_mem.restype = P
        crypto.BIO_new.argtypes = [P]; crypto.BIO_new.restype = P
        crypto.BIO_write.argtypes = [P, C, I]; crypto.BIO_write.restype = I
        crypto.BIO_read.argtypes = [P, C, I]; crypto.BIO_read.restype = I
        crypto.BIO_ctrl.argtypes = [P, I, L, P]; crypto.BIO_ctrl.restype = L
        return crypto, ssl_lib
    except Exception:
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


class WebRTCPeer:
    """Zero-dependency WebRTC DataChannel peer (ICE/STUN + OpenSSL DTLS 1.2 + SCTP/DCEP) for browser UDP hole punching."""
    SCTP_MTU = 1160
    SCTP_ARWND = 1024 * 1024  # 1 MB receive window: sustains 5-10+ MB/s over 5G/WAN (80-150ms RTT) without overflowing 8 MB UDP SO_RCVBUF

    def __init__(self, server, peer_token, need_stun=True):
        if not _LIBCRYPTO or not _LIBSSL:
            raise OSError("当前环境不支持内置 DTLS")
        self.server = server
        self.peer_token = peer_token
        self.sock = UdpTurbo._socket()
        self.sock.bind(("0.0.0.0", 0))
        self.local_port = self.sock.getsockname()[1]
        self.srflx = stun_discover(self.sock, timeout=0.65) if need_stun else None
        self.local_ufrag = secrets.token_hex(4)
        self.local_pwd = secrets.token_hex(12)
        self.remote_ufrag = ""
        self.remote_pwd = ""
        self.remote_candidates = []
        self.peer_addr = None
        self.dtls_started = False
        self.closed = False

        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        subj = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "landrop-webrtc")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subj)
            .issuer_name(subj)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .sign(key, hashes.SHA256())
        )
        cert_der = cert.public_bytes(serialization.Encoding.DER)
        key_der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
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
        self.ooo_tsns = {}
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
                try:
                    self.server.book.fail(item[0], exc)
                except Exception:
                    pass
            finally:
                self._write_q.task_done()

    def add_candidate(self, cand_str):
        m = re.search(r"candidate:\S+\s+\d+\s+udp\s+\d+\s+([0-9.]+)\s+(\d+)", cand_str, re.I)
        if m:
            ip, pt = m.group(1), int(m.group(2))
            if 0 < pt < 65536:
                addr = (ip, pt)
                with self.lock:
                    if addr not in self.remote_candidates:
                        self.remote_candidates.append(addr)
                self._send_stun_check(addr)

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
        try:
            self.sock.sendto(hdr_fp + body + attr_mi + attr_fp, addr)
        except OSError:
            pass

    def _reply_stun(self, pkt, addr):
        msg_type, _, cookie = struct.unpack_from("!HHI", pkt, 0)
        if cookie != 0x2112A442:
            return
        if msg_type == 0x0101:
            if not self.peer_addr:
                self.peer_addr = addr
            return
        if msg_type != 0x0001:
            return
        txid = pkt[8:20]
        ip, port = addr
        ip_int = struct.unpack("!I", socket.inet_aton(ip))[0]
        attr_xor = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, port ^ 0x2112, ip_int ^ 0x2112A442)
        hdr_hmac = struct.pack("!HHI12s", 0x0101, len(attr_xor) + 24, 0x2112A442, txid)
        mac = hmac.new(self.local_pwd.encode("utf-8"), hdr_hmac + attr_xor, hashlib.sha1).digest()
        attr_mi = struct.pack("!HH20s", 0x0008, 20, mac)
        hdr_fp = struct.pack("!HHI12s", 0x0101, len(attr_xor) + 32, 0x2112A442, txid)
        fp = (zlib.crc32(hdr_fp + attr_xor + attr_mi) & 0xFFFFFFFF) ^ 0x5354554E
        attr_fp = struct.pack("!HHI", 0x8028, 4, fp)
        try:
            self.sock.sendto(hdr_fp + attr_xor + attr_mi + attr_fp, addr)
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
                        self.sock.sendto(bytes(batch), self.peer_addr)
                    except OSError:
                        pass
                    batch.clear()
                batch.extend(rec)
            if pos < len(raw):
                batch.extend(raw[pos:])
            if batch:
                try:
                    self.sock.sendto(bytes(batch), self.peer_addr)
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

    def _deliver_ordered_locked(self, sid, sseq, ppid, cflags, udata):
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
            if not job or job.state != BUSY or job.web_writer is None:
                return
            writer = job.web_writer
        self._write_q.put((job, writer, offset, payload))

    def _dispatch_json_msg(self, text):
        try:
            msg = json.loads(text)
        except Exception:
            return
        if msg.get("cmd") == "up_start":
            self._handle_json_msg(text, send_locked=True)
        else:
            threading.Thread(target=self._handle_json_msg, args=(text, False), daemon=True).start()

    def _handle_json_msg(self, text, send_locked=False):
        try:
            msg = json.loads(text)
        except Exception:
            return
        cmd = msg.get("cmd")
        job_id = str(msg.get("id", ""))
        book = self.server.book
        try:
            job = book.get(self.peer_token, job_id)
        except Exception:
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
        elif cmd == "up_finish" and not job.outgoing:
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
                                shutil.copyfileobj(fsrc, fdst, BLOCK)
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
                if 0 < diff < 0x80000000:
                    if tsn not in self.ooo_tsns:
                        self.ooo_tsns[tsn] = (sid, sseq, ppid, cflags, udata)
                        while True:
                            nxt = (self.peer_cum_tsn + 1) & 0xFFFFFFFF
                            item = self.ooo_tsns.pop(nxt, None)
                            if item is None:
                                break
                            self.peer_cum_tsn = nxt
                            self._deliver_ordered_locked(*item)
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
                    while not self.closed:
                        win = max(6, min(int(self.cwnd), (self.peer_arwnd // mtu) - 4))
                        if len(self.inflight) < win:
                            break
                        self._retransmit_expired_locked()
                        self.tx_cond.wait(0.005)
                    if self.closed:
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
            while self.inflight and time.monotonic() < deadline and not self.closed:
                self._retransmit_expired_locked()
                self.tx_cond.wait(0.01)

    def _retransmit_expired_locked(self):
        now = time.monotonic()
        rto = max(0.15, min(1.0, self.srtt * 2.2))
        renege_rto = max(0.9, rto * 3.0)
        resent = 0
        for _, entry in list(self.inflight.items()):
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
        self.sock.setblocking(False)
        rbuf = ctypes.create_string_buffer(65536)
        last_punch = 0.0
        last_dtls_to = 0.0
        spray_round = 0
        while not self.closed:
            try:
                rlist, _, _ = select.select([self.sock], [], [], 0.01)
            except (OSError, ValueError):
                break
            while rlist and not self.closed:
                try:
                    pkt, addr = self.sock.recvfrom(65536)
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
                    self.dtls_started = True
                    with self.lock:
                        if self.closed or not self.ssl:
                            return
                        self.peer_addr = addr
                        _LIBCRYPTO.BIO_write(self.rbio, pkt, len(pkt))
                        if not _LIBSSL.SSL_is_init_finished(self.ssl):
                            _LIBSSL.SSL_do_handshake(self.ssl)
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
                            if not ipaddress.ip_address(cip).is_private:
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
        try:
            self._write_q.put(None)
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        if ssl_ptr and _LIBSSL:
            _LIBSSL.SSL_free(ssl_ptr)
        if ctx_ptr and _LIBSSL:
            _LIBSSL.SSL_CTX_free(ctx_ptr)
