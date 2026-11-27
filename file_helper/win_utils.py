"""Windows 平台功能：Wi-Fi Direct、移动热点、系统图标、剪贴板与文件定位。"""

import base64
from contextlib import ExitStack
import ctypes
import functools
import hmac
import ipaddress
import json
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
import zlib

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
    pointer = ctypes.c_void_p

    class FileInfo(ctypes.Structure):
        _fields_ = [
            ("icon", pointer), ("index", ctypes.c_int), ("attrs", ctypes.c_uint32),
            ("display", ctypes.c_wchar * 260), ("type", ctypes.c_wchar * 80),
        ]

    gdi, user = ctypes.windll.gdi32, ctypes.windll.user32
    info = FileInfo()
    flags = 0x100 | (0x10 if attributes_only else 0)
    ok = ctypes.windll.shell32.SHGetFileInfoW(ctypes.c_wchar_p(path), 16 if folder else 128, ctypes.byref(info), ctypes.sizeof(info), flags)
    if not ok or not info.icon:
        return None
    gdi.CreateCompatibleDC.restype = gdi.CreateDIBSection.restype = gdi.SelectObject.restype = pointer
    dc = pointer(gdi.CreateCompatibleDC(None))
    header = ctypes.create_string_buffer(struct.pack("<IiiHH6I", 40, size, -size, 1, 32, 0, 0, 0, 0, 0, 0))
    bits = pointer()
    bitmap = pointer(gdi.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0))
    old = pointer(gdi.SelectObject(dc, bitmap)) if bitmap else None
    try:
        if not bits.value:
            return None
        frames = []
        for background in (0, 255):
            ctypes.memset(bits, background, size * size * 4)
            if not user.DrawIconEx(dc, 0, 0, pointer(info.icon), size, size, 0, None, 3):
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
        user.DestroyIcon(pointer(info.icon))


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


def _free_global_handles(kernel32, owned):
    for handle in owned.values():
        kernel32.GlobalFree(handle)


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
    u.OpenClipboard.argtypes = [wt.HWND]
    u.OpenClipboard.restype = wt.BOOL
    u.EmptyClipboard.restype = wt.BOOL
    u.CloseClipboard.restype = wt.BOOL
    with ExitStack() as stack:
        owned = {}
        stack.callback(_free_global_handles, k, owned)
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
        opened = False
        for _ in range(4):
            opened = u.OpenClipboard(wt.HWND(hwnd))
            if opened:
                stack.callback(u.CloseClipboard)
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
        if formats:
            return formats
    paths = (str(path.resolve()) + "\0\0").encode("utf-16-le")
    return [(15, struct.pack("<IiiII", 20, 0, 0, 0, 1) + paths)]


def _open_folder_and_select(shell, ole, path) -> int:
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
    try:
        if init >= 0 or init == -2147417850:
            parent_pidl = shell.ILCreateFromPathW(str(path.parent))
            full_pidl = shell.ILCreateFromPathW(str(path))
            if parent_pidl and full_pidl and path.parent != path:
                child_pidl = shell.ILFindLastID(full_pidl)
                arr = (ctypes.c_void_p * 1)(child_pidl)
                return shell.SHOpenFolderAndSelectItems(parent_pidl, 1, arr, 0)
            if full_pidl:
                return shell.SHOpenFolderAndSelectItems(full_pidl, 0, None, 0)
        return -1
    finally:
        if full_pidl:
            ole.CoTaskMemFree(full_pidl)
        if parent_pidl:
            ole.CoTaskMemFree(parent_pidl)
        if init >= 0:
            ole.CoUninitialize()


def reveal_path(path):
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError("该项目已移动或删除")
    if sys.platform == "win32":
        shell, ole = ctypes.windll.shell32, ctypes.windll.ole32
        if _open_folder_and_select(shell, ole, path) < 0:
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
        path = folder / (name + ".bmp")
        path.write_bytes(dib_bitmap(data))
    return path
