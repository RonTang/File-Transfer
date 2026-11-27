"use strict";

const $ = id => document.getElementById(id);
const svg = name => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  node.append(use);
  return node;
};
const element = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};
const errorMessage = error => error?.error?.message || error?.message || String(error);
let toastTimer = 0;
function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").classList.add("show");
  toastTimer = setTimeout(() => $("toast").classList.remove("show"), 3200);
}
async function run(promise, success) {
  try {
    const result = await promise;
    if (success) toast(success);
    await refresh();
    return result;
  } catch (error) {
    toast(errorMessage(error));
    throw error;
  }
}
function formatSize(value) {
  let size = Number(value) || 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index++; }
  return `${index ? size.toFixed(1) : Math.round(size)} ${units[index]}`;
}
function formatTime(timestamp) {
  if (!timestamp) return "";
  const date = new Date(timestamp * 1000);
  const now = new Date();
  const time = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  if (date.toDateString() === now.toDateString()) return `今天 ${time}`;
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return `昨天 ${time}`;
  return `${date.getMonth() + 1}/${date.getDate()} ${time}`;
}
function fileTypeName(job) {
  if (job.folder) return "文件夹";
  const extension = (job.name.match(/\.([a-z0-9]{1,8})$/i)?.[1] || "").toUpperCase();
  if (/^(ZIP|7Z|RAR|TAR|GZ|BZ2|XZ|ZST)$/.test(extension)) return `${extension} 压缩包`;
  if (/^(MP4|MKV|AVI|MOV|WMV|FLV|WEBM|M4V|TS)$/.test(extension)) return `${extension} 视频`;
  if (/^(MP3|AAC|FLAC|OGG|OPUS|M4A|WMA|WAV)$/.test(extension)) return `${extension} 音频`;
  if (/^(DOC|DOCX|XLS|XLSX|PPT|PPTX|PDF|TXT|MD|CSV)$/.test(extension)) return `${extension} 文档`;
  if (/^(EXE|MSI|APK|IPA|DMG|ISO)$/.test(extension)) return `${extension} 安装包`;
  if (/^(PNG|BMP|JPG|JPEG|GIF|WEBP|HEIC|AVIF|SVG)$/.test(extension)) return `${extension} 图片`;
  return extension ? `${extension} 文件` : "文件";
}
function buildFileCard(job) {
  const card = element("div", "file-card");
  const icon = element("span", "file-icon");
  icon.append(svg(job.folder ? "folder" : "file"));
  icon.firstElementChild.classList.add("file-kind");
  const question = element("span", "file-question", "?");
  question.hidden = true;
  const dial = element("span", "file-dial");
  dial.hidden = true;
  const ring = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  ring.setAttribute("viewBox", "0 0 48 48");
  const track = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  const value = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  for (const circle of [track, value]) {
    circle.setAttribute("cx", "24");
    circle.setAttribute("cy", "24");
    circle.setAttribute("r", "21");
  }
  track.setAttribute("class", "file-dial-track");
  value.setAttribute("class", "file-dial-progress");
  value.setAttribute("pathLength", "100");
  ring.append(track, value);
  const percent = element("span", "file-dial-value", "0%");
  dial.append(ring, percent);
  icon.append(question, dial);
  const info = element("div", "file-info");
  const name = element("div", "file-name", job.name);
  name.title = job.name;
  const detail = job.folder ? `${job.count || "多个"} 个文件 · ${formatSize(job.total)}` : `${fileTypeName(job)} · ${formatSize(job.total)}`;
  info.append(name, element("div", "file-detail", detail));
  card.append(icon, info);
  card._icon = icon;
  card._question = question;
  card._dial = dial;
  card._dialProgress = value;
  card._dialValue = percent;
  updateFileCard(card, job);
  return card;
}
function updateFileCard(card, job) {
  const transferring = job.state === "传输中";
  const waiting = !job.outgoing && ["等待接收", "已同意"].includes(job.state);
  const failed = ["失败", "已取消"].includes(job.state);
  const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
  card._question.hidden = transferring || (!waiting && !failed);
  card._question.textContent = failed ? "!" : "?";
  card._dial.hidden = !transferring;
  card._dialProgress.style.strokeDashoffset = String(100 - progress);
  card._dialValue.textContent = `${Math.round(progress)}%`;
  card._icon.classList.toggle("is-waiting", waiting && !transferring);
  card._icon.classList.toggle("is-failed", failed);
  card.setAttribute("aria-label", transferring ? `${job.name}，已传输 ${Math.round(progress)}%` : job.name);
}
function updatePendingImage(message, job) {
  if (!message._imagePlaceholder) return;
  const failed = ["失败", "已取消"].includes(job.state);
  const text = failed ? "图片未接收" : job.state === "传输中"
    ? `正在接收 ${Math.round(Number(job.progress) || 0)}%`
    : "等待图片…";
  message._imagePlaceholderText.textContent = text;
  message._imagePlaceholder.classList.toggle("failed", failed);
  message._imageButton.classList.toggle("failed", failed);
}

