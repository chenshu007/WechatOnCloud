#!/usr/bin/env bash
# ==============================================================================
# nas-zram-reclaim.sh — Safe, opt-in host cgroup v2 memory.reclaim helper for
# WechatOnCloud (`woc-wx-*`) containers on ZRAM-enabled NAS hosts.
#
# Why this runs on the host (not inside woc-panel):
#   woc-panel has no /sys/fs/cgroup mount and runs behind docker-socket-proxy;
#   Docker's API does not expose cgroup v2 `memory.reclaim`.
#
# What it does:
#   1. Verifies root privileges (unless --dry-run is passed).
#   2. Verifies ZRAM swap devices exist and have at least MIN_ZRAM_FREE_MIB
#      (default: 512 MiB) of free headroom.
#   3. Verifies non-ZRAM disk/eMMC swap (e.g. /dev/mmcblk*) has 0 KiB used so
#      reclaim NEVER forces pages onto flash/disk storage.
#   4. Iterates running `woc-wx-*` containers, skips any container whose cgroup
#      `memory.swap.max` is 0 (swap disabled) or nearly exhausted, skips active
#      containers (high CPU or active panel desktop holder when PANEL_URL +
#      PANEL_COOKIE are set), and writes a bounded reclaim target (default 256M)
#      to `<cgroup>/memory.reclaim`.
#
# Optional kernel tuning for ZRAM (recommended on NAS hosts with ZRAM):
#   Default vm.page-cluster=3 reads 8 pages per swap-in (tuned for spinning
#   disks). ZRAM is random-access RAM; setting vm.page-cluster=0 eliminates
#   unnecessary swap-in read-ahead:
#     sudo sysctl -w vm.page-cluster=0
#     echo 'vm.page-cluster = 0' | sudo tee /etc/sysctl.d/99-woc-zram.conf
#
# Installing as a systemd timer (run with sudo on the NAS host):
#   sudo install -m 0755 scripts/nas-zram-reclaim.sh /usr/local/sbin/woc-zram-reclaim.sh
#
#   sudo tee /etc/systemd/system/woc-zram-reclaim.service >/dev/null <<'EOF'
#   [Unit]
#   Description=Bounded cgroup v2 memory.reclaim for idle WechatOnCloud containers
#   After=docker.service
#
#   [Service]
#   Type=oneshot
#   ExecStart=/usr/local/sbin/woc-zram-reclaim.sh
#   # Optional tuning:
#   # Environment=RECLAIM_AMOUNT=256M MIN_ZRAM_FREE_MIB=512 MAX_IDLE_CPU_PCT=25
#   EOF
#
#   sudo tee /etc/systemd/system/woc-zram-reclaim.timer >/dev/null <<'EOF'
#   [Unit]
#   Description=Run WechatOnCloud idle ZRAM reclaim every 15 minutes
#
#   [Timer]
#   OnBootSec=10min
#   OnUnitActiveSec=15min
#   RandomizedDelaySec=60s
#
#   [Install]
#   WantedBy=timers.target
#   EOF
#
#   sudo systemctl daemon-reload
#   sudo systemctl enable --now woc-zram-reclaim.timer
#
# Or installing as a root cron job (every 15 minutes):
#   sudo install -m 0755 scripts/nas-zram-reclaim.sh /usr/local/sbin/woc-zram-reclaim.sh
#   echo '*/15 * * * * root /usr/local/sbin/woc-zram-reclaim.sh >/var/log/woc-zram-reclaim.log 2>&1' \
#     | sudo tee /etc/cron.d/woc-zram-reclaim
# ==============================================================================

set -euo pipefail

