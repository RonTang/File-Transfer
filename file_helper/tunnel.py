"""公网临时 HTTPS 隧道（优先同目录 cloudflared，无则回退内置 ssh.exe）。"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from .config import APP_DIR, dlog


def _kill_proc(proc):
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(2)
    except Exception:
        try:
            proc.kill()
            proc.wait(1)
        except Exception:
            pass


def find_cloudflared():
    """Auto-detect cloudflared in the app's directory (or PATH); return None if absent."""
    names = (
        ("cloudflared.exe", "cloudflared-windows-amd64.exe", "cloudflared-windows-386.exe", "cloudflared-windows-arm64.exe")
        if sys.platform == "win32"
        else ("cloudflared",)
    )
    try:
        for name in names:
            cand = APP_DIR / name
            if cand.is_file():
                return str(cand)
    except Exception:
        pass
    return shutil.which("cloudflared")


def _launch_cloudflared_tunnel(cf_bin, local_port, timeout=18):
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        [cf_bin, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{int(local_port)}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    url_box = [None]
    ready = threading.Event()
    logs = []

    def reader():
        try:
            for line in proc.stdout:
                s = line.strip()
                if s:
                    if len(logs) < 40:
                        logs.append(s)
                    if any(k in s for k in ("Registered tunnel", "ERR", "WRN", "trycloudflare.com")):
                        dlog("CF", s[:200])
                m = re.search(r"https://([a-z0-9-]+\.trycloudflare\.com)", line)
                if m and url_box[0] is None:
                    url_box[0] = m.group(1)
                    ready.set()
        except Exception:
            pass
        finally:
            ready.set()

    threading.Thread(target=reader, daemon=True).start()
    ready.wait(timeout)
    if not url_box[0]:
        _kill_proc(proc)
        tail = logs[-1] if logs else "Cloudflare 隧道超时"
        raise OSError(f"Cloudflare 隧道建立失败：{tail[:120]}")
    return proc, url_box[0]


def _launch_ssh_tunnel(local_port, timeout=22):
    """Use system built-in OpenSSH client (ssh.exe) to open a zero-install public HTTPS tunnel."""
    ssh_bin = shutil.which("ssh")
    if not ssh_bin and sys.platform == "win32":
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if cand.is_file():
            ssh_bin = str(cand)
    if not ssh_bin:
        raise FileNotFoundError("未找到系统自带的 ssh 客户端")
    null_file = "NUL" if sys.platform == "win32" else "/dev/null"
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    base_opts = [
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={null_file}",
        "-o", "ServerAliveInterval=25",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=10",
        "-o", "GSSAPIAuthentication=no",
    ]
    askpass = None
    env = os.environ.copy()
    try:
        if sys.platform == "win32":
            tf = tempfile.NamedTemporaryFile("w", suffix=".bat", prefix="lan-ssh-", delete=False)
            tf.write("@echo.\n")
            tf.close()
            askpass = tf.name
        else:
            tf = tempfile.NamedTemporaryFile("w", suffix=".sh", prefix="lan-ssh-", delete=False)
            tf.write("#!/bin/sh\necho\n")
            tf.close()
            os.chmod(tf.name, 0o700)
            askpass = tf.name
        env["SSH_ASKPASS"] = askpass
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "none"

        pinggy_opts = [
            "-o", "PubkeyAuthentication=no",
            "-o", "IdentitiesOnly=yes",
            "-o", "PreferredAuthentications=password,keyboard-interactive,none",
        ]
        providers = [
            (
                [ssh_bin, *base_opts, "-R", f"80:127.0.0.1:{int(local_port)}", "nokey@localhost.run"],
                r"https://([a-z0-9.-]+\.lhr\.life)",
                None,
                min(12, timeout),
            ),
            (
                [ssh_bin, "-p", "443", *base_opts, *pinggy_opts,
                 "-R0:127.0.0.1:" + str(int(local_port)), "x:pass@a.pinggy.io"],
                r"https://([a-z0-9.-]+\.(?:pinggy-free\.link|free\.pinggy\.net|pinggy\.link))",
                env,
                max(18, timeout),
            ),
        ]
        last_err = "请检查外网连接"
        for cmd, pattern, p_env, wait_s in providers:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=flags, env=p_env,
            )
            url_box = [None]
            ready = threading.Event()
            logs = []

            def reader(p=proc, pat=pattern, ub=url_box, r=ready, lg=logs):
                try:
                    for line in p.stdout:
                        if len(lg) < 40 and line.strip():
                            lg.append(line.strip())
                        m = re.search(pat, line)
                        if m and ub[0] is None:
                            ub[0] = m.group(1)
                            r.set()
                except Exception:
                    pass
                finally:
                    r.set()

            threading.Thread(target=reader, daemon=True).start()
            ready.wait(wait_s)
            if url_box[0]:
                return proc, url_box[0]
            _kill_proc(proc)
            if logs:
                last_err = logs[-1]
        raise OSError(f"未能建立远程公网隧道：{last_err[:120]}")
    finally:
        if askpass:
            try:
                os.unlink(askpass)
            except OSError:
                pass


class RemoteBridge:
    """Manages HTTPS tunnel (prefers local cloudflared if present, otherwise built-in OpenSSH) + WebRTC P2P."""
    def __init__(self, server):
        self.server = server
        self.lock = threading.Lock()
        self.web_proc = None
        self.web_url = ""
        self.tunnel_kind = ""

    def start_web_tunnel(self):
        with self.lock:
            if self.web_proc and self.web_proc.poll() is None and self.web_url:
                return self.web_url
            self.stop_web_tunnel_locked()
        proc = host = None
        kind = ""
        cf_bin = find_cloudflared()
        dlog("TUNNEL", f"start_web_tunnel port={self.server.server_port} cf_bin={cf_bin!r}")
        if cf_bin:
            try:
                proc, host = _launch_cloudflared_tunnel(cf_bin, self.server.server_port)
                kind = "Cloudflare"
            except Exception as exc:
                dlog("TUNNEL", f"cloudflared failed, falling back to ssh: {exc}")
                proc = host = None
        if not host:
            proc, host = _launch_ssh_tunnel(self.server.server_port)
            kind = "内置 SSH"
        url = f"https://{host}{self.server.prefix}/"
        dlog("TUNNEL", f"ready kind={kind} url={url}")
        with self.lock:
            self.web_proc = proc
            self.web_url = url
            self.tunnel_kind = kind
        threading.Thread(target=self._refresh_public_ip, daemon=True).start()
        return url

    def _refresh_public_ip(self):
        try:
            from .transport_lan import UdpTurbo, stun_discover
            with UdpTurbo._socket() as sock:
                sock.bind(("0.0.0.0", 0))
                res = stun_discover(sock, timeout=1.2)
                if res and res[0]:
                    self.server.public_ip = res[0]
                    dlog("TUNNEL", f"local public_ip={res[0]}")
        except Exception:
            pass

    def stop_web_tunnel_locked(self):
        proc = self.web_proc
        self.web_proc = None
        self.web_url = ""
        self.tunnel_kind = ""
        _kill_proc(proc)

    def stop_web_tunnel(self):
        with self.lock:
            self.stop_web_tunnel_locked()

    def close(self):
        self.stop_web_tunnel()
