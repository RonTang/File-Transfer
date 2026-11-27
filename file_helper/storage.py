"""本机证书身份、传输条目模型、清单校验与线程安全随机偏移磁盘读写。"""

import bisect
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import stat
import struct
import tempfile
import threading
import time
import zlib

from .config import (
    AUTO_ACCEPT_MAX,
    BLOCK,
    BUSY,
    CANCEL,
    DATA_BLOCK,
    DONE,
    DRAFT,
    FAIL,
    MAX_ENTRIES,
    NO,
    READY,
    WAIT,
    encode_json,
    is_image_name,
    should_try_compress,
)
from .mini_crypto import generate_private_key, load_pem_private_key, pem_block, self_signed_certificate

SIDE_FLAG = 1 << 31


def public_bytes(key):
    return key.public_bytes()


def device_id(key):
    return hashlib.sha256(public_bytes(key)).hexdigest()


def check_component(name):
    if (
        not isinstance(name, str)
        or not name
        or name.endswith((".", " "))
        or len(name.encode("utf-16-le")) > 510
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or re.fullmatch(
            r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|(?:COM|LPT)[1-9¹²³])",
            name.split(".")[0].rstrip(),
            re.I,
        )
    ):
        raise ValueError("含有无法在接收端还原的文件名")


def _utf16_length(value):
    return len(value.encode("utf-16-le")) // 2


def _truncate_utf16(value, limit):
    result = []
    used = 0
    for char in value:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > limit:
            break
        result.append(char)
        used += width
    return "".join(result)


def _safe_component(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = "_"
    stem, suffix = os.path.splitext(name)
    suffix_units = _utf16_length(suffix)
    if suffix and suffix_units < 128:
        name = _truncate_utf16(stem, 255 - suffix_units) + suffix
    else:
        name = _truncate_utf16(name, 255)
    if re.fullmatch(
        r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|(?:COM|LPT)[1-9¹²³])",
        name.split(".")[0].rstrip(),
        re.I,
    ):
        name = "_" + name
    return name


def normalize_manifest(rows):
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_ENTRIES:
        raise ValueError("文件清单无效")
    normalized = []
    translated = {}
    directories = set()
    used = set()
    for entry in rows:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("文件条目无效")
        relative, size = entry
        if not isinstance(relative, str) or len(relative) > 32767:
            raise ValueError("目录路径无效")
        if size is not None and (type(size) is not int or not 0 <= size < 2**63):
            raise ValueError("文件大小无效")
        original = relative
        if original in translated:
            if size is None and original in directories:
                continue
            if size is None or original in directories:
                raise ValueError("同一路径不能同时是文件和目录")
        parent_original, _, _ = original.rpartition("/")
        if parent_original:
            if parent_original not in directories:
                raise ValueError("文件清单缺少目录")
            parent = translated[parent_original]
        else:
            parent = ""
        safe_name = _safe_component(relative.rsplit("/", 1)[-1])
        candidate = parent + "/" + safe_name if parent else safe_name
        number = 1
        while candidate.casefold() in used:
            number += 1
            stem, suffix = os.path.splitext(safe_name)
            tag = f" ({number})"
            candidate_stem = _truncate_utf16(stem, 255 - _utf16_length(tag) - _utf16_length(suffix))
            renamed = candidate_stem + tag + suffix
            candidate = parent + "/" + renamed if parent else renamed
        translated[original] = candidate
        used.add(candidate.casefold())
        if size is None:
            directories.add(original)
        normalized.append([candidate, size])
    return normalized


def scan_roots(paths, check=None):
    entries, sources, used = [], [], set()

    def visit(path, relative):
        if check:
            check()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == getattr(
            stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003
        ):
            raise ValueError(f"请移除符号链接或目录联接：{path.name}")
        folder = stat.S_ISDIR(info.st_mode)
        if not folder and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"无法发送：{path.name}")
        check_component(relative[-1])
        entries.append(["/".join(relative), None if folder else info.st_size])
        sources.append(path)
        if len(entries) > MAX_ENTRIES:
            raise ValueError("本批条目过多，请分批发送")
        if folder:
            for child in sorted(path.iterdir(), key=lambda p: p.name.casefold()):
                visit(child, relative + (child.name,))

    for root_path in paths:
        name = root_path.name
        check_component(name)
        count = 1
        while name.casefold() in used:
            count += 1
            name = f"{root_path.stem} ({count}){root_path.suffix}"
        used.add(name.casefold())
        visit(root_path, (name,))
    return entries, sources