DRY_RUN=0
CONTAINER_PREFIX="${CONTAINER_PREFIX:-woc-wx-}"
RECLAIM_AMOUNT="${RECLAIM_AMOUNT:-256M}"
MIN_ZRAM_FREE_MIB="${MIN_ZRAM_FREE_MIB:-512}"
MIN_CONTAINER_SWAP_FREE_MIB="${MIN_CONTAINER_SWAP_FREE_MIB:-64}"
# Idle WeChat + openbox/autostart loops typically sit around 14-15% of one core
# (usage_usec-based percentage), so 25% fits the real idle baseline while still
# skipping active desktop interaction / media playback.
MAX_IDLE_CPU_PCT="${MAX_IDLE_CPU_PCT:-25}"
CPU_SAMPLE_SEC="${CPU_SAMPLE_SEC:-2}"
PANEL_URL="${PANEL_URL:-}"
PANEL_COOKIE="${PANEL_COOKIE:-}"

usage() {
  cat <<'EOF'
Usage: nas-zram-reclaim.sh [--dry-run] [--help]

Options:
  --dry-run   Inspect ZRAM, swap, and container eligibility without writing
              to any cgroup memory.reclaim file (does not require root).
  --help      Show this help message.

Environment overrides:
  CONTAINER_PREFIX             Container name prefix (default: woc-wx-)
  RECLAIM_AMOUNT               Per-run reclaim target per container (default: 256M)
  MIN_ZRAM_FREE_MIB            Minimum free ZRAM required to proceed (default: 512)
  MIN_CONTAINER_SWAP_FREE_MIB  Minimum remaining container swap headroom (default: 64)
  MAX_IDLE_CPU_PCT             Skip container if CPU % exceeds this (default: 25; fits WeChat+autostart ~14-15% idle baseline)
  CPU_SAMPLE_SEC               Seconds to sample cgroup cpu.stat (default: 2)
  PANEL_URL                    Optional panel base URL (e.g. http://127.0.0.1:36080)
  PANEL_COOKIE                 Optional panel session cookie (e.g. woc_sess=...)
EOF
}

log() {
  printf '[%s] [woc-zram-reclaim] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# (a) Check root privileges unless dry-run
if [[ "$DRY_RUN" -eq 0 && "$(id -u)" -ne 0 ]]; then
  log "ERROR: Must run as root to write cgroup memory.reclaim (or pass --dry-run)."
  exit 1
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "Running in --dry-run mode (read-only; no memory.reclaim writes will occur)."
fi

# (b) & (c) Inspect /proc/swaps for ZRAM headroom and zero disk/eMMC swap usage
if [[ ! -r /proc/swaps ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "SKIP: /proc/swaps not readable on this host ($(uname -s)); run on a Linux NAS host."
    exit 0
  fi
  log "ERROR: /proc/swaps not readable; this script requires Linux with ZRAM."
  exit 1
fi

read -r zram_found zram_total_kib zram_used_kib disk_swap_used_kib disk_swap_devs < <(
  awk '
    NR == 1 { next }
    {
      dev = $1; size = $3 + 0; used = $4 + 0;
      if (dev ~ /^\/dev\/zram/) {
        zf = 1; zt += size; zu += used;
      } else {
        du += used;
        if (used > 0) {
          ddevs = (ddevs == "" ? dev : ddevs "," dev);
        }
      }
    }
    END {
      printf "%d %d %d %d %s\n", zf + 0, zt + 0, zu + 0, du + 0, (ddevs == "" ? "none" : ddevs);
    }
  ' /proc/swaps
)

if [[ "$zram_found" -ne 1 || "$zram_total_kib" -le 0 ]]; then
  log "ABORT: No active /dev/zram* swap device detected in /proc/swaps."
  exit 0
fi

zram_free_mib=$(( (zram_total_kib - zram_used_kib) / 1024 ))
zram_total_mib=$(( zram_total_kib / 1024 ))
zram_used_mib=$(( zram_used_kib / 1024 ))
log "ZRAM status: used=${zram_used_mib}MiB / total=${zram_total_mib}MiB (free=${zram_free_mib}MiB, min_free=${MIN_ZRAM_FREE_MIB}MiB)"

if [[ "$disk_swap_used_kib" -gt 0 ]]; then
  log "ABORT: Non-ZRAM disk swap in use (${disk_swap_used_kib}KiB on ${disk_swap_devs}); refusing to reclaim to protect eMMC/disk."
  exit 0
fi

if [[ "$zram_free_mib" -lt "$MIN_ZRAM_FREE_MIB" ]]; then
  log "ABORT: ZRAM free headroom (${zram_free_mib}MiB) < threshold (${MIN_ZRAM_FREE_MIB}MiB); skipping reclaim."
  exit 0
fi

if [[ ! -d /sys/fs/cgroup ]]; then
  log "ABORT: /sys/fs/cgroup not found (cgroup v2 required)."
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  log "ABORT: docker CLI not found in PATH."
  exit 0
fi

# Find cgroup v2 directory for a running container
find_cgroup_dir() {
  local cid="$1"
  local pid="$2"
  local rel=""

  if [[ -n "$pid" && "$pid" != "0" && -r "/proc/${pid}/cgroup" ]]; then
    rel="$(awk -F: '$1 == "0" { print $3; exit }' "/proc/${pid}/cgroup" || true)"
    if [[ -n "$rel" && -d "/sys/fs/cgroup${rel}" ]]; then
      printf '%s\n' "/sys/fs/cgroup${rel}"
      return 0
    fi
  fi

  local cand
  for cand in \
    "/sys/fs/cgroup/system.slice/docker-${cid}.scope" \
    "/sys/fs/cgroup/docker/${cid}"; do
    if [[ -d "$cand" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

# Optional panel API check: returns 0 if idle/uncontrolled, 1 if actively held
panel_instance_is_idle() {
  local container_name="$1"
  [[ -z "$PANEL_URL" || -z "$PANEL_COOKIE" ]] && return 0
  command -v curl >/dev/null 2>&1 || return 0

  # Instance ID is the suffix of woc-wx-<id>
  local inst_id="${container_name#"${CONTAINER_PREFIX}"}"
  [[ -z "$inst_id" ]] && return 0

  local resp
  resp="$(curl -fsS --max-time 3 -H "Cookie: ${PANEL_COOKIE}" \
    "${PANEL_URL%/}/api/instances/${inst_id}/control" 2>/dev/null || true)"
  if [[ -z "$resp" ]]; then
    log "  [${container_name}] Panel control check unavailable; falling back to CPU idle check."
    return 0
  fi
  if [[ "$resp" == *'"free":true'* ]]; then
    return 0
  fi
  return 1
}

# Measure container CPU usage % via cgroup v2 cpu.stat over CPU_SAMPLE_SEC
sample_cgroup_cpu_pct() {
  local cg_dir="$1"
  local stat_file="${cg_dir}/cpu.stat"
  if [[ ! -r "$stat_file" ]]; then
    printf '0\n'
    return 0
  fi
  local u1 u2
  u1="$(awk '$1 == "usage_usec" { print $2; exit }' "$stat_file" || true)"
  u1="${u1:-0}"
  sleep "$CPU_SAMPLE_SEC"
  u2="$(awk '$1 == "usage_usec" { print $2; exit }' "$stat_file" || true)"
  u2="${u2:-0}"
  local delta=$(( u2 - u1 ))
  if [[ "$delta" -lt 0 ]]; then
    delta=0
  fi
  # delta usec / (CPU_SAMPLE_SEC * 1_000_000 usec) * 100 = delta / (CPU_SAMPLE_SEC * 10000)
  printf '%d\n' $(( delta / (CPU_SAMPLE_SEC * 10000) ))
}

containers="$(docker ps --filter "name=^/${CONTAINER_PREFIX}" --format '{{.Names}}' 2>/dev/null || true)"
if [[ -z "$containers" ]]; then
  log "No running containers matching prefix '${CONTAINER_PREFIX}'."
  exit 0
fi

while IFS= read -r cname; do
  [[ -z "$cname" ]] && continue
  read -r cid cpid < <(docker inspect --format '{{.Id}} {{.State.Pid}}' "$cname" 2>/dev/null || echo "")
  if [[ -z "${cid:-}" ]]; then
    log "SKIP [${cname}]: unable to inspect container."
    continue
  fi

  cg_dir="$(find_cgroup_dir "$cid" "${cpid:-0}" || true)"
  if [[ -z "$cg_dir" || ! -e "${cg_dir}/memory.reclaim" || ! -r "${cg_dir}/memory.swap.max" ]]; then
    log "SKIP [${cname}]: cgroup v2 memory.reclaim / memory.swap.max not found (${cg_dir:-none})."
    continue
  fi

  # (d) Check memory.swap.max > 0 (never reclaim swap-disabled containers)
  swap_max="$(cat "${cg_dir}/memory.swap.max" 2>/dev/null || echo 0)"
  if [[ "$swap_max" == "0" ]]; then
    log "SKIP [${cname}]: memory.swap.max=0 (swap disabled)."
    continue
  fi

  swap_cur="$(cat "${cg_dir}/memory.swap.current" 2>/dev/null || echo 0)"
  mem_before="$(cat "${cg_dir}/memory.current" 2>/dev/null || echo 0)"

  if [[ "$swap_max" != "max" && "$swap_max" =~ ^[0-9]+$ ]]; then
    swap_free_mib=$(( (swap_max - swap_cur) / 1048576 ))
    if [[ "$swap_free_mib" -lt "$MIN_CONTAINER_SWAP_FREE_MIB" ]]; then
      log "SKIP [${cname}]: container swap headroom (${swap_free_mib}MiB) < ${MIN_CONTAINER_SWAP_FREE_MIB}MiB."
      continue
    fi
  fi

  # (e) Idle checks: optional panel active-controller check + cgroup CPU check
  if ! panel_instance_is_idle "$cname"; then
    log "SKIP [${cname}]: active desktop session reported by panel."
    continue
  fi

  cpu_pct="$(sample_cgroup_cpu_pct "$cg_dir")"
  if [[ "$cpu_pct" -gt "$MAX_IDLE_CPU_PCT" ]]; then
    log "SKIP [${cname}]: container busy (cpu=${cpu_pct}% > ${MAX_IDLE_CPU_PCT}%)."
    continue
  fi

  mem_before_mib=$(( mem_before / 1048576 ))
  swap_before_mib=$(( swap_cur / 1048576 ))

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN [${cname}]: eligible (mem=${mem_before_mib}MiB, swap=${swap_before_mib}MiB, swap.max=${swap_max}, cpu=${cpu_pct}%); would write '${RECLAIM_AMOUNT}' to ${cg_dir}/memory.reclaim"
    continue
  fi

  # Linux cgroup v2 memory.reclaim returns EAGAIN if fewer than requested bytes
  # could be reclaimed; partial reclaim still succeeded, so ignore non-fatal EAGAIN.
  if printf '%s\n' "$RECLAIM_AMOUNT" > "${cg_dir}/memory.reclaim" 2>/dev/null; then
    reclaim_status="complete"
  else
    reclaim_status="partial/eagain"
  fi

  mem_after="$(cat "${cg_dir}/memory.current" 2>/dev/null || echo 0)"
  swap_after="$(cat "${cg_dir}/memory.swap.current" 2>/dev/null || echo 0)"
  mem_after_mib=$(( mem_after / 1048576 ))
  swap_after_mib=$(( swap_after / 1048576 ))
  log "RECLAIMED [${cname}] (${reclaim_status}, target=${RECLAIM_AMOUNT}, cpu=${cpu_pct}%): mem ${mem_before_mib}MiB -> ${mem_after_mib}MiB, swap ${swap_before_mib}MiB -> ${swap_after_mib}MiB"
done <<< "$containers"
