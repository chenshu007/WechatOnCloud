import { MAX_PASTE_IMAGE_BYTES, PASTE_IMAGE_PNG_MAX, PASTE_IMAGE_PNG_TOO_BIG, PasteError, validatePasteImage } from './image-paste.js';
import { createLoginRateLimiter } from './login-rate-limit.js';
import Fastify, { type FastifyReply, type FastifyRequest } from 'fastify';
import cookie from '@fastify/cookie';
import fstatic from '@fastify/static';
import httpProxy from 'http-proxy';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { BlockList, isIP } from 'node:net';
import type { ClientRequest, IncomingMessage } from 'node:http';
import type { Socket } from 'node:net';
import {
  initStore,
  findByUsername,
  findById,
  verifyPassword,
  publicUser,
  listUsers,
  createSub,
  setDisabled,
  resetPassword,
  renameUser,
  deleteUser,
  setUserInstances,
  listInstances,
  findInstance,
  setInstanceMemLimits,
  userInstances,
  userCanAccess,
  createInstance,
  removeInstance as removeInstanceRecord,
  renameInstance,
  setInstanceIcon,
  setInstanceUsers,
  setInstanceCreateError,
  requireSupportedApp,
  publicInstance,
  APP_TYPES,
  type AppType,
  type User,
  type Instance,
} from './store.js';
import {
  waitForDocker,
  recoverInterruptedRestores,
  ensureNetwork,
  checkInstanceNetworks,
  watchInstanceNetwork,
  isFromInstanceNetwork,
  ensureRunning,
  runInstance,
  describeProvisionError,
  imagePullProgress,
  stopInstance,
  upgradeInstance,
  removeInstance as removeInstanceContainer,
  instanceRuntime,
  instanceUptimeSec,
  dockerHealthy,
  wechatWindowInfo,
  captureInstanceScreenshot,
  clickInInstance,
  scrollInInstance,
  captureSessionFingerprint,
  triggerWechat,
  wechatStatus,
  instanceTarget,
  uploadToInstance,
  listInstanceFiles,
  downloadFromInstance,
  deleteInstanceFile,
  instanceLogs,
  buildDiagnostics,
  pasteImageInInstance,
  instanceAcceptsLargePng,
  readClipboardImage,
  typeInInstance,
  clearInputInInstance,
  sendReturnInInstance,
  withInstanceInputLock,
  keyInInstance,
  listOrphanVolumes,
  removeVolume,
  listOrphanContainers,
  removeContainerById,
  instanceMemoryMB,
  instanceHttpHealthy,
  shrinkInstanceDisplayIfLarger,
  regenInstanceMachineId,
  listVolume,
  volMkdir,
  volMove,
  volDelete,
  volUploadFile,
  volExtractArchive,
  volCheckArchive,
  safeVolPath,
  volDownloadFile,
  volBackupStream,
  volRestoreArchive,
  listBackgrounds,
  uploadBackground,
  applyBackground,
  deleteBackground,
  getBackgroundImage,
  getCurrentBackground,
  clearBackground,
  listFonts,
  uploadFont,
  deleteFont,
  applyFont,
  getAppliedFont,
  getFontFamily,
} from './docker.js';
import { createSession, getSession, destroySession, destroyUserSessions, SESSION_TTL_MS } from './sessions.js';
import { parseHost, parseAllowedHosts, isRequestHostAllowed } from './host-guard.js';
import { BUILD_REVISION, CURRENT_VERSION, versionInfo, ensureChecked, checkForUpdate, startUpdateChecker } from './version.js';
import { UPDATE_MESSAGE } from './self-update.js';
import { GiB, MiB, declaredLength, readBody, receiveFile, spoolUpload, cleanSpoolDir, type Spooled } from './upload.js';
import { appendInstanceLog, readInstanceLog, appendPanelLog, readPanelLog, pruneOldLogs, filterSince, rangeToMs, DIAG_RANGES } from './logs.js';
import { createVncRejectLimiter, type VncRejectReason } from './vnc-reject.js';
import { createStuckHealer } from './stuck-heal.js';
import { createIdleDisplayShrinker, parseIdleResizeSec } from './idle-resize.js';
import { registerMcp } from './mcp.js';

const __dirname = dirname(fileURLToPath(import.meta.url));

const PORT = Number(process.env.PORT || 8080);
const HOST = process.env.HOST || '0.0.0.0';
const STATIC_DIR = process.env.STATIC_DIR || join(__dirname, '../../web/dist');
const COOKIE = 'woc_sess';
// Public hostnames the panel will accept Host headers for, in addition to the
// always-on loopback + RFC1918 LAN allowlist. Required for HTTPS reverse-proxy
// deploys (Caddy/nginx/飞牛 内置反代) where the public hostname differs from
// the LAN IP. See .env.example.
const ALLOWED_HOSTS = parseAllowedHosts(process.env.PANEL_ALLOWED_HOSTS);

function basicAuth(inst: Instance) {
  return 'Basic ' + Buffer.from(`${inst.kasmUser}:${inst.kasmPassword}`).toString('base64');
}

initStore();
cleanSpoolDir(); // 上次异常退出时没收完 / 没处理完的上传暂存

const app = Fastify({ logger: true, trustProxy: true });

// 实例从不需要访问面板：来自实例专用网络的请求一律拒绝（移植上游 5ba0d20）
app.addHook('onRequest', async (req, reply) => {
  if (isFromInstanceNetwork(req.socket.remoteAddress)) {
    reply.header('connection', 'close').code(403).send({ error: 'forbidden' });
    return reply;
  }
});

// DNS-rebinding gate: reject requests whose Host header is neither a loopback /
// RFC1918 LAN address nor in PANEL_ALLOWED_HOSTS. Runs before every route so
// /api/*, /desktop/* and static-file responses are all covered.
app.addHook('onRequest', async (req, reply) => {
  if (!isRequestHostAllowed(req.headers.host, req.headers['x-forwarded-host'], ALLOWED_HOSTS)) {
    // 把被拒的 Host / X-Forwarded-Host 一起回显，反代调试时可一眼看出"后端实际收到的是什么"
    // —— 决定是去白名单加这个 host，还是修反代让它透传 Host。不泄露敏感信息。
    reply.code(400).send({
      error: 'Host header not allowed',
      host: parseHost(req.headers.host) || null,
      forwardedHost: req.headers['x-forwarded-host'] || null,
      // 要加的是面板收到的 Host：反代把 Host 改写成多段内部域名时不看 X-Forwarded-Host（移植上游 19b0d17）
      hint: '反代部署请把上面 host 的值（通常就是对外域名）加入 PANEL_ALLOWED_HOSTS（.env 逗号分隔，支持 *.example.com），改完用 docker compose up -d 重建容器（不是 restart）使其生效',
    });
    return reply;
  }
});

await app.register(cookie);
// 文件上传走原始二进制（前端以 application/octet-stream 直传 File）。解析器不读取，把请求流原样交给路由，
// 由路由边收边处理（见 upload.ts）；注意这种解析器不受 bodyLimit 约束，各路由自己限长。
app.addContentTypeParser('application/octet-stream', (_req, payload, done) => done(null, payload));
// Heartbeat and other no-body POST routes send no Content-Type; fall through to this wildcard
// instead of being rejected with 415. Fastify's exact-match parsers above take priority.
app.addContentTypeParser('*', { parseAs: 'buffer' }, (_req, _body, done) => done(null, null));

// ---------- 鉴权辅助 ----------
function currentUser(req: FastifyRequest): User | null {
  const token = req.cookies?.[COOKIE];
  const s = getSession(token);
  if (!s) return null;
  const u = findById(s.userId);
  if (!u || u.disabled) return null;
  return u;
}

function requireAuth(req: FastifyRequest, reply: FastifyReply): User | null {
  const u = currentUser(req);
  if (!u) {
    reply.code(401).send({ error: '未登录' });
    return null;
  }
  return u;
}

// ---------- 上传 ----------
const UPLOAD_LIMIT_TRANSFER = 4 * GiB; // 桌面文件中转（有实例访问权限的人都能传）
const UPLOAD_LIMIT_VOL_FILE = 20 * GiB; // 数据卷里上传单个文件（管理员）
const UPLOAD_LIMIT_ARCHIVE = 100 * GiB; // 上传并解压 / 整卷恢复（管理员；先暂存到面板数据目录，受那里的剩余空间约束）

// 上传路由的响应一律带 connection: close：出错提前返回时，不必把客户端还在发的几个 GB 收完再回
function uploadRoute(reply: FastifyReply): void {
  reply.header('connection', 'close');
}
function sendUploadError(reply: FastifyReply, e: any, fallback: string) {
  const code = Number(e?.statusCode);
  return reply.code(code >= 400 && code < 600 ? code : 400).send({ error: e?.message || fallback });
}

function requireAdmin(req: FastifyRequest, reply: FastifyReply): User | null {
  const u = requireAuth(req, reply);
  if (!u) return null;
  if (u.role !== 'admin') {
    reply.code(403).send({ error: '需要管理员权限' });
    return null;
  }
  return u;
}

// ---------- 登录 / 会话 ----------
// Compose 健康检查不依赖用户会话，仅暴露构建身份与存活状态。
app.get('/api/health', async () => ({ ok: true, version: CURRENT_VERSION, revision: BUILD_REVISION || null }));

// 显式可信反代白名单（WOC_TRUSTED_PROXIES，逗号/空白分隔 IP 或 CIDR，适配上游 a673dbc）：
// 默认留空 = 绝不采信 X-Forwarded-For / CF 头（保持 NAS 零信任基线，防局域网与本机伪造绕过限速）；
// 仅当管理员显式配置了可信反代且 socket 对端命中白名单时，才取 X-Forwarded-For 最右一跳合法 IP。
const trustedProxyList = (() => {
  const raw = (process.env.WOC_TRUSTED_PROXIES || '').split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  if (!raw.length) return null;
  const list = new BlockList();
  for (const entry of raw) {
    const [addr, bits] = entry.split('/');
    const type = isIP(addr) === 6 ? 'ipv6' : isIP(addr) === 4 ? 'ipv4' : null;
    if (!type) continue;
    try {
      if (bits === undefined) list.addAddress(addr, type);
      else list.addSubnet(addr, Number(bits), type);
    } catch {
      /* 忽略配置错误项 */
    }
  }
  return list;
})();

function loginClientIp(req: FastifyRequest): string {
  const peer = (req.raw.socket.remoteAddress || 'unknown').replace(/^::ffff:/, '');
  if (!trustedProxyList) return req.raw.socket.remoteAddress || 'unknown';
  const type = isIP(peer) === 6 ? 'ipv6' : isIP(peer) === 4 ? 'ipv4' : null;
  if (!type || !trustedProxyList.check(peer, type)) return peer;
  const xff = req.headers['x-forwarded-for'];
  const hops = (Array.isArray(xff) ? xff.join(',') : xff || '').split(',').map((s) => s.trim().replace(/^::ffff:/, '')).filter(Boolean);
  const nearest = hops[hops.length - 1];
  return nearest && isIP(nearest) > 0 ? nearest : peer;
}

