import { installImagePasteBridge } from '../image-paste-bridge';
import { fatalErrorMsg, isExtensionErrorEvent } from '../vnc-errors';
import { installSeamlessIme } from '../seamless-ime';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { api, appProfile, fmtUploadSize, provisionProgressText, VIEWER_ID, type Superseded } from '../api';
import { browserImageCodec, fitPasteImage, pasteImageWithFallback } from '../pasteImage';
import { useUI } from '../ui';
import { useAuth } from '../auth';
import { useInstances } from '../AppShell';
import { VncAudio } from '../vncAudio';

// KasmVNC noVNC 页面；反代按实例隔离：/desktop/<id>/* → 对应容器，注入凭据。
// ws 地址带上本页的查看者标识（noVNC 先解码 path 再拼进地址），面板据此做「同一实例只在一处显示」，转发前会去掉。
function desktopUrl(id: string) {
  return (
    `/desktop/${id}/vnc/index.html?autoconnect=1&path=desktop/${id}/websockify%3Fwoc_viewer%3D${VIEWER_ID}&resize=remote` +
    '&reconnect=true&reconnect_delay=2000&clipboard_up=true&clipboard_down=true&clipboard_seamless=true'
  );
}


interface TFile {
  name: string;
  size: number;
}
function humanSize(n: number) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + ' KB';
  if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
  return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}

// KasmVNC/noVNC 客户端 bundle 偶发未捕获异常（实测长时间空闲后报 "Cannot read properties of undefined
// (reading 'lastActiveAt')"），会弹出其致命错误浮层（#noVNC_fallback_error 加 .noVNC_open）并卡死桌面，
// 此时底层 ws 已死、自带重连也救不回。返回错误文案以便记日志；无致命错误则返回 null。
// 致命崩溃自愈限频：同一实例 5 分钟内最多自动重连 4 次，超限改走手动恢复，杜绝"崩溃→重载→又崩"的死循环。
function allowAutoRecover(iid: string): boolean {
  const key = `woc_fatal_${iid}`;
  let n = 0;
  let last = 0;
  try {
    const o = JSON.parse(sessionStorage.getItem(key) || '{}');
    n = Number(o.n) || 0;
    last = Number(o.t) || 0;
  } catch {
    /* ignore */
  }
  const now = Date.now();
  if (now - last > 5 * 60 * 1000) n = 0; // 距上次自愈超 5min → 计数清零（视作长时间稳定后的新一轮崩溃）
  if (n >= 4) return false;
  try {
    sessionStorage.setItem(key, JSON.stringify({ n: n + 1, t: now }));
  } catch {
    /* ignore */
  }
  return true;
}

const MenuIcon = (
  <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
    <path d="M4 6h16M4 12h16M4 18h16" />
  </svg>
);