def inspect_manifest(rows):
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_ENTRIES:
        raise ValueError("文件清单无效")
    known, roots = {}, []
    files = total = 0
    for entry in rows:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("文件条目无效")
        relative, size = entry
        if not isinstance(relative, str) or len(relative) > 32767:
            raise ValueError("目录路径无效")
        parts = relative.split("/")
        for name in parts:
            check_component(name)
        key = relative.casefold()
        if key in known or (len(parts) > 1 and known.get(key.rpartition("/")[0]) is not True):
            raise ValueError("文件清单包含重复路径或缺少目录")
        known[key] = size is None
        if len(parts) == 1:
            roots.append(relative)
        if size is not None:
            if type(size) is not int or not 0 <= size < 2**63:
                raise ValueError("文件大小无效")
            files += 1
            total += size
    return roots, files, total


def manifest_info(rows):
    roots, count, total = inspect_manifest(rows)
    if len(roots) != 1:
        raise ValueError("每个传输项目应包含一个文件或文件夹")
    return dict(
        name=roots[0],
        folder=rows[0][1] is None,
        count=count,
        total=total,
        digest=hashlib.sha256(encode_json(rows)).hexdigest(),
    )


class Identity:
    def __init__(self, directory):
        directory.mkdir(exist_ok=True)
        pem = directory / "本机身份.pem"
        if not pem.exists():
            key = generate_private_key()
            cert = self_signed_certificate(key, "LAN File Transfer", 3650)
            blob = key.private_pem() + pem_block(cert, "CERTIFICATE")
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
                tmp.write(blob)
                temp = Path(tmp.name)
            try:
                try:
                    os.link(temp, pem)
                except FileExistsError:
                    pass
                except OSError:
                    try:
                        with pem.open("xb") as out:
                            out.write(blob)
                    except FileExistsError:
                        pass
            finally:
                temp.unlink(missing_ok=True)
        self.key = load_pem_private_key(pem.read_bytes())
        self.id = device_id(self.key.public_key())
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(pem))


class BlockWriter:
    """Uncompressed blocks stay raw. Sample occasionally on incompressible input."""
    def __init__(self, conn, job):
        self.conn, self.job = conn, job
        self.skip = 0 if should_try_compress(job.name, job.total) or job.folder else 10**9

    def write(self, block):
        payload = block
        if self.skip:
            self.skip -= 1
        elif len(block) >= 4096:
            sample = memoryview(block)[:32768]
            if len(zlib.compress(sample, 1)) < len(sample) * 0.85:
                packed = zlib.compress(block, 1)
                if len(packed) < len(block) * 0.9:
                    payload = packed
            if payload is block:
                self.skip = 7
        lane = self.job.lane
        seq = lane.try_block(payload) if lane else None
        if seq is None:
            self.conn.sendall(struct.pack("!II", len(block), len(payload)) + payload)
        else:
            self.conn.sendall(struct.pack("!III", len(block) | SIDE_FLAG, len(payload), seq))
        self.job.wire_bytes += 8 + len(payload)