let selected = "";
let loading = false;
let deviceSignature = "";
let chatSignature = "";
let currentUrl = "";
let remoteView = false;
let lastConnectionState = null;
let transportSignature = "";
const transportLabels = {auto: "自动加速", parallel: "多路并发 TCP", udp: "UDP 加密高速", direct: "Wi-Fi 直连优先", single: "单路兼容"};
const transportDescriptions = {auto: "智能选择当前最优链路", parallel: "3 路 TLS 通道并行传输", udp: "适合高速稳定的网络", direct: "优先使用热点或 Wi-Fi Direct", single: "兼容性最好的传统通道"};
let hotspotSignature = "";
let dropping = false;

async function refresh(forceScroll = false) {
  if (loading) return;
  loading = true;
  try {
    const state = await get_state(selected);
    selected = state.selected || "";
    renderDevices(state);
    renderConnection(state);
    renderHeader(state);
    renderChat(state, forceScroll);
    renderHotspot(state);
    $("status").textContent = state.status;
    $("debug-toggle").textContent = state.debug ? "关闭调试日志" : "开启调试日志";
    $("debug-open").hidden = !state.debug_exists;
    if ($("pair-modal").open) renderContacts(state.contacts);
  } catch (error) {
    $("status").textContent = "界面连接异常：" + errorMessage(error);
  } finally {
    loading = false;
  }
}

function renderDevices(state) {
  const signature = JSON.stringify([state.selected, state.devices]);
  if (signature === deviceSignature) return;
  deviceSignature = signature;
  const list = $("device-list");
  list.replaceChildren();
  for (const device of state.devices) {
    const button = element("button", "device" + (device.id === state.selected ? " active" : ""));
    const avatar = element("span", "device-avatar", device.name.trim().slice(0, 1).toUpperCase() || "设");
    const info = element("span", "device-info");
    info.append(element("span", "device-name", device.name), element("span", "device-ip", `${device.kind} · ${device.ip}`));
    const badges = element("span", "device-badges");
    if (device.pending) badges.append(element("span", "pending-badge", device.pending));
    if (device.active) badges.append(element("span", "active-dot"));
    button.append(avatar, info, badges);
    button.onclick = async () => {
      if (device.id === selected) return;
      try {
        await select_device(device.id);
        selected = device.id;
        chatSignature = "";
        await refresh(true);
      } catch (error) { toast(errorMessage(error)); }
    };
    list.append(button);
  }
  $("devices-empty").hidden = state.devices.length > 0;
}

