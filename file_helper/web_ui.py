"""网页端聊天式收发界面（支持 WebRTC P2P 直连、文字即时发、图片/≤10MB 自动接收、同行按钮与防抖更新）。"""

PAGE = r"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>文件传输助手</title><style>
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:#eef4f1;color:#163731;font:15px/1.5 system-ui,"Microsoft YaHei",sans-serif}
#app{display:flex;flex-direction:column;height:100dvh;max-width:780px;margin:0 auto;background:#f4f8f6;border-left:1px solid #d5e2dc;border-right:1px solid #d5e2dc}
#app.over{outline:2px dashed #12675c;outline-offset:-4px;background:#eaf4f0}
header{display:flex;align-items:center;gap:10px;padding:12px 16px;background:#ffffff;border-bottom:1px solid #d9e5e0;flex-shrink:0}
header h1{margin:0;font-size:16px;font-weight:700;letter-spacing:.2px}
#badge{margin-left:auto;font-size:12px;padding:3px 10px;border-radius:999px;background:#e6f1ea;color:#155749;white-space:nowrap}
#badge.ok{background:#ddf3ea;color:#0d6558}#badge.warn{background:#f4efe4;color:#7a5b1e}
#diag-open{border:1px solid #cfe0d9;border-radius:8px;padding:4px 8px;background:#f7fbf9;color:#41685e;font:12px system-ui;white-space:nowrap}
#diag{width:min(92vw,680px);padding:12px}
#diag h2{margin:0 0 5px;font-size:16px}
#diag p{margin:0 0 9px;color:#657d75;font-size:12px}
#diag-log{display:block;width:100%;height:48vh;min-height:220px;resize:none;border:1px solid #cfe0d9;border-radius:8px;padding:9px;background:#f5f8f7;color:#284a42;font:11px/1.55 ui-monospace,Consolas,monospace;user-select:text;white-space:pre-wrap;overflow-wrap:anywhere}
.diag-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:10px}
.diag-actions button{border:1px solid #c7dbd2;border-radius:8px;padding:7px 14px;background:#edf5f1;color:#155749;font:13px system-ui}
.diag-actions button.primary{background:#12675c;border-color:#12675c;color:white}
#lan-tip{display:none;align-items:center;gap:8px;padding:8px 14px;background:#fef7e6;border-bottom:1px solid #edd9a3;color:#6e4e10;font-size:12.5px;flex-shrink:0}
#lan-tip.show{display:flex}
#lan-tip a{margin-left:auto;padding:4px 10px;border-radius:7px;background:#12675c;color:#fff;text-decoration:none;font-size:12px;white-space:nowrap}
#lan-tip button{border:0;background:transparent;color:#7a5b1e;cursor:pointer;font-size:15px;line-height:1;padding:2px 4px}
#chat{flex:1;overflow-y:auto;padding:14px 14px 10px;display:flex;flex-direction:column;gap:10px}
.empty{margin:auto;text-align:center;color:#6b827b;font-size:14px;padding:24px 12px}
.time-sep{align-self:center;font-size:11.5px;color:#839791;padding:2px 8px}
.msg{display:flex;flex-direction:row;align-items:flex-end;gap:6px;max-width:92%}
.msg.me{align-self:flex-end;flex-direction:row-reverse}
.msg.peer{align-self:flex-start}
.msg.new{animation:msg-in .18s ease-out}
@keyframes msg-in{from{opacity:0;transform:translateY(7px)}to{opacity:1;transform:translateY(0)}}
@media(prefers-reduced-motion:reduce){.msg.new{animation:none}}
.bubble{border-radius:14px;padding:9px 12px;background:#ffffff;border:1px solid #d7e4de;box-shadow:0 1px 2px rgba(15,48,40,.04);max-width:100%;overflow-wrap:anywhere}
.msg.me .bubble{background:#dff2eb;border-color:#bfe2d5;border-top-right-radius:4px}
.msg.peer .bubble{background:#ffffff;border-color:#d7e4de;border-top-left-radius:4px}
.msg.me .bubble.text-only{background:#12675c;color:#ffffff;border-color:#12675c}
.text-body{white-space:pre-wrap;word-break:break-word;font-size:15px;line-height:1.5;margin:0}
.chat-img{display:block;max-width:min(240px,64vw);max-height:240px;width:auto;height:auto;border-radius:9px;cursor:zoom-in;background:#eaf0ed}
.image-frame{position:relative;max-width:100%}
.image-wait{width:min(240px,64vw);height:150px;border-radius:9px;background:linear-gradient(145deg,#e5efeb,#f4f8f6);color:#68847a;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;overflow:hidden;position:relative}
.image-wait::after{content:"";position:absolute;inset:0;background:linear-gradient(105deg,transparent 30%,#ffffff80 48%,transparent 66%);transform:translateX(-100%);animation:image-shine 1.8s ease-in-out infinite}
.image-wait-logo{width:38px;height:38px;display:grid;place-items:center;border:1px solid #cbded5;border-radius:11px;background:#ffffff80;color:#4d7a6a;font-size:15px;font-weight:600}
.image-wait-text{font-size:12px;font-variant-numeric:tabular-nums}
@keyframes image-shine{55%,100%{transform:translateX(100%)}}
.fcard{display:flex;align-items:center;gap:10px;min-width:190px}
.fcard img.ficon{width:30px;height:30px;flex-shrink:0}
.finfo{flex:1;min-width:0}
.fname{font-weight:600;font-size:14px;word-break:break-all;line-height:1.35}
.fsub{font-size:12px;color:#5a726b;margin-top:2px}
.meta{display:flex;align-items:center;gap:5px;margin:0 0 2px;font-size:11.5px;color:#6b817a;flex-shrink:0;white-space:nowrap}
.msg.me .meta{justify-content:flex-end}
.mini-btn{border:0;border-radius:7px;padding:4px 8px;background:#e6f1ea;color:#155749;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:3px;font-size:12px;line-height:1}
.mini-btn.primary{background:#12675c;color:#fff}
.mini-btn svg{width:15px;height:15px}
.mini-btn:hover{filter:brightness(.96)}
#composer{background:#ffffff;border-top:1px solid #d9e5e0;padding:8px 12px 10px;flex-shrink:0}
.cbar{display:flex;align-items:flex-end;gap:8px}
button.icon{font:inherit;border:1px solid #cfe0d9;border-radius:10px;width:38px;height:38px;padding:0;background:#f7fbf9;color:#155749;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;flex-shrink:0}
button.icon.primary{background:#12675c;border-color:#12675c;color:#ffffff}
button.icon:disabled{opacity:.5}
button.icon svg{width:19px;height:19px}
#msg{flex:1;min-width:0;min-height:38px;max-height:110px;resize:none;border:1px solid #cfe0d9;border-radius:10px;padding:8px 11px;font:15px/1.4 system-ui,"Microsoft YaHei",sans-serif;color:#163731;background:#fafcfb;outline:none}
#msg:focus{border-color:#12675c;background:#ffffff}
#status{font-size:12px;color:#5d746d;margin-top:5px;min-height:1.2em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
form{margin:0;display:inline-flex}
#context{position:fixed;margin:0;padding:4px;background:white;border:1px solid #bbcec6;border-radius:8px;box-shadow:0 3px 14px #22473730;z-index:20}
#context button{border:0;background:transparent;color:#163731;padding:6px 12px;border-radius:6px;cursor:pointer;font:14px system-ui}
#context button:hover{background:#e6f1ea}
dialog{max-width:min(92vw,720px);border:1px solid #bbcec6;border-radius:12px;padding:14px;color:inherit}
dialog textarea{width:100%;min-height:140px;font:14px system-ui}
dialog img.full{display:block;width:auto;height:auto;max-width:84vw;max-height:74vh;margin:0 auto;border-radius:8px}
@media(max-width:520px){#app{border:0}.msg{max-width:94%}}
</style>
<div id="app">
 <header><h1>文件传输助手</h1><span id="badge">正在连接…</span><button id="diag-open" type="button">诊断</button></header>
 <div id="lan-tip"><span>检测到与电脑在同一局域网，建议改用本地局域网连接以获得更快速度</span><a id="lan-go" href="#">切到本地</a><button id="lan-close" title="关闭">×</button></div>
 <div id="chat"><div class="empty" id="empty">输入文字直接发，粘贴/拖入图片或 ≤10 MB 文件/文件夹将自动接收，大文件需确认下载。</div></div>
 <div id="composer">
  <div class="cbar">
   <button class="icon" id="pick"></button>
   <button class="icon" id="dir"></button>
   <textarea id="msg" rows="1" placeholder="输入消息…"></textarea>
   <button class="icon primary" id="send"></button>
  </div>
  <div id="status" role="status"></div>
  <input hidden type="file" id="files" multiple>
  <input hidden type="file" id="folder" webkitdirectory multiple>
 </div>
</div>
<dialog id="diag"><h2>远程连接诊断</h2><p>复现一次 P2P 失败后点击“复制日志”。日志含网络地址，仅保存于当前页面会话，请发给你信任的人排查。</p><textarea id="diag-log" readonly spellcheck="false"></textarea><div class="diag-actions"><button id="diag-close" type="button">关闭</button><button id="diag-copy" class="primary" type="button">复制日志</button></div></dialog>
<script>
const base='__BASE__', $=id=>document.getElementById(id), bodies=new Map(), running=new Set();
const localClips=new Map(), localTexts=new Map(), localUrls=new Map(), autoDone=new Set(), autoBlobs=new Map(), ackedInline=new Set(), imageLoads=new Set();
const el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined&&text!=='')n.textContent=text;return n};
function id(){return Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('')}
function size(n,base=1024){let i=0;while(n>=base&&i<4){n/=base;i++}return n.toFixed(i?1:0)+' '+['B','KB','MB','GB','TB'][i]}
function fmtTime(ts){if(!ts)return '';const d=new Date(ts*1000),now=new Date(),hm=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');return d.toDateString()===now.toDateString()?('今天 '+hm):((d.getMonth()+1)+'/'+d.getDate()+' '+hm)}
function scrollChatToBottom(chat=$('chat')){chat.scrollTo({top:chat.scrollHeight,behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'})}
const diagKey=base+'-diagnostics',diagEvents=[],serverDiagSeen=new Set();
let rtcDiagFetching=false, rtcServerId='', rtcServerEvents=[];
try{const saved=JSON.parse(sessionStorage.getItem(diagKey)||'[]');if(Array.isArray(saved))diagEvents.push(...saved.slice(-240))}catch{}
function renderDiag(){const box=$('diag-log');box.value=diagEvents.join('\n');box.scrollTop=box.scrollHeight}
function appendDiag(line){diagEvents.push(line);if(diagEvents.length>300)diagEvents.splice(0,diagEvents.length-300);try{sessionStorage.setItem(diagKey,JSON.stringify(diagEvents))}catch{}if($('diag').open)renderDiag()}
function diagLog(message,details){const d=new Date(),time=String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0')+':'+String(d.getSeconds()).padStart(2,'0')+'.'+String(d.getMilliseconds()).padStart(3,'0');let suffix='';if(details!==undefined)suffix=' '+(typeof details==='string'?details:JSON.stringify(details));appendDiag(time+' '+message+suffix)}
function showServerDiag(events){if(!Array.isArray(events))return;for(const event of events){if(typeof event==='string'&&!serverDiagSeen.has(event)){serverDiagSeen.add(event);appendDiag(event);if(rtcServerId&&event.startsWith('PC '+rtcServerId+' '))rtcServerEvents.push(event)}}}
async function syncRtcDiagnostics(){if(rtcDiagFetching)return;rtcDiagFetching=true;try{const result=await api('webrtc-diagnostics');showServerDiag(result.diagnostics)}catch(ex){diagLog('读取 PC 诊断失败',ex.message||String(ex))}finally{rtcDiagFetching=false}}
$('diag-open').onclick=()=>{$('diag').showModal();renderDiag();syncRtcDiagnostics()};
$('diag-close').onclick=()=>$('diag').close();
$('diag-copy').onclick=async()=>{await syncRtcDiagnostics();renderDiag();const box=$('diag-log');try{await navigator.clipboard.writeText(box.value)}catch{box.focus();box.select();document.execCommand('copy')}const button=$('diag-copy');button.textContent='已复制';setTimeout(()=>button.textContent='复制日志',1600)};
window.addEventListener('error',e=>diagLog('页面脚本错误',e.message));
window.addEventListener('unhandledrejection',e=>diagLog('未处理的异步错误',String(e.reason)));
diagLog('页面启动',{协议:location.protocol,主机:location.hostname,浏览器:navigator.userAgent,WebRTC支持:!!window.RTCPeerConnection});
let lanTipDismissed=false;
$('lan-close').onclick=()=>{lanTipDismissed=true;$('lan-tip').classList.remove('show')};
async function api(route,data,signal){const headers={'X-Pinggy-No-Screen':'1'};
 const options=data===undefined?{headers}:{method:'POST',headers,body:data instanceof Blob?data:JSON.stringify(data),signal};
 const r=await fetch(base+'/'+route,{...options,cache:'no-store'});
 if(!lanTipDismissed&&r.headers.get('X-Same-Lan')==='1'){
  const lu=r.headers.get('X-Lan-Url')||'';
  const a=$('lan-go');if(lu){a.href=lu;a.style.display=''}else{a.style.display='none'}
  $('lan-tip').classList.add('show');
 }
 if(!r.ok){const j=await r.json().catch(()=>({}));const e=Error(j.error||('HTTP '+r.status));e.status=r.status;throw e}
 return r.json()}
function error(e){$('status').textContent=e.message||String(e)}
const shapes={'选文件':'M5 3h9l5 5v13H5z M14 3v6h5','选文件夹':'M2 7h8l2 2h10l-3 11H2z',
 '发送':'M2 3l20 9-20 9 4-8 10-1-10-1z','接收':'M3 12l6 6L21 5','拒绝':'M5 5l14 14M19 5L5 19',
 '保存文件':'M12 2v13M6 10l6 6 6-6M3 17v4h18v-4','复制':'M9 9h10v10H9z M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1'};
shapes['取消']=shapes['拒绝'];
function symbol(b,label){b.title=label;b.setAttribute('aria-label',label);const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),p=document.createElementNS(ns,'path');
 svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');p.setAttribute('d',shapes[label]||shapes['保存文件']);
 p.setAttribute('stroke','currentColor');p.setAttribute('stroke-width','1.8');p.setAttribute('stroke-linejoin','round');p.setAttribute('stroke-linecap','round');p.setAttribute('fill','none');svg.append(p);b.replaceChildren(svg);return b}
for(const [i,s] of [['pick','选文件'],['dir','选文件夹'],['send','发送']])symbol($(i),s);
function miniBtn(label,fn,primary=false){const b=symbol(el('button','mini-btn'+(primary?' primary':'')),label);b.onclick=()=>Promise.resolve().then(fn).catch(error);return b}

async function sendItem(d){
 const jid=id();
 const payload={id:jid,rows:d.rows,clip:d.clip||''};
 if(d.text!==undefined)payload.text=d.text;
 if(d.clip==='text'&&d.text!==undefined)localTexts.set(jid,d.text);
 if(d.files.length===1&&((d.clip==='image')||/\.(png|jpe?g|gif|webp|bmp)$/i.test(d.files[0].name))){
  localUrls.set(jid,URL.createObjectURL(d.files[0]));
 }
 if(d.clip||d.files.length===1)localClips.set(jid,d.files[0]);
 let res=null;
 for(let t=0;t<3;t++){try{res=await api('offer',payload);break}catch(ex){if(t===2)throw ex;await new Promise(r=>setTimeout(r,500*(t+1)))}}
 if(res.state!=='已完成'){
  bodies.set(jid,new Blob(d.files));
  sessionStorage.setItem(base+jid,'sent');
  if(res.state==='已同意')upload(res);
 }
 await refresh(true);
}
async function sendText(){
 const box=$('msg'), raw=box.value;
 if(!raw||!raw.trim())return;
 box.value='';box.style.height='auto';
 const f=new File([raw],'文本消息-'+Date.now()+'.txt',{type:'text/plain;charset=utf-8'});
 await sendItem({rows:[[f.name,f.size]],files:[f],clip:'text',text:raw});
}
$('send').onclick=()=>sendText().catch(error);
$('msg').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();sendText().catch(error)}});
$('msg').addEventListener('input',()=>{const b=$('msg');b.style.height='auto';b.style.height=Math.min(110,b.scrollHeight)+'px'});
$('pick').onclick=()=>$('files').click();
$('dir').onclick=()=>$('folder').click();
$('files').onchange=e=>{for(const f of e.target.files)sendItem({rows:[[f.name,f.size]],files:[f],clip:f.type.startsWith('image/')?'image':''}).catch(error);e.target.value=''};
$('folder').onchange=e=>{const selected=Array.from(e.target.files||[]);e.target.value='';if(!selected.length)return;
 if(selected.some(f=>!f.webkitRelativePath)){
  if(selected.length===1){const f=selected[0];sendItem({rows:[[f.name,f.size]],files:[f],clip:f.type.startsWith('image/')?'image':''}).catch(error);return}
  const folderName='手机文件-'+new Date().toISOString().slice(0,19).replace(/[:T]/g,'-');
  const d={rows:[[folderName,null]],files:selected};for(const f of selected)d.rows.push([folderName+'/'+f.name,f.size]);
  $('status').textContent='浏览器无法读取原目录，已将 '+selected.length+' 个文件打包为新文件夹';sendItem(d).catch(error);return
 }
 const groups=new Map();for(const f of selected){const relative=f.webkitRelativePath,parts=relative.split('/');let d=groups.get(parts[0]);
 if(!d){d={rows:[],files:[],dirs:new Set()};groups.set(parts[0],d)}for(let i=1;i<parts.length;i++){const p=parts.slice(0,i).join('/');if(!d.dirs.has(p)){d.dirs.add(p);d.rows.push([p,null])}}
 d.rows.push([relative,f.size]);d.files.push(f)}for(const d of groups.values())sendItem(d).catch(error)};
async function visit(entry,parent,d){const path=parent+entry.name;if(entry.isFile){const f=await new Promise((ok,no)=>entry.file(ok,no));d.rows.push([path,f.size]);d.files.push(f)}
 else{d.rows.push([path,null]);const reader=entry.createReader();for(;;){const children=await new Promise((ok,no)=>reader.readEntries(ok,no));if(!children.length)break;for(const c of children)await visit(c,path+'/',d)}}}
document.addEventListener('paste',async e=>{
 if(!e.clipboardData)return;
 const inInput=!!e.target.closest?.('input,textarea,[contenteditable="true"]');
 const data=e.clipboardData, text=data.getData('text/plain');
 const items=Array.from(data.items||[]).filter(x=>x.kind==='file').map(x=>({entry:x.webkitGetAsEntry?.(),file:x.getAsFile()}));
 const files=Array.from(data.files||[]);
 if(items.length||files.length){
  e.preventDefault();
  try{
   if(items.length){for(const {entry,file} of items){const clip=file?.type.startsWith('image/')?'image':'';
    if(entry){const d={rows:[],files:[],clip:entry.isDirectory?'':clip};await visit(entry,'',d);await sendItem(d)}
    else if(file)await sendItem({rows:[[file.name,file.size]],files:[file],clip})}}
   else{for(const f of files)await sendItem({rows:[[f.name,f.size]],files:[f],clip:f.type.startsWith('image/')?'image':''})}
  }catch(ex){error(ex)}
 }else if(text&&!inInput){
  e.preventDefault();
  const f=new File([text],'文本消息-'+Date.now()+'.txt',{type:'text/plain;charset=utf-8'});
  sendItem({rows:[[f.name,f.size]],files:[f],clip:'text',text}).catch(error);
 }
});
const appEl=$('app');
appEl.ondragover=e=>{e.preventDefault();appEl.classList.add('over')};
appEl.ondragleave=e=>{if(e.target===appEl)appEl.classList.remove('over')};
appEl.ondrop=async e=>{e.preventDefault();appEl.classList.remove('over');const entries=Array.from(e.dataTransfer.items||[],x=>x.webkitGetAsEntry?.()).filter(Boolean);
 try{if(entries.length){for(const entry of entries){const d={rows:[],files:[]};await visit(entry,'',d);await sendItem(d)}}
  else{for(const f of e.dataTransfer.files)await sendItem({rows:[[f.name,f.size]],files:[f],clip:f.type.startsWith('image/')?'image':''})}}catch(ex){error(ex)}};

const controllers=new Map(), rtcCallbacks=new Map(), rtcDowns=new Map();
let rtcPC=null, rtcDC=null, rtcReady=false, rtcState='idle', rtcTries=0, rtcWaiters=[];
let rtcCandidateMappings=new Map(), rtcSymmetricNAT=false;
function notifyRTC(){const ws=rtcWaiters;rtcWaiters=[];ws.forEach(f=>f(rtcReady))}
function waitRTC(ms=3800){
 if(rtcReady&&rtcDC?.readyState==='open')return Promise.resolve(true);
 if(rtcState!=='connecting')return Promise.resolve(false);
 return new Promise(r=>{let done=false;const fin=v=>{if(!done){done=true;r(v)}};rtcWaiters.push(fin);setTimeout(()=>fin(rtcReady&&rtcDC?.readyState==='open'),ms)});
}
function hexToBytes16(h){const a=new Uint8Array(16);for(let i=0;i<16;i++)a[i]=parseInt(h.slice(i*2,i*2+2),16);return a}
function bytes16ToHex(a){let s='';for(let i=0;i<16;i++)s+=a[i].toString(16).padStart(2,'0');return s}
async function logRtcStats(pc,stage){
 if(!pc)return;
 try{
  const report=await pc.getStats(),candidates=new Map(),pairs=[];
  for(const stat of report.values())if(stat.type==='local-candidate'||stat.type==='remote-candidate')candidates.set(stat.id,{方向:stat.type==='local-candidate'?'手机':'PC',类型:stat.candidateType,地址:stat.address||stat.ip||'',端口:stat.port,协议:stat.protocol});
  for(const stat of report.values())if(stat.type==='candidate-pair'&&(stat.nominated||stat.state==='succeeded'||stat.state==='failed'))pairs.push({状态:stat.state,已选定:!!stat.nominated,本地:candidates.get(stat.localCandidateId),远端:candidates.get(stat.remoteCandidateId),发送字节:stat.bytesSent,接收字节:stat.bytesReceived});
  diagLog(stage,pairs.length?pairs.slice(0,4):'尚无成功或选定的 ICE 候选对');
 }catch(ex){diagLog(stage+'：读取统计失败',ex.message||String(ex))}
}
function noteRTCCandidate(candidate){
 if(!candidate.includes(' typ srflx '))return;
 const parts=candidate.trim().split(/\s+/),ip=parts[4],port=parts[5],raddr=parts[parts.indexOf('raddr')+1],rport=parts[parts.indexOf('rport')+1];
 if(!ip||!port||!raddr||!rport)return;
 const key=ip+'|'+raddr+'|'+rport,ports=rtcCandidateMappings.get(key)||new Set();
 ports.add(port);rtcCandidateMappings.set(key,ports);
 if(ports.size>1&&!rtcSymmetricNAT){rtcSymmetricNAT=true;diagLog('检测到对称 NAT 候选特征',{本机地址:raddr+':'+rport,公网地址:ip,不同映射端口:Array.from(ports)})}
}
function scheduleRTCRetry(transient=false){
 if(rtcTries>=3){diagLog('已完成三次 P2P 尝试，使用 HTTPS 公网中转');return}
 const progressed=rtcServerEvents.some(event=>/收到手机 STUN|收到 DTLS|DTLS 加密握手完成|DataChannel 已打开/.test(event));
 if(!transient&&rtcSymmetricNAT&&!progressed){diagLog('对称 NAT 下未收到手机 UDP 或 DTLS 数据，不再重复打洞，使用 HTTPS 公网中转');return}
 diagLog(progressed?'已有 UDP 或 DTLS 进展，将重试 P2P':transient?'信令或初始化异常，将重试 P2P':'未确认对称 NAT，将再尝试一次 P2P');
 setTimeout(initRTC,2500);
}
async function initRTC(){
 if(!window.RTCPeerConnection||rtcState==='connecting'||rtcReady)return;
 if(rtcPC){try{rtcPC.close()}catch{}rtcPC=null}
 rtcState='connecting';rtcReady=false;rtcDC=null;rtcTries++;
 rtcCandidateMappings=new Map();rtcSymmetricNAT=false;rtcServerId='';rtcServerEvents=[];
 diagLog('开始建立 P2P',{尝试次数:rtcTries});
 let offerSent=false, pendingCands=[];
 try{
  const pc=new RTCPeerConnection({iceServers:[{urls:['stun:stun.hitv.com:3478','stun:stun.miwifi.com:3478','stun:stun.chat.bilibili.com:3478','stun:stun.l.google.com:19302']}]});
  rtcPC=pc;
  let gatherDone=null;
  const gatherP=new Promise(r=>{gatherDone=r});
  pc.onicecandidate=e=>{
   if(!e.candidate){diagLog('手机 ICE 候选收集完成');gatherDone?.();return}
   const c=e.candidate.candidate||'';
   diagLog('手机 ICE 候选',c);
   noteRTCCandidate(c);
   if(c.includes(' typ srflx '))gatherDone?.();
   if(offerSent&&c)api('webrtc-ice',{candidate:c}).then(result=>showServerDiag(result.diagnostics)).catch(ex=>diagLog('发送 ICE 候选失败',ex.message||String(ex)));
   else if(c)pendingCands.push(c);
  };
  pc.onicegatheringstatechange=()=>{diagLog('ICE 收集状态',pc.iceGatheringState);if(pc.iceGatheringState==='complete')gatherDone?.()};
  pc.oniceconnectionstatechange=()=>{
   if(pc!==rtcPC)return;
   diagLog('ICE 连接状态',pc.iceConnectionState);
   if(pc.iceConnectionState==='failed'||pc.iceConnectionState==='closed'){
    logRtcStats(pc,'ICE 失败时的候选对');
    rtcReady=false;rtcDC=null;rtcState='failed';notifyRTC();
    syncRtcDiagnostics().finally(()=>scheduleRTCRetry());
   }
  };
  const dc=pc.createDataChannel('landrop',{ordered:true});
  dc.binaryType='arraybuffer';
  dc.onopen=()=>{if(pc!==rtcPC)return;rtcDC=dc;rtcReady=true;rtcState='ready';diagLog('DataChannel 已打开，P2P 可用');logRtcStats(pc,'P2P 已选定的候选对');notifyRTC();refresh().catch(()=>{})};
  dc.onclose=()=>{if(pc!==rtcPC)return;diagLog('DataChannel 已关闭');rtcReady=false;rtcDC=null;if(rtcState==='ready')rtcState='failed';notifyRTC()};
  dc.onerror=()=>{if(pc!==rtcPC)return;diagLog('DataChannel 报错');rtcReady=false;rtcDC=null;if(rtcState==='ready')rtcState='failed';notifyRTC()};
  dc.onmessage=e=>{
   if(typeof e.data==='string'){
    let m;try{m=JSON.parse(e.data)}catch{return}
    const cb=rtcCallbacks.get(m.id);if(cb)cb(m);
    const dl=rtcDowns.get(m.id);
    if(dl&&m.ev==='down_done'){rtcDowns.delete(m.id);dl.ok(dl.chunks)}
    else if(dl&&m.ev==='down_error'){rtcDowns.delete(m.id);dl.no(Error(m.error||'下载失败'))}
   }else if(e.data instanceof ArrayBuffer&&e.data.byteLength>24){
    const u8=new Uint8Array(e.data),jid=bytes16ToHex(u8.subarray(0,16));
    const dl=rtcDowns.get(jid);
    if(dl){dl.chunks.push(u8.slice(24));dl.got+=e.data.byteLength-24}
   }
  };
  const offer=await pc.createOffer();await pc.setLocalDescription(offer);
  await Promise.race([gatherP,new Promise(r=>setTimeout(r,location.protocol==='https:'?1200:350))]);
  diagLog('发送 SDP Offer',{候选数量:(pc.localDescription.sdp.match(/a=candidate:/g)||[]).length});
  const ans=await api('webrtc-offer',{sdp:pc.localDescription.sdp});
  const firstServerEvent=Array.isArray(ans.diagnostics)?ans.diagnostics.find(event=>event.startsWith('PC ')):null;
  rtcServerId=firstServerEvent?firstServerEvent.split(' ')[1]:'';
  showServerDiag(ans.diagnostics);
  if(ans&&ans.sdp&&pc===rtcPC){
   diagLog('收到 PC SDP Answer');
   await pc.setRemoteDescription({type:'answer',sdp:ans.sdp});
   offerSent=true;
   const extra=pendingCands;pendingCands=[];
   for(const c of extra){if(!pc.localDescription.sdp.includes(c))api('webrtc-ice',{candidate:c}).then(result=>showServerDiag(result.diagnostics)).catch(ex=>diagLog('发送 ICE 候选失败',ex.message||String(ex)))}
   setTimeout(()=>{if(pc===rtcPC&&!rtcReady&&rtcState==='connecting'){diagLog('P2P 连接超时',{ICE状态:pc.iceConnectionState,连接状态:pc.connectionState});logRtcStats(pc,'P2P 超时时的候选对');rtcState='failed';notifyRTC();syncRtcDiagnostics().finally(()=>scheduleRTCRetry())}},6500);
  }else{throw Error('no sdp')}
 }catch(ex){
  diagLog('P2P 初始化异常',ex.message||String(ex));
  rtcReady=false;rtcDC=null;rtcState='failed';notifyRTC();
  scheduleRTCRetry(true);
 }
}
const isHttps=location.protocol==='https:', isCF=location.hostname.endsWith('.trycloudflare.com'), isLhr=location.hostname.endsWith('.lhr.life');
const useRTC=isHttps;
let rtcSlow=false;
if(useRTC)initRTC();
async function uploadRTC(j,body,signal){
 if(!useRTC||rtcSlow||!rtcReady||!rtcDC||rtcDC.readyState!=='open')return false;
 return new Promise(async(resolve,reject)=>{
  let settled=false, lastSent=performance.now(), startedAt=performance.now(), sentBytes=0;
  const minBps=isCF?102400:65536, checkMs=isCF?4000:6000;
  const wd=setInterval(()=>{
   if(settled)return;
   const now=performance.now();
   if(now-lastSent>4500){if(isCF)rtcSlow=true;done(true,false);return}
   if(now-startedAt>checkMs&&body.size-sentBytes>131072&&sentBytes/((now-startedAt)/1000)<minBps){if(isCF)rtcSlow=true;done(true,false)}
  },1000);
  const done=(ok,val)=>{if(settled)return;settled=true;clearInterval(wd);rtcCallbacks.delete(j.id);ok?resolve(val):reject(val)};
  signal.addEventListener('abort',()=>done(false,Error('已取消')),{once:true});
  let readyResolve=null;
  rtcCallbacks.set(j.id,m=>{
   if(m.ev==='up_ready'&&readyResolve)readyResolve();
   else if(m.ev==='up_done')done(true,true);
   else if(m.ev==='up_error')done(true,false);
  });
  try{
   const readyP=new Promise(r=>{readyResolve=r;setTimeout(r,2500)});
   rtcDC.send(JSON.stringify({cmd:'up_start',id:j.id,total:body.size}));
   await readyP;
   startedAt=performance.now();lastSent=startedAt;
   const jbytes=hexToBytes16(j.id),step=Math.min(65512,Math.max(16384,(rtcPC?.sctp?.maxMessageSize||65536)-64)),batch=524288;
   rtcDC.bufferedAmountLowThreshold=524288;
   for(let boff=0;boff<body.size;boff+=batch){
    const big=new Uint8Array(await body.slice(boff,Math.min(body.size,boff+batch)).arrayBuffer());
    for(let sub=0;sub<big.length;sub+=step){
     const off=boff+sub;
     if(signal.aborted)return done(false,Error('已取消'));
     if(!rtcReady||rtcDC.readyState!=='open'||settled)return done(true,false);
     while(rtcDC.bufferedAmount>1048576&&rtcDC.readyState==='open'&&!settled){
      await new Promise(r=>{rtcDC.onbufferedamountlow=r;setTimeout(r,15)});
     }
     if(settled)return;
     const slice=big.subarray(sub,Math.min(big.length,sub+step));
     const pkt=new Uint8Array(24+slice.length),dv=new DataView(pkt.buffer);
     pkt.set(jbytes,0);dv.setUint32(16,Math.floor(off/4294967296),false);dv.setUint32(20,off>>>0,false);pkt.set(slice,24);
     rtcDC.send(pkt);
     sentBytes+=slice.length;
     lastSent=performance.now();
    }
   }
   rtcDC.send(JSON.stringify({cmd:'up_finish',id:j.id}));
  }catch{done(true,false)}
 });
}
function saveBlob(blob,name){
 const u=URL.createObjectURL(blob),a=el('a');a.href=u;a.download=name;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),5000);
}
async function rtcFetchBlob(j,mime='application/octet-stream'){
 return new Promise((ok,no)=>{
  let settled=false, lastRx=performance.now(), startedAt=performance.now(), lastGot=0;
  const finish=(isOk,val)=>{if(settled)return;settled=true;clearInterval(wd);rtcDowns.delete(j.id);isOk?ok(val):no(val)};
  const entry={chunks:[],got:0,ok:cs=>finish(true,new Blob(cs,{type:mime})),no:e=>finish(false,e)};
  const wd=setInterval(()=>{
   if(settled)return;
   const now=performance.now();
   if(entry.got>lastGot){lastGot=entry.got;lastRx=now}
   if(now-lastRx>5000){
    try{rtcDC?.send(JSON.stringify({cmd:'down_cancel',id:j.id}))}catch{}
    if(isCF)rtcSlow=true;
    finish(false,Error('P2P 下载超时'));
    return;
   }
   if(isCF&&now-startedAt>6000&&j.total-entry.got>524288&&entry.got/((now-startedAt)/1000)<153600){
    try{rtcDC?.send(JSON.stringify({cmd:'down_cancel',id:j.id}))}catch{}
    rtcSlow=true;
    finish(false,Error('P2P 下载限速，自动切回 Cloudflare 通道'));
   }
  },1000);
  rtcDowns.set(j.id,entry);
  rtcDC.send(JSON.stringify({cmd:'down_start',id:j.id}));
 });
}
async function loadImage(j){
 if(localUrls.has(j.id)||imageLoads.has(j.id))return;
 imageLoads.add(j.id);
 const url=base+'/preview/'+j.id;
 try{
  let blob=null;
  if(window.caches){const cached=await caches.match(url);if(cached)blob=await cached.blob()}
  if(!blob){
   if(useRTC&&!rtcSlow&&j.outgoing){
    if(!rtcReady&&rtcState==='connecting')await waitRTC(3500);
    if(rtcReady&&rtcDC?.readyState==='open'){try{blob=await rtcFetchBlob(j,'image/png')}catch{}}
   }
   if(!blob){const response=await fetch(url,{cache:'no-store'});if(!response.ok)throw Error('图片下载失败');blob=await response.blob()}
   if(window.caches){const cache=await caches.open('landrop-images-v1');await cache.put(url,new Response(blob,{headers:{'Content-Type':blob.type||'image/png'}}))}
  }
  localUrls.set(j.id,URL.createObjectURL(blob));localClips.set(j.id,blob);last='';await refresh();
 }catch{
  localUrls.set(j.id,url);last='';await refresh();
 }finally{imageLoads.delete(j.id)}
}
if(window.caches)caches.open('landrop-images-v1').then(cache=>cache.keys()).then(keys=>{for(const request of keys)if(request.url.includes('/preview/')&&!request.url.includes(base+'/preview/'))caches.open('landrop-images-v1').then(cache=>cache.delete(request))}).catch(()=>{});
async function fetchSmallFile(j,autoTrigger=false){
 const dlName=j.folder?(j.name+'.zip'):j.name;
 if(autoBlobs.has(j.id)){if(!autoTrigger)saveBlob(autoBlobs.get(j.id),dlName);return}
 try{
  let blob=null;
  const canRtc=useRTC&&!rtcSlow&&(!j.folder||j.total<=10*1024*1024);
  if(canRtc&&!rtcReady&&rtcState==='connecting')await waitRTC(3500);
  if(canRtc&&rtcReady&&rtcDC?.readyState==='open'){
   try{blob=await rtcFetchBlob(j)}catch{}
  }
  if(!blob){
   for(let t=0;t<3;t++){
    try{
     const r=await fetch(base+'/save/'+j.id,{method:'POST',headers:{'X-Pinggy-No-Screen':'1'},cache:'no-store'});
     if(r.ok){blob=await r.blob();break}
    }catch{}
    await new Promise(r=>setTimeout(r,600*(t+1)));
   }
  }
  if(blob){autoBlobs.set(j.id,blob);saveBlob(blob,dlName);await refresh()}
 }catch{}
}
async function downloadRTC(j,form){
 const dlName=j.folder?(j.name+'.zip'):j.name;
 if(autoBlobs.has(j.id)){saveBlob(autoBlobs.get(j.id),dlName);return}
 const canRtc=useRTC&&!rtcSlow&&(!j.folder||j.total<=10*1024*1024)&&j.total<=256*1024*1024;
 if(!canRtc){form.submit();return}
 if(!rtcReady&&rtcState==='connecting')await waitRTC(3500);
 if(!rtcReady||!rtcDC||rtcDC.readyState!=='open'){form.submit();return}
 try{
  const blob=await rtcFetchBlob(j);
  saveBlob(blob,dlName);
  await refresh();
 }catch{setTimeout(()=>form.submit(),250)}
}
async function cancelJob(j){await api('cancel/'+j.id,{});controllers.get(j.id)?.abort();bodies.delete(j.id);rtcDowns.delete(j.id);await refresh()}
async function upload(j){if(running.has(j.id))return;running.add(j.id);const ctl=new AbortController();controllers.set(j.id,ctl);
 try{const body=bodies.get(j.id);
 let okRTC=false;
 if(useRTC&&body){
  if(!rtcReady&&rtcState==='connecting')await waitRTC(3000);
  if(rtcReady&&rtcDC?.readyState==='open'){
   okRTC=await uploadRTC(j,body,ctl.signal);
   if(!okRTC&&!ctl.signal.aborted){await api('upload-reset/'+j.id,{},ctl.signal).catch(()=>{})}
  }
 }
 if(!okRTC){
  if(useRTC)diagLog('使用 HTTPS 公网中转',{名称:j.name,大小:body?.size||j.total});
  const minChunk=isLhr?32768:(isCF?262144:4*1024*1024);
  if(body&&body.size>=minChunk){
   const chunk=isLhr?32768:(isCF?262144:1048576),lanes=isLhr?1:(isCF?1:4),total=Math.ceil(body.size/chunk);let next=0;
   async function worker(){while(next<total){const seq=next++;const offset=seq*chunk,part=body.slice(offset,Math.min(body.size,offset+chunk));
    let err=null;for(let t=0;t<4;t++){try{await api('upload-chunk/'+j.id+'?seq='+seq+'&offset='+offset+'&total='+total,part,ctl.signal);err=null;break}catch(ex){err=ex;if(ctl.signal.aborted||t===3)throw ex;await new Promise(r=>setTimeout(r,500*(t+1)))}}if(err)throw err}}
   await Promise.all(Array.from({length:Math.min(lanes,total)},worker));
   for(let t=0;t<3;t++){try{await api('upload-finish/'+j.id,{},ctl.signal);break}catch(ex){if(ctl.signal.aborted||t===2)throw ex;await new Promise(r=>setTimeout(r,500*(t+1)))}}
  }else{
   for(let t=0;t<3;t++){try{await api('upload/'+j.id,body,ctl.signal);break}catch(ex){if(ctl.signal.aborted||t===2)throw ex;await api('upload-reset/'+j.id,{},ctl.signal).catch(()=>{});await new Promise(r=>setTimeout(r,500*(t+1)))}}
  }
 }
 bodies.delete(j.id);sessionStorage.removeItem(base+j.id)}
 catch(e){if(!ctl.signal.aborted)error(e)}finally{running.delete(j.id);controllers.delete(j.id)}}

function openImageLightbox(src){
 const dlg=el('dialog'),img=el('img','full');img.src=src;
 dlg.append(img);dlg.onclick=()=>dlg.close();dlg.onclose=()=>dlg.remove();document.body.append(dlg);dlg.showModal();
}
function manualCopy(blob,kind,text=''){
 const dlg=el('dialog'),info=el('p','',kind==='text'?'按 Ctrl+C 或长按复制选中的文字。':'右键或长按图片，选择复制图片。');
 const close=el('button','mini-btn','×');close.onclick=()=>dlg.close();
 dlg.append(info);let address=null,target;
 if(kind==='text'){target=el('textarea');target.readOnly=true;target.value=text}
 else{target=el('img','full');target.alt='图片';address=URL.createObjectURL(blob);target.src=address}
 dlg.append(target,close);document.body.append(dlg);dlg.onclose=()=>{if(address)URL.revokeObjectURL(address);dlg.remove()};
 dlg.showModal();
 if(kind==='text'){target.focus();target.select();try{if(document.execCommand('copy')){dlg.close();$('status').textContent='已复制文本'}}catch{}}
}
async function copyClip(j){
 if(j.clip==='text'&&(j.text||localTexts.has(j.id))){
  const txt=j.text||localTexts.get(j.id);
  try{if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(txt);$('status').textContent='已复制文本';return}}catch{}
  manualCopy(null,'text',txt);return;
 }
 const get=async()=>{if(localClips.has(j.id))return localClips.get(j.id);
  const r=await fetch(base+'/copy/'+j.id,{method:'POST',headers:{'X-Pinggy-No-Screen':'1'},cache:'no-store'});if(!r.ok)throw Error((await r.json()).error||'读取失败');return r.blob()};
 const blob=get();
 if(navigator.clipboard?.write && window.ClipboardItem){
  const type=(j.clip==='image'||j.is_image)?'image/png':'text/plain';
  const ready=blob.then(async b=>{if(j.clip==='text')return new Blob([await b.text()],{type});
   if(b.type==='image/png')return b;const image=await createImageBitmap(b),c=document.createElement('canvas');c.width=image.width;c.height=image.height;
   c.getContext('2d').drawImage(image,0,0);image.close();return new Promise((ok,no)=>c.toBlob(v=>v?ok(v):no(Error('无法转换图片')),type))});
  ready.catch(()=>{});try{await navigator.clipboard.write([new ClipboardItem({[type]:ready})]);$('status').textContent='已复制';return}catch{}
 }
 const b=await blob;manualCopy(b,j.clip||'image',j.clip==='text'?await b.text():'')
}
let menu=null;
function dismiss(){if(menu){menu.remove();menu=null}}
document.addEventListener('pointerdown',e=>{if(menu&&!menu.contains(e.target))dismiss()});
document.addEventListener('keydown',e=>{if(e.key==='Escape')dismiss()});
function clipboardMenu(e,j){
 e.preventDefault();dismiss();menu=el('div');menu.id='context';const b=el('button','',j.clip==='text'?'复制文本':'复制图片');
 b.onclick=()=>{dismiss();copyClip(j).catch(error)};menu.append(b);document.body.append(menu);
 menu.style.left=Math.max(0,Math.min(e.clientX,innerWidth-menu.offsetWidth))+'px';menu.style.top=Math.max(0,Math.min(e.clientY,innerHeight-menu.offsetHeight))+'px';b.focus()
}

let last='',loading=false,chatReady=false;
const domCards=new Map();
function jobSubText(j){
 let st=j.state;
 if(j.outgoing&&st==='已同意')st=j.folder?'待保存 ZIP':(j.auto?'正在接收…':'待保存');
 if(j.state==='传输中'&&j.total){st+=' '+Math.round(j.done*100/j.total)+'%'}
 if(j.state==='传输中'||j.state==='已完成'){const sp=size(j.speed,1000)+'/s';st+=(j.speed?' · '+(j.state==='已完成'?'均速 ':'')+sp:'')}
 return size(j.total)+' · '+st+(j.error?' · '+j.error:'');
}
function jobMetaText(j,isText,isImg,isMe){
 return isText?(isMe?(j.state==='已完成'?'已发送':j.state):'已接收'):(isImg?(size(j.total)+' · '+(j.state==='已完成'?(isMe?'已发送':'已接收'):j.state)):'');
}
async function refresh(forceScroll=false){
 if(loading)return;loading=true;
 try{
  const jobs=await api('state?tab=__TAB__');
  const badge=$('badge');
  if(!isHttps){badge.textContent='局域网高速直连';badge.className='ok'}
  else if(rtcReady&&!rtcSlow){badge.textContent='P2P 直连已就绪';badge.className='ok'}
  else if(rtcState==='connecting'&&!rtcSlow){badge.textContent='正在建立 P2P…';badge.className=''}
  else if(isCF){badge.textContent='Cloudflare 通道';badge.className='ok'}
  else{badge.textContent='公网中转';badge.className='warn'}
  if(useRTC&&(rtcState==='connecting'||$('diag').open))syncRtcDiagnostics();

  for(const j of jobs){
   if(!j.outgoing&&j.state==='已同意'&&bodies.has(j.id))upload(j);
   if(!j.outgoing&&['等待接收','已同意'].includes(j.state)&&!bodies.has(j.id)&&sessionStorage.getItem(base+j.id)){await api('abandon/'+j.id,{});sessionStorage.removeItem(base+j.id)}
   if(['已拒绝','已取消','失败','已完成'].includes(j.state)){if(j.state==='已取消')controllers.get(j.id)?.abort();bodies.delete(j.id);sessionStorage.removeItem(base+j.id)}
   if(j.outgoing&&j.clip==='text'&&j.text&&j.state!=='已完成'&&!ackedInline.has(j.id)){
    ackedInline.add(j.id);api('ack-inline/'+j.id,{}).catch(()=>{});
   }
   if(j.is_image&&!localUrls.has(j.id)&&!imageLoads.has(j.id)&&(j.outgoing||j.state==='已完成')){
    loadImage(j);
   }
   if(j.outgoing&&j.auto&&!j.is_image&&j.clip!=='text'&&j.state==='已同意'&&!autoDone.has(j.id)){
    autoDone.add(j.id);fetchSmallFile(j,true);
   }
  }
  const sig=JSON.stringify(jobs);if(last===sig&&!forceScroll)return;last=sig;
  const chat=$('chat'), nearBottom=chat.scrollHeight-chat.scrollTop-chat.clientHeight<90;
  if(!jobs.length){
   domCards.clear();chat.replaceChildren(el('div','empty','输入文字直接发，粘贴/拖入图片或 ≤10 MB 文件/文件夹将自动接收，大文件需确认下载。'));return;
  }
  chat.querySelector('.empty')?.remove();
  if(jobs.length===domCards.size&&jobs.every(j=>{
   const c=domCards.get(j.id);if(!c)return false;
   const isText=j.clip==='text'&&(j.text||localTexts.has(j.id));
   const isImg=j.is_image;
   return c.structSig===`${j.state}|${isText}|${isImg}|${!!j.error}|${localUrls.has(j.id)}`;
  })){
   for(const j of jobs){
    const c=domCards.get(j.id);
    if(c.subEl)c.subEl.textContent=jobSubText(j);
    if(c.metaTxtEl)c.metaTxtEl.textContent=jobMetaText(j,c.isText,c.isImg,!j.outgoing);
   }
   if(forceScroll)scrollChatToBottom(chat);
   return;
  }
  const ids=new Set(jobs.map(j=>j.id));
  for(const [jobId,card] of domCards){
   if(!ids.has(jobId)){card.entry.remove();domCards.delete(jobId)}
  }
  let lastTs=0,added=false,changed=false;
  for(const [index,j] of jobs.entries()){
   let card=domCards.get(j.id);
   const isNew=!card,currentIsText=j.clip==='text'&&(j.text||localTexts.get(j.id));
   const nextStructSig=`${j.state}|${currentIsText}|${j.is_image}|${!!j.error}|${localUrls.has(j.id)}`;
   if(!card||card.structSig!==nextStructSig){
   const isMe=!j.outgoing;
   const wrap=el('div','msg '+(isMe?'me':'peer'));
   const isText=j.clip==='text'&&(j.text||localTexts.has(j.id));
   const isImg=j.is_image;
   const bub=el('div','bubble'+(isText?' text-only':''));
   let subEl=null, metaTxtEl=null;
   if(isText){
    bub.append(el('p','text-body',j.text||localTexts.get(j.id)));
    bub.addEventListener('contextmenu',e=>clipboardMenu(e,j));
   }else if(isImg){
    const src=localUrls.get(j.id)||'';
    const frame=el('div','image-frame'),waiting=el('div','image-wait');
    subEl=el('span','image-wait-text',jobSubText(j));
    waiting.append(el('span','image-wait-logo','图'),subEl);frame.append(waiting);
    if(src){
     const img=el('img','chat-img');img.alt=j.name;img.style.display='none';
     img.onclick=()=>openImageLightbox(src);
     img.addEventListener('load',()=>{waiting.remove();img.style.display='block';if(chat.scrollHeight-chat.scrollTop-chat.clientHeight<320)scrollChatToBottom(chat)});
     img.addEventListener('error',()=>{img.remove();subEl.textContent='图片加载失败'});
     img.addEventListener('contextmenu',e=>clipboardMenu(e,j));frame.append(img);img.src=src;
    }
    bub.append(frame);
   }else{
    const card=el('div','fcard'),icon=el('img','ficon'),info=el('div','finfo');
    icon.alt='';icon.src=base+'/icon/'+j.id;
    subEl=el('div','fsub',jobSubText(j));
    info.append(el('div','fname',j.name),subEl);
    card.append(icon,info);bub.append(card);
   }
   wrap.append(bub);
   const meta=el('div','meta');
   const mtxt=jobMetaText(j,isText,isImg,isMe);
   if(isMe&&mtxt){metaTxtEl=el('span','',mtxt);meta.append(metaTxtEl)}
   if(j.outgoing&&j.state==='等待接收'&&!j.auto){
    meta.append(miniBtn('接收',async()=>{await api('accept/'+j.id,{});await refresh()},true));
   }
   if(j.outgoing&&!isText&&(j.state==='已同意'||j.state==='已完成')){
    const form=el('form');form.method='POST';form.action=base+'/save/'+j.id;
    form.onsubmit=e=>{if(autoBlobs.has(j.id)||((rtcReady||rtcState==='connecting')&&!rtcSlow&&(!j.folder||j.total<=10*1024*1024)&&j.total<=256*1024*1024)){e.preventDefault();downloadRTC(j,form)}};
    form.append(symbol(el('button','mini-btn'+(j.state==='已同意'?' primary':'')),j.folder?'保存文件夹（ZIP）':'保存文件'));
    meta.append(form);
   }
   if(['等待接收','已同意','传输中'].includes(j.state)&&!isText){
    meta.append(miniBtn('取消',()=>cancelJob(j)));
   }
   if((isText||isImg)&&(localClips.has(j.id)||j.text||localTexts.has(j.id)||j.outgoing)){
    meta.append(miniBtn('复制',()=>copyClip(j)));
   }
   if(!isMe&&mtxt){metaTxtEl=el('span','',mtxt);meta.append(metaTxtEl)}
   if(meta.childNodes.length)wrap.append(meta);
   if(chatReady&&isNew){
    wrap.classList.add('new');
    wrap.addEventListener('animationend',e=>{if(e.target===wrap)wrap.classList.remove('new')},{once:true});
   }
   if(card){
    card.wrap.replaceWith(wrap);card.entry.querySelector('.time-sep')?.remove();changed=true;
   }else{
    card={entry:el('div','msg-entry')};card.entry.append(wrap);added=true;
   }
   Object.assign(card,{wrap,structSig:nextStructSig,subEl,metaTxtEl,isText,isImg,timeText:''});
   domCards.set(j.id,card);
   }else{
    if(card.subEl)card.subEl.textContent=jobSubText(j);
    if(card.metaTxtEl)card.metaTxtEl.textContent=jobMetaText(j,card.isText,card.isImg,!j.outgoing);
   }
   const showTime=j.ts&&(!lastTs||j.ts-lastTs>=300),timeText=showTime?fmtTime(j.ts):'';
   if(card.timeText!==timeText){
    card.entry.querySelector('.time-sep')?.remove();
    if(timeText)card.entry.prepend(el('div','time-sep',timeText));
    card.timeText=timeText;
   }
   if(showTime)lastTs=j.ts;
   const current=chat.children[index];
   if(current!==card.entry)chat.insertBefore(card.entry,current||null);
  }
  chatReady=true;
  if(forceScroll||((added||changed)&&nearBottom))scrollChatToBottom(chat);
 }catch(e){error(e)}finally{loading=false}
}
window.addEventListener('pagehide',()=>navigator.sendBeacon(base+'/leave/__TAB__'));
window.addEventListener('pageshow',()=>refresh());
refresh(true);setInterval(()=>refresh(),1000);
</script></html>"""