const loginRateLimiter = createLoginRateLimiter();
app.post('/api/auth/login', async (req, reply) => {
  const { username, password } = (req.body as any) ?? {};
  if (typeof username !== 'string' || username.length > 256 || typeof password !== 'string' || password.length > 4096) {
    return reply.code(400).send({ error: '登录参数不合法' });
  }
  const ip = loginClientIp(req);
  const retryAfter = loginRateLimiter.check(ip, username);
  if (retryAfter) return reply.header('Retry-After', String(retryAfter)).code(429).send({ error: '登录失败次数过多，请稍后重试' });
  // Verification and counter update are synchronous: concurrent requests cannot
  // all pass the budget check before recording their failure.
  const u = username ? findByUsername(username) : undefined;
  if (!u || u.disabled || !verifyPassword(u, password)) {
    loginRateLimiter.fail(ip, username);
    return reply.code(401).send({ error: '用户名或密码错误' });
  }
  loginRateLimiter.success(ip, username);
  const token = createSession(u.id);
  reply.setCookie(COOKIE, token, {
    httpOnly: true,
    sameSite: 'lax',
    path: '/',
    maxAge: Math.floor(SESSION_TTL_MS / 1000), // 与服务端会话时长一致（WOC_SESSION_DAYS，默认 30 天）
  });
  return { user: publicUser(u) };
});

app.post('/api/auth/logout', async (req, reply) => {
  destroySession(req.cookies?.[COOKIE]);
  reply.clearCookie(COOKIE, { path: '/' });
  return { ok: true };
});

app.get('/api/auth/me', async (req, reply) => {
  const u = currentUser(req);
  if (!u) return reply.code(401).send({ error: '未登录' });
  return { user: publicUser(u) };
});

// ---------- 版本与更新检测 ----------
// 当前构建版本 + 缓存的「最新版」检测结果（后台每 6h 查一次 Docker Hub/GHCR）。任何登录用户可读。
app.get('/api/version', async (req, reply) => {
  if (!requireAuth(req, reply)) return;
  ensureChecked(); // 刚启动还没首检时，触发一次后台检查（不阻塞本次响应）
  return versionInfo();
});
// 立即重新检查（管理员，用于「检查更新」按钮）。
app.post('/api/admin/version/check', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return await checkForUpdate();
});

// 定制面板禁止切换到普通发布镜像；旧客户端调用也明确拒绝。
app.post('/api/admin/version/self-update', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return reply.code(409).send({ error: UPDATE_MESSAGE });
});

// ---------- 自助改密 ----------
app.post('/api/account/password', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const { oldPassword, newPassword } = (req.body as any) ?? {};
  if (!verifyPassword(u, oldPassword ?? '')) return reply.code(400).send({ error: '原密码错误' });
  if (!newPassword || String(newPassword).length < 6) return reply.code(400).send({ error: '新密码至少 6 位' });
  resetPassword(u.id, newPassword);
  // 改密码多半是怀疑泄露：其他设备上已登录的会话一并作废（会话滑动续期，不踢掉的话一直用着就永不过期），当前这个保留
  destroyUserSessions(u.id, req.cookies?.[COOKIE]);
  return { ok: true };
});

// ---------- 管理员：子账号管理 ----------
app.get('/api/admin/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return { users: listUsers() };
});

app.post('/api/admin/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { username, password } = (req.body as any) ?? {};
  if (!username || !/^[a-zA-Z0-9_]{3,20}$/.test(username)) {
    return reply.code(400).send({ error: '用户名为 3-20 位字母、数字或下划线' });
  }
  if (!password || String(password).length < 6) return reply.code(400).send({ error: '密码至少 6 位' });
  const allowedInstances = Array.isArray((req.body as any)?.allowedInstances) ? (req.body as any).allowedInstances : [];
  try {
    return { user: createSub(username, password, allowedInstances) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 账户侧：设置某账户可访问的实例
app.post('/api/admin/users/:id/instances', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const instanceIds = Array.isArray((req.body as any)?.instanceIds) ? (req.body as any).instanceIds : [];
  try {
    return { user: setUserInstances(id, instanceIds) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.post('/api/admin/users/:id/disable', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { disabled } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  try {
    const user = setDisabled(id, !!disabled);
    if (disabled) destroyUserSessions(id);
    return { user };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.post('/api/admin/users/:id/reset', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { newPassword } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  if (!newPassword || String(newPassword).length < 6) return reply.code(400).send({ error: '密码至少 6 位' });
  try {
    const user = resetPassword(id, newPassword);
    destroyUserSessions(id);
    return { user };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 改用户名（登录名）。会话以 userId 为准，改名后保持登录、下次用新名登录即可。
app.post('/api/admin/users/:id/rename', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { username } = (req.body as any) ?? {};
  const id = (req.params as any).id;
  if (!username || !/^[a-zA-Z0-9_]{3,20}$/.test(username)) {
    return reply.code(400).send({ error: '用户名为 3-20 位字母、数字或下划线' });
  }
  try {
    return { user: renameUser(id, username) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

app.delete('/api/admin/users/:id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  try {
    deleteUser(id);
    destroyUserSessions(id);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// ---------- 微信实例管理 ----------
// 列出当前用户可见实例（含运行态 + 微信安装状态）
app.get('/api/instances', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const visible = userInstances(u);
  const out = await Promise.all(
    visible.map(async (pub) => {
      const inst = findInstance(pub.id)!;
      const [runtime, wx] = await Promise.all([instanceRuntime(inst), wechatStatus(inst)]);
      const provision = provisionView(inst, runtime, u.role === 'admin');
      return { ...pub, runtime, wechat: wx, ...(provision ? { provision } : {}) };
    }),
  );
  return { instances: out };
});

// ---------- 创建实例（后台进行，移植上游 1f04426，#129） ----------
const provisioning = new Map<string, number>();
const PENDING_CREATE = {
  summary: '上次创建没有完成（创建途中面板重启了）',
  advice: '点卡片上的「重试创建」即可，数据不受影响。',
};
function startProvision(inst: Instance, what: '创建' | '重试创建'): void {
  if (provisioning.has(inst.id)) return;
  provisioning.set(inst.id, Date.now());
  setInstanceCreateError(inst.id, PENDING_CREATE);
  appendInstanceLog(inst.id, `开始${what}容器（本地没有实例镜像时会先拉取，首次可能要几分钟）`);
  void (async () => {
    try {
      await runInstance(inst);
      setInstanceCreateError(inst.id, null);
      appendPanelLog('INFO', `${what}实例「${inst.name}」(id=${inst.id}) 成功`);
    } catch (e: any) {
      const d = describeProvisionError(e);
      setInstanceCreateError(inst.id, d);
      appendInstanceLog(inst.id, `${what}失败：${d.summary}\n  怎么办：${d.advice}\n  原始错误：${d.raw}`);
      appendPanelLog('ERROR', `${what}实例「${inst.name}」(id=${inst.id}) 失败：${d.summary}：${d.raw}`);
    } finally {
      provisioning.delete(inst.id);
    }
  })();
}
function provisionView(inst: Instance, runtime: string, admin: boolean) {
  const since = provisioning.get(inst.id);
  if (since) {
    const pull = imagePullProgress();
    return pull
      ? { state: 'creating' as const, since, step: 'pulling' as const, downloadedMB: pull.downloadedMB, totalMB: pull.totalMB }
      : { state: 'creating' as const, since, step: 'container' as const };
  }
  if (!inst.createError || runtime !== 'missing') return null;
  return { state: 'failed' as const, at: inst.createErrorAt, ...(admin ? { error: inst.createError, hint: inst.createErrorHint } : {}) };
}

// 用户自助「卡死自愈」：当客户端检测到 VNC 多次干净重连仍连不上（多半是实例 KasmVNC 的 ws 接收器卡死——
// nginx 仍能serve 静态页让 noVNC 显示"正在连接"，但新 ws 永远 accept 不了，刷新/重启面板都无效、只能重启容器），
// 客户端调用本接口重启该实例（数据卷保留，约十几秒恢复）。需对该实例有访问权；每实例 3 分钟限一次防重启风暴。
const lastHealAt = new Map<string, number>();
app.post('/api/instances/:id/heal', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const now = Date.now();
  if (now - (lastHealAt.get(id) || 0) < 180000) {
    return { ok: true, restarted: false, message: '近期已尝试恢复，请稍候重连' };
  }
  lastHealAt.set(id, now);
  appendPanelLog('WARN', `实例「${inst.name}」(id=${id}) 由 ${u.username} 触发卡死自愈（VNC 连不上 → 重启容器，数据保留）`);
  try {
    await runInstance(inst, { keepImage: true });
    return { ok: true, restarted: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `实例「${inst.name}」(id=${id}) 卡死自愈重启失败：${e?.message || e}`);
    return reply.code(500).send({ error: '恢复失败：' + (e?.message || e) });
  }
});

// 客户端连接日志：前端把 VNC 连接态/动作回传，记进实例持久日志（[client] 前缀），与 [vnc] 服务端日志对齐排查。
app.post('/api/instances/:id/clientlog', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const msg = String((req.body as any)?.msg ?? '')
    .replace(/[\r\n]+/g, ' ')
    .slice(0, 200);
  if (msg) appendInstanceLog(id, `[client] ${msg}（${u.username}）`);
  return { ok: true };
});

// 新建实例（仅管理员）：生成凭据 + docker run + 分配访问账户
app.post('/api/admin/instances', async (req, reply) => {
  const admin = requireAdmin(req, reply);
  if (!admin) return;
  const { name, reuseVolume, appType } = (req.body as any) ?? {};
  const allowedUserIds = Array.isArray((req.body as any)?.allowedUserIds) ? (req.body as any).allowedUserIds : [];
  // 名称可留空（自动命名为「微信 1」这类，移植上游 972d0c3）
  const instName = typeof name === 'string' ? name.trim() : '';
  if (instName.length > 30) {
    return reply.code(400).send({ error: '实例名称最多 30 个字符' });
  }
  if (appType !== undefined && !APP_TYPES.includes(appType)) {
    return reply.code(400).send({ error: '不支持的应用类型' });
  }
  const type: AppType = appType ?? 'wechat';
  // 复用卷：必须以 woc-data- 开头，且不能被现存实例占用。后端先校验，避免坏名穿透到 docker run。
  let reuseVolumeName: string | undefined;
  if (reuseVolume) {
    if (typeof reuseVolume !== 'string' || !/^woc-data-[0-9a-zA-Z._-]{1,64}$/.test(reuseVolume)) {
      return reply.code(400).send({ error: '复用卷名不合法' });
    }
    if (listInstances().some((i) => i.volumeName === reuseVolume)) {
      return reply.code(409).send({ error: '该数据卷已被另一个实例占用' });
    }
    reuseVolumeName = reuseVolume;
  }
  const inst = createInstance(instName, admin.id, allowedUserIds, reuseVolumeName, type);
  appendPanelLog(
    'INFO',
    `创建实例「${inst.name}」(${type}, id=${inst.id}) by ${admin.username}${reuseVolumeName ? ` · 复用卷 ${reuseVolumeName}` : ''} → 开始创建容器（镜像缺失会自动拉取，首次较慢）`,
  );
  appendInstanceLog(inst.id, `实例创建（${type}）by ${admin.username}`);
  // 不再同步等容器建好、失败也不再回滚登记（#129）：后台创建，失败时卡片显示原因 + 重试
  startProvision(inst, '创建');
  return { instance: publicInstance(inst), started: true };
});

// 列出"未被任何实例引用的 woc-data-* 数据卷"。删除实例时默认保留卷（聊天记录），但 panel 里
// 看不到这些孤儿卷；本接口让管理员在新建实例时复用旧卷（同微信号扫码可继承聊天记录），
// 或在不需要时彻底删除。
app.get('/api/admin/orphan-volumes', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const referenced = new Set(listInstances().map((i) => i.volumeName));
  try {
    const volumes = await listOrphanVolumes(referenced);
    return { volumes };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '读取数据卷失败' });
  }
});

// 列出"残留的 woc-wx-* 容器"：docker 里存在但 store 没登记。多为 runInstance 启动失败遗留
// 的 Created 容器，会占着 woc-data-<id> 卷名让删卷报 409。提供给管理员一键清理。
app.get('/api/admin/orphan-containers', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const known = new Set(listInstances().map((i) => i.containerName));
  try {
    const containers = await listOrphanContainers(known);
    return { containers };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '读取容器失败' });
  }
});

// 强制删除一个残留容器。仅当它不在 store 的已知容器集中（防误删正在用的实例）。
app.delete('/api/admin/orphan-containers/:idOrName', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const idOrName = (req.params as any).idOrName;
  if (!idOrName || typeof idOrName !== 'string') return reply.code(400).send({ error: '参数不合法' });
  if (listInstances().some((i) => i.containerName === idOrName)) {
    return reply.code(409).send({ error: '该容器属于现存实例，不能在此删除' });
  }
  try {
    await removeContainerById(idOrName);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '删除容器失败' });
  }
});

// 显式删除一个未使用的数据卷。被现存实例占用时拒绝（避免误删聊天记录）。
app.delete('/api/admin/orphan-volumes/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const name = (req.params as any).name;
  if (!name || typeof name !== 'string' || !name.startsWith('woc-data-')) {
    return reply.code(400).send({ error: '卷名不合法' });
  }
  if (listInstances().some((i) => i.volumeName === name)) {
    return reply.code(409).send({ error: '该数据卷正被某个实例使用，不能删除' });
  }
  try {
    await removeVolume(name);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '删除数据卷失败' });
  }
});