function renderConnection(state) {
  lastConnectionState = state;
  if (state.current_url.startsWith("https://")) remoteView = true;
  const isRemote = remoteView || state.remote_starting;
  $("mode-lan").classList.toggle("active", !isRemote);
  $("mode-remote").classList.toggle("active", isRemote);
  $("mode-remote").textContent = state.remote_starting ? "正在建立…" : "远程连接";
  $("mode-remote").disabled = state.remote_starting || state.remote_stopping;
  $("connect-actions").hidden = isRemote;
  $("remote-start").hidden = !isRemote || state.remote_active || state.remote_starting;
  $("remote-start").textContent = state.custom_ssh?.host ? "通过自有 SSH 连接" : "通过默认服务连接";
  $("remote-config").hidden = !isRemote || state.remote_active || state.remote_starting;
  $("remote-config").textContent = state.custom_ssh?.host ? `自有 SSH：${state.custom_ssh.host}` : "自有 SSH 设置（可选）";
  $("remote-stop").hidden = !isRemote || !state.remote_active;
  $("remote-stop").disabled = state.remote_stopping;
  $("remote-stop").textContent = state.remote_stopping ? "正在关闭…" : "关闭远程链接";
  const remoteUnavailable = isRemote && !state.current_url.startsWith("https://");
  $("tunnel-label").textContent = isRemote
    ? (state.remote_starting ? "正在建立公网隧道" : state.remote_active ? (state.tunnel_kind || "公网隧道") : "远程未启动")
    : "仅当前网络可访问";
  $("qr").hidden = remoteUnavailable;
  $("qr-pending").hidden = !remoteUnavailable;
  $("qr-pending").classList.toggle("starting", state.remote_starting);
  if (!remoteUnavailable && $("qr").src !== state.qr) $("qr").src = state.qr || "";
  $("qr-title").textContent = remoteUnavailable
    ? (state.remote_starting ? "正在建立远程连接" : "远程链接尚未生成")
    : "扫码即可互传";
  $("qr-subtitle").textContent = remoteUnavailable
    ? (state.remote_starting ? "请稍候，无需重复点击" : "启动后显示公网二维码")
    : "手机无需安装应用";
  const short = state.current_url.replace(/^https?:\/\//, "").replace(/\/$/, "") || "暂无可用地址";
  $("address-text").textContent = remoteUnavailable
    ? (state.remote_starting ? "正在生成公网地址…" : "远程链接尚未生成")
    : short;
  $("address").title = remoteUnavailable ? "请先启动远程连接" : state.current_url;
  $("address").disabled = remoteUnavailable || !state.current_url;
  currentUrl = state.current_url;
  const select = $("address-list");
  const signature = JSON.stringify([state.addresses, state.current_url]);
  if (select.dataset.signature !== signature) {
    select.dataset.signature = signature;
    select.replaceChildren();
    for (const url of state.addresses) {
      const option = element("option", "", `${url.startsWith("https://") ? "远程" : "本地"} · ${url.replace(/^https?:\/\//, "")}`);
      option.value = url;
      option.selected = url === state.current_url;
      select.append(option);
    }
  }
  select.hidden = state.addresses.length <= 1 || remoteUnavailable;
}

function renderHeader(state) {
  const info = state.selected_info;
  $("peer-name").textContent = info ? info.name : "选择设备开始传输";
  const route = $("peer-route");
  route.replaceChildren(element("span", "online-dot"), document.createTextNode(info ? `${info.route} · ${info.ip}` : "等待设备连接"));
  const avatar = $("peer-avatar");
  avatar.textContent = info ? info.name.trim().slice(0, 1).toUpperCase() : "";
  if (!info) avatar.append(svg("devices"));
  $("transport-current").textContent = transportLabels[state.transport_mode] || state.transport_mode;
  const signature = JSON.stringify([state.transport_modes, state.transport_mode]);
  if (signature !== transportSignature) {
    transportSignature = signature;
    const menu = $("transport-menu");
    menu.replaceChildren();
    for (const mode of state.transport_modes) {
      const active = mode.id === state.transport_mode;
      const option = element("button", "transport-option" + (active ? " selected" : ""));
      option.type = "button";
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", String(active));
      const copy = element("span", "option-copy");
      copy.append(element("span", "option-name", mode.name), element("span", "option-description", transportDescriptions[mode.id] || "自定义传输通道"));
      const check = svg("check");
      check.classList.add("option-check");
      option.append(copy, check);
      option.onclick = async () => {
        closeTransportMenu();
        if (!active) await run(set_transport_mode(mode.id)).catch(() => {});
      };
      menu.append(option);
    }
  }
}

function actionButton(label, primary, handler) {
  const button = element("button", "mini-action" + (primary ? " primary" : ""), label);
  button.type = "button";
  button.onclick = event => {
    event.stopPropagation();
    Promise.resolve(handler()).catch(error => toast(errorMessage(error)));
  };
  return button;
}

function renderMessageActions(job, actions) {
  const signature = JSON.stringify([job.state, job.can_open, job.outgoing, job.clip, !!job.text, job.is_image]);
  if (actions.dataset.signature === signature) return;
  actions.dataset.signature = signature;
  actions.replaceChildren();
  actions.classList.toggle("always", (!job.outgoing && job.state === "等待接收") || job.state === "传输中");
  if (!job.outgoing && job.state === "等待接收") {
    actions.append(actionButton("接收", true, () => job_action(selected, job.id, "accept").then(refresh)));
  }
  if (["待发送", "整理中", "等待接收", "已同意", "传输中"].includes(job.state)) {
    actions.append(actionButton("取消", false, () => job_action(selected, job.id, "cancel").then(refresh)));
  }
  const isText = job.clip === "text" && !!job.text;
  if ((isText || job.is_image) && (job.can_open || (!job.outgoing && ["等待接收", "已同意", "传输中"].includes(job.state)))) {
    actions.append(actionButton(isText ? "复制文字" : "复制图片", false, () => copyJob(job)));
  }
  if (job.can_open) actions.append(actionButton("打开位置", false, () => reveal_job(selected, job.id)));
}

let chatScrollFrame = 0;
function cancelChatScroll() {
  if (chatScrollFrame) cancelAnimationFrame(chatScrollFrame);
  chatScrollFrame = 0;
}
function scrollChatToBottom() {
  const chat = $("chat");
  cancelChatScroll();
  const start = chat.scrollTop;
  const target = chat.scrollHeight - chat.clientHeight;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || Math.abs(target - start) < 2) {
    chat.scrollTop = target;
    return;
  }
  const started = performance.now();
  const step = now => {
    const progress = Math.min(1, (now - started) / 220);
    const eased = 1 - (1 - progress) ** 3;
    const currentTarget = chat.scrollHeight - chat.clientHeight;
    chat.scrollTop = start + (currentTarget - start) * eased;
    if (progress < 1) {
      chatScrollFrame = requestAnimationFrame(step);
    } else {
      chatScrollFrame = 0;
      chat.scrollTop = chat.scrollHeight;
    }
  };
  chatScrollFrame = requestAnimationFrame(step);
}

