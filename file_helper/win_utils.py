"""Windows 平台功能：Wi-Fi Direct、移动热点、系统图标、剪贴板、文件定位、超采样圆角与统一窗口栏。"""

import base64
import ctypes
import functools
import hmac
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import zlib

from .config import CHAT_BG, INK, MUTED, PAPER, SIDEBAR_BG, TEAL, TEAL_HOVER, tkwebui

RADIO_BOOTSTRAP = r"""$ErrorActionPreference = 'Stop'
$fx = [Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()
$meta = Join-Path $env:SystemRoot 'System32\WinMetadata'
$refs = @('System.dll','System.Core.dll','System.Windows.Forms.dll','System.Runtime.dll','System.Runtime.WindowsRuntime.dll','System.Runtime.InteropServices.WindowsRuntime.dll') | ForEach-Object { Join-Path $fx $_ }
$refs += @('Windows.Foundation','Windows.Devices','Windows.Security','Windows.Storage','Windows.Networking') | ForEach-Object { Join-Path $meta ($_+'.winmd') }
try {
    $src = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))
    $cmd = [Console]::ReadLine().Split(' ')
    $compiler = New-Object Microsoft.CSharp.CSharpCodeProvider
    $params = New-Object System.CodeDom.Compiler.CompilerParameters
    $params.GenerateInMemory = $true
    $params.ReferencedAssemblies.AddRange([string[]]$refs)
    $build = $compiler.CompileAssemblyFromSource($params,$src)
    if ($build.Errors.HasErrors) { throw ($build.Errors | Out-String) }
    $bridge = $build.CompiledAssembly.GetType('NearbyRadio',$true)
    if ($cmd[0] -eq 'compile') { [Console]::WriteLine('COMPILED') }
    else { $bridge::Run($cmd[0],$cmd[1],$cmd[2],$cmd[3]) }
} catch {
    [Console]::WriteLine('END '+$_.Exception.Message)
    exit 1
}
"""

