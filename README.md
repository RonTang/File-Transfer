# lan-drop（文件传输助手）

一个面向局域网的轻量级跨设备文件传输工具：支持电脑双机点对点互传、一键开启 Windows 移动热点直连提速、手机/浏览器扫码零安装收发，以及实验性的无服务器公网远程传输。

桌面界面基于 [`pyminiwebview`](https://github.com/RonTang/pyminiwebview) 和 Windows WebView2 构建，使用完全自定义的 HTML/CSS/JavaScript 聊天式收发布局，专门解决以下日常痛点：

- **校园网传几个 G 大文件太慢**：U 盘来回拷往往只有几 MB/s，QQ 闪传有时也卡在 2 MB/s；人在附近时直接在软件里一键开启本机移动热点，绕过校园网限速直连满速传输。
- **台式机 + 笔记本双机办公传文件麻烦**：微信 / QQ 无法两台电脑同时登录，靠微信文件传输助手传 Excel、Word 还会被 Windows 附带“来自其他计算机”的网络下载安全锁定；本工具同网段点对点直接落盘，文字、截图、小文档自动接收，双击即开。
- **临时给手机或没装客户端的电脑传东西**：左下角自带二维码与短链接，扫码或浏览器打开即可使用聊天式网页端收发，零安装。

## 实测效果

同一份 **100 MB 随机不可压缩测试文件**（真实载荷 100.0 MB，关闭压缩增益）在两台 Windows 电脑间的实测表现：

| 传输方式 | 实测均速 | 说明 |
|---|---|---|
| 校园网 Wi-Fi 点对点（3 路并发 TCP） | **9.6 MB/s** | 满足日常文档、PPT、代码包在工位台式与笔记本间互传 |
| 一键开启本机移动热点直连（3 路并发 TCP） | **36.5 MB/s** | 绕过校园网路由限速，100 MB 不到 3 秒传完，大文件首选 |

### 校园网双机互传（9.6 MB/s）

![校园网双机互传实测](docs/01-校园网互传-100MB实测.png)

### 本机一键热点直连（36.5 MB/s）

![热点直连实测](docs/03-热点直连-100MB实测.png)

### 手机 / 浏览器免安装网页端

![网页端收发界面](docs/02-网页端收发界面.png)

## 主要特性

- **双机自动发现与一次配对**：通过 UDP `43829` 广播/组播自动发现局域网设备；校园网隔离广播时，点击左下角「配对」粘贴对方链接即可完成 TLS 身份配对（两台电脑只需至少一个方向能访问对方）。
- **针对 Wi-Fi 调优的高速通道**：默认采用 3 路并发 TLS 通道（96 KB BDP 发送缓冲 + 256 KB 分块 + 可压缩数据自动分块压缩），避免无线路由器缓冲膨胀导致掉速。
- **一键开启本机移动热点**：Windows 端内置热点控制面板，支持一键开关移动热点并自动生成 Wi-Fi 连接二维码，大文件近距离互传直接提速。
- **聊天式收发与剪贴板直发**：
  - 支持直接输入文字、`Ctrl+V` 粘贴剪贴板文本/截图/文件/文件夹，或直接拖入窗口发送；
  - 文字、图片与 `≤ 10 MB` 小文件自动接收并在会话中直接展示；`> 10 MB` 大文件或整个文件夹需接收方确认后再开始传输，防止误占空间；
  - 保留原有文件夹目录结构，同名项目自动编号；右键条目支持一键复制文本/图片或「打开所在文件夹并选中」。
- **网页端零安装接入**：手机或未安装客户端的电脑扫码/打开链接即可进入聊天式网页端，支持拖放、粘贴图片与文件收发、文件夹打包下载。
- **实验性公网远程传输**：默认开启临时公网 HTTPS 链接（同目录或 PATH 存在 `cloudflared` 时优先走 Cloudflare Quick Tunnel，否则回退系统自带 `OpenSSH (ssh.exe)` 与 Pinggy）。也可在远程页的「自有 SSH 设置」中填写自己的服务器，由程序自动建立 SSH 反向隧道并生成自有域名的扫码链接；网页与 HTTPS 回退文件均经过该服务器，不再依赖 Pinggy。
  - 远程页面使用浏览器原生 `WebRTC DataChannel`，PC 端以标准库和 OpenSSL 实现精简 ICE/STUN、DTLS 1.2 与 SCTP，支持 IPv4/IPv6 双栈候选；P2P 受阻时回退 HTTPS 分片传输，并发数随隧道类型调整。
  > 说明：P2P 成功率受运营商 NAT 类型影响；免费隧道可能限速、出现确认页或只有几十 KB/s。自有服务器的体验主要取决于其带宽与线路。
  > 自有服务器需为域名配置有效 HTTPS 证书，并反向代理到 `127.0.0.1:远程转发端口`，同时允许 SSH 用户监听该端口。应用只保存服务器配置和本机私钥路径，不保存或上传私钥内容。

## 快速开始

### 源码运行

需要 64 位 Python 3.10+、Windows 10/11 和 Microsoft Edge WebView2 Runtime（Windows 11 通常已预装）。当前 `pyminiwebview` 从 TestPyPI 安装：

```powershell
git clone https://github.com/RonTang/File-Transfer.git
cd File-Transfer
python -m pip install --index-url https://test.pypi.org/simple/ --no-deps pyminiwebview==0.1.12
python -m pip install -r requirements.txt
python 文件传输助手.py
```

开发验证可运行 `python 文件传输助手.py --smoke-test`，它会打开真实 WebView2 窗口、验证 Bridge 状态调用并自动退出。

### 依赖说明

- `pyminiwebview`：无边框 WebView2 桌面窗口、JavaScript Bridge、DPI 与原生窗口控制
- Python 自带 OpenSSL：通过精简 `ctypes` 绑定完成设备身份证书、TLS 双向校验与 AES-GCM 加密，无需 `cryptography` / `cffi`
- `qrcode` + `pypng`：以纯 Python 生成连接二维码与热点 Wi-Fi 二维码
- WebView2：直接解码和缩放桌面图片预览，无需 Pillow

桌面拖放通过仅监听本机回环请求的流式暂存接口写入磁盘，支持文件夹与空文件，不会把大文件转换成 Base64 后占用 UI 内存。

可选增强：
- 默认远程服务如需更好的公网隧道稳定性，可自行下载 `cloudflared.exe` 放在 `文件传输助手.py` 同目录下，程序会自动检测并优先使用；配置自有 SSH 服务器后则优先使用自有隧道。

## 项目结构

```text
lan-drop/
├── 文件传输助手.py              # 程序入口（可将 DEBUG 改为 True、使用 --debug 或点击底部日志按钮）
├── requirements.txt            # 运行依赖
├── file_helper/
│   ├── config.py               # 常量、Socket 缓冲调优、二进制帧与智能压缩
│   ├── desktop_ui.py           # pyminiwebview 窗口、JS Bridge 与原生 Windows 交互
│   ├── desktop_assets/         # 完全自定义的桌面 HTML/CSS/JavaScript 界面
│   ├── mini_crypto.py          # Python 自带 OpenSSL 的精简绑定（ECDSA / X.509 / AES-GCM）
│   ├── storage.py              # 身份证书管理、传输任务队列、分块落盘与目录保留
│   ├── transport_lan.py        # 局域网发现、TLS 校验、多路并发 TCP、UDP 通道与 Wi-Fi Direct
│   ├── transport_webrtc.py     # 零依赖内置 WebRTC DataChannel（ICE/STUN + DTLS 1.2 + SCTP）
│   ├── tunnel.py               # 自有 SSH、Cloudflare 与 Pinggy 公网隧道
│   ├── web_server.py           # HTTP / TLS 复用服务器与网页端 API
│   ├── web_ui.py               # 响应式单页聊天式网页界面
│   └── win_utils.py            # Windows 移动热点、剪贴板、系统文件图标与文件定位
└── docs/                       # 文档截图
```

## 安全与使用提示

- 请在**可信的局域网或个人热点**环境下使用。
- 每台电脑首次运行会在同目录生成 `本机设置/`（含本机身份私钥与已配对设备记录），请勿将自己的 `本机设置/` 目录拷贝给他人或上传到公开仓库。
- 关闭主机窗口后，本次网页链接与远程隧道立即失效。
- 首次启动时若 Windows 防火墙弹出提示，在专用网络中允许 Python 通过即可。

## 致谢

感谢 [bvb6417/lan-drop](https://github.com/bvb6417/lan-drop)。本项目的一部分原始代码移植自该项目，并在此基础上进行了大幅修改与扩展。

## License

[MIT](LICENSE)