function buildMessage(job, animate = false) {
  const mine = job.outgoing;
  const wrap = element("article", "message" + (mine ? " mine" : "") + (job.state === "失败" ? " error" : "") + (animate ? " new" : ""));
  if (animate) wrap.addEventListener("animationend", () => wrap.classList.remove("new"), { once: true });
  wrap.dataset.id = job.id;
  const bubble = element("div", "bubble");
  const isText = job.clip === "text" && !!job.text;
  const isImage = job.is_image;
  let fileCard = null;
  let imageButton = null;
  let imagePlaceholder = null;
  let imagePlaceholderText = null;
  if (isText) {
    bubble.classList.add("text-bubble");
    bubble.append(element("p", "text-content", job.text));
  } else if (isImage) {
    imageButton = element("button", "image-button" + (job.has_thumb ? "" : " is-pending"));
    imageButton.type = "button";
    const image = element("img", "chat-image");
    image.alt = job.name;
    imagePlaceholder = element("div", "image-placeholder");
    const placeholderIcon = element("span", "image-placeholder-icon");
    placeholderIcon.append(svg("image"));
    imagePlaceholderText = element("span", "image-placeholder-text", "等待图片…");
    imagePlaceholder.append(placeholderIcon, imagePlaceholderText);
    imageButton.append(imagePlaceholder);
    imageButton.disabled = !job.has_thumb;
    if (job.has_thumb) {
      image.addEventListener("load", () => {
        const chat = $("chat");
        if (chat.scrollHeight - chat.scrollTop - chat.clientHeight < 160) scrollChatToBottom();
      });
      get_job_image(selected, job.id, false).then(result => {
        image.src = result.data;
        imageButton.replaceChildren(image);
        imageButton.disabled = false;
        imageButton.classList.remove("is-pending");
      }).catch(() => { imagePlaceholderText.textContent = "无法加载图片"; });
    }
    imageButton.onclick = () => { if (job.has_thumb) openImage(job); };
    bubble.append(imageButton);
  } else {
    fileCard = buildFileCard(job);
    bubble.append(fileCard);
  }
  if (job.can_open && !isImage) bubble.ondblclick = () => reveal_job(selected, job.id).catch(error => toast(errorMessage(error)));
  wrap.append(bubble);
  const meta = element("div", "message-meta");
  const actions = element("div", "message-actions");
  renderMessageActions(job, actions);
  const status = element("span", "message-status", job.status);
  const progress = element("div", "progress-track");
  const fill = element("div", "progress-fill");
  fill.style.width = `${job.progress}%`;
  progress.append(fill);
  progress.hidden = job.state !== "传输中";
  if (mine) {
    meta.append(status, progress, actions);
  } else {
    meta.append(actions, progress, status);
  }
  wrap.append(meta);
  wrap._bubble = bubble;
  wrap._status = status;
  wrap._progress = progress;
  wrap._fill = fill;
  wrap._actions = actions;
  wrap._fileCard = fileCard;
  wrap._imageButton = imageButton;
  wrap._imagePlaceholder = imagePlaceholder;
  wrap._imagePlaceholderText = imagePlaceholderText;
  updatePendingImage(wrap, job);
  return wrap;
}