RADIO_BRIDGE = r"""using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Windows.Devices.Enumeration;
using Windows.Devices.WiFiDirect;
using Windows.Security.Cryptography;

public sealed class NearbyRadio {
    readonly Control ui = new Control();
    readonly Dictionary<string, DeviceInformation> devices = new Dictionary<string, DeviceInformation>();
    readonly string[] props = { "System.Devices.WiFiDirect.InformationElements", "System.Devices.Aep.DeviceAddress" };
    WiFiDirectAdvertisementPublisher publisher;
    WiFiDirectConnectionListener listener;
    DeviceWatcher watcher;
    WiFiDirectDevice link;
    DeviceInformation counterpart;
    bool caller, busy, ended;
    string localTag, remoteTag;
    string[] peerAddresses;
    int seen, withIE;
    string phase="discover";

    static void Say(string msg) { Console.WriteLine(msg); Console.Out.Flush(); }
    static Task<T> Await<T>(Windows.Foundation.IAsyncOperation<T> op) {
        var done = new TaskCompletionSource<T>();
        op.Completed = (result,status) => {
            try { done.TrySetResult(result.GetResults()); }
            catch(Exception ex) { done.TrySetException(ex); }
        };
        return done.Task;
    }
    void Post(Action fn) {
        try { if (!ui.IsDisposed) ui.BeginInvoke(fn); } catch (InvalidOperationException) {}
    }
    void End(string why) {
        if (ended) return;
        ended = true;
        Say("END " + why);
        Application.ExitThread();
    }
    bool Match(DeviceInformation dev) {
        if (MatchAddress(dev)) return true;
        try {
            var ies=WiFiDirectInformationElement.CreateFromDeviceInformation(dev);
            if(ies.Count>0) withIE++;
            return ies.Any(e =>
                e.OuiType == 77 &&
                CryptographicBuffer.EncodeToHexString(e.Oui).Equals("02c17a",StringComparison.OrdinalIgnoreCase) &&
                CryptographicBuffer.EncodeToHexString(e.Value).Equals(remoteTag,StringComparison.OrdinalIgnoreCase));
        } catch { return false; }
    }
    void Consider(DeviceInformation dev) {
        if (ended || !Match(dev)) return;
        counterpart = dev;
        if (caller && !busy) Open(dev, null);
    }
    static string Address(DeviceInformation dev) {
        object addr;
        return dev.Properties.TryGetValue("System.Devices.Aep.DeviceAddress",out addr) ? Convert.ToString(addr) : "";
    }
    bool MatchAddress(DeviceInformation dev) {
        string addr=Address(dev).Replace(":","").Replace("-","").Trim();
        return addr.Length==12 && peerAddresses.Contains(addr,StringComparer.OrdinalIgnoreCase);
    }
    async void Incoming(WiFiDirectConnectionRequest req) {
        bool delegated = false;
        try {
            var dev = req.DeviceInformation;
            bool matched=MatchAddress(dev);
            for (int i=0; !matched && counterpart == null && !ended && i<24; ++i) await Task.Delay(125);
            if (ended || busy) return;
            if (!matched && (counterpart==null || !String.Equals(dev.Id,counterpart.Id,StringComparison.OrdinalIgnoreCase))) {
                var full = await Await(DeviceInformation.CreateFromIdAsync(dev.Id,props));
                var address = full == null ? "" : Address(full);
                if (String.IsNullOrEmpty(address) && full != null) {
                    full = await Await(DeviceInformation.CreateFromIdAsync(dev.Id,props,DeviceInformationKind.AssociationEndpoint));
                    address = full == null ? "" : Address(full);
                }
                if (!(full!=null && MatchAddress(full)) && (counterpart==null || String.IsNullOrEmpty(address) || !address.Equals(Address(counterpart),StringComparison.OrdinalIgnoreCase))) return;
            }
            if (ended || busy) return;
            delegated = true;
            Open(dev,req);
        } catch (Exception ex) { End(ex.GetType().Name); }
        finally { if (!delegated) req.Dispose(); }
    }
    async void Open(DeviceInformation dev, WiFiDirectConnectionRequest request) {
        busy = true;
        try {
            phase="pairing";
            var pairing = (counterpart ?? dev).Pairing;
            if (!pairing.IsPaired) {
                var result = await Await(pairing.PairAsync());
                if (result.Status != DevicePairingResultStatus.Paired && result.Status != DevicePairingResultStatus.AlreadyPaired) {
                    End("pairing-" + result.Status); return;
                }
            }
            if (ended) return;
            phase="opening";
            link = await Await(WiFiDirectDevice.FromIdAsync(dev.Id));
            if (link == null) { End("no-link"); return; }
            link.ConnectionStatusChanged += (s,a) => {
                if (s.ConnectionStatus == WiFiDirectConnectionStatus.Disconnected) Post(() => End("disconnected"));
            };
            for(int i=0;i<16 && !ended;++i) {
                foreach(var ep in link.GetConnectionEndpointPairs()) {
                    IPAddress near, far;
                    if(ep.LocalHostName != null && ep.RemoteHostName != null &&
                       IPAddress.TryParse(ep.LocalHostName.CanonicalName,out near) &&
                       IPAddress.TryParse(ep.RemoteHostName.CanonicalName,out far) &&
                       near.AddressFamily==AddressFamily.InterNetwork && far.AddressFamily==AddressFamily.InterNetwork) {
                        Say("LINK " + near + " " + far);
                        return;
                    }
                }
                await Task.Delay(200);
            }
            End("no-ipv4");
        } catch(Exception ex) { End(ex.GetType().Name); }
        finally { if(request!=null) request.Dispose(); }
    }
    void Start() {
        try {
            publisher = new WiFiDirectAdvertisementPublisher();
            publisher.StatusChanged += (s,a) => {
                if (a.Status == WiFiDirectAdvertisementPublisherStatus.Aborted) Post(() => End("radio-"+a.Error));
            };
            listener = new WiFiDirectConnectionListener();
            if(!caller) listener.ConnectionRequested += (s,a) => {
                var req=a.GetConnectionRequest();
                Post(()=>Incoming(req));
            };
            var ad=publisher.Advertisement;
            ad.ListenStateDiscoverability=WiFiDirectAdvertisementListenStateDiscoverability.Intensive;
            ad.IsAutonomousGroupOwnerEnabled=!caller;
            var tag=new WiFiDirectInformationElement();
            tag.Oui=CryptographicBuffer.DecodeFromHexString("02c17a");
            tag.OuiType=77;
            tag.Value=CryptographicBuffer.DecodeFromHexString(localTag);
            ad.InformationElements.Add(tag);
            var selector=WiFiDirectDevice.GetDeviceSelector(WiFiDirectDeviceSelectorType.AssociationEndpoint);
            watcher=DeviceInformation.CreateWatcher(selector, props);
            watcher.Added+=(s,d)=>Post(()=>{ seen++; devices[d.Id]=d; Consider(d); });
            watcher.Updated+=(s,u)=>Post(()=>{ DeviceInformation d; if(devices.TryGetValue(u.Id,out d)){d.Update(u);Consider(d);} });
            watcher.Removed+=(s,u)=>Post(()=>devices.Remove(u.Id));
            watcher.Stopped+=(s,a)=>Post(()=>{if(!ended)End("watcher-"+s.Status);});
            publisher.Start();
            if (publisher.Status == WiFiDirectAdvertisementPublisherStatus.Aborted) { End("radio-unavailable"); return; }
            watcher.Start();
            Say("WATCHING");
            var timer=new System.Windows.Forms.Timer();
            timer.Interval=2500;
            timer.Tick+=(s,a)=>Say("TRACE "+phase+" seen="+seen+" ies="+withIE+" peer="+(counterpart!=null)+" radio="+publisher.Status+" watcher="+watcher.Status);
            timer.Start();
        } catch(Exception ex) { End(ex.GetType().Name+"-"+ex.HResult.ToString("X8")); }
    }
    public static void Run(string role,string mine,string theirs,string macs) {
        var r=new NearbyRadio();
        r.caller=role=="connect"; r.localTag=mine; r.remoteTag=theirs;
        r.peerAddresses=(macs??"").Split(',');
        var hwnd=r.ui.Handle;
        SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
        Task.Run(()=>{ Console.ReadLine(); r.Post(()=>r.End("released")); });
        r.Post(r.Start);
        try { Application.Run(); }
        finally {
            if(r.watcher!=null && (r.watcher.Status==DeviceWatcherStatus.Started || r.watcher.Status==DeviceWatcherStatus.EnumerationCompleted)) r.watcher.Stop();
            if(r.publisher!=null && r.publisher.Status==WiFiDirectAdvertisementPublisherStatus.Started) r.publisher.Stop();
            if(r.link!=null) r.link.Dispose();
            r.ui.Dispose();
        }
    }
}
"""

HOTSPOT_SCRIPT = r"""$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
    $t = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $t.Wait() | Out-Null
    return $t.Result
}
[Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime] | Out-Null
[Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime] | Out-Null
[Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime] | Out-Null
$prof = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
if (-not $prof) { Write-Output '{"ok":false,"error":"当前未连接网络，无法通过此方式一键开启热点，请使用系统热点设置"}'; exit 0 }
$mgr = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($prof)
$act = $args[0]
if ($act -eq 'start' -and $mgr.TetheringOperationalState -ne 'On') {
    $res = Await ($mgr.StartTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
    if ($res.Status -ne 'Success') { Write-Output ('{"ok":false,"error":"开启热点失败：'+$res.Status+'"}'); exit 0 }
} elseif ($act -eq 'stop' -and $mgr.TetheringOperationalState -eq 'On') {
    $res = Await ($mgr.StopTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
    if ($res.Status -ne 'Success') { Write-Output ('{"ok":false,"error":"关闭热点失败：'+$res.Status+'"}'); exit 0 }
}
$cfg = $mgr.GetCurrentAccessPointConfiguration()
$out = @{ ok = $true; on = ($mgr.TetheringOperationalState -eq 'On'); ssid = $cfg.Ssid; key = $cfg.Passphrase; clients = $mgr.ClientCount }
Write-Output ($out | ConvertTo-Json -Compress)
"""


