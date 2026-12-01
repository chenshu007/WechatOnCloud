import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PassThrough } from 'node:stream';
import zlib from 'node:zlib';
import Docker from 'dockerode';
import Fastify from 'fastify';
import { createIdleDisplayShrinker, parseIdleResizeSec } from '../src/idle-resize.js';
import type { McpDeps } from '../src/mcp.js';

const dir = mkdtempSync(join(tmpdir(), 'woc-part4-tests-'));
process.env.PANEL_DATA = join(dir, 'accounts.json');
process.env.WOC_DOCKER_NETWORK = 'isolated-test-network';
process.env.WOC_WECHAT_IMAGE = 'example.invalid/wechat:fixed-test';
after(() => rmSync(dir, { recursive: true, force: true }));

const { registerMcp } = await import('../src/mcp.js');

const {
  runInstance,
  isAudioDisabled,
  buildDiagnostics,
  shrinkInstanceDisplayIfLarger,
  withInstanceInputLock,
} = await import('../src/docker.js');

const inst: any = {
  id: 'p4test',
  name: 'part4-test',
  containerName: 'woc-wx-p4test',
  volumeName: 'woc-data-p4test',
  kasmUser: 'test',
  kasmPassword: 'test',
  createdAt: new Date().toISOString(),
};

function withEnv(overrides: Record<string, string | undefined>, fn: () => Promise<void> | void) {
  const prev: Record<string, string | undefined> = {};
  for (const [k, v] of Object.entries(overrides)) {
    prev[k] = process.env[k];
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  const restore = () => {
    for (const [k, v] of Object.entries(prev)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  };
  try {
    const res = fn();
    if (res && typeof (res as Promise<void>).then === 'function') {
      return (res as Promise<void>).finally(restore);
    }
    restore();
    return res;
  } catch (e) {
    restore();
    throw e;
  }
}

function fakeCreateDocker(t: any) {
  let created: any;
  t.mock.method(Docker.prototype, 'getContainer', () => ({
    inspect: async () => ({ Image: 'sha256:test-image', State: {}, HostConfig: {} }),
    logs: async () => Buffer.from(''),
    exec: async () => { throw new Error('unexpected exec'); },
    remove: async () => {},
  }));
  t.mock.method(Docker.prototype, 'getImage', (image: string) => ({
    inspect: async () => ({ Id: image, Created: '2026-01-01T00:00:00Z' }),
  }));
  t.mock.method(Docker.prototype, 'createContainer', async (config: any) => {
    created = config;
    return { start: async () => {}, remove: async () => {} };
  });
  return { get created() { return created; } };
}

function makeMuxFrame(streamType: 1 | 2, text: string): Buffer {
  const payload = Buffer.from(text, 'utf8');
  const hdr = Buffer.alloc(8);
  hdr[0] = streamType;
  hdr.writeUInt32BE(payload.length, 4);
  return Buffer.concat([hdr, payload]);
}

function fakeExecDocker(t: any, outputs: string[]) {
  const cmds: string[][] = [];
  t.mock.method(Docker.prototype, 'getContainer', () => ({
    exec: async (opts: any) => {
      cmds.push(opts.Cmd);
      const out = outputs.shift() ?? '';
      return {
        start: async () => {
          const s = new PassThrough();
          process.nextTick(() => {
            if (out) s.write(makeMuxFrame(1, out));
            s.end();
          });
          return s;
        },
        inspect: async () => ({ Running: false, ExitCode: 0 }),
      };
    },
  }));
  return { cmds };
}

test('WOC_DISABLE_AUDIO env passthrough: unset/0 omits env, 1/true passes WOC_DISABLE_AUDIO=1', async (t) => {
  const fake = fakeCreateDocker(t);

  await withEnv({ WOC_DISABLE_AUDIO: undefined }, async () => {
    assert.equal(isAudioDisabled(), false);
    await runInstance(inst, { keepImage: true });
    assert.ok(!fake.created.Env.some((e: string) => e.startsWith('WOC_DISABLE_AUDIO=')));
  });

  await withEnv({ WOC_DISABLE_AUDIO: '0' }, async () => {
    assert.equal(isAudioDisabled(), false);
    await runInstance(inst, { keepImage: true });
    assert.ok(!fake.created.Env.some((e: string) => e.startsWith('WOC_DISABLE_AUDIO=')));
  });

  await withEnv({ WOC_DISABLE_AUDIO: '1' }, async () => {
    assert.equal(isAudioDisabled(), true);
    await runInstance(inst, { keepImage: true });
    assert.ok(fake.created.Env.includes('WOC_DISABLE_AUDIO=1'));
  });

  await withEnv({ WOC_DISABLE_AUDIO: 'true' }, async () => {
    assert.equal(isAudioDisabled(), true);
    await runInstance(inst, { keepImage: true });
    assert.ok(fake.created.Env.includes('WOC_DISABLE_AUDIO=1'));
  });
});

test('buildDiagnostics reports WOC_DISABLE_AUDIO setting', async (t) => {
  t.mock.method(Docker.prototype, 'info', async () => ({
    ServerVersion: '29.6.2',
    KernelVersion: '6.12.0',
    OperatingSystem: 'Linux',
    Architecture: 'aarch64',
    NCPU: 4,
    MemTotal: 8 * 1024 * 1024 * 1024,
    MemoryLimit: true,
    SwapLimit: true,
    CgroupVersion: '2',
    CgroupDriver: 'systemd',
    Driver: 'overlay2',
  }));
  t.mock.method(Docker.prototype, 'getImage', (image: string) => ({
    inspect: async () => ({ Id: image, Created: '2026-01-01T00:00:00Z' }),
  }));
  t.mock.method(Docker.prototype, 'listContainers', async () => []);

  await withEnv({ WOC_DISABLE_AUDIO: '1' }, async () => {
    const tgz = await buildDiagnostics([], Date.now() - 3600_000, { version: 'test', range: '1h' });
    const tarText = zlib.gunzipSync(tgz).toString('utf8');
    assert.match(tarText, /禁用音频\(WOC_DISABLE_AUDIO\)=是/);
  });
});

test('parseIdleResizeSec clamps invalid/negative values to 0', () => {
  assert.equal(parseIdleResizeSec(undefined), 0);
  assert.equal(parseIdleResizeSec(''), 0);
  assert.equal(parseIdleResizeSec('0'), 0);
  assert.equal(parseIdleResizeSec('-60'), 0);
  assert.equal(parseIdleResizeSec('abc'), 0);
  assert.equal(parseIdleResizeSec('Infinity'), 0);
  assert.equal(parseIdleResizeSec('600'), 600);
  assert.equal(parseIdleResizeSec('120.9'), 120);
});

test('idle display shrinker gates on disabled, active VNC viewer, recent activity, pending draft, and display size', async () => {
  let nowMs = 1_000_000;
  let viewers = 0;
  let activeSession = false;
  let pendingDrafts = false;
  let shrinkCalls = 0;
  let shrinkResult: { action: 'resized' | 'already-small' | 'busy'; from?: any; to?: any } = {
    action: 'resized',
    from: { width: 1920, height: 1080 },
    to: { width: 1024, height: 768 },
  };
  const logs: string[] = [];

  // Disabled when idleSec=0
  const disabled = createIdleDisplayShrinker({
    idleSec: 0,
    activeVncViewerCount: () => 0,
    hasActiveSession: () => false,
    hasPendingDrafts: () => false,
    shrink: async () => { shrinkCalls++; return shrinkResult; },
    now: () => nowMs,
  });
  assert.deepEqual(await disabled.maybeShrink(inst), { status: 'disabled' });
  assert.equal(shrinkCalls, 0);

  const shrinker = createIdleDisplayShrinker({
    idleSec: 600,
    activeVncViewerCount: () => viewers,
    hasActiveSession: () => activeSession,
    hasPendingDrafts: () => pendingDrafts,
    shrink: async () => { shrinkCalls++; return shrinkResult; },
    now: () => nowMs,
    log: (_id, msg) => logs.push(msg),
  });

  // First observation seeds timestamp without shrinking immediately
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'not_idle_yet' });
  assert.equal(shrinkCalls, 0);

  // Active VNC viewer blocks shrink even after idleSec elapses
  nowMs += 700_000;
  viewers = 1;
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'active_session' });
  assert.equal(shrinkCalls, 0);

  // Viewer disconnects and touches activity; not idle yet
  viewers = 0;
  shrinker.touch(inst.id);
  nowMs += 300_000;
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'not_idle_yet' });

  // Pending draft blocks shrink even when past idle threshold
  nowMs += 400_000;
  pendingDrafts = true;
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'pending_draft' });
  assert.equal(shrinkCalls, 0);

  // Draft clears, wait idle window, MCP activity resets clock
  pendingDrafts = false;
  nowMs += 500_000;
  shrinker.touch(inst.id); // e.g. MCP tool call
  nowMs += 300_000;
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'not_idle_yet' });
  assert.equal(shrinkCalls, 0);

  // Past idle window with already-small display skips resize cleanly
  nowMs += 350_000;
  shrinkResult = { action: 'already-small', from: { width: 1024, height: 768 } };
  assert.deepEqual(await shrinker.maybeShrink(inst), { status: 'skipped', reason: 'already_small' });
  assert.equal(shrinkCalls, 1);
  assert.equal(logs.length, 0);

  // Larger display shrinks to 1024x768 and logs
  shrinkResult = { action: 'resized', from: { width: 1920, height: 1080 }, to: { width: 1024, height: 768 } };
  const resized = await shrinker.maybeShrink(inst);
  assert.equal(resized.status, 'resized');
  assert.equal(shrinkCalls, 2);
  assert.equal(logs.length, 1);
  assert.match(logs[0], /1920x1080.*1024x768/);
});