async function copyJob(job) {
  if (job.is_image && job.can_open && !/\.(png|bmp)$/i.test(job.name)) {
    try {
      const source = await get_job_image(selected, job.id, true);
      const response = await fetch(source.data);
      if (!response.ok) throw new Error("无法读取图片");
      const bitmap = await createImageBitmap(await response.blob());
      const canvas = document.createElement("canvas");
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
      canvas.getContext("2d").drawImage(bitmap, 0, 0);
      bitmap.close();
      const blob = await new Promise((resolve, reject) => canvas.toBlob(
        value => value ? resolve(value) : reject(new Error("图片转换失败")), "image/png"
      ));
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error || new Error("图片转换失败"));
        reader.readAsDataURL(blob);
      });
      await copy_png_data(dataUrl);
      toast("图片已复制");
      return;
    } catch (_) {
    }
  }
  await copy_job(selected, job.id);
}

async function openImage(job) {
  try {
    const result = await get_job_image(selected, job.id, true);
    $("image-full").src = result.data;
    $("image-name").textContent = result.name;
    $("image-modal").showModal();
  } catch (error) { toast(errorMessage(error)); }
}

function renderChat(state, forceScroll) {
  const chat = $("chat");
  const nearBottom = chatScrollFrame !== 0 || chat.scrollHeight - chat.scrollTop - chat.clientHeight < 100;
  if (chatSignature !== state.selected) {
    chatSignature = state.selected;
    chat.replaceChildren();
    chat._entries = new Map();
    const empty = element("div", "chat-empty");
    empty.id = "chat-empty";
    const illustration = element("div", "empty-illustration");
    illustration.append(svg("logo"));
    empty.append(illustration, element("h2", "", state.selected ? "开始一次安全传输" : "近场分享，简单直接"));
    empty.append(element("p", "", state.selected ? "输入文字，或把文件、图片和文件夹拖进窗口。" : "选择左侧设备，然后发送文字、图片、文件或整个文件夹。"));
    const features = element("div", "feature-row");
    for (const text of ["TLS 加密", "多路并发", "断点续传"]) features.append(element("span", "", text));
    empty.append(features);
    chat.append(empty);
  }
  const entries = chat._entries || new Map();
  chat._entries = entries;
  const ids = new Set(state.jobs.map(job => job.id));
  for (const [id, entry] of entries) {
    if (!ids.has(id)) {
      entry.remove();
      entries.delete(id);
    }
  }
  let previousTime = 0;
  let added = false;
  let bodyChanged = false;
  for (const [index, job] of state.jobs.entries()) {
    const signature = JSON.stringify([
      job.outgoing, job.clip, job.text, job.is_image, job.is_image && job.can_open,
      job.has_thumb, job.folder, job.name, job.total, job.count,
    ]);
    let entry = entries.get(job.id);
    if (!entry) {
      entry = element("div", "message-entry");
      entry._message = buildMessage(job, true);
      entry._bodySignature = signature;
      entry.append(entry._message);
      entries.set(job.id, entry);
      added = true;
    } else if (entry._bodySignature !== signature) {
      const replacement = buildMessage(job);
      entry._message.replaceWith(replacement);
      entry._message = replacement;
      entry._bodySignature = signature;
      bodyChanged = true;
    }
    const showTime = job.ts && (!previousTime || job.ts - previousTime >= 300);
    const timeText = showTime ? formatTime(job.ts) : "";
    if (entry._timeText !== timeText) {
      entry.querySelector(".time-separator")?.remove();
      if (timeText) entry.prepend(element("div", "time-separator", timeText));
      entry._timeText = timeText;
    }
    if (showTime) previousTime = job.ts;
    const current = chat.children[index];
    if (current !== entry) chat.insertBefore(entry, current || $("chat-empty"));
    const card = entry._message;
    card.classList.toggle("error", job.state === "失败");
    card._bubble.ondblclick = job.can_open && !job.is_image
      ? () => reveal_job(selected, job.id).catch(error => toast(errorMessage(error)))
      : null;
    card._status.textContent = job.status;
    card._fill.style.width = `${job.progress}%`;
    card._progress.hidden = job.state !== "传输中";
    if (card._fileCard) updateFileCard(card._fileCard, job);
    updatePendingImage(card, job);
    renderMessageActions(job, card._actions);
  }
  $("chat-empty").hidden = state.jobs.length > 0;
  if (forceScroll || ((added || bodyChanged) && nearBottom)) scrollChatToBottom();
}