// 查/改单实例的内存安全阀（soft / hard）。前端"实例卡片 → 安全"弹窗用。
// GET 返回 per-instance 当前覆盖值 + 全局默认 + 实时内存（用于弹窗里展示）。
// PUT 接受 {soft, hard}，每项可为正整数 / null（null = 恢复默认）。
app.get('/api/admin/instances/:id/mem-limits', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  let currentMB = 0;
  try {
    if ((await instanceRuntime(inst)) === 'running') currentMB = await instanceMemoryMB(inst);
  } catch {
    /* ignore：未运行时为 0 */
  }
  return {
    soft: inst.memSoftLimitMB ?? null,
    hard: inst.memHardLimitMB ?? null,
    defaultSoft: DEFAULT_SOFT_MB,
    defaultHard: DEFAULT_HARD_MB,
    currentMB,
    watchdogEnabled: WATCHDOG_ENABLED,
    intervalSec: WATCHDOG_INTERVAL_SEC,
  };
});
app.put('/api/admin/instances/:id/mem-limits', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const body = (req.body as any) ?? {};
  // 允许 number / null；其它类型都视为"未提供"（保持原值）
  const norm = (v: any): number | null | undefined =>
    v === null ? null : typeof v === 'number' && Number.isFinite(v) ? Math.round(v) : undefined;
  const s = norm(body.soft);
  const h = norm(body.hard);
  // 取最终生效值（写入前校验）
  const finalSoft = s === undefined ? inst.memSoftLimitMB ?? null : s;
  const finalHard = h === undefined ? inst.memHardLimitMB ?? null : h;
  try {
    const pub = setInstanceMemLimits(
      id,
      finalSoft,
      finalHard,
    );
    return { instance: pub };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '阈值不合法' });
  }
});

// 重置实例的设备 machine-id（仅管理员）：滚一个全新的唯一设备身份并重启实例。
// 用于某微信账号被腾讯按"设备风险"标记、登录即被踢时，像"换台新设备"一样恢复。会触发重新扫码登录。
app.post('/api/admin/instances/:id/regen-machine-id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await regenInstanceMachineId(inst);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '重置设备 ID 失败' });
  }
});

// 删除实例（仅管理员）：默认保留数据卷，?purge=1 才永久删聊天记录
app.delete('/api/admin/instances/:id', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const purge = (req.query as any)?.purge === '1' || (req.query as any)?.purge === 'true';
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  if (provisioning.has(id)) {
    return reply.code(409).send({ error: '实例正在创建，请等它结束后再删除（拉取卡住时几分钟内会自动判定失败）' });
  }
  appendPanelLog('INFO', `删除实例「${inst.name}」(id=${id})${purge ? ' · 同时清除数据卷' : ' · 保留数据卷'}`);
  await removeInstanceContainer(inst, purge);
  removeInstanceRecord(id);
  controlHolders.delete(id);
  currentViewers.delete(id);
  supersededViewers.delete(id);
  return { ok: true };
});

// 重命名实例（仅管理员）：只改显示名，不动容器/卷。
app.post('/api/admin/instances/:id/rename', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { name } = (req.body as any) ?? {};
  try {
    return { instance: renameInstance((req.params as any).id, String(name ?? '')) };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// 设置实例自定义图标（仅管理员）：icon = builtin:<key> / data:image 图片 / 空串(恢复默认)。
app.post('/api/admin/instances/:id/icon', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const { icon } = (req.body as any) ?? {};
  try {
    return { instance: setInstanceIcon((req.params as any).id, typeof icon === 'string' ? icon : null) };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '设置图标失败' });
  }
});

// 启动实例容器（仅管理员）：容器停止或被删后，一键拉起（不重建数据卷）。
app.post('/api/admin/instances/:id/start', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    requireSupportedApp(inst);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '不支持的应用类型' });
  }
  if (provisioning.has(inst.id)) return { ok: true, started: true };
  if ((await instanceRuntime(inst)) === 'missing') {
    appendPanelLog('INFO', `重新创建实例「${inst.name}」(id=${inst.id}) 的容器`);
    startProvision(inst, '重试创建');
    return { ok: true, started: true };
  }
  try {
    await ensureRunning(inst);
    appendPanelLog('INFO', `启动实例「${inst.name}」(id=${inst.id})`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `启动实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '启动失败：' + (e?.message || e) });
  }
});

// 停止实例容器（仅管理员）：保留容器与数据卷。
app.post('/api/admin/instances/:id/stop', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await stopInstance(inst);
    appendPanelLog('INFO', `停止实例「${inst.name}」(id=${inst.id})`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `停止实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '停止失败：' + (e?.message || e) });
  }
});

