// 安全空闲缩屏控制器：在无 VNC 观看者、无控制锁、无待确认 MCP 草稿、且超过空闲时长后，
// 将实例 X11 分辨率缩回 1024x768，释放高分辨率 framebuffer / 编码缓冲内存。
// 默认 WOC_IDLE_RESIZE_SEC=0（关闭），按需开启（如 NAS 上设为 600 秒）。
import type { Instance } from './store.js';

export interface DisplayShrinkOutcome {
  action: 'resized' | 'already-small' | 'busy';
  from?: { width: number; height: number };
  to?: { width: number; height: number };
}

export type IdleShrinkCheckResult =
  | { status: 'disabled' }
  | { status: 'skipped'; reason: 'active_session' | 'pending_draft' | 'not_idle_yet' | 'already_small' | 'input_busy' }
  | { status: 'resized'; from?: { width: number; height: number }; to?: { width: number; height: number } };

export interface IdleDisplayShrinkerOptions {
  idleSec: number;
  activeVncViewerCount: (instId: string) => number;
  hasActiveSession: (instId: string) => boolean;
  hasPendingDrafts: (instId: string) => boolean;
  shrink: (inst: Instance) => Promise<DisplayShrinkOutcome>;
  now?: () => number;
  log?: (instId: string, msg: string) => void;
}

export function parseIdleResizeSec(raw: string | undefined): number {
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
}

export function createIdleDisplayShrinker(opts: IdleDisplayShrinkerOptions) {
  const idleMs = Math.max(0, opts.idleSec) * 1000;
  const now = opts.now ?? (() => Date.now());
  const lastActivityAt = new Map<string, number>();

  function touch(instId: string): void {
    if (!instId) return;
    lastActivityAt.set(instId, now());
  }

  function clear(instId: string): void {
    lastActivityAt.delete(instId);
  }

  function getLastActivityAt(instId: string): number | undefined {
    return lastActivityAt.get(instId);
  }

  async function maybeShrink(inst: Instance): Promise<IdleShrinkCheckResult> {
    if (idleMs <= 0) return { status: 'disabled' };

    const ts = now();
    if (opts.hasActiveSession(inst.id) || opts.activeVncViewerCount(inst.id) > 0) {
      lastActivityAt.set(inst.id, ts);
      return { status: 'skipped', reason: 'active_session' };
    }
    if (opts.hasPendingDrafts(inst.id)) {
      lastActivityAt.set(inst.id, ts);
      return { status: 'skipped', reason: 'pending_draft' };
    }

    const last = lastActivityAt.get(inst.id);
    if (last === undefined) {
      // 首次见到该运行中实例时先记为当前时间，避免面板刚重启就立刻缩屏打断外部自动化。
      lastActivityAt.set(inst.id, ts);
      return { status: 'skipped', reason: 'not_idle_yet' };
    }
    if (ts - last < idleMs) {
      return { status: 'skipped', reason: 'not_idle_yet' };
    }

    const res = await opts.shrink(inst);
    if (res.action === 'already-small') {
      return { status: 'skipped', reason: 'already_small' };
    }
    if (res.action === 'busy') {
      return { status: 'skipped', reason: 'input_busy' };
    }
    const fromStr = res.from ? `${res.from.width}x${res.from.height}` : '?';
    const toStr = res.to ? `${res.to.width}x${res.to.height}` : '1024x768';
    opts.log?.(inst.id, `[空闲缩屏] 实例 ${inst.containerName} 空闲 ≥ ${opts.idleSec}s，已将分辨率从 ${fromStr} 缩回 ${toStr}`);
    return { status: 'resized', from: res.from, to: res.to };
  }

  return { touch, clear, getLastActivityAt, maybeShrink };
}