class BlockReader:
    def __init__(self, stream, job):
        self.stream, self.job = stream, job
        self.remaining = job.total
        self.buffer = memoryview(b"")

    def read(self, size):
        if not self.buffer:
            if self.remaining <= 0:
                return b""
            header = self.stream.read(8)
            if len(header) != 8:
                raise ConnectionError("文件传输中断")
            logical, length = struct.unpack("!II", header)
            direct = bool(logical & SIDE_FLAG)
            logical &= ~SIDE_FLAG
            if not 0 < length <= logical <= min(DATA_BLOCK, self.remaining):
                raise ValueError("数据块大小无效")
            if direct:
                seq = self.stream.read(4)
                if len(seq) != 4 or self.job.lane is None:
                    raise ValueError("缺少已协商的直连通道")
                payload = self.job.lane.take(struct.unpack("!I", seq)[0], length)
            else:
                payload = self.stream.read(length)
                if self.job.route_note == "Wi-Fi Direct":
                    self.job.route_note = "局域网 · 已续传"
            if len(payload) != length:
                raise ConnectionError("数据块不完整")
            if length != logical:
                decoder = zlib.decompressobj()
                try:
                    payload = decoder.decompress(payload, logical + 1)
                except zlib.error as exc:
                    raise ValueError("压缩数据无效") from exc
                if len(payload) != logical or not decoder.eof or decoder.unused_data:
                    raise ValueError("数据块校验失败")
            self.remaining -= logical
            self.job.wire_bytes += length + 8
            self.buffer = memoryview(payload)
        part, self.buffer = self.buffer[:size], self.buffer[size:]
        return part


class ChunkFileWriter:
    """Thread-safe random-offset writer across the linear byte stream of a file or folder."""
    def __init__(self, temp_dir, rows, total):
        self.root = Path(temp_dir)
        self.total = total
        self.files = []
        self.starts = []
        self.handles = OrderedDict()
        self.lock = threading.Lock()
        self.written_ranges = set()
        self.written_bytes = 0
        cursor = 0
        for relative, size in rows:
            path = self.root.joinpath(*relative.split("/"))
            if size is None:
                path.mkdir()
                continue
            with path.open("xb") as f:
                if size > 0:
                    f.truncate(size)
            if size > 0:
                self.starts.append(cursor)
                self.files.append((cursor, cursor + size, path))
                cursor += size
        if cursor != total:
            raise ValueError("文件总大小与清单不一致")

    def _handle(self, idx):
        fh = self.handles.get(idx)
        if fh is not None:
            self.handles.move_to_end(idx)
            return fh
        if len(self.handles) >= 8:
            _, old = self.handles.popitem(last=False)
            old.close()
        fh = self.files[idx][2].open("r+b")
        self.handles[idx] = fh
        return fh

    def write_at(self, offset, data):
        length = len(data)
        if not length:
            return
        if offset < 0 or offset + length > self.total:
            raise ValueError("写入数据块超出文件范围")
        with self.lock:
            idx = bisect.bisect_right(self.starts, offset) - 1
            pos = 0
            view = memoryview(data)
            while pos < length:
                f_start, f_end, _ = self.files[idx]
                f_off = offset + pos - f_start
                take = min(length - pos, f_end - (offset + pos))
                fh = self._handle(idx)
                fh.seek(f_off)
                fh.write(view[pos:pos + take])
                pos += take
                idx += 1
            self.written_bytes += length

    def close(self):
        with self.lock:
            for fh in self.handles.values():
                try:
                    fh.close()
                except OSError:
                    pass
            self.handles.clear()