def wifi_macs():
    if sys.platform != "win32":
        return []
    from ctypes import wintypes as wt

    class Row(ctypes.Structure):
        _fields_ = [
            ("name", ctypes.c_wchar * 256), ("index", wt.DWORD), ("kind", wt.DWORD),
            ("mtu", wt.DWORD), ("speed", wt.DWORD), ("length", wt.DWORD),
            ("physical", ctypes.c_ubyte * 8), ("counters", wt.DWORD * 15),
            ("desc_length", wt.DWORD), ("description", ctypes.c_char * 256),
        ]

    length = wt.DWORD()
    get = ctypes.windll.iphlpapi.GetIfTable
    if get(None, ctypes.byref(length), False) != 122:
        return []
    data = ctypes.create_string_buffer(length.value)
    if get(data, ctypes.byref(length), False):
        return []
    count = wt.DWORD.from_buffer(data).value
    if 4 + count * ctypes.sizeof(Row) > len(data):
        return []
    result = set()
    for row in (Row * count).from_buffer(data, 4):
        if row.length == 6 and (row.kind == 71 or b"wi-fi direct" in row.description.lower()):
            mac = bytes(row.physical[:6])
            if any(mac) and not mac[0] & 1:
                result.add(mac.hex())
    return sorted(result)[:16]