function renderContacts(contacts) {
  const box = $("contacts");
  box.replaceChildren();
  if (!contacts.length) return;
  for (const contact of contacts) {
    const row = element("div", "contact");
    const info = element("div", "contact-info");
    info.append(element("span", "contact-name", contact.name), element("span", "contact-endpoint", contact.endpoint));
    const forget = element("button", "", "移除");
    forget.type = "button";
    forget.onclick = () => run(forget_contact(contact.id), "已移除配对设备").catch(() => {});
    row.append(info, forget);
    box.append(row);
  }
}

function renderHotspot(state) {
  if (!$("hotspot-modal").open) return;
  const signature = JSON.stringify([state.hotspot, state.hotspot_running]);
  if (signature === hotspotSignature) return;
  hotspotSignature = signature;
  const content = $("hotspot-content");
  content.replaceChildren();
  const result = state.hotspot;
  if (state.hotspot_running && !result) {
    content.append(element("div", "loading-line", "正在读取热点状态…"));
  } else if (!result) {
    content.append(element("div", "loading-line", "点击按钮读取热点状态"));
  } else if (!result.ok) {
    content.append(element("div", "hotspot-error", result.error || "热点状态不可用"));
  } else {
    const ready = element("div", "hotspot-ready");
    if (result.qr) {
      const image = element("img");
      image.src = result.qr;
      image.alt = "Wi-Fi 连接二维码";
      ready.append(image);
    }
    const info = element("div", "hotspot-info");
    info.append(element("div", "hotspot-state", result.on ? `热点已开启 · ${result.clients || 0} 台设备` : "热点未开启"));
    const list = element("dl");
    for (const [label, value] of [["Wi-Fi 名称", result.ssid || "由系统管理"], ["连接密码", result.key || "由系统管理"]]) {
      list.append(element("dt", "", label), element("dd", "", value));
    }
    info.append(list);
    ready.append(info);
    content.append(ready);
  }
  $("hotspot-toggle").disabled = state.hotspot_running;
  $("hotspot-toggle").textContent = state.hotspot_running ? "请稍候…" : result?.on ? "关闭热点" : "一键开启";
}

async function sendMessage() {
  const box = $("message");
  const text = box.value;
  if (!text.trim() || !selected) {
    if (!selected) toast("请先选择一台设备");
    return;
  }
  $("send").disabled = true;
  try {
    if (await send_text(text)) {
      box.value = "";
      box.style.height = "auto";
      await refresh(true);
    }
  } catch (error) { toast(errorMessage(error)); }
  finally { $("send").disabled = !box.value.trim(); }
}

async function pasteNative() {
  try { await paste_clipboard(); await refresh(true); }
  catch (error) { toast(errorMessage(error)); }
}

async function visitEntry(entry, parent, output) {
  const path = parent ? `${parent}/${entry.name}` : entry.name;
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    output.push({ path, file, directory: false });
  } else if (entry.isDirectory) {
    output.push({ path, directory: true });
    const reader = entry.createReader();
    for (;;) {
      const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!children.length) break;
      for (const child of children) await visitEntry(child, path, output);
    }
  }
}