test('shrinkInstanceDisplayIfLarger skips xrandr when <= 1024x768, runs xrandr when larger, and returns busy under lock', async (t) => {
  // 1) Already 1024x768 -> only 1 exec (wechatWindowInfo), no xrandr
  const small = fakeExecDocker(t, ['DISPLAY\t:1\t1024\t768\n']);
  const r1 = await shrinkInstanceDisplayIfLarger(inst, 1024, 768);
  assert.equal(r1.action, 'already-small');
  assert.equal(small.cmds.length, 1);

  t.mock.restoreAll();

  // 2) 1920x1080 -> calls xrandr -s 1024x768 with DISPLAY=:1
  const large = fakeExecDocker(t, ['DISPLAY\t:1\t1920\t1080\n', '']);
  const r2 = await shrinkInstanceDisplayIfLarger(inst, 1024, 768);
  assert.equal(r2.action, 'resized');
  assert.deepEqual(r2.from, { width: 1920, height: 1080 });
  assert.deepEqual(r2.to, { width: 1024, height: 768 });
  assert.equal(large.cmds.length, 2);
  assert.match(large.cmds[1][2], /export DISPLAY=:1/);
  assert.match(large.cmds[1][2], /xrandr -s 1024x768/);

  // 3) Input lock held -> returns busy without exec
  const r3 = await withInstanceInputLock(inst, async () => shrinkInstanceDisplayIfLarger(inst, 1024, 768));
  assert.equal(r3.action, 'busy');
  assert.equal(large.cmds.length, 2);
});