export default function InstanceView({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { id } = useParams<{ id: string }>();
  const nav = useNavigate();
  const { user } = useAuth();
  const { toast, confirm } = useUI();
  const { instances, loaded, reload } = useInstances();
  const isAdmin = user?.role === 'admin';

  const [frameLoaded, setFrameLoaded] = useState(false);
  const [frameGeneration, setFrameGeneration] = useState(0);
  const [pasteFallback, setPasteFallback] = useState<File | null>(null);
  const [showImagePaste, setShowImagePaste] = useState(false);
  const [imageBusy, setImageBusy] = useState(false);
  const pasteBox = useRef<HTMLDivElement>(null);
  const [loadStuck, setLoadStuck] = useState(false); // iframe 久未加载出来（疑似实例无响应）
  const [dragging, setDragging] = useState(false);
  const [showFiles, setShowFiles] = useState(false);
  const [files, setFiles] = useState<TFile[]>([]);
  const [showClip, setShowClip] = useState(false);
  const [clipTab, setClipTab] = useState<'text' | 'image'>('text');
  const [clipText, setClipText] = useState('');
  // 中文输入模式：'forward'=底部输入条转发（默认，最稳）；'seamless'=无感（直接在微信里打，提交后转发）。
  const [inputMode, setInputMode] = useState<'forward' | 'seamless'>(() => {
    try {
      return window.localStorage.getItem('woc_input_mode') === 'seamless' ? 'seamless' : 'forward';
    } catch {
      return 'forward';
    }
  });
  const setMode = (m: 'forward' | 'seamless') => {
    try {
      window.localStorage.setItem('woc_input_mode', m);
      // 同步写好 enable_ime，重载后新页面的 noVNC 连接时即读到
      window.localStorage.setItem('enable_ime', m === 'seamless' ? 'true' : 'false');
    } catch {
      /* 隐私模式禁用 localStorage：忽略 */
    }
    // 整页重载切换：先卸载旧页面（彻底关闭旧 VNC ws），再以新 enable_ime 干净重连。
    // 不能在页内重挂 iframe 重连——新旧两条 ws 短暂并存会概率性把实例的 Xvnc 卡死（需重启容器才恢复、
    // 面板重启无效），且新连接常读不到新模式（仍是英文）。整页重载是实测唯一可靠的方式；
    // 「重新连接」按钮与「重启实例」后的重连同样走整页重载（见 restartInstance / 桌面无响应面板）。
    window.location.reload();
  };
  // 声音（扬声器）开关：每次打开实例都默认【关】，不持久化 on 状态（用户要求）。音频桥是额外一条到 kclient
  // 的 socket.io，蓝牙外放(AirPods)等场景交互较敏感，默认关最稳、最可预期；想听声音手动开即可（开→建立音频桥，
  // 关→断开）。开了之后在桌面上点一下即可解挂起出声（见下方 resumePlayback 的 iframe 手势监听）。
  // Explicit per-page opt-in. Reloading or opening another desktop disables it.
  const [autoEnter, setAutoEnter] = useState(false);
  useEffect(() => setAutoEnter(false), [id]);
  const [soundOn, setSoundOn] = useState(false);
  const toggleSound = () => {
    const v = !soundOn;
    setSoundOn(v);
    try {
      window.localStorage.setItem('woc_sound_on', v ? '1' : '0');
    } catch {
      /* ignore */
    }
  };
  // 麦克风开关（默认关）：仅在「声音」开启时有意义；默认不抢占麦克风，避免把 AirPods 切到低质通话模式。
  const [micOn, setMicOn] = useState(() => {
    try {
      return window.localStorage.getItem('woc_mic_enabled') === '1';
    } catch {
      return false;
    }
  });
  const toggleMic = () => {
    const v = !micOn;
    setMicOn(v);
    try {
      window.localStorage.setItem('woc_mic_enabled', v ? '1' : '0');
    } catch {
      /* ignore */
    }
    audioRef.current?.setMicEnabled(v);
  };
  const [imeText, setImeText] = useState('');
  const [imeSending, setImeSending] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState(''); // 进行中的上传进度文案（「37%」「(2/5) 80%」）
  const uploadQueue = useRef<File[]>([]);
  const uploadBusy = useRef(false);
  const [starting, setStarting] = useState(false);
  const [control, setControl] = useState<{ free: boolean; mine: boolean; holder: string | null } | null>(null);
  // 本页面已被别处打开的页面接管（同一实例同一时间只在一处显示）：不再显示桌面，等用户点「在这里继续使用」
  const [superseded, setSuperseded] = useState<Superseded | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [settingsTab, setSettingsTab] = useState<'bg' | 'font'>('bg');
  const [bgList, setBgList] = useState<string[]>([]);
  const [fontList, setFontList] = useState<string[]>([]);
  const [bgUploading, setBgUploading] = useState(false);
  const [fontUploading, setFontUploading] = useState(false);
  const [currentBg, setCurrentBg] = useState('');
  const [currentFont, setCurrentFont] = useState('');
  const bgInput = useRef<HTMLInputElement>(null);
  const fontInput = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const frameRef = useRef<HTMLIFrameElement>(null);
  const dragDepth = useRef(0);
  const lastBeat = useRef(0);
  const audioRef = useRef<VncAudio | null>(null);
  const recovering = useRef(false); // 致命崩溃自愈进行中（防错误浮层轮询与 error 事件重复触发重载）
  const extensionErrorLogged = useRef(false);
  const onExtensionError = () => {
    if (extensionErrorLogged.current || !id) return;
    extensionErrorLogged.current = true;
    api.clientLog(id, '忽略浏览器扩展误报：VNC 仍连接，不重载');
  };
  const reconnectGapLogged = useRef(false); // 断线重连空档的 lastActiveAt 报错：每次页面加载只记一条
  const onReconnectGap = () => {
    if (reconnectGapLogged.current || !id) return;
    reconnectGapLogged.current = true;
    api.clientLog(id, 'VNC 断线，noVNC 自带重连中（忽略重连空档的 lastActiveAt 报错，不整页重载）');
  };

  const inst = instances.find((i) => i.id === id);
  const profile = appProfile(inst?.appType); // 按应用类型显示正确文案（微信/Telegram…）
  const appLabel = profile.label;
  // 进入实例时，共享列表可能尚未同步（管理页新建/安装后），先按"探测中"显示加载态，
  // 等列表刷新到该实例或超时后再判定是否真的不存在，避免从管理页跳转时误报"实例不存在"。
  const [probing, setProbing] = useState(true);
  const offline = inst ? inst.runtime !== 'running' : false;
  const installed = !!inst && inst.wechat.installed && inst.wechat.phase !== 'downloading';
  const showVnc = !!inst && !offline && installed;

  // 切换实例时重置内嵌态
  useEffect(() => {
    setFrameLoaded(false);
    setPasteFallback(null);
    setLoadStuck(false);
    setShowFiles(false);
    setFiles([]);
    setShowClip(false);
    setClipText('');
    setImeText('');
    setProbing(true);
    setSuperseded(null); // 被接管是按实例算的：换到别的实例先照常连，回来时轮询会再次发现
    recovering.current = false;
  }, [id]);

  // 桌面久未加载出来 → 判为"无响应"，把无限转圈换成可操作的重试/重启，不让用户干等。
  // （实测容器跑久了会 I/O/服务 stall，进程没死、显示在线，但读不出 VNC 文件而永远连接中。）
  useEffect(() => {
    setLoadStuck(false);
    if (!showVnc || frameLoaded) return;
    const t = window.setTimeout(() => setLoadStuck(true), 12000);
    return () => window.clearTimeout(t);
  }, [showVnc, frameLoaded, id]);

  // 探测态收敛：找到实例即结束；否则给共享列表一点刷新时间（AppShell 已在导航时拉取），超时仍无则判定不存在。
  useEffect(() => {
    if (inst) {
      setProbing(false);
      return;
    }
    if (!probing) return;
    const t = window.setTimeout(() => setProbing(false), 2500);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inst, probing, id]);

  // 实例未就绪（启动中 / 安装中 / 上下文状态未刷新）时，每 3s 拉取最新状态：
  // 就绪后自动进入桌面，无需手动刷新（修复"安装完进度 100% 仍提示无实例"）。
  useEffect(() => {
    if (showVnc || !id) return;
    const t = window.setInterval(() => {
      if (!document.hidden) reload();
    }, 3000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showVnc, id]);

  // 文件拖到窗口 → 弹出落区（覆盖 iframe 接住 drop）
  useEffect(() => {
    if (!showVnc) return;
    const hasFiles = (e: DragEvent) => Array.from(e.dataTransfer?.types || []).includes('Files');
    const onEnter = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth.current++;
      setDragging(true);
    };
    const onOver = (e: DragEvent) => hasFiles(e) && e.preventDefault();
    const onLeave = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      dragDepth.current = Math.max(0, dragDepth.current - 1);
      if (dragDepth.current === 0) setDragging(false);
    };
    const onDropWin = (e: DragEvent) => {
      if (hasFiles(e)) e.preventDefault();
      dragDepth.current = 0;
      setDragging(false);
    };
    window.addEventListener('dragenter', onEnter);
    window.addEventListener('dragover', onOver);
    window.addEventListener('dragleave', onLeave);
    window.addEventListener('drop', onDropWin);
    return () => {
      window.removeEventListener('dragenter', onEnter);
      window.removeEventListener('dragover', onOver);
      window.removeEventListener('dragleave', onLeave);
      window.removeEventListener('drop', onDropWin);
    };
  }, [showVnc]);

  // 粘贴图片 → 上传到桌面（issue #91）：截图不能经 VNC 剪贴板送进容器（RFB 剪贴板仅文本），故把粘贴的
  // 图片存成桌面文件，用户在应用里「+/文件」取用即可。焦点在输入框/文本域时不拦截（让原生粘贴文字生效）。
  useEffect(() => {
    if (!showVnc) return;
    const onPaste = (e: ClipboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
      const items = e.clipboardData?.items;
      if (!items) return;
      const imgs: File[] = [];
      for (const it of Array.from(items)) {
        if (it.kind === 'file' && it.type.startsWith('image/')) {
          const f = it.getAsFile();
          if (f) {
            const ext = (f.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
            imgs.push(new File([f], `粘贴图片-${Date.now()}.${ext}`, { type: f.type }));
          }
        }
      }
      if (imgs.length) {
        e.preventDefault();
        uploadFiles(imgs); // 内部会 toast 上传结果
      }
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showVnc]);

  // 先传原图，旧实例 / 反代拒收大图时再压缩重试一次（移植上游 4436fe1 + 82f86d9）
  const pasteImageWithRetry = async (instId: string, file: Blob) => {
    await pasteImageWithFallback(
      file,
      (b) => api.pasteImage(instId, b),
      async (b) => (await fitPasteImage(b, browserImageCodec)).blob,
      () => toast(`图片较大（${fmtUploadSize(file.size)}），正在压缩后重试…`, 'ok'),
    );
  };
  const pasteImageFile = async (file: File) => {
    if (!id || imageBusy) return;
    setImageBusy(true);
    try {
      await pasteImageWithRetry(id, file);
      setPasteFallback(null); setShowImagePaste(false);
      toast('已执行图片粘贴，请检查微信输入框（未发送）', 'ok');
    } catch (e) {
      setPasteFallback(new File([file], `粘贴图片-${Date.now()}.png`, {type:file.type}));
      toast(e instanceof Error ? e.message : '图片粘贴失败', 'error');
    } finally { setImageBusy(false); }
  };
  const pasteLocalImage = () => {
    setShowClip(true); setClipTab('image'); setShowImagePaste(true);
    if (!navigator.clipboard?.read) { requestAnimationFrame(() => pasteBox.current?.focus()); return; }
    // Invocation must remain in this click gesture, including on Safari.
    const reading = navigator.clipboard.read();
    setImageBusy(true);
    void reading.then(async items => {
      const item = items.find(i => i.types.includes('image/png'));
      if (!item) throw new Error('剪贴板没有图片；可在下方粘贴框内按 Ctrl+V');
      const blob = await item.getType('image/png');
      if (!id) return;
      const file = new File([blob], 'clipboard.png', {type:'image/png'});
      try { await pasteImageWithRetry(id, file); }
      catch (e) { setPasteFallback(file); throw e; }
      setShowImagePaste(false); toast('已执行图片粘贴，请检查微信输入框（未发送）', 'ok');
    }).catch(e => {
      toast(e instanceof Error ? e.message : '请在下方粘贴框内按 Ctrl+V', 'error');
      requestAnimationFrame(() => pasteBox.current?.focus());
    }).finally(() => setImageBusy(false));
  };
  const copyRemoteImage = () => {
    if (!id || imageBusy) return;
    if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') {
      toast('复制图片需要 HTTPS 和浏览器剪贴板权限', 'error'); return;
    }
    setImageBusy(true);
    // Promise-valued ClipboardItem keeps write inside the click activation.
    const image = api.clipboardImage(id);
    void image.catch(() => {});
    void navigator.clipboard.write([new ClipboardItem({'image/png': image})])
      .then(() => toast('已复制微信图片到本机剪贴板', 'ok'))
      .catch(e => toast(e instanceof Error ? e.message : '复制图片失败，请检查剪贴板权限', 'error'))
      .finally(() => setImageBusy(false));
  };

  // Direct image paste is confined to the desktop iframe. The parent page's
  // existing paste-to-file handler and the file upload button remain available.
  useEffect(() => {
    if (!showVnc || !frameLoaded || !id) return;
    const win = frameRef.current?.contentWindow;
    const doc = frameRef.current?.contentDocument;
    if (!win || !doc) return;
    let alive = true;
    const cleanup = installImagePasteBridge(win, doc, window, {
      image: async file => {
        try {
          await pasteImageWithRetry(id, file);
          if (alive) { setPasteFallback(null); toast('已执行图片粘贴，请检查微信输入框（未发送）', 'ok'); }
        } catch (e) {
          if (alive) { setShowClip(true); setClipTab('image'); setPasteFallback(new File([file], `粘贴图片-${Date.now()}.${file.type.split('/')[1] || 'png'}`, {type:file.type})); }
          throw e;
        }
      },
      plain: async () => { await api.keyInInstance(id, 'ctrl+v'); },
      error: message => { if (alive) { setShowClip(true); setClipTab('image'); toast(message, 'error'); } },
    });
    return () => { alive = false; cleanup(); };
  }, [showVnc, frameLoaded, frameGeneration, id]);

  // 控制权（交互驱动的心跳软锁）：每 3s 只读轮询当前操作者；超 TTL 自动释放。
  useEffect(() => {
    if (!showVnc || !id) {
      setControl(null);
      return;
    }
    let alive = true;
    const poll = async () => {
      if (document.hidden) return;
      try {
        const r = await api.controlStatus(id);
        if (!alive) return;
        setControl(r);
        const sup = r.superseded;
        if (sup) setSuperseded((prev) => prev ?? sup); // 只认第一次，免得每次轮询都重渲染
        if (!r.free && !r.mine) frameRef.current?.blur(); // 只读：移开键盘焦点
      } catch {
        /* ignore */
      }
    };
    poll();
    const t = window.setInterval(poll, 3000);
    return () => {
      alive = false;
      window.clearInterval(t);
    };
  }, [showVnc, id]);

  useEffect(() => {
    if (superseded && id) api.clientLog(id, `本页面已被「${superseded.by}」接管，停止显示桌面`);
  }, [superseded, id]);

  const beat = useCallback(async () => {
    if (!id) return;
    const now = Date.now();
    if (now - lastBeat.current < 2500) return;
    lastBeat.current = now;
    try {
      const r = await api.controlBeat(id);
      setControl({ free: false, mine: r.mine, holder: r.holder });
    } catch {
      /* ignore */
    }
  }, [id]);
  const readOnly = !!superseded || (!!control && !control.free && !control.mine);

  // 用户在 VNC 内真实操作（鼠标/键盘/滚轮）时续约控制权（同源 iframe 可监听）。节流 2.5s。
  // 只读用户的操作已被遮罩拦截/失焦，不会误续约；空闲不操作则超时自动释放。
  useEffect(() => {
    if (!showVnc || !id || !frameLoaded) return;
    const win = frameRef.current?.contentWindow;
    if (!win) return;
    const onInteract = () => void beat();
    const evs = ['mousedown', 'keydown', 'wheel'] as const;
    try {
      evs.forEach((e) => win.addEventListener(e, onInteract, { capture: true, passive: true }));
    } catch {
      return;
    }
    return () => {
      try {
        evs.forEach((e) => win.removeEventListener(e, onInteract, { capture: true } as any));
      } catch {
        /* ignore */
      }
    };
  }, [showVnc, id, frameLoaded, frameGeneration, beat]);

  // 进入/重连桌面前，按输入模式设 KasmVNC 的 enable_ime（iframe 同源共享 localStorage，加载前设好即生效）。
  //   无感（seamless）：enable_ime=true，启用 noVNC 合成 textarea；中文 keysym 已被容器补丁抑制，
  //     成品由「无感输入」钩子经 xdotool 转发（见 installSeamlessIme）。
  //   转发（forward）：enable_ime=false，VNC 直接打字纯 keysym（英文/数字正常）；中文走底部输入条。
  useEffect(() => {
    try {
      window.localStorage.setItem('enable_ime', inputMode === 'seamless' ? 'true' : 'false');
    } catch {
      /* 隐私模式等禁用 localStorage：忽略 */
    }
  }, [id, inputMode]);

  // 无感模式：往同源 iframe 装「中文转发 + 有序队列」钩子；切回转发/重连/卸载时自动移除。
  useEffect(() => {
    if (inputMode !== 'seamless' || !showVnc || !frameLoaded || !id) return;
    const win = frameRef.current?.contentWindow;
    const doc = frameRef.current?.contentDocument;
    if (!win || !doc) return;
    let lastFail = 0;
    const send = { text: (t: string) => api.typeInInstance(id, t), key: (k: string) => api.keyInInstance(id, k) };
    const cleanup = installSeamlessIme(win, doc, send, (e) => {
      if (Date.now() - lastFail < 5000) return; // 连续失败只提示一次
      lastFail = Date.now();
      toast(`刚输入的文字没有发出去：${e?.message || '网络或实例异常'}`, 'error');
    });
    return cleanup;
    // iframe 页内换文档（自动重连页 → noVNC）后必须重挂，否则监听留在已销毁的旧文档上，中文被吞、只剩英文能打（上游 0479b1b）
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputMode, showVnc, frameLoaded, frameGeneration, id]);

  // 音频/麦克风桥接：实例就绪即自动连接 kclient 的音频流（扬声器恒开，无需手动找工具条）；
  // 仅当本实例处于焦点（标签页可见且窗口聚焦）时出声/收音，失焦立即断开，避免多实例多端串音。
  useEffect(() => {
    if (!showVnc || !id || !soundOn) return; // 声音默认关：未开则完全不连音频桥（回到 1.1.7 无音频的连接行为）
    if (superseded) return; // 已被别处接管：声音和麦克风跟着桌面一起交出去
    const audio = new VncAudio(id, micOn);
    audioRef.current = audio;
    audio.connect().catch(() => {}); // 加载 socket.io 失败：本次无声，再开一次「声音」会重新加载
    const isFocused = () => !document.hidden && document.hasFocus();
    const sync = () => audio.setActive(isFocused());
    sync(); // 初始：若当前已聚焦则立即开声
    // 关窗/关标签页时彻底断开音频桥（issue #82）：React effect 的清理在直接关闭窗口时不一定执行，
    // 残留的 audio socket.io（开了麦克风时还占着 getUserMedia）会留在实例上，下次再进与新连接并存，
    // 把实例顶到"需重启"。pagehide 在页面真正被丢弃（非进 bfcache）时同步断开，避免该残留。
    const onPageHide = (e: PageTransitionEvent) => {
      if (!e.persisted) audio.destroy();
    };
    document.addEventListener('visibilitychange', sync);
    window.addEventListener('focus', sync);
    window.addEventListener('blur', sync);
    window.addEventListener('pagehide', onPageHide);
    return () => {
      document.removeEventListener('visibilitychange', sync);
      window.removeEventListener('focus', sync);
      window.removeEventListener('blur', sync);
      window.removeEventListener('pagehide', onPageHide);
      audio.destroy();
      audioRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showVnc, id, soundOn, superseded]);

  // 让「点桌面画面」也能解挂起音频出声：浏览器自动播放策略会挂起 AudioContext，需用户手势恢复；但音频桥
  // 的手势监听绑在父窗口上，而用户点的是同源 iframe 内的桌面，事件不冒泡到父窗口 → 故"点画面没用、得重开声音
  // 开关"。这里在 iframe 内补一个手势监听，点桌面/按键即转调 resumePlayback() 恢复播放。
  useEffect(() => {
    if (!showVnc || !id || !soundOn || !frameLoaded) return;
    const win = frameRef.current?.contentWindow;
    if (!win) return;
    const onGesture = () => audioRef.current?.resumePlayback();
    try {
      win.addEventListener('pointerdown', onGesture, true);
      win.addEventListener('keydown', onGesture, true);
    } catch {
      return;
    }
    return () => {
      try {
        win.removeEventListener('pointerdown', onGesture, true);
        win.removeEventListener('keydown', onGesture, true);
      } catch {
        /* ignore */
      }
    };
  }, [showVnc, id, soundOn, frameLoaded, frameGeneration]);

  // 致命崩溃自愈：仅在 KasmVNC 真的弹出致命错误浮层时触发——整页重载是干净重连的唯一可靠路径
  // （旧 ws 已死，重载后干净重连；与 setMode/restartInstance 同理，不会引发新旧 ws 并存卡死 Xvnc）。
  // 与本会话曾撤掉的"激进自动重连"本质不同：那是连接态一抖就重连导致 churn；这里只在【确认致命崩溃】
  // 时重载一次，且 5min 内限 4 次、超限转手动恢复浮层，绝不死循环。
  const recoverFromFatal = async (msg: string) => {
    if (recovering.current || !id) return;
    recovering.current = true;
    // 被别处接管后连接被断开，旧客户端可能随即报致命错误：这时整页重载会换个新查看者把对方踢掉、两边互踢，
    // 所以先问一下面板，被接管了就只盖上「在这里继续使用」
    const sup = await api.controlStatus(id).then((r) => r.superseded, () => null);
    if (sup) {
      setSuperseded(sup);
      recovering.current = false;
      return;
    }
    if (allowAutoRecover(id)) {
      api.clientLog(id, `桌面连接异常，自动整页重连：${msg}`);
      toast('桌面连接异常，正在自动重连…', 'error');
      window.setTimeout(() => window.location.reload(), 800);
    } else {
      api.clientLog(id, `桌面连接反复异常，停止自动重连、转手动恢复：${msg}`);
      setFrameLoaded(false);
      setLoadStuck(true); // 露出"桌面无响应"浮层，由用户「重新连接/重启实例」
      recovering.current = false;
    }
  };

  // VNC 连接态监测 + 致命崩溃检测。
  // 连接态：把 kasmweb 在 iframe <html> 上的连接态 class 变化回传 [client] 日志，用于排查（仅记录、不因抖动重连）。
  // 致命崩溃：每 3s 检查 KasmVNC 致命错误浮层是否弹出（如长时间空闲后的 'lastActiveAt' 崩溃），弹出即自愈重连。
  useEffect(() => {
    if (!showVnc || !frameLoaded || !id) return;
    let lastState = '';
    let disconnectedTicks = 0;
    const t = window.setInterval(() => {
      const doc = frameRef.current?.contentDocument;
      const fatal = fatalErrorMsg(doc, onExtensionError, onReconnectGap);
      if (fatal) {
        recoverFromFatal(fatal);
        return;
      }
      let state = '';
      try {
        const c = doc?.documentElement?.classList;
        if (!c) return;
        state = c.contains('noVNC_connected')
          ? 'connected'
          : c.contains('noVNC_reconnecting')
            ? 'reconnecting'
            : c.contains('noVNC_connecting')
              ? 'connecting'
              : c.contains('noVNC_disconnected')
                ? 'disconnected'
                : 'other';
      } catch {
        return; // 理论上同源；偶发不可读则跳过本次
      }
      if (state && state !== lastState) {
        lastState = state;
        api.clientLog(id, `VNC状态→${state}`);
      }
      // 停在 disconnected（约 6s）说明 noVNC 不会再自己重连（#175，移植自上游 a6f916f），走同一套自愈重连。
      if (state === 'disconnected') {
        if (++disconnectedTicks >= 2) {
          disconnectedTicks = 0;
          recoverFromFatal('桌面连接已断开，且不会自动重连');
        }
      } else {
        disconnectedTicks = 0;
      }
    }, 3000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showVnc, frameLoaded, id]);

  // 更快的致命崩溃捕获：直接监听同源 iframe window 的 'error'（KasmVNC 报 Uncaught 时同步触发，比 3s 轮询快），
  // 但仅在延迟复核确认致命错误浮层真的弹出后才重连——排除良性报错，杜绝误重载。
  useEffect(() => {
    if (!showVnc || !frameLoaded || !id) return;
    const win = frameRef.current?.contentWindow;
    if (!win) return;
    const onErr = (ev: Event) => {
      if (ev.type === 'error' && ev.target !== win) return; // 捕获阶段也会收到 img 等资源加载失败，与崩溃无关
      if (isExtensionErrorEvent(ev, frameRef.current?.contentDocument)) {
        ev.stopImmediatePropagation(); // 先于 KasmVNC 的全局处理器：扩展报错连浮层都不弹
        onExtensionError();
        return;
      }
      window.setTimeout(() => {
        const msg = fatalErrorMsg(frameRef.current?.contentDocument, onExtensionError, onReconnectGap);
        if (msg) recoverFromFatal(msg);
      }, 400);
    };
    try {
      win.addEventListener('error', onErr, true);
      win.addEventListener('unhandledrejection', onErr, true);
    } catch {
      return;
    }
    return () => {
      try {
        win.removeEventListener('error', onErr, true);
        win.removeEventListener('unhandledrejection', onErr, true);
      } catch {
        /* ignore */
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showVnc, frameLoaded, frameGeneration, id]);

  if (!id) {
    nav('/', { replace: true });
    return null;
  }

  const refreshFiles = async () => {
    try {
      const { files } = await api.listFiles(id);
      setFiles(files);
    } catch {
      /* ignore */
    }
  };

  // 逐个上传；上传途中再拖进 / 粘贴 / 选择的文件排进队列，由正在跑的这一轮接着传（此前会另起一轮并发上传）
  const uploadFiles = async (list: FileList | File[]) => {
    uploadQueue.current.push(...Array.from(list));
    if (uploadBusy.current || !uploadQueue.current.length) return;
    uploadBusy.current = true;
    setUploading(true);
    let ok = 0;
    let done = 0;
    try {
      while (uploadQueue.current.length) {
        const f = uploadQueue.current.shift()!;
        const total = done + 1 + uploadQueue.current.length;
        const prefix = total > 1 ? `(${done + 1}/${total}) ` : '';
        setUploadPct(`${prefix}0%`);
        try {
          await api.uploadFile(id, f, (loaded, size) =>
            setUploadPct(loaded < size ? `${prefix}${Math.floor((loaded / size) * 100)}%` : `${prefix}写入中`),
          );
          ok++;
        } catch (e: any) {
          toast(`${f.name}: ${e.message || '上传失败'}`, 'error');
        }
        done++;
      }
    } finally {
      uploadBusy.current = false;
      setUploading(false);
      setUploadPct('');
    }
    if (ok) {
      toast(`已上传 ${ok} 个文件到桌面，应用里可直接取用`, 'ok');
      refreshFiles();
    }
  };

  const onDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragging(false);
    dragDepth.current = 0;
    if (e.dataTransfer.files?.length) uploadFiles(e.dataTransfer.files);
  };

  const delFile = async (name: string) => {
    if (!(await confirm({ title: `删除「${name}」？`, body: '将从桌面（~/Desktop）移除该文件。', danger: true, confirmText: '删除' }))) return;
    try {
      await api.deleteFile(id, name);
      toast('已删除', 'ok');
      refreshFiles();
    } catch (e: any) {
      toast(e.message || '删除失败', 'error');
    }
  };

  // ---------- 桌面壁纸 ----------
  const refreshBgList = async () => {
    if (!id) return;
    try { const r = await api.listBackgrounds(id); setBgList(r.backgrounds); } catch { /* ignore */ }
    try { const r = await api.getCurrentBackground(id); setCurrentBg(r.background); } catch { /* ignore */ }
  };

  const uploadBg = async () => {
    const input = bgInput.current;
    if (!input?.files?.length) return;
    setBgUploading(true);
    for (const f of Array.from(input.files)) {
      try {
        await api.uploadBackground(id, f.name, f);
        toast(`壁纸「${f.name}」已上传`, 'ok');
      } catch (e: any) { toast(e.message || '上传失败', 'error'); }
    }
    setBgUploading(false);
    input.value = '';
    refreshBgList();
  };

  const applyBg = async (name: string) => {
    try {
      await api.applyBackground(id, name);
      setCurrentBg(name);
      toast('壁纸已应用', 'ok');
    } catch (e: any) { toast(e.message || '应用失败', 'error'); }
  };

  const clearBg = async () => {
    try {
      await api.clearBackground(id);
      setCurrentBg('');
      toast('已恢复默认黑屏', 'ok');
    } catch (e: any) { toast(e.message || '清除失败', 'error'); }
  };

  const deleteBg = async (name: string) => {
    if (!(await confirm({ title: `删除壁纸「${name}」？`, danger: true, confirmText: '删除' }))) return;
    try {
      await api.deleteBackground(id, name);
      toast('已删除', 'ok');
      refreshBgList();
    } catch (e: any) { toast(e.message || '删除失败', 'error'); }
  };

  // ---------- 字体管理 ----------
  const refreshFontList = async () => {
    if (!id) return;
    try { const r = await api.listFonts(id); setFontList(r.fonts); } catch { /* ignore */ }
    try { const r = await api.getCurrentFont(id); setCurrentFont(r.fontFile); } catch { /* ignore */ }
  };

  const uploadFont = async () => {
    const input = fontInput.current;
    if (!input?.files?.length) return;
    setFontUploading(true);
    for (const f of Array.from(input.files)) {
      try {
        await api.uploadFont(id, f.name, f);
        toast(`字体「${f.name}」已安装`, 'ok');
      } catch (e: any) { toast(e.message || '上传失败', 'error'); }
    }
    setFontUploading(false);
    input.value = '';
    refreshFontList();
  };

  const deleteFont = async (name: string) => {
    if (!(await confirm({ title: `删除字体「${name}」？`, danger: true, confirmText: '删除' }))) return;
    try {
      await api.deleteFont(id, name);
      toast('已删除，字体缓存已刷新', 'ok');
      refreshFontList();
    } catch (e: any) { toast(e.message || '删除失败', 'error'); }
  };

  const applyUserFont = async (name: string) => {
    try {
      await api.applyFont(id, name);
      setCurrentFont(name);
      toast('字体已应用，重启微信后完全生效', 'ok');
    } catch (e: any) { toast(e.message || '应用失败', 'error'); }
  };

  const resetFontDefault = async () => {
    try {
      await api.resetFontDefault(id);
      setCurrentFont('');
      toast('已恢复系统默认字体（文泉驿），重启微信后生效', 'ok');
    } catch (e: any) { toast(e.message || '重置失败', 'error'); }
  };

  // 同源 iframe：把键盘焦点交给 VNC，帮助宿主机输入法把合成的字送进去
  const focusFrame = () => {
    try {
      frameRef.current?.focus();
      frameRef.current?.contentWindow?.focus();
      const ki = frameRef.current?.contentDocument?.getElementById('noVNC_keyboardinput') as HTMLElement | null;
      ki?.focus();
    } catch {
      /* 跨域兜底（正常同源不会到这） */
    }
  };

  // 桌面加载后给 noVNC 原生控制条注入"实心可见"样式：原生背景近纯黑半透明，叠在深色/黑屏上看不见。
  // 注入后，用 KasmVNC 自带的左侧边缘手柄拉出控制条（音频/剪贴板/键盘/全屏等）时即可见。iframe 同源可直接访问。
  const injectVncStyle = () => {
    try {
      const doc = frameRef.current?.contentDocument;
      if (!doc || doc.getElementById('woc-vnc-style')) return;
      const st = doc.createElement('style');
      st.id = 'woc-vnc-style';
      st.textContent =
        '#noVNC_control_bar_anchor{z-index:2147483647!important;}' +
        '#noVNC_control_bar{background:rgba(18,22,30,.96)!important;border:1px solid rgba(255,255,255,.55)!important;box-shadow:0 0 24px rgba(0,0,0,.55)!important;}' +
        '#noVNC_control_bar_handle{opacity:1!important;background:rgba(18,22,30,.96)!important;border:1px solid rgba(255,255,255,.5)!important;}' +
        // macOS 中文输入法需要目标元素有非零尺寸才能激活；KasmVNC 默认 0x0 导致无法切换输入法
        '#noVNC_keyboardinput{width:1px!important;height:1px!important;opacity:0!important;overflow:hidden!important;}';
      (doc.head || doc.documentElement).appendChild(st);
    } catch {
      /* 同源正常不会到这 */
    }
  };

  // 跨设备剪贴板（文本）：通过同源 iframe 直接喂给 KasmVNC 自带的剪贴板 textarea 并触发其发送逻辑
  // （内部走 RFB.clipboardPasteFrom → clientCutText）。不依赖浏览器异步剪贴板 API，故 http/局域网 IP 下也可用，
  // 规避了"非安全上下文禁用 navigator.clipboard 导致粘贴失败"的问题。文本会进入容器系统剪贴板，
  // 在微信输入框按 Ctrl+V 即可粘贴。
  const pushClipboardToRemote = (text: string): boolean => {
    try {
      const doc = frameRef.current?.contentDocument;
      const ta = doc?.getElementById('noVNC_clipboard_text') as HTMLTextAreaElement | null;
      if (!doc || !ta) return false;
      ta.value = text;
      ta.dispatchEvent(new (frameRef.current!.contentWindow as any).Event('change', { bubbles: true }));
      return true;
    } catch {
      return false;
    }
  };

  const sendClip = () => {
    const t = clipText;
    if (!t) {
      toast('请先输入要发送的文本', 'error');
      return;
    }
    if (pushClipboardToRemote(t)) {
      toast('已发送到容器剪贴板，请在应用输入框按 Ctrl+V 粘贴', 'ok');
    } else {
      toast('发送失败：桌面尚未连接', 'error');
    }
  };

  // 中文输入条发送：把本框文本经 xclip+xdotool 直接粘进微信当前会话的输入框（绕开 VNC IME）。
  // 在面板的真实 textarea 里用原生输入法打字，100% 可靠，不依赖 VNC 的 enable_ime / 合成事件。
  // focusChat：服务端先把焦点锁到微信当前会话的输入框再粘贴，不用事先在微信里点好光标（其它应用忽略此项）。
  const sendImeText = async () => {
    const t = imeText;
    if (!t.trim() || !id) return;
    setImeSending(true);
    try {
      // 仅本页显式勾选后才补 Return（与粘贴同一次执行）；默认只填字。焦点始终留在本输入条。
      // 切勿在转发模式把焦点切回虚拟机——那等于开了"无感输入"，用户接着打的拼音会以原始 keysym 直灌微信
      // 输入框（出现 "nniih'h你好啊" 这种串码）。下一条仍在本条用本机输入法安全地打。
      await api.typeInInstance(id, t, { focusChat: true, send: autoEnter });
      setImeText('');
    } catch (e: any) {
      toast(e?.message || '发送失败：请确认实例已「升级实例」（镜像含 xclip/xdotool）', 'error');
    } finally {
      setImeSending(false);
    }
  };

  // 读取容器（微信侧）当前剪贴板内容到本框，便于把容器内复制的文字带回本地
  const pullClipboardFromRemote = () => {
    try {
      const doc = frameRef.current?.contentDocument;
      const ta = doc?.getElementById('noVNC_clipboard_text') as HTMLTextAreaElement | null;
      if (ta) {
        setClipText(ta.value || '');
        toast('已读取容器剪贴板', 'ok');
      } else {
        toast('读取失败：桌面尚未连接', 'error');
      }
    } catch {
      toast('读取失败', 'error');
    }
  };

  const restartInstance = async () => {
    const ok = await confirm({
      title: '重启该实例？',
      body: `会重建容器（数据保留），${appLabel}重新启动，约十几秒；用于修复卡死/最小化丢失等。`,
      confirmText: '重启',
    });
    if (!ok) return;
    try {
      await api.instanceRestart(id);
      toast('已重启，正在重连…', 'ok');
      // 整页重载干净重连：旧 ws 指向已销毁的旧容器，重载后连到全新容器。
      // 不能页内 bump iframe 重挂——新旧 ws 并存会概率性把 Xvnc 卡死（与 setMode 同理，见上方注释）。
      // 稍等让新容器的 KasmVNC 起来；noVNC autoconnect+reconnect 会在就绪后自动连上。
      setTimeout(() => window.location.reload(), 1200);
    } catch (e: any) {
      toast(e.message || '重启失败', 'error');
    }
  };

  const takeControl = async () => {
    try {
      const r = await api.controlTake(id);
      setControl({ free: false, mine: r.mine, holder: r.holder });
      lastBeat.current = Date.now();
      focusFrame();
    } catch (e: any) {
      toast(e.message || '接管失败', 'error');
    }
  };

  const start = async () => {
    setStarting(true);
    try {
      const r = await api.instanceStart(id);
      toast(r?.started ? '已开始创建容器…' : '实例已启动', r?.started ? 'info' : 'ok');
      await reload();
    } catch (e: any) {
      toast(e.message || '启动失败', 'error');
    } finally {
      setStarting(false);
    }
  };

  const title = inst?.name || '实例';

  return (
    <div className="ws-page">
      <header className="ws-head">
        <button className="ws-menu" onClick={onOpenMenu} aria-label="菜单">
          {MenuIcon}
        </button>
        <span className="ws-title">{title}</span>
        {showVnc && (
          <>
            <button
              className="ws-action"
              title="文件传输"
              onClick={() => {
                setShowFiles((v) => !v);
                if (!showFiles) refreshFiles();
              }}
            >
              {uploading ? `文件 ${uploadPct}` : '文件'}
            </button>
            <button
              className={'ws-action' + (inputMode === 'seamless' ? ' on' : '')}
              title={
                inputMode === 'seamless'
                  ? '无感输入：直接在应用输入框里打中文（提交后转发，已修复混数字丢字）。点击切回「转发输入条」'
                  : '转发输入：用底部输入条打中文，最稳。点击切到「无感输入」（直接在应用里打）'
              }
              onClick={() => setMode(inputMode === 'seamless' ? 'forward' : 'seamless')}
            >
              输入：{inputMode === 'seamless' ? '无感' : '转发'}
            </button>
            <button
              className={'ws-action' + (showClip ? ' on' : '')}
              title="传输文本或图片"
              onClick={() => setShowClip((v) => !v)}
            >
              剪贴板
            </button>
            <button
              className={'ws-action' + (soundOn ? ' on' : '')}
              title={soundOn ? '声音已开：已连接实例音频。点击关闭（关闭可减少一条到实例的连接，更稳）' : '声音已关：默认不连音频桥（连接更稳）。点此开启以听到实例声音'}
              onClick={toggleSound}
            >
              声音：{soundOn ? '开' : '关'}
            </button>
            {soundOn && (
              <button
                className={'ws-action' + (micOn ? ' on' : '')}
                title={
                  micOn
                    ? '麦克风已开：占用本机麦克风（AirPods 等可能被切到低音质通话模式）。点击关闭'
                    : '麦克风已关：不占用麦克风，AirPods 保持高音质输出。需要语音/通话时点此开启'
                }
                onClick={toggleMic}
              >
                麦克风：{micOn ? '开' : '关'}
              </button>
            )}
            {isAdmin && (
              <>
                <button className={'ws-action' + (showSettings ? ' on' : '')} title="桌面设置（壁纸/字体）" onClick={() => { setShowSettings((v) => !v); if (!showSettings) { refreshBgList(); refreshFontList(); } }}>
                  桌面
                </button>
                <button className="ws-action" title="重启实例（修复卡死/最小化丢失）" onClick={restartInstance}>
                  重启
                </button>
              </>
            )}
          </>
        )}
      </header>

      {/* —— 各种态 —— */}
      {!loaded || (probing && !inst) ? (
        <div className="iv-stage iv-center">
          <div className="spinner" />
        </div>
      ) : !inst ? (
        <div className="iv-stage iv-center">
          <div className="iv-notice">
            <div className="iv-notice-title">无权访问或实例不存在</div>
            <button className="btn btn-primary iv-notice-btn" onClick={() => nav('/')}>
              返回主页
            </button>
          </div>
        </div>
      ) : inst.provision?.state === 'creating' ? (
        <div className="iv-stage iv-center">
          <div className="iv-notice">
            <div className="spinner" />
            <div className="iv-notice-title">实例创建中…</div>
            <div className="iv-notice-sub">{provisionProgressText(inst.provision)} ——完成后自动刷新，无需手动操作</div>
          </div>
        </div>
      ) : offline ? (
        <div className="iv-stage iv-center">
          <div className="iv-notice">
            <div className="iv-notice-title">
              {inst.provision?.state === 'failed' ? '实例创建失败' : inst.runtime === 'missing' ? '容器尚未创建' : '实例已停止'}
            </div>
            {inst.provision?.error && <div className="iv-notice-sub iv-notice-error">{inst.provision.error}</div>}
            {inst.provision?.hint && <div className="inst-hint iv-notice-hint">{inst.provision.hint}</div>}
            {isAdmin ? (
              <button className="btn btn-primary iv-notice-btn" disabled={starting} onClick={start}>
                {starting ? '启动中…' : inst.provision?.state === 'failed' ? '重试创建' : inst.runtime === 'missing' ? '创建并启动' : '启动实例'}
              </button>
            ) : (
              <div className="iv-notice-sub">请联系管理员启动该实例</div>
            )}
            {isAdmin && (
              <button className="btn-text" onClick={() => window.open(api.instanceLogsUrl(id), '_blank')}>
                查看日志
              </button>
            )}
          </div>
        </div>
      ) : ['downloading', 'extracting', 'installing'].includes(inst.wechat.phase) ? (
        <div className="iv-stage iv-center">
          <div className="iv-notice">
            <div className="spinner" />
            <div className="iv-notice-title">{appLabel}安装中…</div>
            <div className="iv-notice-sub">
              {inst.wechat.message || '请稍候'}
              {inst.wechat.percent >= 0 ? ` · ${inst.wechat.percent}%` : ''} ——完成后自动进入，无需刷新
            </div>
          </div>
        </div>
      ) : !installed ? (
        <div className="iv-stage iv-center">
          <div className="iv-notice">
            <div className="iv-notice-title">{inst.wechat.phase === 'error' ? `${appLabel}安装出错` : `${appLabel}尚未安装`}</div>
            <div className="iv-notice-sub">
              {inst.wechat.phase === 'error'
                ? inst.wechat.message || '安装失败，可在「管理」重试'
                : `该实例容器已就绪，但尚未安装${appLabel}`}
            </div>
            {isAdmin ? (
              <button className="btn btn-primary iv-notice-btn" onClick={() => nav('/admin')}>
                去「管理」{inst.wechat.phase === 'error' ? '重试 / 更新' : '下载安装'}
              </button>
            ) : (
              <div className="iv-notice-sub">请联系管理员在「管理」中下载安装{appLabel}</div>
            )}
            {isAdmin && (
              <button className="btn-text" onClick={() => window.open(api.instanceLogsUrl(id), '_blank')}>
                查看日志
              </button>
            )}
          </div>
        </div>
      ) : (
        <div className="iv-stage iv-stage--vnc">
          <div className="iv-canvas">
          {/* 切勿给本 iframe 加 key（如 key={id}）：那会让切换实例时 React 重挂 iframe（先删旧元素再建新元素），
              旧元素被删时 ws 未必干净关闭 → 实例服务端残留半开连接 → 回到该实例再开新 ws 时新旧并存把 Xvnc 卡死
              （刷新都救不了、要重启容器）。无 key 时切实例只改 src，浏览器会“导航”iframe：旧文档 unload 干净关闭旧 ws，
              再加载新实例。重连仍走整页重载（见 setMode / 重新连接 / restartInstance）。 */}
          {/* 被别处接管后改成空白页：卸掉 noVNC，停掉它的自动重连（同样只改 src、不加 key） */}
          <iframe
            ref={frameRef}
            className="iv-frame"
            src={superseded ? 'about:blank' : desktopUrl(id)}
            title={`${appLabel} · 实例桌面`}
            allow="clipboard-read; clipboard-write; microphone; camera; autoplay"
            onLoad={() => {
              setFrameLoaded(true);
              setFrameGeneration(v => v + 1);
              if (superseded) return;
              if (id) api.clientLog(id, 'iframe 已加载（noVNC 页面就绪，开始连 VNC）');
              setTimeout(() => {
                focusFrame(); // 加载完把键盘焦点交给 VNC
                injectVncStyle(); // 让原生控制条在深色背景下可见
                // 无感输入模式的键盘钩子由单独的 effect（依赖 inputMode/frameLoaded）安装，不在此处；
                // 转发模式则 enable_ime=false，直接打字走纯 keysym（英文/数字正常），中文用底部输入条。
              }, 500);
            }}
          />

          {!frameLoaded && !loadStuck && (
            <div className="iv-loading">
              <div className="spinner" />
              <div className="iv-loading-text">正在连接桌面…</div>
              <div className="iv-loading-sub">{profile.enterHint}</div>
              <div className="iv-loading-sub">拖文件到此处即可上传；需要声音点顶部「声音」开启，再在画面上点一下即出声</div>
              {!window.isSecureContext && (
                <div className="iv-loading-warn">当前非 HTTPS 访问，浏览器将禁用麦克风与摄像头（音频播放不受影响）</div>
              )}
            </div>
          )}

          {!frameLoaded && loadStuck && (
            <div className="iv-loading">
              <div className="iv-loading-text">桌面无响应</div>
              <div className="iv-loading-sub">连接超时。可能是实例临时卡住，先「重新连接」；若仍无效请「重启实例」。</div>
              <div className="iv-stuck-actions">
                <button
                  className="btn btn-primary"
                  onClick={() => window.location.reload()}
                  title="整页重载干净重连（避免页内重挂导致 ws 并存把 Xvnc 卡死）"
                >
                  重新连接
                </button>
                {isAdmin && (
                  <button className="btn" onClick={restartInstance}>
                    重启实例
                  </button>
                )}
              </div>
              <div className="iv-loading-sub" style={{ marginTop: 8 }}>
                若反复无响应，点「重启实例」即可恢复（数据保留）。
              </div>
            </div>
          )}

          {dragging && (
            <div className="iv-drop" onDrop={onDrop} onDragOver={(e) => e.preventDefault()}>
              <div className="drop-card">
                <div className="drop-icon">⬇</div>
                <div className="drop-title">松开上传到桌面</div>
                <div className="drop-sub">上传后在应用里「+ / 文件」选择即可</div>
              </div>
            </div>
          )}

          {superseded && (
            <div className="iv-lock">
              <div className="iv-lock-card">
                <div className="iv-lock-title">已在别处打开</div>
                <div className="iv-lock-sub">
                  「{superseded.by}」打开了这个实例。为保证桌面稳定，同一实例同一时间只在一处显示。
                </div>
                <button
                  className="btn btn-primary iv-notice-btn"
                  onClick={() => window.location.reload()}
                  title="整页重载、在这里重新连接（另一处会被切到这个提示）"
                >
                  在这里继续使用
                </button>
              </div>
            </div>
          )}

          {!superseded && control && !control.free && !control.mine && (
            <div className="iv-lock">
              <div className="iv-lock-card">
                <div className="iv-lock-title">「{control.holder}」正在操作</div>
                <div className="iv-lock-sub">为避免多端互相干扰，你当前为只读模式。</div>
                <button className="btn btn-primary iv-notice-btn" onClick={takeControl}>
                  申请控制
                </button>
              </div>
            </div>
          )}

          {showFiles && (
            <div className="iv-files">
              <div className="files-head">
                <span>文件传输</span>
                <button className="btn-text" onClick={() => setShowFiles(false)}>
                  关闭
                </button>
              </div>
              <input
                ref={fileInput}
                type="file"
                multiple
                style={{ display: 'none' }}
                onChange={(e) => {
                  if (e.target.files) uploadFiles(e.target.files);
                  e.target.value = '';
                }}
              />
              <button className="btn btn-primary files-upload" disabled={uploading} onClick={() => fileInput.current?.click()}>
                {uploading ? `上传中 ${uploadPct}` : '＋ 选择文件上传'}
              </button>
              <div className="files-hint">也可直接把文件拖进来。下方为桌面（~/Desktop）里的文件，应用收到的文件另存到桌面即可在此下载。</div>
              <div className="files-list">
                {files.length === 0 && (
                  <div className="muted small" style={{ padding: '10px 2px' }}>
                    暂无文件
                  </div>
                )}
                {files.map((f) => (
                  <div key={f.name} className="files-item">
                    <a className="files-dl" href={api.downloadFileUrl(id, f.name)} download={f.name} title="下载">
                      <span className="files-name">{f.name}</span>
                      <span className="files-size">{humanSize(f.size)} ↓</span>
                    </a>
                    <button className="files-del" title="删除" onClick={() => delFile(f.name)}>
                      ✕
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {showClip && (
            <div className="iv-files iv-clipboard">
              <div className="files-head">
                <span>剪贴板</span>
                <button className="btn-text" onClick={() => setShowClip(false)}>
                  关闭
                </button>
              </div>
              <div className="settings-tabs" role="tablist" aria-label="剪贴板内容类型">
                <button id="clip-text-tab" role="tab" aria-selected={clipTab === 'text'} aria-controls="clip-text-panel" className={'settings-tab' + (clipTab === 'text' ? ' on' : '')} onClick={() => setClipTab('text')}>文本</button>
                <button id="clip-image-tab" role="tab" aria-selected={clipTab === 'image'} aria-controls="clip-image-panel" className={'settings-tab' + (clipTab === 'image' ? ' on' : '')} onClick={() => setClipTab('image')}>图片</button>
              </div>
              {clipTab === 'text' ? <div id="clip-text-panel" className="clip-panel" role="tabpanel" aria-labelledby="clip-text-tab">
              <textarea
                className="clip-area"
                value={clipText}
                onChange={(e) => setClipText(e.target.value)}
                placeholder="在此输入或粘贴文本，点「发送到剪贴板」后到应用输入框按 Ctrl+V 粘贴"
                rows={5}
              />
              <button className="btn btn-primary files-upload" onClick={sendClip}>
                发送到剪贴板
              </button>
              <button className="btn-text" style={{ alignSelf: 'flex-start', marginTop: 6 }} onClick={pullClipboardFromRemote}>
                ↓ 读取容器剪贴板到此框
              </button>
              <div className="files-hint">
                局域网 http 访问时浏览器会禁用系统级剪贴板同步，故用此框中转：文本→容器剪贴板，再在应用里 Ctrl+V。
              </div>
              </div> : <div id="clip-image-panel" className="clip-panel" role="tabpanel" aria-labelledby="clip-image-tab">
              <div className="clip-image-actions">
                <button className="btn btn-primary" disabled={imageBusy} onClick={pasteLocalImage}>
                  {imageBusy ? '处理中…' : '粘贴图片'}
                </button>
                <button className="btn" disabled={imageBusy} onClick={copyRemoteImage}>复制微信图片</button>
              </div>
              <div className="files-hint">粘贴前先点选微信输入框；复制前先在微信内复制图片。</div>
      {showImagePaste && <div className="clip-image-entry" role="status">
        <span className="files-hint">点击下方区域，按 Ctrl+V 粘贴图片。</span>
        <div ref={pasteBox} contentEditable suppressContentEditableWarning role="textbox"
          aria-label="图片粘贴框" tabIndex={0} className="clip-image-box" data-placeholder="在这里粘贴图片"
          onPaste={e => {
            e.preventDefault(); e.stopPropagation();
            if (imageBusy) return;
            const file = Array.from(e.clipboardData.items).find(i => i.kind === 'file' && i.type.startsWith('image/'))?.getAsFile();
            if (file) void pasteImageFile(file);
            else toast('剪贴板未提供图片，请复制图片内容后重试', 'error');
          }} />
        <button className="btn-text clip-secondary" disabled={imageBusy} onClick={() => setShowImagePaste(false)}>收起粘贴框</button>
      </div>}
      {pasteFallback && <div className="clip-image-fallback" role="status">
        <span className="files-hint">图片粘贴未确认成功，请先检查微信输入框。</span>
        <button className="btn" disabled={uploading} onClick={() => { const f = pasteFallback; setPasteFallback(null); void uploadFiles([f]); }}>改为上传图片文件</button>
        <button className="btn-text" onClick={() => setPasteFallback(null)}>忽略</button>
      </div>}
              </div>}
            </div>
          )}

          {showSettings && (
            <div className="iv-files">
              <div className="files-head">
                <span>桌面设置</span>
                <button className="btn-text" onClick={() => setShowSettings(false)}>关闭</button>
              </div>
              <div className="settings-tabs">
                <button className={'settings-tab' + (settingsTab === 'bg' ? ' on' : '')} onClick={() => setSettingsTab('bg')}>壁纸</button>
                <button className={'settings-tab' + (settingsTab === 'font' ? ' on' : '')} onClick={() => setSettingsTab('font')}>字体</button>
              </div>

              {settingsTab === 'bg' && (
                <div className="settings-panel">
                  <input ref={bgInput} type="file" accept="image/*" multiple style={{ display: 'none' }} onChange={uploadBg} />
                  <button className="btn btn-primary files-upload" disabled={bgUploading} onClick={() => bgInput.current?.click()}>
                    {bgUploading ? '上传中…' : '＋ 上传壁纸'}
                  </button>
                  {currentBg && (
                    <button className="btn-text" style={{ alignSelf: 'flex-start', color: 'var(--danger)', fontSize: 12 }} onClick={clearBg}>
                      清除壁纸，恢复默认黑屏
                    </button>
                  )}
                  <div className="files-hint">单击缩略图即可应用。支持 JPG / PNG 等常见格式。</div>
                  {bgList.length === 0 && <div className="muted small" style={{ padding: '10px 2px' }}>暂无壁纸</div>}
                  <div className="bg-grid">
                    {bgList.map((name) => (
                      <div key={name} className={'bg-card' + (currentBg === name ? ' active' : '')} onClick={() => applyBg(name)} title="单击应用">
                        <div className="bg-thumb-wrap">
                          <img className="bg-thumb" src={`/api/admin/instances/${id}/backgrounds/${encodeURIComponent(name)}/image`} alt={name} loading="lazy" />
                          {currentBg !== name && <div className="bg-hint">单击应用</div>}
                          {currentBg === name && <span className="bg-active-badge">✓ 使用中</span>}
                          <button className="bg-del" title="删除" onClick={(e) => { e.stopPropagation(); deleteBg(name); }}>✕</button>
                        </div>
                        <span className="bg-name">{name}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {settingsTab === 'font' && (
                <div className="settings-panel">
                  <input ref={fontInput} type="file" accept=".ttf,.otf,.ttc" multiple style={{ display: 'none' }} onChange={uploadFont} />
                  <button className="btn btn-primary files-upload" disabled={fontUploading} onClick={() => fontInput.current?.click()}>
                    {fontUploading ? '上传中…' : '＋ 上传字体'}
                  </button>
                  {currentFont && (
                    <button className="btn-text" style={{ alignSelf: 'flex-start', color: 'var(--danger)', fontSize: 12 }} onClick={resetFontDefault}>
                      恢复默认（文泉驿）
                    </button>
                  )}
                  <div className="files-hint">支持 TTF / OTF / TTC 格式。应用字体后需重启微信（在面板杀一次）才能完全生效。</div>
                  {fontList.length === 0 && <div className="muted small" style={{ padding: '10px 2px' }}>暂无字体</div>}
                  <div className="font-grid">
                    {fontList.map((name) => (
                      <div key={name} className={'font-card' + (currentFont === name ? ' active' : '')} onClick={() => applyUserFont(name)} title="点击应用">
                        {currentFont === name && <span className="font-badge">✓ 使用中</span>}
                        <button className="font-del" title="删除" onClick={(e) => { e.stopPropagation(); deleteFont(name); }}>✕</button>
                        <div className="font-preview">
                          <span className="font-preview-text">Aa</span>
                        </div>
                        <span className="font-name">{name}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
          </div>

          {inputMode === 'forward' && (
            <div className="iv-imebar">
              <textarea
                className="iv-imebar-input"
                value={imeText}
                disabled={readOnly}
                onChange={(e) => setImeText(e.target.value)}
                onKeyDown={(e) => {
                  void beat();
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    sendImeText();
                  }
                }}
                placeholder={
                  superseded
                    ? '这个实例已在别处打开；要在这里用，请点桌面上的「在这里继续使用」'
                    : readOnly
                      ? `「${control?.holder}」正在操作，你当前为只读；要操作请点桌面上的「申请控制」`
                      : autoEnter
                        ? '回车将填入并发送到应用。Shift+回车换行。'
                        : '回车只填入应用输入框；确认内容后请在应用内发送。Shift+回车换行。'
                }
                rows={1}
              />
              <label>
                <input type="checkbox" checked={autoEnter} disabled={imeSending || readOnly}
                  onChange={(e) => setAutoEnter(e.target.checked)} />
                自动回车发送
              </label>
              <button
                className="btn btn-primary iv-imebar-send"
                disabled={imeSending || !imeText.trim() || readOnly}
                onClick={sendImeText}
              >
                {imeSending ? '处理中' : autoEnter ? '填入并发送' : '填入'}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