async function uploadDroppedEntry(entry) {
  const session = await begin_drop(selected, entry.name, entry.isDirectory);
  try {
    const entries = [];
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      entries.push({ path: "", file, directory: false });
    } else {
      await visitEntry(entry, "", entries);
    }
    let completed = 0;
    for (const item of entries) {
      if (item.directory && item.path === entry.name) continue;
      const query = `?path=${encodeURIComponent(item.path)}${item.directory ? "&dir=1" : ""}`;
      const response = await fetch(session.url + query, {
        method: "POST",
        headers: { "Content-Type": "text/plain" },
        body: item.directory ? new Blob([], { type: "text/plain" }) : new Blob([item.file], { type: "text/plain" }),
      });
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        throw new Error(result.error || `拖放上传失败 (${response.status})`);
      }
      completed++;
      $("status").textContent = `正在暂存 ${entry.name} · ${completed}/${entries.length}`;
    }
    await finish_drop(session.token);
  } catch (error) {
    await cancel_drop(session.token).catch(() => {});
    throw error;
  }
}

$("send").onclick = sendMessage;
$("message").addEventListener("input", () => {
  $("send").disabled = !$("message").value.trim();
  $("message").style.height = "auto";
  $("message").style.height = `${Math.min(140, $("message").scrollHeight)}px`;
});
$("message").addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendMessage();
  }
});
$("pick-files").onclick = () => run(pick_files()).catch(() => {});
$("pick-folder").onclick = () => run(pick_folder()).catch(() => {});
$("paste").onclick = pasteNative;
$("refresh").onclick = () => run(refresh_devices(), "已刷新设备列表").catch(() => {});
$("open-folder").onclick = () => run(open_received_folder()).catch(() => {});
$("address").onclick = () => currentUrl && run(copy_address(currentUrl), "连接地址已复制").catch(() => {});
$("address-list").onchange = event => {
  remoteView = event.target.value.startsWith("https://");
  run(set_address(event.target.value)).catch(() => {});
};
$("mode-lan").onclick = () => {
  remoteView = false;
  const option = Array.from($("address-list").options).find(item => item.value.startsWith("http://"));
  if (lastConnectionState) renderConnection(lastConnectionState);
  if (option) run(set_address(option.value)).catch(() => {});
};
$("mode-remote").onclick = () => {
  remoteView = true;
  if (lastConnectionState?.remote_active) run(start_remote()).catch(() => {});
  else if (lastConnectionState) renderConnection(lastConnectionState);
};
$("remote-start").onclick = () => run(start_remote()).catch(() => {});
$("remote-stop").onclick = () => run(stop_remote()).catch(() => {});
$("remote-config").onclick = async () => {
  try {
    const settings = (await get_state(selected)).custom_ssh;
    $("ssh-host").value = settings.host || "";
    $("ssh-username").value = settings.username || "landrop";
    $("ssh-port").value = settings.ssh_port || 22;
    $("ssh-remote-port").value = settings.remote_port || 18080;
    $("ssh-key").value = settings.key_path || "";
    $("ssh-modal").showModal();
  } catch (error) { toast(errorMessage(error)); }
};
$("ssh-form").onsubmit = async event => {
  event.preventDefault();
  try {
    await save_ssh_settings({
      host: $("ssh-host").value,
      username: $("ssh-username").value,
      ssh_port: Number($("ssh-port").value),
      remote_port: Number($("ssh-remote-port").value),
      key_path: $("ssh-key").value,
    });
    $("ssh-modal").close();
    toast("远程服务器设置已保存");
    await refresh();
  } catch (error) { toast(errorMessage(error)); }
};
function closeTransportMenu() {
  $("transport-menu").hidden = true;
  $("transport-dropdown").classList.remove("open");
  $("transport-button").setAttribute("aria-expanded", "false");
}
$("transport-button").onclick = () => {
  const open = $("transport-menu").hidden;
  $("transport-menu").hidden = !open;
  $("transport-dropdown").classList.toggle("open", open);
  $("transport-button").setAttribute("aria-expanded", String(open));
};
document.addEventListener("pointerdown", event => {
  if (!event.target.closest("#transport-dropdown")) closeTransportMenu();
});
document.addEventListener("keydown", event => { if (event.key === "Escape") closeTransportMenu(); });
$("debug-toggle").onclick = () => run(toggle_debug()).catch(() => {});
$("debug-open").onclick = () => run(open_debug_log()).catch(() => {});