// 重启实例容器（仅管理员）：沿用该容器的镜像 ID，不拉取或切换版本。
app.post('/api/admin/instances/:id/restart', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    appendPanelLog('INFO', `重启实例「${inst.name}」(id=${inst.id})`);
    await runInstance(inst, { keepImage: true });
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `重启实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '重启失败：' + (e?.message || e) });
  }
});

// 升级实例（仅管理员）：拉取最新微信镜像后重建（保留数据卷）。用于把旧实例更新到新版镜像
// （如修复"最小化丢失"等），类似「更新微信」但更新的是实例容器镜像本身。
app.post('/api/admin/instances/:id/upgrade', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    appendPanelLog('INFO', `升级实例「${inst.name}」(id=${inst.id})：拉取最新镜像后重建`);
    await upgradeInstance(inst);
    appendPanelLog('INFO', `升级实例「${inst.name}」(id=${inst.id}) 完成`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `升级实例「${inst.name}」(id=${inst.id}) 失败：${e?.message || e}`);
    return reply.code(500).send({ error: '升级失败：' + (e?.message || e) });
  }
});

// 实例侧：设置该实例可被哪些账户访问
app.post('/api/admin/instances/:id/users', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const id = (req.params as any).id;
  const userIds = Array.isArray((req.body as any)?.userIds) ? (req.body as any).userIds : [];
  try {
    setInstanceUsers(id, userIds);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e.message });
  }
});

// ---------- 文件中转（有访问权限即可用；走面板鉴权，不额外暴露） ----------
// 上传：原始二进制直传，落到实例 ~/Desktop，微信文件选择器可直接选到。
// 流式：边收边写进实例，面板内存不随文件大小增长；收完整了才出现在桌面上（见 docker.ts putFileStream）。
app.post('/api/instances/:id/upload', async (req, reply) => {
  uploadRoute(reply);
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    await receiveFile(req, UPLOAD_LIMIT_TRANSFER, (size, body) => uploadToInstance(inst, name, size, body));
    return { ok: true };
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
});

// 列出可下载的中转文件
app.get('/api/instances/:id/files', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  try {
    return { files: await listInstanceFiles(findInstance(id)!) };
  } catch {
    return { files: [] };
  }
});

// 删除某个中转文件（有访问权限即可）
app.delete('/api/instances/:id/files', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    await deleteInstanceFile(findInstance(id)!, name);
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '删除失败' });
  }
});

// 下载某个中转文件
app.get('/api/instances/:id/download', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const name = String((req.query as any)?.name || '').trim();
  try {
    const { size, stream } = await downloadFromInstance(findInstance(id)!, name);
    reply.header('content-type', 'application/octet-stream');
    reply.header('content-length', String(size));
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(name)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '下载失败' });
  }
});

// ---------- 多端协作：操作控制权（心跳软锁，避免多人同时操作打架） ----------
// 同一实例被多个浏览器连的是同一会话，键鼠会互相打架。这里用"心跳持锁"：
// 当前操作者每隔几秒 beat 续约；TTL 内他人只读（前端盖只读遮罩）。空闲超 TTL 自动释放。
const CONTROL_TTL = 10_000; // ms：超过则视为已空闲，可被接管
const controlHolders = new Map<string, { userId: string; username: string; at: number }>();

const IDLE_RESIZE_SEC = parseIdleResizeSec(process.env.WOC_IDLE_RESIZE_SEC);
let mcpHasPendingDrafts: (instId: string) => boolean = () => false;
const idleShrinker = createIdleDisplayShrinker({
  idleSec: IDLE_RESIZE_SEC,
  activeVncViewerCount: (id) => activeVncViewerCount(id),
  hasActiveSession: (id) => hasActiveSession(id),
  hasPendingDrafts: (id) => mcpHasPendingDrafts(id),
  shrink: (inst) => shrinkInstanceDisplayIfLarger(inst, 1024, 768),
  log: (id, msg) => {
    app.log.info(msg);
    appendInstanceLog(id, msg);
  },
});

// 续约/认领：无人持有、已超时、或本来就是我 → 我成为操作者；否则返回当前操作者。
app.post('/api/instances/:id/control/beat', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const sup = supersededBy(id, viewerOf(req));
  if (sup) return reply.code(409).send(supersededBusy(sup));
  const now = Date.now();
  idleShrinker.touch(id);
  const h = controlHolders.get(id);
  if (!h || now - h.at > CONTROL_TTL || h.userId === u.id) {
    controlHolders.set(id, { userId: u.id, username: u.username, at: now });
    return { mine: true, holder: u.username };
  }
  return { mine: false, holder: h.username };
});

// 只读查询当前操作者（前端轮询；不认领）。超 TTL 视为空闲。
app.get('/api/instances/:id/control', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const superseded = supersededBy(id, viewerOf(req));
  const h = controlHolders.get(id);
  if (!h || Date.now() - h.at > CONTROL_TTL) return { free: true, mine: false, holder: null, superseded };
  return { free: false, mine: h.userId === u.id, holder: h.username, superseded };
});

// 主动接管（"申请控制"）：强制把操作权抢过来。
app.post('/api/instances/:id/control/take', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const sup = supersededBy(id, viewerOf(req));
  if (sup) return reply.code(409).send(supersededBusy(sup));
  idleShrinker.touch(id);
  controlHolders.set(id, { userId: u.id, username: u.username, at: Date.now() });
  return { mine: true, holder: u.username };
});

// ---------- 单连接：同一实例同一时间只在一处显示（移植上游 3642608） ----------
// KasmVNC 的编码缓存（EncCache）只在 ≥2 条连接同时在线时启用并存在内存泄漏（kasmtech/KasmVNC#371），
// 多连接也容易引发双 ws 卡死。新页面连上即接管并断开旧页面；被接管页面的自动重连与输入请求一律 409，
// 前端显示「已在别处打开 · 在这里继续使用」，避免两边互踢。
type Viewer = { id: string; userId: string; username: string; sockets: Set<Socket> };
type Superseded = { by: string; at: number };
const currentViewers = new Map<string, Viewer>();
const supersededViewers = new Map<string, Map<string, Superseded>>();
const VIEWER_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const SUPERSEDED_KEEP = 32;

function viewerOf(req: FastifyRequest): string | null {
  const v = req.headers['x-woc-viewer'] ?? (req.query as any)?.v;
  const s = Array.isArray(v) ? v[0] : v;
  return typeof s === 'string' && VIEWER_ID_RE.test(s) ? s : null;
}
function supersededBy(instId: string, viewer: string | null): Superseded | null {
  return (viewer && supersededViewers.get(instId)?.get(viewer)) || null;
}
const supersededBusy = (s: Superseded) => ({
  error: `「${s.by}」已在别处打开这个实例，这个页面不能再操作；要在这里用，请点「在这里继续使用」`,
  code: 'superseded',
});

function deviceLabel(ua: string | undefined): string {
  const s = ua || '';
  const os = /iPhone/.test(s) ? 'iPhone' : /iPad/.test(s) ? 'iPad' : /Android/.test(s) ? 'Android'
    : /Macintosh|Mac OS X/.test(s) ? 'Mac' : /Windows/.test(s) ? 'Windows' : /Linux/.test(s) ? 'Linux' : '';
  const br = /Edg\//.test(s) ? 'Edge' : /Firefox\//.test(s) ? 'Firefox' : /Chrome\//.test(s) ? 'Chrome' : /Safari\//.test(s) ? 'Safari' : '';
  return [os, br].filter(Boolean).join(' · ') || '另一台设备';
}

function attachViewer(instId: string, viewer: string, u: User, device: string, socket: Socket): void {
  let cur = currentViewers.get(instId);
  if (!cur || cur.id !== viewer) {
    if (cur) {
      let m = supersededViewers.get(instId);
      if (!m) supersededViewers.set(instId, (m = new Map()));
      m.set(cur.id, { by: `${u.username}（${device}）`, at: Date.now() });
      if (m.size > SUPERSEDED_KEEP) m.delete(m.keys().next().value!);
      for (const s of cur.sockets) s.destroy();
      appendInstanceLog(instId, `[vnc] ${u.username}（${device}）打开了桌面，接管了 ${cur.username} 的页面（同一实例同一时间只在一处显示）`);
    }
    cur = { id: viewer, userId: u.id, username: u.username, sockets: new Set() };
    currentViewers.set(instId, cur);
    controlHolders.set(instId, { userId: u.id, username: u.username, at: Date.now() });
  }
  const c = cur;
  c.sockets.add(socket);
  socket.once('close', () => c.sockets.delete(socket));
}

// 操作控制权门禁（移植自上游 4f8c0ec + 3642608）：输入条/按键/粘贴图片同样受控制权和单连接约束；
// 已被别处接管的页面一律拒绝，空闲或本人持有时自动续约，他人持有时返回 409。
function requireControl(id: string, u: User, req: FastifyRequest, reply: any, extra?: Record<string, unknown>): boolean {
  const sup = supersededBy(id, viewerOf(req));
  if (sup) {
    reply.code(409).send({ ...supersededBusy(sup), ...extra });
    return false;
  }
  const now = Date.now();
  const h = controlHolders.get(id);
  if (h && now - h.at <= CONTROL_TTL && h.userId !== u.id) {
    reply.code(409).send({ error: `「${h.username}」正在操作该实例，请先在桌面点「申请控制」`, ...extra });
    return false;
  }
  controlHolders.set(id, { userId: u.id, username: u.username, at: now });
  return true;
}

// 通过 xdotool 在实例容器内输入文字（绕过 VNC XKB keysym 容量限制，修复中文 IME 吞字）
app.post('/api/instances/:id/type', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  if (!requireControl(id, u, req, reply)) return;
  const { text, focusChat, send } = (req.body as any) ?? {};
  if (!text || typeof text !== 'string' || text.length > 500) return reply.code(400).send({ error: '文字为空或过长' });
  try {
    await typeInInstance(findInstance(id)!, text, { focusChat: focusChat === true, send: send === true });
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '输入失败' });
  }
});

app.get('/api/instances/:id/clipboard-image', async (req, reply) => {
  reply.header('Cache-Control', 'no-store, max-age=0');
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try { return reply.type('image/png').send(await readClipboardImage(inst)); }
  catch (e) {
    return reply.type('application/json').code(e instanceof PasteError ? e.statusCode : 502)
      .send({ error: e instanceof PasteError ? e.message : '读取微信图片失败' });
  }
});

app.post('/api/instances/:id/paste-image', async (req, reply) => {
  uploadRoute(reply);
  const u = requireAuth(req, reply);
  if (!u) return;
  // octet-stream 不再整体缓冲（见 upload.ts）：先按全局上限拒绝超限，再按实例能力细分 PNG 上限
  if ((declaredLength(req) ?? 0) > MAX_PASTE_IMAGE_BYTES) return reply.code(413).send({ error: '图片过大', outcome: 'not-started' });
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例', outcome: 'not-started' });
  if (!requireControl(id, u, req, reply, { outcome: 'not-started' })) return;
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在', outcome: 'not-started' });
  const mime = String((req.query as any)?.type || '').toLowerCase();
  // PNG 超过 1MB 会卡死【旧】实例的容器剪贴板（移植上游 4436fe1 / 82f86d9）。已修复的实例（新镜像）放行原图；
  // 旧实例按声明长度当场拒收并回 code=png_too_big，前端据此压缩后重试。
  const isPng = mime === 'image/png';
  const largeOk = isPng && (await instanceAcceptsLargePng(inst));
  const limit = isPng && !largeOk ? PASTE_IMAGE_PNG_MAX : MAX_PASTE_IMAGE_BYTES;
  if ((declaredLength(req) ?? 0) > limit) {
    return reply.code(413).send({ error: PASTE_IMAGE_PNG_TOO_BIG, code: 'png_too_big', outcome: 'not-started' });
  }
  try {
    const body = await readBody(req, limit);
    validatePasteImage(mime, body);
    await pasteImageInInstance(inst, mime, body, { allowLargePng: largeOk });
    return { ok: true, outcome: 'dispatched' };
  } catch (e: any) {
    if (e instanceof PasteError) {
      return reply.code(e.statusCode).send({ error: e.message, ...(e.code ? { code: e.code } : {}), outcome: e.outcome });
    }
    if (Number(e?.statusCode) === 413) {
      if (isPng && !largeOk) {
        return reply.code(413).send({ error: PASTE_IMAGE_PNG_TOO_BIG, code: 'png_too_big', outcome: 'not-started' });
      }
      return reply.code(413).send({ error: e.message, outcome: 'not-started' });
    }
    return reply.code(400).send({ error: '实例不支持图片粘贴', outcome: 'not-started' });
  }
});

// 模拟单个按键（无感输入模式下按序送出被截下的回车/退格，保证与中文转发的顺序）
app.post('/api/instances/:id/key', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  if (!requireControl(id, u, req, reply)) return;
  const { key } = (req.body as any) ?? {};
  if (!key || typeof key !== 'string') return reply.code(400).send({ error: '按键名为空' });
  try {
    await keyInInstance(findInstance(id)!, key);
    return { ok: true };
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '按键失败' });
  }
});

// 查看实例容器日志（仅管理员）：排查"无法进入/未安装/卡死"等。inline 文本，浏览器可直接看/另存。
app.get('/api/admin/instances/:id/logs', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  reply.header('content-type', 'text/plain; charset=utf-8');
  // 持久化历史（重启原因 + 上一容器日志快照，跨重建保留）+ 本次容器实时日志。
  const history = readInstanceLog(inst.id).trimEnd();
  let live = '';
  try {
    live = (await instanceLogs(inst)).trimEnd();
  } catch (e: any) {
    live = '获取本次容器日志失败：' + (e?.message || e);
  }
  if (!history && !live) return reply.send('（暂无日志）');
  if (!history) return reply.send(live);
  return reply.send(
    `═══ 历史日志（持久化 · 跨重启保留）═══\n${history}\n\n═══ 本次容器日志（实时）═══\n${live || '（本次容器暂无日志）'}`,
  );
});

// ---------- 全局日志 / 诊断包（仅管理员）----------
// 面板全局运维日志（创建/删除/升级/启停/镜像拉取/错误等跨实例事件），可按时间范围裁剪。
app.get('/api/admin/panel-log', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  reply.header('content-type', 'text/plain; charset=utf-8');
  const since = Date.now() - rangeToMs((req.query as any)?.range);
  const text = filterSince(readPanelLog(), since).trimEnd();
  return reply.send(text || '（暂无面板日志）');
});

// 一键导出诊断包（tar.gz）：系统信息 + 面板日志 + 各实例容器状态/持久日志/实时日志 + 全部容器清单。
// 单实例日志只记录"实例内单次日志"，这里把全局 + 全部实例 + 容器层面的信息打包，便于排查
// 首个实例创建卡死 / 打开实例黑屏不可用 / 升级失败等问题。range：24h（默认）/7d/30d/1y。
app.get('/api/admin/diagnostics', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const range = ((req.query as any)?.range as string) || '24h';
  if (!DIAG_RANGES[range]) return reply.code(400).send({ error: '时间范围非法（24h/7d/30d/1y）' });
  const since = Date.now() - rangeToMs(range);
  try {
    const buf = await buildDiagnostics(listInstances(), since, { range, 面板版本: CURRENT_VERSION });
    const stamp = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19);
    reply.header('content-type', 'application/gzip');
    reply.header('content-disposition', `attachment; filename="woc-diag-${range}-${stamp}.tar.gz"`);
    appendPanelLog('INFO', `导出诊断包（范围 ${range}，${buf.length} 字节）`);
    return reply.send(buf);
  } catch (e: any) {
    appendPanelLog('ERROR', `导出诊断包失败：${e?.message || e}`);
    return reply.code(500).send({ error: '生成诊断包失败：' + (e?.message || e) });
  }
});

// ---------- 数据卷管理（仅管理员）：浏览/上传/解压/下载/改名/移动/删除 + 整卷备份/恢复 ----------
// 数据卷 = 容器 /config，含微信完整会话与加密聊天库 → 仅 admin 可见可用（admin 本就有 docker.sock=宿主 root，
// 不新增风险；子账号永不可达）。
// 全程在「运行中」的实例上操作：浏览/改名/移动/删除靠 docker exec（需容器运行），上传/解压/下载/备份靠
// getArchive/putArchive。不强制停止实例（exec 在停止容器无法运行）。整卷恢复会覆盖全部数据，前端强提示
// 并建议恢复后重启实例以加载数据。

// 浏览目录（一层）
app.get('/api/admin/instances/:id/volume', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    return await listVolume(inst, String((req.query as any)?.path || ''));
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '读取目录失败' });
  }
});

// 新建文件夹
app.post('/api/admin/instances/:id/volume/mkdir', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await volMkdir(inst, String((req.body as any)?.path || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '新建失败' });
  }
});

// 重命名 / 移动
app.post('/api/admin/instances/:id/volume/move', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const { from, to } = (req.body as any) ?? {};
  try {
    await volMove(inst, String(from || ''), String(to || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '移动失败' });
  }
});

// 删除文件 / 目录
app.delete('/api/admin/instances/:id/volume', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await volDelete(inst, String((req.query as any)?.path || ''));
    return { ok: true };
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '删除失败' });
  }
});

// 下载单个文件
app.get('/api/admin/instances/:id/volume/download', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const path = String((req.query as any)?.path || '');
  const name = path.split('/').filter(Boolean).pop() || 'file';
  try {
    const { size, stream } = await volDownloadFile(inst, path);
    reply.header('content-type', 'application/octet-stream');
    reply.header('content-length', String(size));
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(name)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(400).send({ error: e?.message || '下载失败' });
  }
});

// 上传单个文件到当前目录（原始二进制；落地为 abc 属主）
app.post('/api/admin/instances/:id/volume/upload', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const path = String((req.query as any)?.path || '');
  const name = String((req.query as any)?.name || '').trim();
  try {
    await receiveFile(req, UPLOAD_LIMIT_VOL_FILE, (size, body) => volUploadFile(inst, path, name, size, body));
    return { ok: true };
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
});

// ---------- 数据卷：上传并解压 / 整卷恢复（后台任务） ----------
// 压缩包先完整收下、暂存到面板数据目录，校验通过后再写进实例：直接边收边解的话，上传中途断开会留下解了一半的
// 数据（整卷恢复时就是一个半新半旧、微信打不开的卷），包本身坏了也要写到一半才发现。
// 收完之后的校验和写入在后台做，接口立即返回任务号，前端轮询进度：几十 GB 的包要写好几分钟，同步等的话
// 反代的读超时（nginx 默认 60 秒）会先把请求掐掉，前端报失败、实际却还在写。
interface VolJob {
  id: string;
  instId: string;
  kind: 'extract' | 'restore';
  state: 'running' | 'done' | 'error';
  stage: string;
  error?: string;
  endedAt?: number;
}
const volJobs = new Map<string, VolJob>();
// 正在接收压缩包、或其后台任务还没结束的实例：同一实例同时只做一件（恢复会停掉实例，另一边的解压就会失败）
const volBusy = new Set<string>();
function startVolJob(instId: string, kind: VolJob['kind'], work: (stage: (s: string) => void) => Promise<void>): VolJob {
  const now = Date.now();
  for (const [k, j] of volJobs) if (j.endedAt && now - j.endedAt > 60 * 60 * 1000) volJobs.delete(k);
  const job: VolJob = { id: randomUUID(), instId, kind, state: 'running', stage: '校验压缩包' };
  volJobs.set(job.id, job);
  work((s) => {
    job.stage = s;
  })
    .then(
      () => {
        job.state = 'done';
      },
      (e: any) => {
        job.state = 'error';
        job.error = e?.message || String(e);
      },
    )
    .finally(() => {
      job.endedAt = Date.now();
      volBusy.delete(instId);
    });
  return job;
}
// 收压缩包（暂存到面板数据目录）；期间把实例标为忙，收失败就撤销
async function receiveVolArchive(instId: string, req: FastifyRequest): Promise<Spooled> {
  if (volBusy.has(instId)) throw Object.assign(new Error('该实例还有一个解压 / 恢复在进行，请等它完成再试'), { statusCode: 409 });
  volBusy.add(instId);
  try {
    return await spoolUpload(req, UPLOAD_LIMIT_ARCHIVE);
  } catch (e) {
    volBusy.delete(instId);
    throw e;
  }
}

app.get('/api/admin/instances/:id/volume/jobs/:job', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const job = volJobs.get((req.params as any).job);
  if (!job || job.instId !== (req.params as any).id) return reply.code(404).send({ error: '任务不存在（面板可能重启过）' });
  return { state: job.state, stage: job.stage, error: job.error || null };
});

// 上传压缩包并解压到当前目录（.tar / .tar.gz；PC 微信数据迁移用）
app.post('/api/admin/instances/:id/volume/extract', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  const rel = String((req.query as any)?.path || '');
  let spool: Spooled;
  try {
    safeVolPath(rel);
    if ((await instanceRuntime(inst)) !== 'running') return reply.code(409).send({ error: '实例未运行，请先启动实例' });
    spool = await receiveVolArchive(inst.id, req);
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
  const job = startVolJob(inst.id, 'extract', async (stage) => {
    try {
      const info = await volCheckArchive(spool.path, 'extract');
      stage('写入数据');
      await volExtractArchive(inst, rel, spool.path, info);
    } finally {
      spool.dispose();
    }
  });
  return { ok: true, job: job.id };
});

// 整卷备份：流式下载 /config 为 .tar.gz
app.get('/api/admin/instances/:id/volume/backup', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    const stream = await volBackupStream(inst);
    reply.header('content-type', 'application/gzip');
    reply.header('content-disposition', `attachment; filename*=UTF-8''${encodeURIComponent(`woc-${inst.name}-backup.tar.gz`)}`);
    return reply.send(stream);
  } catch (e: any) {
    return reply.code(500).send({ error: e?.message || '备份失败' });
  }
});

// 整卷恢复：上传本系统导出的 .tar.gz 备份。写入前自动停止实例、写完自动启动（原本在运行的话）。
app.post('/api/admin/instances/:id/volume/restore', async (req, reply) => {
  uploadRoute(reply);
  const admin = requireAdmin(req, reply);
  if (!admin) return;
  const inst = findInstance((req.params as any).id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  let spool: Spooled;
  try {
    if ((await instanceRuntime(inst)) === 'missing') return reply.code(409).send({ error: '实例容器不存在：请先在卡片上启动一次实例，再恢复' });
    spool = await receiveVolArchive(inst.id, req);
  } catch (e: any) {
    return sendUploadError(reply, e, '上传失败');
  }
  const job = startVolJob(inst.id, 'restore', async (stage) => {
    try {
      const info = await volCheckArchive(spool.path, 'restore');
      appendPanelLog('INFO', `实例「${inst.name}」(id=${inst.id}) 由 ${admin.username} 整卷恢复（备份校验通过）`);
      await volRestoreArchive(inst, spool.path, info, stage);
    } catch (e: any) {
      appendPanelLog('ERROR', `实例「${inst.name}」(id=${inst.id}) 整卷恢复失败：${e?.message || e}`);
      throw e;
    } finally {
      spool.dispose();
    }
  });
  return { ok: true, job: job.id };
});

// 该实例的微信安装状态（有访问权限即可看）
app.get('/api/instances/:id/wechat/status', async (req, reply) => {
  const u = requireAuth(req, reply);
  if (!u) return;
  const id = (req.params as any).id;
  if (!userCanAccess(u, id)) return reply.code(403).send({ error: '无权访问该实例' });
  return { status: await wechatStatus(findInstance(id)!) };
});

// 触发该实例微信下载/更新（仅管理员）
async function triggerInstanceWechat(id: string, cmd: 'install' | 'update', reply: FastifyReply) {
  const inst = findInstance(id);
  if (!inst) return reply.code(404).send({ error: '实例不存在' });
  try {
    await triggerWechat(inst, cmd);
    appendPanelLog('INFO', `实例「${inst.name}」(id=${id}) 触发${cmd === 'install' ? '下载安装' : '更新'}应用`);
    return { ok: true };
  } catch (e: any) {
    appendPanelLog('ERROR', `实例「${inst.name}」(id=${id}) 触发${cmd === 'install' ? '安装' : '更新'}失败：${e?.message || e}`);
    return reply.code(500).send({ error: '无法触发安装：' + (e?.message || e) });
  }
}

app.post('/api/admin/instances/:id/wechat/install', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return triggerInstanceWechat((req.params as any).id, 'install', reply);
});

app.post('/api/admin/instances/:id/wechat/update', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  return triggerInstanceWechat((req.params as any).id, 'update', reply);
});

// ---------- 桌面壁纸管理 ----------
const bgHandler = (id: string, reply: FastifyReply): Instance | null => {
  const inst = findInstance(id);
  if (!inst) {
    reply.code(404).send({ error: '实例不存在' });
    return null; // 关键：reply 是 truthy，不能 return 它，否则调用方 `if (!inst)` 拦不住
  }
  return inst;
};

app.get('/api/admin/instances/:id/backgrounds', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { backgrounds: await listBackgrounds(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '列出壁纸失败' }); }
});

app.post('/api/admin/instances/:id/backgrounds', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  const name = String((req.query as any)?.name || '').trim();
  try {
    const body = await readBody(req, 50 * MiB);
    if (!body.length) return reply.code(400).send({ error: '空文件' });
    await uploadBackground(inst, name, body);
    return { ok: true };
  } catch (e: any) { return sendUploadError(reply, e, '上传失败'); }
});

app.get('/api/admin/instances/:id/backgrounds/current', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { background: await getCurrentBackground(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '获取当前壁纸失败' }); }
});

app.get('/api/admin/instances/:id/backgrounds/:name/image', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    const buf = await getBackgroundImage(inst, (req.params as any).name, true);
    const name = (req.params as any).name as string;
    const ext = name.includes('.') ? name.split('.').pop()!.toLowerCase() : 'png';
    const mime: Record<string, string> = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp', bmp: 'image/bmp' };
    reply.header('Content-Type', mime[ext] || 'application/octet-stream');
    reply.header('Cache-Control', 'public, max-age=86400');
    return reply.send(buf);
  } catch (e: any) { return reply.code(404).send({ error: '图片不存在' }); }
});

app.post('/api/admin/instances/:id/backgrounds/:name/apply', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyBackground(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '应用壁纸失败' }); }
});

app.post('/api/admin/instances/:id/backgrounds/clear', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await clearBackground(inst);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '清除壁纸失败' }); }
});

app.delete('/api/admin/instances/:id/backgrounds/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await deleteBackground(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '删除失败' }); }
});

// ---------- 字体管理 ----------
app.get('/api/admin/instances/:id/fonts', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { fonts: await listFonts(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '列出字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts', async (req, reply) => {
  uploadRoute(reply);
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  const name = String((req.query as any)?.name || '').trim();
  try {
    const body = await readBody(req, 50 * MiB);
    if (!body.length) return reply.code(400).send({ error: '空文件' });
    await uploadFont(inst, name, body);
    return { ok: true };
  } catch (e: any) { return sendUploadError(reply, e, '上传失败'); }
});

app.delete('/api/admin/instances/:id/fonts/:name', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await deleteFont(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '删除失败' }); }
});

app.get('/api/admin/instances/:id/fonts/current', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try { return { fontFile: await getAppliedFont(inst) }; }
  catch (e: any) { return reply.code(500).send({ error: e?.message || '获取当前字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts/:name/apply', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyFont(inst, (req.params as any).name);
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '应用字体失败' }); }
});

app.post('/api/admin/instances/:id/fonts/default', async (req, reply) => {
  if (!requireAdmin(req, reply)) return;
  const inst = bgHandler((req.params as any).id, reply);
  if (!inst) return;
  try {
    await applyFont(inst, 'default');
    return { ok: true };
  } catch (e: any) { return reply.code(400).send({ error: e?.message || '重置字体失败' }); }
});

// ---------- 反向代理到内网 KasmVNC（按实例注入 Basic auth，会话 + 权限把守） ----------
// 单个 proxy 实例，target 与凭据逐请求指定：凭据暂存在 req 上，proxyReq 时注入。
const proxy = httpProxy.createProxyServer({ changeOrigin: true, ws: true });
// 控制权心跳只代表“最近有键鼠操作”，不能代表“桌面是否仍在观看”。Chrome 标签页进入后台后
// 不再产生键鼠事件，但 VNC WebSocket 通常仍保持连接；watchdog 必须把这种连接视为活跃会话，
// 否则实例一超过 soft 阈值就会被误重启，表现为切走页面后微信退出 / 桌面断线。
const activeVncSockets = new Map<string, Set<Socket>>();

function trackActiveVncSocket(instId: string, socket: Socket) {
  let sockets = activeVncSockets.get(instId);
  if (!sockets) {
    sockets = new Set<Socket>();
    activeVncSockets.set(instId, sockets);
  }
  if (sockets.has(socket)) return;
  sockets.add(socket);
  idleShrinker.touch(instId);
  appendInstanceLog(instId, `[vnc] 活跃观看连接=${sockets.size}`);
  socket.once('close', () => {
    const current = activeVncSockets.get(instId);
    if (!current) return;
    current.delete(socket);
    if (current.size === 0) activeVncSockets.delete(instId);
    idleShrinker.touch(instId);
    appendInstanceLog(instId, `[vnc] 活跃观看连接=${current.size}`);
  });
}

function activeVncViewerCount(instId: string): number {
  return activeVncSockets.get(instId)?.size ?? 0;
}

// KasmVNC 卡死识别 + 自愈（见 stuck-heal.ts）。WOC_STUCK_HEAL=0 只断开记日志、不自动重启。
const stuckHealer = createStuckHealer({
  enabled: process.env.WOC_STUCK_HEAL !== '0',
  uptimeSec: async (id) => {
    const inst = findInstance(id);
    return inst ? instanceUptimeSec(inst) : null;
  },
  heal: async (id) => {
    const inst = findInstance(id);
    if (inst) await runInstance(inst, { keepImage: true }); // 自愈=重启：沿用当前镜像，绝不隐式换版
  },
  log: (id, msg, level) => {
    appendInstanceLog(id, msg);
    if (level) appendPanelLog(level, `实例 ${findInstance(id)?.name ?? id} ${msg}`);
  },
});

// 转发给实例前去掉浏览器带来的 Cookie（移植自上游 d9caf3a，#179）：
// 同 IP / 域名下其它 NAS 服务种的 Cookie 超过实例 nginx 8KB 单头上限会报 400，且实例只认注入的 Basic auth。
function scrubUpstreamHeaders(proxyReq: ClientRequest) {
  proxyReq.removeHeader('cookie');
}

proxy.on('proxyReq', (proxyReq, req, res) => {
  scrubUpstreamHeaders(proxyReq);
  const auth = (req as any)._wocAuth;
  if (auth) proxyReq.setHeader('authorization', auth);
  // 只盯 noVNC 页面本身：它出不来 = 实例服务卡住。其余资源 / 音频长轮询不计。
  const instId = (req as any)._wocInstId;
  if (instId && (req.url || '').startsWith('/vnc/index.html')) stuckHealer.watch(proxyReq, instId, '桌面页面', res);
});
proxy.on('proxyReqWs', (proxyReq, req, socket) => {
  scrubUpstreamHeaders(proxyReq);
  req.socket?.setKeepAlive(true, 30_000);
  proxyReq.on('socket', (upstreamSocket: Socket) => upstreamSocket.setKeepAlive(true, 30_000));
  const auth = (req as any)._wocAuth;
  if (auth) proxyReq.setHeader('authorization', auth);
  // 上游（实例 nginx → KasmVNC websockify）回 101 = ws 接收器接受了连接，桌面真正连上。
  // 卡死时这条不会出现（接收器停止 accept），即可定位"卡在面板→实例之间还是实例内部"。
  const instId = (req as any)._wocInstId;
  if (instId) {
    // 只盯 VNC 连接本身（/websockify）；音频桥等其它 ws 不计
    const isVnc = (req.url || '').startsWith('/websockify');
    proxyReq.on('upgrade', (_res: IncomingMessage, proxySocket: Socket) => {
      trackActiveVncSocket(instId, req.socket as Socket);
      appendInstanceLog(instId, '[vnc] 上游已接受(101) · 桌面连接建立');
      (req.socket as Socket).once('close', () => proxySocket.destroy());
      if (isVnc) stuckHealer.watchGreeting(proxySocket, socket as Socket, instId);
    });
    if (isVnc) {
      stuckHealer.watch(proxyReq, instId, '桌面连接（websocket 升级）', socket, () => socket.destroy());
      proxyReq.once('response', (res: IncomingMessage) => {
        if ((res.statusCode || 0) >= 500) void stuckHealer.onDown(instId, `HTTP ${res.statusCode}`);
      });
    }
  }
});
// 兜底：剥掉 KasmVNC 401 的 WWW-Authenticate 头，避免浏览器弹出原生 Basic Auth 登录框。
// 正常路径下我们已注入正确凭据（不会 401）；万一凭据失配，宁可桌面加载失败也绝不把登录弹窗暴露给用户。
proxy.on('proxyRes', (proxyRes) => {
  delete proxyRes.headers['www-authenticate'];
});
// 上游（实例 Web）暂时连不上时，给浏览器导航请求回一个「自动重连」的友好页面，而不是死的纯文本。
// 实例在 创建初始化 / 升级 / 重启 / 内存自愈软重启，以及面板自更新（代理短暂中断）时都会短暂 502，
// 几秒后即恢复；旧版回纯文本"桌面服务暂时不可用"且 iframe 一旦载入它就判 frameLoaded=true、不再重试，
// 用户就卡在黑屏死页（用户反馈的"新版黑屏 桌面服务暂不可用"）。此页每 3s 自动重载，实例一就绪即自动连上；
// 连续约 30s 仍不行才转手动重试，并按 20s 间隔重置计数（区分新一轮故障）。
const UPSTREAM_DOWN_HTML =
  `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">` +
  `<meta name="viewport" content="width=device-width,initial-scale=1"><title>桌面连接中…</title><style>` +
  `html,body{height:100%;margin:0}body{display:flex;align-items:center;justify-content:center;background:#14161c;` +
  `color:#e7eaef;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}.box{text-align:center;` +
  `max-width:340px;padding:24px}.sp{width:34px;height:34px;border:3px solid rgba(255,255,255,.16);border-top-color:#07C160;` +
  `border-radius:50%;margin:0 auto 16px;animation:r 1s linear infinite}@keyframes r{to{transform:rotate(360deg)}}` +
  `.t{font-size:15px;font-weight:600}.s{font-size:13px;color:#969ca6;margin-top:8px;line-height:1.6}.b{margin-top:18px;` +
  `display:none}button{background:#07C160;color:#fff;border:0;border-radius:999px;padding:9px 22px;font-size:14px;cursor:pointer}` +
  `</style></head><body><div class="box"><div class="sp" id="sp"></div><div class="t" id="t">桌面正在启动 / 重连中…</div>` +
  `<div class="s" id="s">实例重启或初始化时会短暂不可用，将自动重连，请稍候。</div>` +
  `<div class="b" id="b"><button onclick="location.reload()">重试</button></div></div><script>(function(){` +
  `function rl(){location.reload()}try{var K='woc_up_retry',now=Date.now(),o={};try{o=JSON.parse(sessionStorage.getItem(K)||'{}')}catch(e){}` +
  `var n=(now-(o.t||0)>20000)?1:((o.n||0)+1);sessionStorage.setItem(K,JSON.stringify({n:n,t:now}));` +
  `if(n<=10){setTimeout(rl,3000)}else{document.getElementById('sp').style.display='none';document.getElementById('b').style.display='block';` +
  `document.getElementById('t').textContent='桌面长时间未就绪';document.getElementById('s').textContent='实例可能在重启或未运行。可继续重试，或用左上角菜单返回主页让管理员检查。'}` +
  `}catch(e){setTimeout(rl,3000)}})();</script></body></html>`;
proxy.on('error', (_err, req, res) => {
  try {
    const r = res as any;
    if (r && typeof r.writeHead === 'function') {
      // 仅对浏览器导航（接受 text/html）回友好自动重连页；JS/CSS/XHR 等子资源回纯文本，避免把 HTML 喂给非页面请求。
      const accept = String((req as any)?.headers?.accept || '');
      if (accept.includes('text/html')) {
        r.writeHead(502, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
        r.end(UPSTREAM_DOWN_HTML);
      } else {
        r.writeHead(502, { 'content-type': 'text/plain; charset=utf-8' });
        r.end('桌面服务暂时不可用');
      }
    } else if (r && typeof r.destroy === 'function') {
      r.destroy();
    }
  } catch {
    /* ignore */
  }
});

// /desktop/:id/rest → rest（剥掉前缀与实例段）。返回 null 表示 url 非法。
function parseDesktopUrl(rawUrl: string): { id: string; rest: string } | null {
  const m = rawUrl.match(/^\/desktop\/([0-9a-f]{6,})(\/.*|\?.*|)?$/);
  if (!m) return null;
  const id = m[1];
  let rest = m[2] || '/';
  if (rest.startsWith('?')) rest = '/' + rest;
  if (rest === '') rest = '/';
  return { id, rest };
}

const desktopHandler = (req: FastifyRequest, reply: FastifyReply) => {
  const u = currentUser(req);
  if (!u) {
    reply.code(302).header('location', '/login').send();
    return;
  }
  const parsed = parseDesktopUrl(req.raw.url || '');
  if (!parsed || !userCanAccess(u, parsed.id)) {
    reply.code(403).send({ error: '无权访问该实例' });
    return;
  }
  const inst = findInstance(parsed.id)!;
  reply.hijack();
  req.raw.url = parsed.rest;
  (req.raw as any)._wocAuth = basicAuth(inst);
  (req.raw as any)._wocInstId = inst.id;
  proxy.web(req.raw, reply.raw, { target: instanceTarget(inst) });
};

app.all('/desktop/:id', desktopHandler);
app.all('/desktop/:id/*', desktopHandler);

// ---------- 只读 MCP 端点（POST /mcp；未设 MCP_AUTH_TOKEN 时默认完全禁用） ----------
const mcpHandle = registerMcp(app, {
  allowedHosts: ALLOWED_HOSTS,
  panelVersion: CURRENT_VERSION,
  buildRevision: BUILD_REVISION || null,
  dockerHealthy,
  listInstances,
  findInstance,
  instanceRuntime,
  instanceUptimeSec,
  instanceMemoryMB,
  instanceHttpHealthy,
  wechatStatus,
  instanceLogs,
  readInstanceLog,
  listInstanceFiles,
  wechatWindowInfo,
  captureInstanceScreenshot,
  readClipboardImage,
  clickInInstance,
  scrollInInstance,
  typeInInstance,
  pasteImageInInstance,
  clearInputInInstance,
  sendReturnInInstance,
  withInputLock: withInstanceInputLock,
  captureSessionFingerprint,
  effectiveLimits: (inst) => effectiveLimits(inst),
  activeVncViewerCount,
  getControlLock: (id) => {
    const h = controlHolders.get(id);
    if (!h) return { active: false, holder: null, ageMs: null };
    const ageMs = Date.now() - h.at;
    if (ageMs > CONTROL_TTL) return { active: false, holder: null, ageMs: null };
    return { active: true, holder: h.username, ageMs };
  },
  hasActiveSession: (id) => hasActiveSession(id),
  onInstanceActivity: (id) => idleShrinker.touch(id),
});
mcpHasPendingDrafts = mcpHandle.hasPendingDrafts;

// ---------- 静态 SPA + 前端路由回退 ----------
function setStaticCacheHeaders(reply: FastifyReply, pathName: string) {
  if (
    pathName.endsWith('index.html') ||
    pathName.endsWith('/sw.js') ||
    pathName.endsWith('/registerSW.js') ||
    pathName.endsWith('/manifest.webmanifest')
  ) {
    reply.header('Cache-Control', 'no-store, max-age=0');
    return;
  }
  if (pathName.includes('/assets/')) {
    reply.header('Cache-Control', 'public, max-age=31536000, immutable');
  }
}

function sendSpaIndex(reply: FastifyReply) {
  reply.header('Cache-Control', 'no-store, max-age=0');
  return reply.sendFile('index.html');
}

await app.register(fstatic, {
  root: STATIC_DIR,
  wildcard: false,
  index: ['index.html'],
  setHeaders: setStaticCacheHeaders,
});
app.setNotFoundHandler((req, reply) => {
  const url = req.raw.url || '';
  if (
    url.startsWith('/api') ||
    url.startsWith('/desktop') ||
    url === '/mcp' ||
    url.startsWith('/mcp/') ||
    url.startsWith('/mcp?')
  ) {
    return reply.code(404).send({ error: 'not found' });
  }
  return sendSpaIndex(reply);
});

// ---------- 启动 + WebSocket 升级（同样校验会话） ----------
function parseCookies(header?: string): Record<string, string> {
  const out: Record<string, string> = {};
  if (!header) return out;
  for (const part of header.split(';')) {
    const idx = part.indexOf('=');
    if (idx === -1) continue;
    try {
      out[part.slice(0, idx).trim()] = decodeURIComponent(part.slice(idx + 1).trim());
    } catch {
      // A malformed cookie must not throw out of the raw upgrade handler.
    }
  }
  return out;
}

const shouldLogVncReject = createVncRejectLimiter();
await app.ready();

app.server.on('upgrade', (req: IncomingMessage, socket: Socket, head: Buffer) => {
  const parsed = req.url ? parseDesktopUrl(req.url) : null;
  const reject = (reason: VncRejectReason) => {
    // Unknown client-supplied IDs are aggregated and never create log files.
    const id = parsed && findInstance(parsed.id) ? parsed.id : '-';
    if (shouldLogVncReject(id, reason)) {
      if (id !== '-') appendInstanceLog(id, `[vnc] 连接被拒：${reason}`);
      appendPanelLog('WARN', `[vnc] 连接被拒：${reason} instance=${id}`);
    }
    socket.destroy();
  };
  if (isFromInstanceNetwork(req.socket.remoteAddress)) {
    reject('INSTANCE_NETWORK');
    return;
  }
  // DNS-rebinding gate for WebSocket upgrades (Fastify's onRequest hook does
  // not run on raw upgrades). KasmVNC proxying goes through this path.
  if (!isRequestHostAllowed(req.headers.host, req.headers['x-forwarded-host'], ALLOWED_HOSTS)) {
    reject('HOST_NOT_ALLOWED');
    return;
  }
  if (!parsed) {
    reject('INVALID_URL');
    return;
  }
  const cookies = parseCookies(req.headers.cookie);
  const s = getSession(cookies[COOKIE]);
  const u = s && findById(s.userId);
  if (!u || u.disabled || !userCanAccess(u, parsed.id)) {
    reject(!cookies[COOKIE] ? 'COOKIE_MISSING' : !s ? 'SESSION_INVALID' :
      !u ? 'USER_MISSING' : u.disabled ? 'USER_DISABLED' : 'ACCESS_DENIED');
    return;
  }
  const inst = findInstance(parsed.id)!;
  // 桌面连接（/websockify）带着页面的查看者标识（woc_viewer，见「单连接」）：取出来、从转发地址里去掉。
  // 已被别处接管的页面（它的 noVNC 在自动重连）直接 409 拒绝，免得把正在用的那一处踢掉；音频桥等其它 ws 不参与。
  let viewer: string | null = null;
  const isVnc = parsed.rest.startsWith('/websockify');
  if (isVnc) {
    const q = new URL(parsed.rest, 'http://x');
    const v = q.searchParams.get('woc_viewer');
    q.searchParams.delete('woc_viewer');
    parsed.rest = q.pathname + q.search;
    viewer = v && VIEWER_ID_RE.test(v) ? v : null;
    if (supersededBy(inst.id, viewer)) {
      if (shouldLogVncReject(inst.id, 'SUPERSEDED')) {
        appendInstanceLog(inst.id, '[vnc] 已被别处接管的页面在自动重连，已拒绝（该页面会提示「在这里继续使用」）');
      }
      socket.end('HTTP/1.1 409 Conflict\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
      return;
    }
  }
  req.url = parsed.rest;
  (req as any)._wocAuth = basicAuth(inst);
  (req as any)._wocInstId = inst.id;
  // 远程桌面连接日志：记录每次 ws 连接尝试 / 上游接受(在 proxyReqWs 里) / 失败 / 关闭时长。
  // 与实例容器内 KasmVNC 的 "got client connection" 按时间对齐，即可看出卡在哪一段。
  const ip = (req.socket && req.socket.remoteAddress) || '?';
  const uname = (u as any).username || '?';
  // 没带标识的（面板升级前打开、还没刷新的旧页面）每条连接当一个新页面：能接管，但挡不住它重连
  if (isVnc) attachViewer(inst.id, viewer || `anon-${randomUUID()}`, u, deviceLabel(req.headers['user-agent']), socket);
  appendInstanceLog(inst.id, `[vnc] 连接尝试 user=${uname} ip=${ip}`);
  const t0 = Date.now();
  socket.on('close', () => appendInstanceLog(inst.id, `[vnc] 连接关闭（持续 ${Math.round((Date.now() - t0) / 1000)}s）`));
  proxy.ws(req, socket, head, { target: instanceTarget(inst) }, (err: any) => {
    appendInstanceLog(inst.id, `[vnc] 连接失败：${err?.message || err}`);
    if (err?.code === 'ECONNREFUSED' && (req.url || '').startsWith('/websockify')) {
      void stuckHealer.onDown(inst.id, '拒绝连接');
    }
  });
});

// 等待 Docker 就绪（socket-proxy 晚到几秒时避免启动探测落空，移植自上游 b0ff007）
await waitForDocker();
// 上次整卷恢复被面板重启打断的，先收尾再拉起实例（移植自上游 d3f0eee）
await recoverInterruptedRestores(listInstances().map((p) => findInstance(p.id)!).filter(Boolean));
// 探测面板网络 + 重启后把已登记实例的容器拉起来
await ensureNetwork().catch(() => {});
// WOC_BOOT_NO_AUTOSTART：逗号分隔的实例 ID。面板启动时不去拉起这些实例，保持它们当时的运行 / 停止状态
// （例如下班后故意停掉的号，不该因为面板升级、回滚或重启被顺带上线）。之后仍可在面板里手动启动。
const BOOT_NO_AUTOSTART = new Set(
  (process.env.WOC_BOOT_NO_AUTOSTART || '').split(',').map((s) => s.trim()).filter(Boolean),
);
for (const pub of listInstances()) {
  if (BOOT_NO_AUTOSTART.has(pub.id)) {
    app.log.info(`[instance] WOC_BOOT_NO_AUTOSTART：启动时跳过实例 ${pub.id}，保持其当前状态`);
    continue;
  }
  const inst = findInstance(pub.id)!;
  if (inst.createError) {
    if ((await instanceRuntime(inst)) === 'missing') {
      appendPanelLog('WARN', `实例「${inst.name}」(id=${inst.id}) 上次创建没成功（${inst.createError}），启动时不自动重试，等管理员在卡片上点「重试创建」`);
      if (inst.createError === PENDING_CREATE.summary) appendInstanceLog(inst.id, `${PENDING_CREATE.summary}，等管理员点「重试创建」`);
      continue;
    }
    setInstanceCreateError(inst.id, null);
  }
  try {
    await ensureRunning(inst);
  } catch (e: any) {
    app.log.warn(`[instance] 启动实例 ${pub.id} 失败: ${e?.message || e}`);
  }
}
// 启动网络体检 + 定时复查实例专用网络（移植上游 2cb3f1e + 5ba0d20）
void checkInstanceNetworks(listInstances().map((p) => findInstance(p.id)!).filter(Boolean)).catch(() => {});
watchInstanceNetwork();

// Watchdog：KasmVNC/Xvnc 长跑会泄漏（实测 24h 可达 ~9 GiB），小内存机器会被拖垮。
// 两档阈值，按"是否有人在用"决定时机：
//   soft：mem >= soft 且当前无活跃会话 → 主动重启（柔和自愈，不打扰）
//   hard：mem >= hard → 无视会话强制重启（防止 OOM）
// 优先级 hard > soft。两档阈值可在面板"管理 → 实例卡片 → 安全"按钮里单实例覆盖；缺省走 env。
//
// env 默认（可被 per-instance 覆盖）：
//   WOC_INSTANCE_MEM_SOFT_MB    soft 阈值；默认 1500
//   WOC_INSTANCE_MEM_HARD_MB    hard 阈值；默认 2500（也兼容旧名 WOC_INSTANCE_MEM_LIMIT_MB）
//   WOC_WATCHDOG_INTERVAL_SEC   巡检间隔秒；默认 300（5 分钟），最小 60；0 关闭整个 watchdog
//   WOC_WATCHDOG_HEALTH_FAILS   VNC 响应性探测：连续无响应几次才重启；默认 0=关闭该探测（仅保留内存自愈）
const DEFAULT_SOFT_MB = Math.max(0, Number(process.env.WOC_INSTANCE_MEM_SOFT_MB ?? 1500));
const CONFIGURED_HARD_MB = Math.max(
  0,
  Number(process.env.WOC_INSTANCE_MEM_HARD_MB ?? process.env.WOC_INSTANCE_MEM_LIMIT_MB ?? 2500),
);
const INSTANCE_MEM_LIMIT_MB = Math.max(0, Number(process.env.WOC_INSTANCE_MEM_GB || 0) * 1024);
// cgroup 上限存在时，hard 阈值最多取其 90%，预留文件缓存和采样误差空间，避免阈值高于容器
// 上限而永远无法触发（例如 2 GiB 容器配 2500 MiB hard）。0 仍表示显式关闭 hard。
function clampHardLimit(hard: number): number {
  if (hard <= 0 || INSTANCE_MEM_LIMIT_MB <= 0) return Math.max(0, hard);
  return Math.min(hard, Math.floor(INSTANCE_MEM_LIMIT_MB * 0.9));
}
const DEFAULT_HARD_MB = clampHardLimit(CONFIGURED_HARD_MB);
const WATCHDOG_INTERVAL_SEC = Math.max(60, Number(process.env.WOC_WATCHDOG_INTERVAL_SEC ?? 300));
// VNC 响应性探测默认关闭（=0）。实测健康实例 ~1ms 响应，但偶发宿主级 CPU/IO 争用（如同机重 docker build）
// 会让探测超时被误判为 stall 而重启正常实例，故默认不启用；需要时设为正整数 N（连续 N 次无响应才重启）开启。
const HEALTH_FAIL_LIMIT = Math.max(0, Number(process.env.WOC_WATCHDOG_HEALTH_FAILS ?? 0));
const WATCHDOG_ENABLED =
  WATCHDOG_INTERVAL_SEC > 0 && (DEFAULT_SOFT_MB > 0 || DEFAULT_HARD_MB > 0 || HEALTH_FAIL_LIMIT > 0 || IDLE_RESIZE_SEC > 0);

// 单实例生效阈值：per-instance 覆盖优先；为 undefined 则用 env 默认。
function effectiveLimits(inst: Instance): { soft: number; hard: number } {
  return {
    soft: inst.memSoftLimitMB ?? DEFAULT_SOFT_MB,
    hard: clampHardLimit(inst.memHardLimitMB ?? DEFAULT_HARD_MB),
  };
}

// “当前有人在远程会话”同时看两类信号：VNC WebSocket 表示仍在观看，控制权心跳表示最近
// 有键鼠操作。Chrome 后台标签页会停止交互心跳，但只要桌面连接仍在，就不能做 soft 重启。
function hasActiveSession(id: string): boolean {
  if (activeVncViewerCount(id) > 0) return true;
  const h = controlHolders.get(id);
  return !!h && Date.now() - h.at <= CONTROL_TTL;
}

if (WATCHDOG_ENABLED) {
  const recovering = new Set<string>(); // 防重入：自愈期间跳过本实例
  const healthFails = new Map<string, number>(); // id → 连续无响应次数（仅 HEALTH_FAIL_LIMIT>0 时启用）

  const recover = async (inst: Instance, reason: string, detail: string) => {
    recovering.add(inst.id);
    app.log.warn(`[watchdog] ${inst.containerName} ${detail}`);
    appendInstanceLog(inst.id, `[看门狗] 自愈重启（${reason}）：${detail}`);
    appendPanelLog('WARN', `[看门狗] 实例「${inst.name}」(id=${inst.id}) 自愈重启（${reason}）：${detail}`);
    try {
      await runInstance(inst, { keepImage: true });
      healthFails.delete(inst.id);
      app.log.info(`[watchdog] ${inst.containerName} 自愈完成（${reason}）`);
    } catch (e: any) {
      appendPanelLog('ERROR', `[看门狗] 实例「${inst.name}」(id=${inst.id}) 自愈失败（${reason}）：${e?.message || e}`);
      app.log.error(`[watchdog] ${inst.containerName} 自愈失败（${reason}）: ${e?.message || e}`);
    } finally {
      recovering.delete(inst.id);
    }
  };

  const tick = async () => {
    for (const pub of listInstances()) {
      const inst = findInstance(pub.id);
      if (!inst || inst.appType === 'chromium' || recovering.has(inst.id)) continue;
      try {
        if ((await instanceRuntime(inst)) !== 'running') {
          healthFails.delete(inst.id);
          idleShrinker.clear(inst.id);
          continue;
        }
        // 1) 内存阈值自愈（既有）：hard 强制 / soft 仅在无人会话时
        const mb = await instanceMemoryMB(inst);
        if (mb > 0) {
          const { soft, hard } = effectiveLimits(inst);
          const active = hasActiveSession(inst.id);
          const viewers = activeVncViewerCount(inst.id);
          if (hard > 0 && mb >= hard) {
            await recover(inst, 'hard', `mem=${mb}MiB ≥ hard=${hard}MiB，强制重启（active=${active}, viewers=${viewers}）`);
            idleShrinker.clear(inst.id);
            continue;
          }
          if (soft > 0 && mb >= soft && !active) {
            await recover(inst, 'soft', `mem=${mb}MiB ≥ soft=${soft}MiB 且无活跃会话，柔和重启`);
            idleShrinker.clear(inst.id);
            continue;
          }
          if (soft > 0 && mb >= soft && active) {
            app.log.info(`[watchdog] ${inst.containerName} mem=${mb}MiB ≥ soft=${soft}MiB 但用户在使用，延后（viewers=${viewers}）`);
          }
        }
        // 2) 响应性自愈：探测 VNC 是否还能提供页面；连续 N 次无响应 → 重启。
        //    应对"进程没死、显示在线，但 I/O/服务 stall 读不出 VNC 文件、永远卡在正在连接桌面"。
        //    默认关闭（HEALTH_FAIL_LIMIT=0）：偶发宿主级争用会误判健康实例为 stall；需要时用 env 开启。
        if (HEALTH_FAIL_LIMIT > 0) {
          const healthy = await instanceHttpHealthy(inst);
          if (healthy) {
            healthFails.delete(inst.id);
          } else {
            const fails = (healthFails.get(inst.id) || 0) + 1;
            healthFails.set(inst.id, fails);
            app.log.warn(`[watchdog] ${inst.containerName} VNC 无响应（连续 ${fails}/${HEALTH_FAIL_LIMIT}）`);
            if (fails >= HEALTH_FAIL_LIMIT) {
              await recover(inst, 'unresponsive', `VNC 连续 ${fails} 次无响应（疑似 I/O/服务 stall），自愈重启`);
              idleShrinker.clear(inst.id);
              continue;
            }
          }
        }
        // 3) 安全空闲缩屏：无人观看、无控制锁、无待确认 MCP 草稿且空闲满 WOC_IDLE_RESIZE_SEC 秒后缩回 1024x768。
        if (IDLE_RESIZE_SEC > 0) {
          await idleShrinker.maybeShrink(inst);
        }
      } catch (e: any) {
        app.log.warn(`[watchdog] ${pub.id} 检查异常: ${e?.message || e}`);
      }
    }
  };
  setInterval(() => void tick(), WATCHDOG_INTERVAL_SEC * 1000).unref();
  console.log(
    `[watchdog] 已启用 · soft=${DEFAULT_SOFT_MB} MiB · hard=${DEFAULT_HARD_MB} MiB · 间隔=${WATCHDOG_INTERVAL_SEC}s · VNC响应性探测=${HEALTH_FAIL_LIMIT > 0 ? `连续${HEALTH_FAIL_LIMIT}次` : '关闭'} · 空闲缩屏=${IDLE_RESIZE_SEC > 0 ? `${IDLE_RESIZE_SEC}s` : '关闭'}`,
  );
}

await app.listen({ port: PORT, host: HOST });
console.log(`[panel] 监听 http://${HOST}:${PORT}  （多实例反代已就绪）· 版本 ${CURRENT_VERSION}`);
appendPanelLog('INFO', `面板启动 · 版本 ${CURRENT_VERSION} · 监听 ${HOST}:${PORT}`);
startUpdateChecker(); // 后台检测新版（best-effort，失败静默）
// 日志保留期清理：启动后跑一次 + 每 24h 一次，删除超过一年的日志行（unref 不阻止退出）。
pruneOldLogs();
setInterval(() => pruneOldLogs(), 24 * 60 * 60 * 1000).unref();