test('registerMcp reports instance activity via onInstanceActivity and exposes hasPendingDrafts', async () => {
  const touched: string[] = [];
  const app = Fastify({ logger: false });
  const deps: McpDeps = {
    authToken: 'test-token-part4',
    allowWrite: false,
    allowedHosts: [],
    panelVersion: 'test',
    buildRevision: null,
    dockerHealthy: async () => true,
    listInstances: () => [inst],
    findInstance: (id) => (id === inst.id ? inst : undefined),
    instanceRuntime: async () => 'stopped',
    instanceUptimeSec: async () => null,
    instanceMemoryMB: async () => 0,
    instanceHttpHealthy: async () => false,
    wechatStatus: async () => ({ installed: false, running: false, version: null, installing: false, phase: null, pct: null, error: null }),
    instanceLogs: async () => '',
    readInstanceLog: () => '',
    listInstanceFiles: async () => [],
    wechatWindowInfo: async () => ({ display: ':1', displayWidth: 1024, displayHeight: 768, wechatWindow: null }),
    captureInstanceScreenshot: async () => ({ png: Buffer.alloc(0), displayWidth: 1024, displayHeight: 768, width: 1024, height: 768, scale: 1, mode: 'full' }),
    effectiveLimits: () => ({ soft: 1500, hard: 2500 }),
    activeVncViewerCount: () => 0,
    getControlLock: () => ({ active: false, holder: null, ageMs: null }),
    hasActiveSession: () => false,
    onInstanceActivity: (id) => touched.push(id),
    log: () => {},
  };

  const handle = registerMcp(app, deps);
  assert.equal(handle.enabled, true);
  assert.equal(handle.hasPendingDrafts(inst.id), false);

  const res = await app.inject({
    method: 'POST',
    url: '/mcp',
    headers: {
      host: '127.0.0.1:8080',
      authorization: 'Bearer test-token-part4',
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
    },
    payload: {
      jsonrpc: '2.0',
      id: 1,
      method: 'tools/call',
      params: { name: 'woc_instance_status', arguments: { instance_id: inst.id } },
    },
  });
  assert.equal(res.statusCode, 200);
  assert.ok(touched.includes(inst.id), `expected ${inst.id} in ${JSON.stringify(touched)}`);
  await app.close();
});