$("pair-open").onclick = async () => {
  $("pair-modal").showModal();
  $("pair-address").focus();
  try { renderContacts((await get_state(selected)).contacts); } catch (error) { toast(errorMessage(error)); }
};
$("pair-form").onsubmit = async event => {
  event.preventDefault();
  try {
    await start_pair($("pair-address").value);
    $("pair-address").value = "";
    $("pair-modal").close();
    toast("正在配对，请稍候");
    await refresh();
  } catch (error) { toast(errorMessage(error)); }
};
$("hotspot-open").onclick = () => {
  hotspotSignature = "";
  $("hotspot-modal").showModal();
  run(hotspot_action("status")).catch(() => {});
};
$("hotspot-toggle").onclick = () => {
  const on = $("hotspot-toggle").textContent === "关闭热点";
  run(hotspot_action(on ? "stop" : "start")).catch(() => {});
};
$("hotspot-settings").onclick = () => run(open_hotspot_settings()).catch(() => {});
for (const button of document.querySelectorAll(".modal-close")) {
  button.onclick = () => button.closest("dialog").close();
}
$("image-modal").onclick = event => { if (event.target === $("image-modal") || event.target.closest(".image-close")) $("image-modal").close(); };

document.addEventListener("paste", event => {
  if (Array.from(event.clipboardData?.files || []).length) {
    event.preventDefault();
    pasteNative();
  }
});
document.addEventListener("keydown", event => {
  if (event.ctrlKey && event.key.toLowerCase() === "v" && !event.target.closest("textarea,input,[contenteditable=true]")) {
    event.preventDefault();
    pasteNative();
  }
});

let dragDepth = 0;
document.addEventListener("dragenter", event => {
  event.preventDefault();
  if (dropping) return;
  dragDepth++;
  $("drop-target").textContent = selected ? `发送到 ${$("peer-name").textContent}` : "请先选择一台接收设备";
  $("drop-overlay").classList.add("show");
});
document.addEventListener("dragover", event => { event.preventDefault(); });
document.addEventListener("dragleave", event => {
  event.preventDefault();
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) $("drop-overlay").classList.remove("show");
});
document.addEventListener("drop", async event => {
  event.preventDefault();
  dragDepth = 0;
  $("drop-overlay").classList.remove("show");
  if (!selected || dropping) {
    if (!selected) toast("请先选择一台设备");
    return;
  }
  const entries = Array.from(event.dataTransfer?.items || [], item => item.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) {
    toast("请使用文件或文件夹按钮发送此内容");
    return;
  }
  dropping = true;
  try {
    for (const entry of entries) await uploadDroppedEntry(entry);
    toast(`已加入 ${entries.length} 个发送项目`);
    await refresh(true);
  } catch (error) { toast(errorMessage(error)); }
  finally { dropping = false; $("status").textContent = "发送项目已准备"; }
});

$("window-min").onclick = () => __window_minimize();
$("window-max").onclick = () => __window_toggle_maximize();
$("window-close").onclick = () => __window_close();
$("titlebar").addEventListener("mousedown", event => {
  if (event.button === 0 && !event.target.closest(".window-controls")) __window_start_move();
});
$("titlebar").addEventListener("dblclick", event => {
  if (!event.target.closest(".window-controls")) __window_toggle_maximize();
});
function syncMaximizeRect() {
  const rect = $("window-max").getBoundingClientRect();
  const scale = window.devicePixelRatio || 1;
  __window_set_maximize_rect(rect.left * scale, rect.top * scale, rect.right * scale, rect.bottom * scale);
}
new ResizeObserver(syncMaximizeRect).observe($("window-max"));
window.addEventListener("resize", syncMaximizeRect);
$("chat").addEventListener("wheel", cancelChatScroll, { passive: true });
$("chat").addEventListener("pointerdown", cancelChatScroll);
window.app = {
  setMaximized(maximized) {
    $("max-icon").setAttribute("href", maximized ? "#i-restore" : "#i-maximize");
    $("window-max").setAttribute("aria-label", maximized ? "还原" : "最大化");
    syncMaximizeRect();
  },
};

refresh(true);
setInterval(refresh, 500);