# noinspection PyClassHasNoInit
@dataclass
class Item:
    peer: str
    id: str
    name: str
    folder: bool
    outgoing: bool
    state: str
    total: int = 0
    count: int = 0
    digest: str = ""
    mode: str = ""
    path: Path | None = None
    rows: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    done: int = 0
    progress_floor: int = 0
    error: str = ""
    created: float = field(default_factory=time.monotonic)
    created_wall: float = field(default_factory=time.time)
    started: float = 0.0
    last_byte: float = 0.0
    transferred: int = 0
    samples: tuple = ()
    connection: object = field(default=None, repr=False)
    reconcile_until: float = 0.0
    wire_bytes: int = 0
    lane: object = field(default=None, repr=False)
    route_note: str = "局域网"
    direct_bytes: int = 0
    clip_kind: str = ""
    auto_copy: bool = False
    preview_text: str = ""
    parallel_send: object = field(default=None, repr=False)
    parallel_recv: object = field(default=None, repr=False)
    web_writer: object = field(default=None, repr=False)
    web_temp: object = field(default=None, repr=False)
    web_chunks: set = field(default_factory=set, repr=False)
    web_partial: dict = field(default_factory=dict, repr=False)
    web_chunk_size: int = 0
    rtc_chunk_seq: int = -1
    rtc_chunk_data: bytearray = field(default_factory=bytearray, repr=False)
    download_stamp: tuple = ()

    def mark_clip(self, kind):
        ext = Path(self.name).suffix.lower()
        if not self.folder and ((kind == "text" and ext == ".txt") or (kind == "image" and is_image_name(self.name))):
            self.clip_kind = kind

    def is_image(self):
        return not self.folder and (
            self.clip_kind == "image" or (is_image_name(self.name) and self.total <= AUTO_ACCEPT_MAX)
        )

    def is_auto_accept(self):
        return self.clip_kind in ("text", "image") or self.total <= AUTO_ACCEPT_MAX

    def load_preview_text(self):
        if self.clip_kind != "text":
            return ""
        if self.preview_text:
            return self.preview_text
        if self.path and (self.outgoing or self.state == DONE) and self.total <= 65536:
            try:
                p = Path(self.path)
                if p.is_file():
                    self.preview_text = p.read_bytes().decode("utf-8-sig", errors="replace")[:4096]
            except OSError:
                pass
        return self.preview_text

    def check(self):
        if self.state == CANCEL:
            raise InterruptedError("传输已取消")

    def start_meter(self):
        self.started = time.monotonic()
        self.samples = ((self.started, 0),)

    def advance(self, count):
        now = time.monotonic()
        self.transferred += count
        self.last_byte = now
        if now - self.samples[-1][0] >= 0.25:
            self.samples = (*self.samples[-8:], (now, self.transferred))

    def speed(self):
        if not self.started or not self.transferred:
            return 0
        if self.state == DONE:
            return int(self.transferred / max(0.001, self.last_byte - self.started))
        now = time.monotonic()
        if self.state != BUSY or now - self.last_byte >= 6:
            return 0
        since, before = next((p for p in self.samples if p[0] >= now - 4), self.samples[-1])
        if now - self.started < 0.25:
            return 0
        if now - since < 0.15:
            since, before = self.samples[0]
        return int(max(0, self.transferred - before) / max(0.001, now - since))

    def show_done(self):
        self.progress_floor = max(self.done, self.progress_floor)
        return self.progress_floor

    def summary(self):
        return dict(
            id=self.id,
            name=self.name,
            folder=self.folder,
            total=self.total,
            count=self.count,
            digest=self.digest,
        )

    def view(self):
        return dict(
            self.summary(),
            outgoing=self.outgoing,
            state=self.state,
            done=self.show_done(),
            error=self.error,
            speed=self.speed(),
            clip=self.clip_kind,
            text=self.load_preview_text(),
            is_image=self.is_image(),
            auto=self.is_auto_accept(),
            ts=int(self.created_wall),
        )