def open_radio(role, ticket, remote_macs=()):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = base64.b64encode(RADIO_BOOTSTRAP.encode("utf-16le")).decode("ascii")
    child = subprocess.Popen(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", command],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    tags = [hmac.digest(bytes.fromhex(ticket), r.encode(), "sha256")[:20].hex() for r in ("connect", "listen")]
    if role == "listen":
        tags.reverse()
    try:
        child.stdin.write(base64.b64encode(RADIO_BRIDGE.encode("utf8")) + b"\n")
        if not isinstance(remote_macs, (list, tuple)):
            remote_macs = []
        addresses = [s for s in remote_macs[:16] if isinstance(s, str) and re.fullmatch("[a-fA-F0-9]{12}", s)]
        child.stdin.write((" ".join([role] + tags + [",".join(addresses) or "-"]) + "\n").encode("ascii"))
        child.stdin.flush()
    except OSError:
        close_radio(child)
        raise
    return child


def close_radio(child):
    if child is None:
        return
    try:
        child.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        child.wait(1.5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    child.stdout.close()


def radio_endpoints(child, stopped, timeout=35, trace=None):
    lines = queue.Queue()

    def read_output():
        try:
            for line in child.stdout:
                lines.put(line.decode("ascii", errors="replace").strip())
        except (ValueError, OSError):
            pass
        finally:
            lines.put(None)

    threading.Thread(target=read_output, daemon=True).start()
    end = time.monotonic() + timeout
    last = "not started"
    while not stopped.is_set() and time.monotonic() < end:
        try:
            msg = lines.get(timeout=0.15)
        except queue.Empty:
            continue
        if msg is None or msg.startswith("END"):
            raise OSError((msg or "radio helper stopped")[:140])
        if msg.startswith(("WATCHING", "TRACE")):
            last = msg[:150]
            if trace:
                trace(last)
        if msg.startswith("LINK "):
            _, local, remote = msg.split()
            a, b = ipaddress.IPv4Address(local), ipaddress.IPv4Address(remote)
            if a != b and not any(ip.is_loopback or ip.is_unspecified or ip.is_multicast for ip in (a, b)):
                return str(a), str(b)
    raise TimeoutError("Wi-Fi Direct timeout: " + last)


def hotspot_control(action="status"):
    if sys.platform != "win32":
        return {"ok": False, "error": "仅 Windows 支持一键热点控制"}
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = HOTSPOT_SCRIPT.replace("$args[0]", f"'{action}'")
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        [str(ps), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=18,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    out = (proc.stdout or "").strip().splitlines()
    if not out:
        return {"ok": False, "error": (proc.stderr or "热点状态查询失败").strip()[:140]}
    try:
        return json.loads(out[-1])
    except ValueError:
        return {"ok": False, "error": out[-1][:140]}


@functools.lru_cache(maxsize=768)
def item_icon(path, name, folder, size=24):
    rgba = None
    if sys.platform == "win32":
        if path and Path(path).exists():
            rgba = shell_pixels(str(path), folder, size, False)
        if rgba is None:
            rgba = shell_pixels("folder" if folder else "item" + Path(name).suffix, folder, size, True)
    if rgba is None:
        rgba = bytearray(size * size * 4)
        for y in range(size):
            for x in range(size):
                if folder:
                    on = 1 < x < size - 2 and (size * 0.34 < y < size * 0.86 or x < size * 0.5 and size * 0.22 < y < size * 0.40)
                    color = (232, 176, 61, 255)
                else:
                    on = size * 0.18 < x < size * 0.8 and 1 < y < size - 2
                    color = (92, 134, 158, 255)
                if on:
                    i = (y * size + x) * 4
                    rgba[i:i + 4] = bytes(color)

    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + rgba[i:i + size * 4] for i in range(0, len(rgba), size * 4))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!2I5B", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def shell_pixels(path, folder, size, attributes_only):
    P = ctypes.c_void_p

    class FileInfo(ctypes.Structure):
        _fields_ = [
            ("icon", P), ("index", ctypes.c_int), ("attrs", ctypes.c_uint32),
            ("display", ctypes.c_wchar * 260), ("type", ctypes.c_wchar * 80),
        ]

    gdi, user = ctypes.windll.gdi32, ctypes.windll.user32
    info = FileInfo()
    flags = 0x100 | (0x10 if attributes_only else 0)
    ok = ctypes.windll.shell32.SHGetFileInfoW(ctypes.c_wchar_p(path), 16 if folder else 128, ctypes.byref(info), ctypes.sizeof(info), flags)
    if not ok or not info.icon:
        return None
    gdi.CreateCompatibleDC.restype = gdi.CreateDIBSection.restype = gdi.SelectObject.restype = P
    dc = P(gdi.CreateCompatibleDC(None))
    header = ctypes.create_string_buffer(struct.pack("<IiiHH6I", 40, size, -size, 1, 32, 0, 0, 0, 0, 0, 0))
    bits = P()
    bitmap = P(gdi.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0))
    old = P(gdi.SelectObject(dc, bitmap)) if bitmap else None
    try:
        if not bits.value:
            return None
        frames = []
        for background in (0, 255):
            ctypes.memset(bits, background, size * size * 4)
            if not user.DrawIconEx(dc, 0, 0, P(info.icon), size, size, 0, None, 3):
                return None
            gdi.GdiFlush()
            frames.append(ctypes.string_at(bits, size * size * 4))
        dark, light = frames
        rgba = bytearray(len(dark))
        for i in range(0, len(dark), 4):
            alpha = max(0, min(255, 255 - (light[i] - dark[i])))
            if alpha:
                rgba[i:i + 4] = bytes([min(255, dark[i + c] * 255 // alpha) for c in (2, 1, 0)] + [alpha])
        return rgba
    finally:
        if old:
            gdi.SelectObject(dc, old)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)
        user.DestroyIcon(P(info.icon))


def windows_clipboard(hwnd):
    from ctypes import wintypes as wt
    user, kernel = ctypes.windll.user32, ctypes.windll.kernel32
    user.GetClipboardData.argtypes = [wt.UINT]
    user.GetClipboardData.restype = wt.HANDLE
    kernel.GlobalLock.argtypes = [wt.HANDLE]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalSize.argtypes = [wt.HANDLE]
    kernel.GlobalSize.restype = ctypes.c_size_t
    kernel.GlobalUnlock.argtypes = [wt.HANDLE]
    opened = False
    for _ in range(4):
        if user.OpenClipboard(wt.HWND(hwnd)):
            opened = True
            break
        time.sleep(0.025)
    if not opened:
        raise OSError("剪贴板正被其他程序使用，请再按一次 Ctrl+V")
    try:
        if user.IsClipboardFormatAvailable(15):
            handle = user.GetClipboardData(15)
            query = ctypes.windll.shell32.DragQueryFileW
            query.argtypes = [wt.HANDLE, wt.UINT, wt.LPWSTR, wt.UINT]
            query.restype = wt.UINT
            paths = []
            for index in range(query(handle, 0xFFFFFFFF, None, 0)):
                n = query(handle, index, None, 0)
                buf = ctypes.create_unicode_buffer(n + 1)
                if query(handle, index, buf, n + 1):
                    paths.append(Path(buf.value))
            if paths:
                return "paths", paths
        png = user.RegisterClipboardFormatW("PNG")
        mime_png = user.RegisterClipboardFormatW("image/png")
        for fmt, kind in ((png, "png"), (mime_png, "png"), (17, "dib"), (8, "dib"), (13, "text")):
            if not fmt or not user.IsClipboardFormatAvailable(fmt):
                continue
            handle = user.GetClipboardData(fmt)
            n = kernel.GlobalSize(handle) if handle else 0
            ptr = kernel.GlobalLock(handle) if n else None
            if not ptr:
                continue
            try:
                data = ctypes.string_at(ptr, n)
            finally:
                kernel.GlobalUnlock(handle)
            if kind == "text":
                return kind, data.decode("utf-16-le", errors="replace").split("\0", 1)[0]
            if kind == "dib" or data.startswith(b"\x89PNG\r\n\x1a\n"):
                return kind, data
    finally:
        user.CloseClipboard()
    raise ValueError("剪贴板里没有可发送的文件、文件夹、文本或图片")


def set_windows_clipboard(hwnd, formats):
    from ctypes import wintypes as wt
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    k.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    k.GlobalAlloc.restype = wt.HANDLE
    k.GlobalLock.argtypes = [wt.HANDLE]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalUnlock.argtypes = [wt.HANDLE]
    k.GlobalFree.argtypes = [wt.HANDLE]
    u.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    u.SetClipboardData.restype = wt.HANDLE
    owned = {}
    opened = False
    try:
        for fmt, data in formats:
            if not fmt:
                raise OSError("无法注册剪贴板格式")
            handle = k.GlobalAlloc(2, len(data))
            if not handle:
                raise MemoryError("图片或文件清单过大")
            owned[fmt] = handle
            ptr = k.GlobalLock(handle)
            if not ptr:
                raise OSError("无法写入剪贴板内存")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                k.GlobalUnlock(handle)
        for _ in range(4):
            opened = u.OpenClipboard(wt.HWND(hwnd))
            if opened:
                break
            time.sleep(0.025)
        if not opened:
            raise OSError("剪贴板正在使用，请再试一次")
        if not u.EmptyClipboard():
            raise OSError("无法更新剪贴板")
        for fmt, handle in list(owned.items()):
            if not u.SetClipboardData(fmt, handle):
                raise OSError("系统未接受此剪贴板格式")
            del owned[fmt]
    finally:
        if opened:
            u.CloseClipboard()
        for handle in owned.values():
            k.GlobalFree(handle)


def clipboard_formats(path, kind):
    if kind == "text":
        text = path.read_bytes().decode("utf-8-sig")
        return [(13, (text + "\0").encode("utf-16-le"))]
    if kind == "image":
        data = path.read_bytes()
        png_format = ctypes.windll.user32.RegisterClipboardFormatW("PNG")
        formats = []
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            formats.append((png_format, data))
        if data.startswith(b"BM") and len(data) > 14:
            formats.append((8, data[14:]))
        try:
            from PIL import Image
        except ImportError:
            if formats:
                return formats
            raise ValueError("该图片格式需要主机安装 Pillow")
        with Image.open(io.BytesIO(data)) as original:
            if not any(fmt == png_format for fmt, _ in formats):
                png = io.BytesIO()
                original.convert("RGBA").save(png, "PNG")
                formats.append((png_format, png.getvalue()))
            if not any(fmt == 8 for fmt, _ in formats):
                bmp = io.BytesIO()
                original.convert("RGB").save(bmp, "BMP")
                formats.append((8, bmp.getvalue()[14:]))
        return formats
    paths = (str(path.resolve()) + "\0\0").encode("utf-16-le")
    return [(15, struct.pack("<IiiII", 20, 0, 0, 0, 1) + paths)]


def reveal_path(path):
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError("该项目已移动或删除")
    if sys.platform == "win32":
        shell, ole = ctypes.windll.shell32, ctypes.windll.ole32
        ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        ole.CoInitializeEx.restype = ctypes.c_long
        ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        shell.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell.ILCreateFromPathW.restype = ctypes.c_void_p
        shell.ILFindLastID.argtypes = [ctypes.c_void_p]
        shell.ILFindLastID.restype = ctypes.c_void_p
        shell.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong]
        shell.SHOpenFolderAndSelectItems.restype = ctypes.c_long
        init = ole.CoInitializeEx(None, 2)
        parent_pidl = full_pidl = None
        hr = -1
        try:
            if init >= 0 or init == -2147417850:
                parent_pidl = shell.ILCreateFromPathW(str(path.parent))
                full_pidl = shell.ILCreateFromPathW(str(path))
                if parent_pidl and full_pidl and path.parent != path:
                    child_pidl = shell.ILFindLastID(full_pidl)
                    arr = (ctypes.c_void_p * 1)(child_pidl)
                    hr = shell.SHOpenFolderAndSelectItems(parent_pidl, 1, arr, 0)
                elif full_pidl:
                    hr = shell.SHOpenFolderAndSelectItems(full_pidl, 0, None, 0)
        finally:
            if full_pidl:
                ole.CoTaskMemFree(full_pidl)
            if parent_pidl:
                ole.CoTaskMemFree(parent_pidl)
            if init >= 0:
                ole.CoUninitialize()
        if hr < 0:
            subprocess.Popen(f'explorer.exe /select,"{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


def dib_bitmap(dib):
    if len(dib) < 12:
        raise ValueError("剪贴板位图不完整")
    header, = struct.unpack_from("<I", dib)
    if header == 12:
        depth, = struct.unpack_from("<H", dib, 10)
        pixels = header + (3 * (1 << depth) if depth <= 8 else 0)
    elif 40 <= header <= len(dib):
        depth, compression = struct.unpack_from("<HI", dib, 14)
        used, = struct.unpack_from("<I", dib, 32)
        palette = used or (1 << depth if depth <= 8 else 0)
        masks = {3: 12, 6: 16}.get(compression, 0) if header == 40 else 0
        pixels = header + masks + 4 * palette
    else:
        raise ValueError("无法识别剪贴板位图")
    if pixels >= len(dib):
        raise ValueError("剪贴板位图缺少像素数据")
    return struct.pack("<2sIHHI", b"BM", 14 + len(dib), 0, 0, 14 + pixels) + dib


def save_paste(folder, kind, data):
    name = ("剪贴板文本" if kind == "text" else "剪贴板图片") + time.strftime("-%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    if kind == "text":
        path = folder / (name + ".txt")
        path.write_bytes(data.encode("utf8"))
    elif kind == "png":
        path = folder / (name + ".png")
        path.write_bytes(data)
    else:
        bmp = dib_bitmap(data)
        try:
            from PIL import Image
            with Image.open(io.BytesIO(bmp)) as image:
                path = folder / (name + ".png")
                image.save(path, format="PNG", compress_level=1)
        except (ImportError, OSError, ValueError):
            path = folder / (name + ".bmp")
            path.write_bytes(bmp)
    return path


def _hex_rgb(color):
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def _png_rgba(width, height, rgba):
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    stride = width * 4
    rows = b"".join(b"\0" + rgba[i:i + stride] for i in range(0, len(rgba), stride))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 1))
        + chunk(b"IEND", b"")
    )


def _rounded_patch(root, fill, border, bg, radius, width=72, height=48, stroke=1.0):
    """4x4 supersampled rounded rectangle blended smoothly onto `bg` (or transparent if bg is None)."""
    width, height = max(width, radius * 2 + 4), max(height, radius * 2 + 4)
    rf, gf, bf = _hex_rgb(fill)
    rb, gb, bb = _hex_rgb(border)
    rbg, gbg, bbg = _hex_rgb(bg) if bg else (0, 0, 0)
    rgba = bytearray(width * height * 4)
    fill_px = bytes((rf, gf, bf, 255))
    border_px = bytes((rb, gb, bb, 255))
    row_fill = border_px + fill_px * (width - 2) + border_px
    top_border = border_px * width
    rgba[0:width * 4] = top_border
    for y in range(1, height - 1):
        rgba[y * width * 4:(y + 1) * width * 4] = row_fill
    rgba[(height - 1) * width * 4:height * width * 4] = top_border

    r = float(radius)
    inner = max(0.0, r - stroke)
    offs = (0.125, 0.375, 0.625, 0.875)
    c_size = radius + 1
    corner = []
    for y in range(c_size):
        row = []
        for x in range(c_size):
            sr = sg = sb = sa = 0
            for dy in offs:
                cy = max(0.0, r - (y + dy))
                for dx in offs:
                    cx = max(0.0, r - (x + dx))
                    d = math.hypot(cx, cy)
                    if d <= inner:
                        sr += rf; sg += gf; sb += bf; sa += 255
                    elif d <= r:
                        sr += rb; sg += gb; sb += bb; sa += 255
                    elif bg is not None:
                        sr += rbg; sg += gbg; sb += bbg; sa += 255
            if bg is not None:
                px = bytes((round(sr / 16), round(sg / 16), round(sb / 16), 255))
            elif sa == 0:
                px = b"\x00\x00\x00\x00"
            else:
                cnt = sa / 255.0
                px = bytes((round(sr / cnt), round(sg / cnt), round(sb / cnt), round(sa / 16)))
            row.append(px)
        corner.append(row)

    for y in range(c_size):
        for x in range(c_size):
            px = corner[y][x]
            for py, px_x in ((y, x), (y, width - 1 - x), (height - 1 - y, x), (height - 1 - y, width - 1 - x)):
                idx = (py * width + px_x) * 4
                rgba[idx:idx + 4] = px
    return tk.PhotoImage(master=root, data=_png_rgba(width, height, bytes(rgba)), format="png")


def _make_app_icon(root, size, outer_bg=None):
    """4x4 supersampled teal rounded badge with white bidirectional transfer arrows."""
    rf, gf, bf = _hex_rgb(TEAL)
    rbg, gbg, bbg = _hex_rgb(outer_bg) if outer_bg else (0, 0, 0)
    rgba = bytearray(size * size * 4)
    offs = (0.125, 0.375, 0.625, 0.875)
    segs = (
        ((5.5, 9.0), (18.0, 9.0)), ((14.5, 5.8), (18.2, 9.0)), ((14.5, 12.2), (18.2, 9.0)),
        ((18.5, 15.0), (6.0, 15.0)), ((9.5, 11.8), (5.8, 15.0)), ((9.5, 18.2), (5.8, 15.0)),
    )
    stroke = 1.05
    rad = 5.2

    def on_arrow(u, v):
        for (ax, ay), (bx, by) in segs:
            vx, vy = bx - ax, by - ay
            l2 = vx * vx + vy * vy
            t = max(0.0, min(1.0, ((u - ax) * vx + (v - ay) * vy) / l2))
            if math.hypot(u - (ax + t * vx), v - (ay + t * vy)) <= stroke:
                return True
        return False

    for y in range(size):
        for x in range(size):
            sr = sg = sb = sa = 0
            for dy in offs:
                v = (y + dy) * 24.0 / size
                for dx in offs:
                    u = (x + dx) * 24.0 / size
                    cx = max(rad - u, 0.0, u - (24.0 - rad))
                    cy = max(rad - v, 0.0, v - (24.0 - rad))
                    if math.hypot(cx, cy) <= rad:
                        if on_arrow(u, v):
                            sr += 255; sg += 255; sb += 255; sa += 255
                        else:
                            sr += rf; sg += gf; sb += bf; sa += 255
                    elif outer_bg is not None:
                        sr += rbg; sg += gbg; sb += bbg; sa += 255
            idx = (y * size + x) * 4
            if outer_bg is not None:
                rgba[idx:idx + 4] = bytes((round(sr / 16), round(sg / 16), round(sb / 16), 255))
            elif sa == 0:
                rgba[idx:idx + 4] = b"\x00\x00\x00\x00"
            else:
                cnt = sa / 255.0
                rgba[idx:idx + 4] = bytes((round(sr / cnt), round(sg / cnt), round(sb / cnt), round(sa / 16)))
    return tk.PhotoImage(master=root, data=_png_rgba(size, size, bytes(rgba)), format="png")


def _make_pill_icon(root, kind, size=14, color=INK):
    """4x4 supersampled crisp vector icon for sidebar pills ('pair' chain link / 'hotspot' wifi arcs)."""
    rf, gf, bf = _hex_rgb(color)
    rgba = bytearray(size * size * 4)
    offs = (0.125, 0.375, 0.625, 0.875)

    def dist_seg(u, v, ax, ay, bx, by):
        vx, vy = bx - ax, by - ay
        l2 = vx * vx + vy * vy
        t = max(0.0, min(1.0, ((u - ax) * vx + (v - ay) * vy) / l2))
        return math.hypot(u - (ax + t * vx), v - (ay + t * vy))

    def dist_rrect(u, v, x0, y0, x1, y1, r):
        cx = min(max(u, x0 + r), x1 - r)
        cy = min(max(v, y0 + r), y1 - r)
        return abs(math.hypot(u - cx, v - cy) - r)

    def hit(u, v):
        if kind == "pair":
            # Two interlocked rounded chain links rotated slightly / horizontal
            d1 = dist_rrect(u, v, 2.2, 8.2, 13.0, 15.8, 3.6)
            d2 = dist_rrect(u, v, 11.0, 8.2, 21.8, 15.8, 3.6)
            return min(d1, d2) <= 1.15
        # Wi-Fi / hotspot signal arcs centered at (12, 18.5)
        dx, dy = u - 12.0, v - 18.5
        r = math.hypot(dx, dy)
        if r <= 2.1:
            return True
        if dy < -0.5 and abs(dx) <= -dy * 1.15:
            return abs(r - 6.8) <= 1.15 or abs(r - 11.6) <= 1.15 or abs(r - 16.4) <= 1.15
        return False

    for y in range(size):
        for x in range(size):
            sa = 0
            for dy in offs:
                v = (y + dy) * 24.0 / size
                for dx in offs:
                    u = (x + dx) * 24.0 / size
                    if hit(u, v):
                        sa += 255
            idx = (y * size + x) * 4
            if sa:
                rgba[idx:idx + 4] = bytes((rf, gf, bf, round(sa / 16)))
    return tk.PhotoImage(master=root, data=_png_rgba(size, size, bytes(rgba)), format="png")


def _install_crisp_buttons(root, style, px):
    imgs = getattr(root, "_crisp_button_images", None)
    if imgs is None:
        imgs = root._crisp_button_images = []
    icon_font = ("Segoe MDL2 Assets", 12) if sys.platform == "win32" else ("TkDefaultFont", 12)
    style.configure("Titlebar.TFrame", background=PAPER)
    specs = [
        # (style_name, fill, border, hover_fill, hover_border, press_fill, fg, bg, radius, is_icon)
        ("TButton", "#ffffff", "#d5deda", "#eef5f2", "#bdd0c8", "#e1ede8", INK, "#ffffff", px(7), False),
        ("Icon.TButton", "#ffffff", "#d5deda", "#eef5f2", "#bdd0c8", "#e1ede8", INK, "#ffffff", px(7), True),
        ("Primary.TButton", TEAL, TEAL, TEAL_HOVER, TEAL_HOVER, "#09423b", "#ffffff", "#ffffff", px(7), False),
        ("Icon.Primary.TButton", TEAL, TEAL, TEAL_HOVER, TEAL_HOVER, "#09423b", "#ffffff", "#ffffff", px(7), True),
        # Left mint-sidebar buttons (matched to SIDEBAR_BG so anti-aliased rounded corners blend invisibly!)
        ("Side.Icon.TButton", "#ffffff", "#d2e0da", "#f4faf7", "#b7ccc3", "#e2efe9", INK, SIDEBAR_BG, px(7), True),
        ("Side.Addr.TButton", "#ffffff", "#d2e0da", "#f3faf6", "#9dc2b5", "#e1efe9", INK, SIDEBAR_BG, px(7), False),
        ("Side.Copy.TButton", "#ffffff", "#ffffff", "#eaf3ef", "#eaf3ef", "#dbeae3", MUTED, "#ffffff", px(5), True),
        ("Side.Qr.TButton", "#ffffff", "#d2e0da", "#f4faf7", "#b7ccc3", "#e2efe9", INK, SIDEBAR_BG, px(7), False),
        ("Side.QrActive.TButton", TEAL, TEAL, TEAL_HOVER, TEAL_HOVER, "#09423b", "#ffffff", SIDEBAR_BG, px(7), False),
        ("Side.Pill.TButton", "#ffffff", "#d2e0da", "#f4faf7", "#b7ccc3", "#e2efe9", INK, SIDEBAR_BG, px(8), False),
        ("Side.CloseRem.TButton", "#f7f3eb", "#dfd5c0", "#f0e7d4", "#cbbba0", "#e6dac2", "#7a5b1e", SIDEBAR_BG, px(7), True),
        # Footer / chrome / dialog
        ("Foot.Icon.TButton", "#ffffff", "#cfd9d4", "#e7f1ec", "#b4c9c0", "#d9e8e1", INK, PAPER, px(7), True),
        ("Chrome.Quiet.TButton", PAPER, PAPER, "#e0eae5", "#e0eae5", "#d3e2db", MUTED, PAPER, px(5), False),
        ("Chrome.Pin.TButton", "#d8ece3", "#d8ece3", "#c8e3d7", "#c8e3d7", "#b8dacb", TEAL, PAPER, px(5), False),
        ("Chrome.Close.TButton", PAPER, PAPER, "#fde2e2", "#fde2e2", "#f9c8c8", MUTED, PAPER, px(5), False),
        ("Dlg.Close.TButton", "#ffffff", "#ffffff", "#fde2e2", "#fde2e2", "#f9c8c8", MUTED, "#ffffff", px(5), False),
        # Composer & Chat inline action buttons
        ("Composer.Icon.TButton", "#ffffff", "#ffffff", "#edf5f1", "#edf5f1", "#dfece6", "#4f665f", "#ffffff", px(6), True),
        ("Composer.Send.TButton", "#eef3f1", "#eef3f1", "#e3ece8", "#e3ece8", "#d7e5df", "#8fa39c", "#ffffff", px(7), False),
        ("Composer.SendActive.TButton", TEAL, TEAL, TEAL_HOVER, TEAL_HOVER, "#09423b", "#ffffff", "#ffffff", px(7), False),
        ("ChatMini.TButton", "#eaf3ef", "#d6e6df", "#dcece5", "#bed8cd", "#cee4db", "#155749", CHAT_BG, px(7), True),
        ("ChatMini.Primary.TButton", TEAL, TEAL, TEAL_HOVER, TEAL_HOVER, "#09423b", "#ffffff", CHAT_BG, px(7), True),
    ]
    for name, fill, border, hfill, hborder, pfill, fg, bg, radius, is_icon in specs:
        elem = f"Crisp.{name}.surface"
        n_img = _rounded_patch(root, fill, border, bg, radius)
        h_img = _rounded_patch(root, hfill, hborder, bg, radius)
        p_img = _rounded_patch(root, pfill, hborder, bg, radius)
        d_img = _rounded_patch(root, "#f4f7f5", "#e2e9e6", bg, radius)
        imgs.extend((n_img, h_img, p_img, d_img))
        try:
            style.element_create(
                elem, "image", n_img,
                ("disabled", d_img), ("pressed", p_img), ("active", h_img),
                border=radius + 1, padding=0, sticky="nsew",
            )
        except tk.TclError:
            pass
        style.layout(name, [(elem, {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
        cfg = dict(foreground=fg, background=bg, anchor="center", focusthickness=0)
        if name.startswith("ChatMini."):
            cfg["font"] = ("Segoe MDL2 Assets", 10) if sys.platform == "win32" else ("TkDefaultFont", 10)
            cfg["padding"] = (px(6), px(4))
        elif name == "Composer.Icon.TButton":
            cfg["font"] = ("Segoe MDL2 Assets", 12) if sys.platform == "win32" else ("TkDefaultFont", 12)
            cfg["padding"] = (px(6), px(4))
        elif name.startswith("Composer.Send"):
            cfg["font"] = ("Microsoft YaHei UI", 9)
            cfg["padding"] = (px(16), px(5))
        elif name in ("Side.Qr.TButton", "Side.QrActive.TButton"):
            cfg["font"] = ("Microsoft YaHei UI", 9)
            cfg["padding"] = (px(8), px(5))
        elif name == "Side.Pill.TButton":
            cfg["font"] = ("Microsoft YaHei UI", 9)
            cfg["padding"] = (px(8), px(7))
        elif name == "Side.Addr.TButton":
            cfg["font"] = ("Consolas", 9)
            cfg["anchor"] = "w"
            cfg["padding"] = (px(9), px(6))
        elif name == "Side.Copy.TButton":
            cfg["font"] = ("Segoe MDL2 Assets", 10) if sys.platform == "win32" else ("TkDefaultFont", 10)
            cfg["padding"] = (px(4), px(3))
        elif name == "Side.CloseRem.TButton":
            cfg["font"] = ("Segoe MDL2 Assets", 9) if sys.platform == "win32" else ("TkDefaultFont", 9)
            cfg["padding"] = (px(5), px(4))
        elif name.startswith(("Chrome.", "Dlg.")):
            cfg["padding"] = (px(10), px(6))
        elif is_icon:
            cfg["font"] = icon_font
            cfg["padding"] = (px(6), px(5))
        else:
            cfg["padding"] = (px(11), px(5))
        style.configure(name, **cfg)
        style.map(name, foreground=[("disabled", "#9aa8a4")], background=[("active", bg), ("pressed", bg), ("disabled", bg)])

    frame_specs = [
        ("SidebarCard.TFrame", SIDEBAR_BG, "#d9e6e0", PAPER, px(10)),
        ("MainCard.TFrame", "#ffffff", "#d9e4df", PAPER, px(10)),
        ("SideAddr.TFrame", "#ffffff", "#d2e0da", SIDEBAR_BG, px(8)),
        ("SideQrBox.TFrame", "#ffffff", "#d6e4de", SIDEBAR_BG, px(8)),
        ("ChatArea.TFrame", CHAT_BG, "#dce8e2", "#ffffff", px(10)),
        ("BubbleSentText.TFrame", "#dff2eb", "#c0e2d5", CHAT_BG, px(10)),
        ("BubbleSentCard.TFrame", "#dff2eb", "#c0e2d5", CHAT_BG, px(10)),
        ("BubbleRecv.TFrame", "#ffffff", "#d6e4de", CHAT_BG, px(10)),
        ("Composer.TFrame", "#ffffff", "#d5e1dc", "#ffffff", px(10)),
        ("ComposerFocus.TFrame", "#ffffff", TEAL, "#ffffff", px(10)),
    ]
    for fname, fill, border, outer_bg, radius in frame_specs:
        elem = f"Crisp.{fname}.box"
        f_img = _rounded_patch(root, fill, border, outer_bg, radius, width=radius * 2 + 24, height=radius * 2 + 24)
        imgs.append(f_img)
        try:
            style.element_create(elem, "image", f_img, border=radius + 2, padding=0, sticky="nsew")
        except tk.TclError:
            pass
        style.layout(fname, [(elem, {"sticky": "nsew", "children": [("Frame.padding", {"sticky": "nsew"})]})])
        style.configure(fname, background=fill)


def _blend_card_corners(root, card, outer_bg, radius):
    surface = getattr(card, "_surface", None)
    corners = getattr(card, "_corners", None)
    if not surface or not corners:
        return
    surface.configure(background=outer_bg)
    border = "#d9e2de"
    for item in getattr(card, "_edges", ()):
        surface.itemconfigure(item, fill=border)
    src = _rounded_patch(root, "#ffffff", border, outer_bg, radius, width=radius * 2 + 12, height=radius * 2 + 12)
    w, h = src.width(), src.height()
    size = radius + 1
    imgs = getattr(root, "_crisp_card_images", None)
    if imgs is None:
        imgs = root._crisp_card_images = []
    cropped = []
    for x, y in ((0, 0), (w - size, 0), (0, h - size), (w - size, h - size)):
        part = tk.PhotoImage(master=root, width=size, height=size)
        part.tk.call(part, "copy", src, "-from", x, y, x + size, y + size, "-to", 0, 0)
        cropped.append(part)
    imgs.extend(cropped)
    for item, img in zip(corners, cropped):
        surface.itemconfigure(item, image=img)


def _attach_unified_chrome(win, title, bg, px, *, is_dialog=False, on_close=None, icon_img=None):
    bar = tk.Frame(win, bg=bg, height=px(38))
    bar.pack_propagate(False)
    drags = [bar]
    if icon_img is not None:
        ic = tk.Label(bar, image=icon_img, bg=bg)
        ic.pack(side="left", padx=(px(12), px(6)), pady=px(4))
        drags.append(ic)
    lbl = tk.Label(bar, text=title, bg=bg, fg=INK, font=("Microsoft YaHei UI", 10, "bold"))
    lbl.pack(side="left", padx=(0 if icon_img is not None else px(14), 0), pady=px(4))
    drags.append(lbl)
    chrome = tkwebui.WindowChrome(win, bar, drag_widgets=tuple(drags), on_close=on_close)
    if sys.platform == "win32" and hasattr(chrome, "controls"):
        if bg == PAPER:
            chrome.controls.configure(style="Titlebar.TFrame")
            chrome.controls.pack_configure(padx=(px(12), px(6)), pady=px(2))

            def paint_paper(key, hover=False):
                button = chrome.buttons.get(key)
                if button is None or not button.winfo_exists():
                    return
                pinned = key == "pin" and chrome.pinned
                disabled = button.instate(["disabled"])
                hover = hover and not disabled
                b_bg = ("#fde2e2" if key == "close" else "#e0eae5") if hover else ("#d8ece3" if pinned else PAPER)
                color = "#9aa8a4" if disabled else "#cc2b2b" if key == "close" and hover else TEAL if pinned else MUTED
                sym = "restore" if key == "maximize" and chrome.attached and chrome.u.IsZoomed(chrome.hwnd) else key
                sig = (sym, color, b_bg, pinned)
                if chrome._drawn_controls.get(key) == sig:
                    return
                chrome._drawn_controls[key] = sig
                st = "Chrome.Close.TButton" if key == "close" else "Chrome.Pin.TButton" if pinned else "Chrome.Quiet.TButton"
                button.configure(image=tkwebui.icon(win, sym, chrome.icon_size, color=color, background=b_bg), style=st)

            chrome.paint_control = paint_paper
            orig_handles = chrome.install_resize_handles

            def paper_handles():
                orig_handles()
                for h in chrome.resize_handles.values():
                    h.configure(bg=PAPER)

            chrome.install_resize_handles = paper_handles
            for k in list(chrome.buttons):
                chrome.buttons[k].configure(padding=(px(10), px(6)))
                chrome._drawn_controls.pop(k, None)
                chrome.paint_control(k, False)
        else:
            chrome.controls.pack_configure(padx=(px(8), px(6)), pady=px(2))
        if is_dialog:
            for k in ("pin", "minimize", "maximize"):
                btn = chrome.buttons.pop(k, None)
                if btn is not None and btn.winfo_exists():
                    btn.destroy()
            if "close" in chrome.buttons:
                btn = chrome.buttons["close"]
                btn.configure(style="Dlg.Close.TButton", padding=(px(10), px(6)))

                def paint_dlg(key, hover=False):
                    if key != "close" or not btn.winfo_exists():
                        return
                    b_bg = "#fde2e2" if hover else "#ffffff"
                    color = "#cc2b2b" if hover else MUTED
                    sig = ("close", color, b_bg, False)
                    if chrome._drawn_controls.get("close") == sig:
                        return
                    chrome._drawn_controls["close"] = sig
                    btn.configure(image=tkwebui.icon(win, "close", chrome.icon_size, color=color, background=b_bg), style="Dlg.Close.TButton")

                chrome.paint_control = paint_dlg
                chrome._drawn_controls.pop("close", None)
                paint_dlg("close", False)
    return bar, chrome