class Transfers:
    def __init__(self, folder):
        self.folder = folder
        self.lock = threading.RLock()
        self.items = {}

    def list(self, peer):
        with self.lock:
            return [j for j in self.items.values() if j.peer == peer]

    def get(self, peer, job_id):
        with self.lock:
            job = self.items.get((peer, job_id))
            if job is None:
                raise ValueError("找不到这个传输项目")
            return job

    def draft(self, peer, path):
        with self.lock:
            job = Item(peer, secrets.token_hex(16), path.name, path.is_dir(), True, DRAFT, path=path)
            self.items[peer, job.id] = job
            return job

    def transition(self, job, expected, state):
        with self.lock:
            if job.state not in expected:
                raise ValueError("项目状态已改变，请刷新后重试")
            job.state = state

    @staticmethod
    def cleanup_web(job):
        writer = job.web_writer
        temp = job.web_temp
        job.web_writer = None
        job.web_temp = None
        job.web_chunks.clear()
        job.web_partial.clear()
        job.rtc_chunk_data.clear()
        job.web_chunk_size = 0
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        if temp is not None:
            try:
                temp.cleanup()
            except OSError:
                pass

    def reset_web_upload(self, job):
        """Reset an interrupted WebRTC upload cleanly back to READY so HTTP fallback can retry seamlessly."""
        with self.lock:
            if job.outgoing or job.state in (DONE, NO, CANCEL):
                return
            self.cleanup_web(job)
            job.progress_floor = max(job.progress_floor, job.done)
            job.done = 0
            job.transferred = 0
            job.started = 0.0
            job.error = ""
            job.state = READY

    def open_chunks(self, job, width, remote):
        with self.lock:
            if not 0 < width <= 2 * DATA_BLOCK:
                raise ValueError("分片大小无效")
            if job.state == BUSY and job.web_writer is not None and not job.web_chunk_size:
                self.reset_web_upload(job)
            if job.state == READY:
                self.verify_rows(job, job.rows)
                temp = tempfile.TemporaryDirectory(dir=self.folder, prefix=".receiving-")
                try:
                    writer = ChunkFileWriter(temp.name, job.rows, job.total)
                except Exception:
                    temp.cleanup()
                    raise
                job.web_writer, job.web_temp = writer, temp
                job.web_chunk_size = width
                job.route_note = "公网并发上传" if remote else "局域网并发上传"
                job.start_meter()
                job.state = BUSY
            if job.state != BUSY or job.web_chunk_size != width or job.web_writer is None:
                raise ValueError("上传状态已改变")

    def commit_chunk(self, job, seq, data, streamed=False):
        with self.lock:
            width = job.web_chunk_size
            offset = seq * width
            if job.state != BUSY or not width or job.web_writer is None:
                raise ValueError("上传状态已改变")
            if not 0 <= offset < job.total or len(data) != min(width, job.total - offset):
                raise ValueError("分片范围与清单不一致")
            partial = job.web_partial.pop(seq, 0)
            if seq not in job.web_chunks:
                try:
                    job.web_writer.write_at(offset, data)
                except OSError as exc:
                    self.fail(job, exc)
                    raise
                job.web_chunks.add(seq)
                job.done += len(data) - partial if streamed else len(data)
                if not streamed:
                    job.advance(len(data))

    def finish_chunks(self, job):
        with self.lock:
            if job.state == DONE:
                return
            if job.state != BUSY or not job.web_chunk_size:
                raise ValueError("上传状态已改变")
            if job.done != job.total or job.web_writer.written_bytes != job.total:
                raise ValueError("仍有分片未收到")
            try:
                job.web_writer.close()
                self.publish_temp(job, job.web_temp.name)
            except OSError as exc:
                self.fail(job, exc)
                raise
            finally:
                self.cleanup_web(job)

    def fail(self, job, exc):
        with self.lock:
            if job.state not in (DONE, NO, CANCEL):
                job.state, job.error = FAIL, str(exc) or "连接中断"
                job.reconcile_until = time.monotonic() + 60
                if job.parallel_send:
                    job.parallel_send.abort()
                if job.parallel_recv:
                    job.parallel_recv.abort()
                self.cleanup_web(job)

    def cancel(self, job):
        with self.lock:
            if job.state in (DONE, NO, CANCEL):
                return
            job.state, job.error = CANCEL, ""
            job.reconcile_until = time.monotonic() + 60
            if job.lane:
                job.lane.stop_io()
            if job.parallel_send:
                job.parallel_send.abort()
            if job.parallel_recv:
                job.parallel_recv.abort()
            self.cleanup_web(job)
            if job.connection is not None:
                try:
                    job.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    @contextmanager
    def stream(self, job, conn):
        with self.lock:
            job.check()
            previous = job.connection
            job.connection = conn
        try:
            yield
        finally:
            with self.lock:
                job.connection = previous

    def prepare(self, job):
        with self.lock:
            if job.state != DRAFT:
                return
            job.state = "整理中"
        try:
            rows, sources = scan_roots([job.path], job.check)
            info = manifest_info(rows)
            with self.lock:
                job.check()
                job.rows, job.sources = rows, sources
                job.digest, job.count, job.total = info["digest"], info["count"], info["total"]
                job.created = time.monotonic()
                if job.clip_kind == "text":
                    job.load_preview_text()
                job.state = READY if (job.peer.startswith("web-") and job.is_auto_accept()) else WAIT
        except (OSError, ValueError, RecursionError) as exc:
            self.fail(job, exc)

    def incoming(self, peer, info, mode, rows=None):
        check_component(info["name"])
        if (
            not re.fullmatch("[0-9a-f]{32}", info["id"])
            or not re.fullmatch("[0-9a-f]{64}", info["digest"])
            or type(info["total"]) is not int
            or not 0 <= info["total"] < 2**63
            or type(info["count"]) is not int
            or not 0 <= info["count"] <= MAX_ENTRIES
            or type(info["folder"]) is not bool
        ):
            raise ValueError("传输信息不完整")
        with self.lock:
            key = (peer, info["id"])
            if key in self.items:
                job = self.items[key]
                if job.outgoing or job.summary() != info:
                    raise ValueError("传输编号冲突")
                return job
            if sum(j.state == WAIT for j in self.list(peer)) >= 250:
                raise ValueError("待确认的项目太多")
            job = Item(peer=peer, outgoing=False, state=WAIT, mode=mode, rows=rows or [], **info)
            self.items[key] = job
            return job

    def verify_rows(self, job, rows):
        info = manifest_info(rows)
        if any(v != getattr(job, k) for k, v in info.items()):
            raise ValueError("文件清单与已同意的项目不一致")
        self.folder.mkdir(exist_ok=True)
        if job.total > shutil.disk_usage(self.folder).free:
            raise ValueError("接收磁盘空间不足")

    def publish_temp(self, job, temp):
        with self.lock:
            job.check()
            source = Path(temp) / job.name
            target = self.folder / job.name
            number = 1
            while True:
                if not os.path.lexists(target):
                    try:
                        source.rename(target)
                        break
                    except FileExistsError:
                        pass
                number += 1
                stem, ext = (job.name, "") if job.folder else (source.stem, source.suffix)
                target = self.folder / f"{stem} ({number}){ext}"
            job.path = target
            job.state = DONE

    def save_with_writer(self, job, rows, receive_fn, finish=lambda: None, verified=False):
        if not verified:
            self.verify_rows(job, rows)
        with tempfile.TemporaryDirectory(dir=self.folder, prefix=".receiving-") as temp:
            writer = ChunkFileWriter(temp, rows, job.total)
            try:
                receive_fn(writer)
            finally:
                writer.close()
            if writer.written_bytes != job.total:
                raise ConnectionError("文件接收不完整")
            finish()
            self.publish_temp(job, temp)

    def save(self, job, rows, read, finish=lambda: None, verified=False):
        if not verified:
            self.verify_rows(job, rows)
        job.start_meter()
        with tempfile.TemporaryDirectory(dir=self.folder, prefix=".receiving-") as temp:
            for relative, size in rows:
                job.check()
                path = Path(temp).joinpath(*relative.split("/"))
                if size is None:
                    path.mkdir()
                    continue
                with path.open("xb") as stream:
                    remaining = size
                    while remaining:
                        job.check()
                        block = read(min(remaining, DATA_BLOCK))
                        if not block:
                            raise ConnectionError("文件传输中断")
                        stream.write(block)
                        remaining -= len(block)
                        job.done += len(block)
                        job.advance(len(block))
            finish()
            self.publish_temp(job, temp)

    @staticmethod
    def write_files(job, write, block_size=BLOCK):
        job.start_meter()
        pending = bytearray()

        def emit(output_block):
            write(output_block)
            job.done += len(output_block)
            job.advance(len(output_block))

        for (name, size), path in zip(job.rows, job.sources):
            job.check()
            if size is None:
                continue
            with path.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != size:
                    raise ValueError("文件大小已改变：" + name)
                remaining = size
                while remaining:
                    job.check()
                    block = stream.read(min(remaining, block_size))
                    if not block:
                        raise ConnectionError("文件读取中断：" + name)
                    remaining -= len(block)
                    if pending and len(pending) + len(block) > block_size:
                        emit(pending)
                        pending.clear()
                    if len(block) == block_size:
                        emit(block)
                    else:
                        pending.extend(block)
        if pending:
            emit(pending)
