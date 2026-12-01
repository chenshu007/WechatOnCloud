#!/usr/bin/env python3
"""
woc-chat-mcp: Read-only Streamable HTTP MCP Server for NAS WOC WeChat 4.1.x chat analysis.
Exposes 7 tools:
  - list_contacts
  - sync_contact
  - read_messages
  - search_messages
  - get_image
  - get_video
  - get_emoji
"""
import base64
import collections
import datetime
import gc
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

try:
    from mcp.server.transport_security import TransportSecuritySettings

    _SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
except Exception:
    _SECURITY = None

# Import shared helpers from export_contact.py
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import export_contact as ec  # noqa: E402

HOST = os.environ.get("MCP_HOST", "0.0.0.0")
PORT = int(os.environ.get("MCP_PORT", "8765"))
KEYS_FILE = os.environ.get("KEYS_FILE", "/secrets/keys.json")
EXPORT_OUT = os.environ.get("EXPORT_OUT", "/output")
EMOTICON_CACHE_TTL_SEC = max(0.0, float(os.environ.get("EMOTICON_CACHE_TTL_SEC", "600")))

mcp = MCPServer("woc-chat-mcp")

# Concurrency lock to prevent overlapping exports / DB snapshot races
_EXPORT_LOCK = threading.Lock()


def _load_exported_manifests() -> dict[str, dict[str, Any]]:
    """Return mapping wxid -> {bundle_name, bundle_dir, manifest} for all exported bundles."""
    result: dict[str, dict[str, Any]] = {}
    if not os.path.isdir(EXPORT_OUT):
        return result
    for name in sorted(os.listdir(EXPORT_OUT)):
        bdir = os.path.join(EXPORT_OUT, name)
        mpath = os.path.join(bdir, "manifest.json")
        if os.path.isfile(mpath):
            try:
                with open(mpath, "r", encoding="utf-8") as f:
                    mf = json.load(f)
                wxid = mf.get("contact", {}).get("username", "")
                if wxid:
                    result[wxid] = {
                        "bundle_name": name,
                        "bundle_dir": bdir,
                        "manifest": mf,
                    }
            except Exception:
                continue
    return result


def _resolve_exported_bundle(contact: str) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a contact query (bundle_name, wxid, remark, nick_name, display_name) to an exported bundle."""
    q = ec.normalize_unicode_text(contact or "").strip()
    if not q:
        return None, "contact parameter is required"
    exported = _load_exported_manifests()
    if not exported:
        return None, "No contacts have been exported yet. Call sync_contact first."

    # 1. Exact match on wxid or bundle_name or remark/nick/display_name
    exact = []
    for wxid, info in exported.items():
        c = info["manifest"].get("contact", {})
        if q in (
            wxid,
            info["bundle_name"],
            c.get("remark", ""),
            c.get("nick_name", ""),
            c.get("display_name", ""),
            c.get("alias", ""),
        ):
            exact.append(info)
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        names = [
            f"{i['manifest']['contact'].get('display_name')} ({i['manifest']['contact'].get('username')})"
            for i in exact
        ]
        return None, f"Multiple exported contacts match '{q}': {names}. Please pass exact wxid."

    # 2. Case-insensitive substring match
    ql = q.lower()
    sub = []
    for wxid, info in exported.items():
        c = info["manifest"].get("contact", {})
        hay = " ".join(
            [wxid, info["bundle_name"], c.get("remark", ""), c.get("nick_name", ""), c.get("display_name", "")]
        ).lower()
        if ql in hay:
            sub.append(info)
    if len(sub) == 1:
        return sub[0], None
    if len(sub) > 1:
        names = [
            f"{i['manifest']['contact'].get('display_name')} ({i['manifest']['contact'].get('username')})"
            for i in sub
        ]
        return None, f"Multiple exported contacts match '{q}': {names}. Please pass exact wxid."

    avail = [
        f"{i['manifest']['contact'].get('display_name')} ({i['manifest']['contact'].get('username')})"
        for i in exported.values()
    ]
    return None, f"Contact '{q}' is not exported yet. Exported contacts: {avail}. Call sync_contact('{q}') first."


def _parse_iso_bound(val: str, end_of_day: bool = False) -> datetime.datetime | None:
    s = (val or "").strip()
    if not s:
        return None
    if len(s) == 10 and re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        dt = datetime.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=ec.TZ_SHANGHAI)
        if end_of_day:
            dt = dt + datetime.timedelta(days=1) - datetime.timedelta(seconds=1)
        return dt
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ec.TZ_SHANGHAI)
    return dt


def _remove_sqlite_files(db_path: str) -> None:
    """Remove a temporary decrypted SQLite DB and any WAL/SHM sidecar files immediately."""
    if not db_path:
        return
    for ext in ("", "-wal", "-shm"):
        p = db_path + ext
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


@mcp.tool()
def list_contacts(keyword: str = "", limit: int = 50) -> dict[str, Any]:
    """
    Search or list WeChat contacts/groups that have chat messages.
    Returns remark, nick_name, display_name, wxid, message_count, exported status, and last_exported_at.
    """
    limit = max(1, min(int(limit), 200))
    kw = ec.normalize_unicode_text(keyword or "").strip().lower()
    _evict_emoticon_cache_if_expired()

    with _EXPORT_LOCK:
        with open(KEYS_FILE, "r", encoding="utf-8") as kf:
            keys = json.load(kf)
        wxid_dir_name = keys["wxid"]
        db_root = f"/config/xwechat_files/{wxid_dir_name}/db_storage"
        work_dir = tempfile.mkdtemp(prefix="woc_mcp_list_")
        try:
            contact_db = ec.decrypt_db_snapshot(
                db_root, "contact/contact.db", keys["db_keys"]["contact/contact.db"], work_dir
            )
            try:
                contacts = ec.load_contacts(contact_db)
            finally:
                _remove_sqlite_files(contact_db)

            msg_rels = sorted(r for r in keys["db_keys"] if re.match(r"^message/message_\d+\.db$", r))
            table_counts: dict[str, int] = {}
            for r in msg_rels:
                mdb = ec.decrypt_db_snapshot(db_root, r, keys["db_keys"][r], work_dir)
                if not mdb:
                    continue
                try:
                    conn = ec.connect_sqlite_utf8(mdb)
                    try:
                        for (tname,) in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                        ):
                            cnt = conn.execute(f'SELECT count(*) FROM "{tname}"').fetchone()[0]
                            table_counts[tname] = table_counts.get(tname, 0) + cnt
                    finally:
                        conn.close()
                finally:
                    _remove_sqlite_files(mdb)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            gc.collect()

    exported = _load_exported_manifests()
    items = []
    for u, c in contacts.items():
        tname = "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()
        cnt = table_counts.get(tname, 0)
        if cnt <= 0:
            continue
        if kw:
            hay = " ".join([u, c["display_name"], c["remark"], c["nick_name"], c["alias"]]).lower()
            if kw not in hay:
                continue
        exp = exported.get(u)
        items.append(
            {
                "wxid": u,
                "display_name": c["display_name"],
                "remark": c["remark"],
                "nick_name": c["nick_name"],
                "is_group": u.endswith("@chatroom"),
                "message_count": cnt,
                "exported": exp is not None,
                "bundle_name": exp["bundle_name"] if exp else None,
                "exported_message_count": exp["manifest"].get("message_count") if exp else 0,
                "last_exported_at": exp["manifest"].get("exported_at") if exp else None,
            }
        )

    items.sort(key=lambda x: -x["message_count"])
    return {
        "total_matched": len(items),
        "returned": min(len(items), limit),
        "contacts": items[:limit],
    }


@mcp.tool()
def sync_contact(
    contact: str,
    incremental: bool = True,
    since: str = "",
    until: str = "",
    enable_stt: bool = True,
) -> dict[str, Any]:
    """
    Trigger an incremental (default) or full read-only export for a specified WeChat contact.
    Returns total/new message counts, image decryption stats, voice STT stats, and latest watermark.
    """
    contact_q = ec.normalize_unicode_text(contact or "").strip()
    if not contact_q:
        return {"ok": False, "error": "contact parameter is required"}

    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "export_contact.py")
    cmd = [sys.executable, "-u", script_path, "--contact", contact_q]
    if incremental:
        cmd.append("--incremental")
    if since.strip():
        cmd.extend(["--since", since.strip()])
    if until.strip():
        cmd.extend(["--until", until.strip()])
    if not enable_stt:
        cmd.append("--no-stt")

    _evict_emoticon_cache_if_expired()
    try:
        with _EXPORT_LOCK:
            proc = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=True)

        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()
            return {"ok": False, "error": err_msg}

        m = re.search(r"\[\+\] Export complete: (.+)", proc.stdout)
        if not m:
            return {
                "ok": False,
                "error": "Export finished but output bundle path was not found",
                "stdout": proc.stdout[-500:],
            }

        bundle_dir = m.group(1).strip()
        manifest_path = os.path.join(bundle_dir, "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        return {
            "ok": True,
            "bundle_name": os.path.basename(bundle_dir),
            "account_wxid": manifest.get("account_wxid"),
            "contact": manifest.get("contact"),
            "mode": manifest.get("mode"),
            "exported_at": manifest.get("exported_at"),
            "total_messages": manifest.get("message_count"),
            "new_messages": manifest.get("last_delta_count"),
            "images": manifest.get("images"),
            "new_images": manifest.get("last_delta_images"),
            "videos": manifest.get("videos"),
            "new_videos": manifest.get("last_delta_videos"),
            "voice_stt": manifest.get("voice_stt"),
            "watermark": manifest.get("watermark"),
        }
    finally:
        gc.collect()


def _stream_read_messages(
    fpath: str,
    since_dt: datetime.datetime | None,
    until_dt: datetime.datetime | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Stream a JSONL file and return (total_matched, page) retaining only [offset, offset + limit)."""
    total = 0
    page: list[dict[str, Any]] = []
    end = offset + limit
    with open(fpath, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            obj = json.loads(line)
            if since_dt or until_dt:
                ts_str = obj.get("timestamp", "")
                if ts_str:
                    msg_dt = datetime.datetime.fromisoformat(ts_str)
                    if since_dt and msg_dt < since_dt:
                        continue
                    if until_dt and msg_dt > until_dt:
                        continue
            if offset <= total < end:
                page.append(obj)
            total += 1
    return total, page


def _message_matches_keyword(msg: dict[str, Any], kwl: str) -> bool:
    fields = (
        str(msg.get("content", "")),
        str(msg.get("transcript", "")),
        str(msg.get("quote", {}).get("content", "") if isinstance(msg.get("quote"), dict) else ""),
        str(msg.get("meta", {}).get("title", "") if isinstance(msg.get("meta"), dict) else ""),
        str(msg.get("meta", {}).get("description", "") if isinstance(msg.get("meta"), dict) else ""),
    )
    return any(kwl in fld.lower() for fld in fields)


def _stream_search_messages(fpath: str, kwl: str, limit: int) -> list[dict[str, Any]]:
    """
    Single-pass streaming keyword search over a JSONL file.
    Retains a 2-message sliding window (`context_before`) and a small `pending` list collecting up to
    2 trailing messages (`context_after`) per hit, stopping early once `limit` hits are complete.
    """
    hits: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    before_window: collections.deque[dict[str, Any]] = collections.deque(maxlen=2)
    idx = 0

    with open(fpath, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            msg = json.loads(line)

            if pending:
                still_pending: list[dict[str, Any]] = []
                for h in pending:
                    h["context_after"].append(msg)
                    if len(h["context_after"]) < 2:
                        still_pending.append(h)
                pending = still_pending

            if len(hits) < limit and _message_matches_keyword(msg, kwl):
                hit = {
                    "index": idx,
                    "message": msg,
                    "context_before": list(before_window),
                    "context_after": [],
                }
                hits.append(hit)
                pending.append(hit)

            if len(hits) >= limit and not pending:
                break

            before_window.append(msg)
            idx += 1

    return hits


@mcp.tool()
def read_messages(
    contact: str,
    since: str = "",
    until: str = "",
    limit: int = 100,
    offset: int = 0,
    only_delta: bool = False,
) -> dict[str, Any]:
    """
    Read structured chat messages for an already-exported contact with optional date range, pagination,
    or only_delta=True (reads only messages added in the latest incremental sync).
    """
    info, err = _resolve_exported_bundle(contact)
    if err or not info:
        return {"ok": False, "error": err}

    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))

    fname = "latest_delta.jsonl" if only_delta else "messages.jsonl"
    fpath = os.path.join(info["bundle_dir"], fname)
    if not os.path.isfile(fpath):
        if only_delta:
            return {
                "ok": True,
                "bundle_name": info["bundle_name"],
                "contact": info["manifest"].get("contact"),
                "only_delta": True,
                "total_matched": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "messages": [],
                "note": "No latest_delta.jsonl yet (last export was full mode). Use only_delta=False or run sync_contact(incremental=True).",
            }
        return {"ok": False, "error": f"File not found: {fname}"}

    try:
        since_dt = _parse_iso_bound(since, end_of_day=False)
        until_dt = _parse_iso_bound(until, end_of_day=True)
    except ValueError as e:
        return {"ok": False, "error": f"Invalid date format (use YYYY-MM-DD or ISO8601): {e}"}

    total, page = _stream_read_messages(fpath, since_dt, until_dt, offset, limit)
    return {
        "ok": True,
        "bundle_name": info["bundle_name"],
        "contact": info["manifest"].get("contact"),
        "only_delta": only_delta,
        "total_matched": total,
        "offset": offset,
        "limit": limit,
        "returned": len(page),
        "has_more": (offset + len(page)) < total,
        "messages": page,
    }


@mcp.tool()
def search_messages(contact: str, keyword: str, limit: int = 30) -> dict[str, Any]:
    """
    Search exported messages for a specified contact by keyword (case-insensitive across text,
    voice transcripts, quoted messages, and link titles/descriptions). Returns each hit with
    up to 2 surrounding messages before and after for context.
    """
    kw = ec.normalize_unicode_text(keyword or "").strip()
    if not kw:
        return {"ok": False, "error": "keyword parameter is required"}

    info, err = _resolve_exported_bundle(contact)
    if err or not info:
        return {"ok": False, "error": err}

    limit = max(1, min(int(limit), 100))
    fpath = os.path.join(info["bundle_dir"], "messages.jsonl")
    if not os.path.isfile(fpath):
        return {"ok": False, "error": "messages.jsonl not found"}

    hits = _stream_search_messages(fpath, kw.lower(), limit)

    return {
        "ok": True,
        "bundle_name": info["bundle_name"],
        "contact": info["manifest"].get("contact"),
        "keyword": kw,
        "returned": len(hits),
        "hits": hits,
    }


@mcp.tool()
def get_image(contact: str, image_path: str) -> list[ImageContent] | dict[str, Any]:
    """
    Read a decrypted image from an exported contact bundle and return it as native MCP ImageContent.
    Validates image_path strictly to prevent directory traversal outside the contact's images/ directory.
    """
    info, err = _resolve_exported_bundle(contact)
    if err or not info:
        return {"ok": False, "error": err}

    rel = (image_path or "").strip()
    if not rel:
        return {"ok": False, "error": "image_path is required (e.g. 'images/0001_52.jpg')"}

    if "/" not in rel and "\\" not in rel:
        rel = os.path.join("images", rel)

    bundle_real = os.path.realpath(info["bundle_dir"])
    images_real = os.path.realpath(os.path.join(bundle_real, "images"))
    target_real = os.path.realpath(os.path.join(bundle_real, rel))

    if not (target_real.startswith(images_real + os.sep) and os.path.isfile(target_real)):
        return {"ok": False, "error": f"Invalid or missing image_path '{image_path}' (must stay inside images/)"}

    with open(target_real, "rb") as f:
        raw = f.read()
    ext = os.path.splitext(target_real)[1].lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    mime = mime_map.get(ext, "image/jpeg")
    b64 = base64.b64encode(raw).decode("ascii")
    return [ImageContent(type="image", data=b64, mimeType=mime)]


_SAFE_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_SAFE_YM_RE = re.compile(r"^\d{4}-\d{2}$")


def _get_wechat_video_root() -> str:
    override = os.environ.get("WOC_VIDEO_ROOT", "").strip()
    if override:
        return override
    if not os.path.isfile(KEYS_FILE):
        return ""
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            keys = json.load(f)
        wxid_dir_name = keys.get("wxid", "")
        if wxid_dir_name:
            return f"/config/xwechat_files/{wxid_dir_name}/msg/video"
    except Exception:
        return ""
    return ""


def _compute_frame_count(duration_sec: float | None, requested: int | None) -> int:
    if requested is not None:
        return max(1, min(int(requested), 12))
    dur = float(duration_sec or 0.0)
    if dur <= 5.0:
        return 4
    if dur <= 15.0:
        return 5
    return 6


def _compute_sample_timestamps(duration_sec: float | None, frame_count: int) -> list[float]:
    count = max(1, int(frame_count))
    dur = float(duration_sec or 0.0)
    if dur <= 0.4 or count == 1:
        return [round(max(0.0, dur * 0.1), 3)]
    start = dur * 0.08
    end = dur * 0.92
    if end <= start:
        return [round(dur * 0.5, 3)]
    step = (end - start) / (count - 1)
    return [round(start + i * step, 3) for i in range(count)]


def _probe_video_meta(mp4_path: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "size_bytes": os.path.getsize(mp4_path) if os.path.isfile(mp4_path) else 0,
        "duration_sec": None,
        "width": None,
        "height": None,
    }
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "json",
                mp4_path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            dur_str = (data.get("format") or {}).get("duration")
            if dur_str:
                meta["duration_sec"] = round(float(dur_str), 2)
            streams = data.get("streams") or []
            if streams:
                meta["width"] = streams[0].get("width")
                meta["height"] = streams[0].get("height")
    except Exception:
        pass
    return meta


def _extract_video_frames(mp4_path: str, timestamps: list[float], max_width: int) -> list[tuple[float, bytes]]:
    max_width = max(320, min(int(max_width), 1920))
    vf = f"scale='min(iw,{max_width})':-2"
    frames_out: list[tuple[float, bytes]] = []
    for ts in timestamps:
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts:.3f}",
                    "-i",
                    mp4_path,
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    "3",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout:
                frames_out.append((ts, proc.stdout))
        except Exception:
            continue
    return frames_out


def _resolve_live_video_files(
    video_root: str, video_key: str, video_ym: str = "", video_md5: str = ""
) -> tuple[str | None, str | None]:
    """Locate live mp4 and cover jpg inside WeChat's read-only msg/video/ directory."""
    if not video_root or not os.path.isdir(video_root):
        return None, None
    root_real = os.path.realpath(video_root)

    stems: list[str] = []
    for raw in (video_key, video_md5):
        s = (raw or "").strip()
        if s and _SAFE_HASH_RE.match(s) and s not in stems:
            stems.append(s)
    if not stems:
        return None, None

    ym_dirs: list[str] = []
    ym_clean = (video_ym or "").strip()
    if ym_clean and _SAFE_YM_RE.match(ym_clean):
        cand = os.path.realpath(os.path.join(root_real, ym_clean))
        if cand.startswith(root_real + os.sep) and os.path.isdir(cand):
            ym_dirs.append(cand)
    for sub in sorted(os.listdir(root_real), reverse=True):
        if not _SAFE_YM_RE.match(sub):
            continue
        cand = os.path.realpath(os.path.join(root_real, sub))
        if cand.startswith(root_real + os.sep) and os.path.isdir(cand) and cand not in ym_dirs:
            ym_dirs.append(cand)

    mp4_found: str | None = None
    thumb_found: str | None = None
    for d in ym_dirs:
        for stem in stems:
            if mp4_found is None:
                p_mp4 = os.path.realpath(os.path.join(d, f"{stem}.mp4"))
                if p_mp4.startswith(root_real + os.sep) and os.path.isfile(p_mp4) and os.path.getsize(p_mp4) > 0:
                    mp4_found = p_mp4
            if thumb_found is None:
                for suf in (".jpg", "_thumb.jpg"):
                    p_jpg = os.path.realpath(os.path.join(d, f"{stem}{suf}"))
                    if p_jpg.startswith(root_real + os.sep) and os.path.isfile(p_jpg) and os.path.getsize(p_jpg) > 0:
                        thumb_found = p_jpg
                        break
            if mp4_found and thumb_found:
                return mp4_found, thumb_found
    return mp4_found, thumb_found


def _find_target_video_msg(
    msg_path: str,
    message_id: int | None = None,
    video_key: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Stream messages.jsonl in O(1) RAM and return (target_msg, last_video_msg) with last-match-wins semantics."""
    target_msg: dict[str, Any] | None = None
    last_video_msg: dict[str, Any] | None = None
    target_id = int(message_id) if message_id is not None else None
    vkey_strip = video_key.strip() if video_key else ""
    vkey_lower = vkey_strip.lower()

    with open(msg_path, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            m = json.loads(line)
            if m.get("type") == "video":
                last_video_msg = m
                if target_id is not None and m.get("id") == target_id:
                    target_msg = m
                elif vkey_strip and (m.get("video_key") == vkey_strip or m.get("video_md5") == vkey_lower):
                    target_msg = m
    return target_msg, last_video_msg


@mcp.tool()
def get_video(
    contact: str,
    message_id: int | None = None,
    video_key: str = "",
    frames: int | None = None,
    max_width: int = 1024,
    save_mp4: bool = False,
) -> list[TextContent | ImageContent] | dict[str, Any]:
    """
    Inspect a WeChat video message natively by extracting evenly spaced keyframes via ffmpeg
    and returning them as MCP ImageContent blocks plus JSON metadata (duration, resolution, timestamps).
    Live-checks WeChat's read-only msg/video/ directory so freshly played videos work without re-syncing.
    If the .mp4 is not downloaded in WeChat yet, gracefully falls back to the native HD cover thumbnail
    with video_status="thumbnail_only" (the calling agent may trigger playback via woc_click and retry).
    If neither message_id nor video_key is provided, inspects the latest video message for the contact.
    """
    info, err = _resolve_exported_bundle(contact)
    if err or not info:
        return {"ok": False, "error": err}

    bundle_real = os.path.realpath(info["bundle_dir"])
    msg_path = os.path.join(bundle_real, "messages.jsonl")
    if not os.path.isfile(msg_path):
        return {"ok": False, "error": "messages.jsonl not found"}

    target_msg, last_video_msg = _find_target_video_msg(msg_path, message_id=message_id, video_key=video_key)

    if target_msg is None:
        if message_id is not None or video_key.strip():
            return {
                "ok": False,
                "error": f"No exported video message matched message_id={message_id}, video_key='{video_key}'. "
                "Call sync_contact(incremental=False) if this video was exported before video metadata support.",
            }
        if last_video_msg is None:
            return {"ok": False, "error": f"No video messages found for contact '{contact}'."}
        target_msg = last_video_msg

    vkey = (target_msg.get("video_key") or video_key or "").strip()
    vym = (target_msg.get("video_ym") or "").strip()
    vmd5 = (target_msg.get("video_md5") or "").strip()
    if not vym and target_msg.get("timestamp"):
        vym = str(target_msg["timestamp"])[:7]

    video_root = _get_wechat_video_root()
    live_mp4, live_thumb = _resolve_live_video_files(video_root, vkey, vym, vmd5)

    # Also check if mp4 was previously saved into bundle/videos/
    saved_mp4_rel: str | None = None
    videos_real = os.path.realpath(os.path.join(bundle_real, "videos"))
    if live_mp4 is None and vkey and _SAFE_HASH_RE.match(vkey) and os.path.isdir(videos_real):
        cand_saved = os.path.realpath(os.path.join(videos_real, f"{vkey}.mp4"))
        if cand_saved.startswith(videos_real + os.sep) and os.path.isfile(cand_saved):
            live_mp4 = cand_saved
            saved_mp4_rel = f"videos/{vkey}.mp4"

    if live_mp4:
        if save_mp4 and saved_mp4_rel is None and vkey and _SAFE_HASH_RE.match(vkey):
            ec.ensure_dir(videos_real)
            dest = os.path.realpath(os.path.join(videos_real, f"{vkey}.mp4"))
            if dest.startswith(videos_real + os.sep):
                shutil.copyfile(live_mp4, dest)
                ec.apply_perms(dest, is_dir=False)
                saved_mp4_rel = f"videos/{vkey}.mp4"

        probe = _probe_video_meta(live_mp4)
        dur = probe["duration_sec"] or target_msg.get("duration_sec") or 0
        fcount = _compute_frame_count(dur, frames)
        timestamps = _compute_sample_timestamps(dur, fcount)
        extracted = _extract_video_frames(live_mp4, timestamps, max_width=max_width)
        if extracted:
            meta_payload: dict[str, Any] = {
                "ok": True,
                "video_status": "original",
                "message_id": target_msg.get("id"),
                "timestamp": target_msg.get("timestamp"),
                "sender_name": target_msg.get("sender_name"),
                "video_key": vkey,
                "duration_sec": probe["duration_sec"] or target_msg.get("duration_sec"),
                "width": probe["width"],
                "height": probe["height"],
                "size_bytes": probe["size_bytes"],
                "frames_returned": len(extracted),
                "frame_timestamps_sec": [ts for ts, _ in extracted],
            }
            if saved_mp4_rel:
                meta_payload["saved_mp4_path"] = saved_mp4_rel
            blocks: list[TextContent | ImageContent] = [
                TextContent(type="text", text=json.dumps(meta_payload, ensure_ascii=False))
            ]
            for _ts, jpg_bytes in extracted:
                blocks.append(
                    ImageContent(type="image", data=base64.b64encode(jpg_bytes).decode("ascii"), mimeType="image/jpeg")
                )
            return blocks

    # Fallback: native cover thumbnail (exported bundle/videos/ first, then live /config)
    thumb_file: str | None = None
    exp_thumb_rel = (target_msg.get("video_thumb_path") or "").strip()
    if exp_thumb_rel:
        cand = os.path.realpath(os.path.join(bundle_real, exp_thumb_rel))
        if cand.startswith(videos_real + os.sep) and os.path.isfile(cand):
            thumb_file = cand
    if thumb_file is None and live_thumb and os.path.isfile(live_thumb):
        thumb_file = live_thumb

    if thumb_file:
        with open(thumb_file, "rb") as tf:
            raw = tf.read()
        meta_payload = {
            "ok": True,
            "video_status": "thumbnail_only",
            "message_id": target_msg.get("id"),
            "timestamp": target_msg.get("timestamp"),
            "sender_name": target_msg.get("sender_name"),
            "video_key": vkey,
            "duration_sec": target_msg.get("duration_sec"),
            "frames_returned": 1,
            "hint": "Full .mp4 is not yet downloaded in WeChat. Open/play it in WeChat (or trigger via woc_click when no VNC viewer is active), then retry get_video.",
        }
        return [
            TextContent(type="text", text=json.dumps(meta_payload, ensure_ascii=False)),
            ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType="image/jpeg"),
        ]

    return {
        "ok": False,
        "video_status": "not_downloaded",
        "message_id": target_msg.get("id"),
        "error": "Neither .mp4 nor cover thumbnail was found for this video. "
        "Re-export with sync_contact(incremental=False) if exported before video support, "
        "or play the video in WeChat first.",
    }


_SAFE_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_ALLOWED_EMOJI_CDN_SUFFIXES = (".tc.qq.com", ".qpic.cn", ".qlogo.cn", ".weixin.qq.com")
_MAX_CDN_EMOJI_BYTES = 15 * 1024 * 1024
_EMOTICON_DB_CACHE_LOCK = threading.Lock()
_EMOTICON_DB_CACHE: dict[str, Any] = {
    "sig": None,
    "loaded_at": 0.0,
    "store_files": {},
    "non_store": {},
    "captions": {},
}


def _reset_emoticon_cache_locked() -> None:
    """Clear _EMOTICON_DB_CACHE entries in place (caller must hold _EMOTICON_DB_CACHE_LOCK)."""
    _EMOTICON_DB_CACHE["sig"] = None
    _EMOTICON_DB_CACHE["loaded_at"] = 0.0
    _EMOTICON_DB_CACHE["store_files"] = {}
    _EMOTICON_DB_CACHE["non_store"] = {}
    _EMOTICON_DB_CACHE["captions"] = {}


def _evict_emoticon_cache_if_expired(now: float | None = None) -> bool:
    """
    Evict _EMOTICON_DB_CACHE if its entry has exceeded EMOTICON_CACHE_TTL_SEC.
    Returns True if an entry was evicted (and runs gc.collect() outside the lock).
    """
    ts = time.monotonic() if now is None else now
    ttl = max(0.0, float(EMOTICON_CACHE_TTL_SEC))
    evicted = False
    with _EMOTICON_DB_CACHE_LOCK:
        if _EMOTICON_DB_CACHE["sig"] is not None:
            age = ts - float(_EMOTICON_DB_CACHE.get("loaded_at", 0.0))
            if ttl <= 0.0 or age >= ttl:
                _reset_emoticon_cache_locked()
                evicted = True
    if evicted:
        gc.collect()
    return evicted


def _get_wechat_root() -> str:
    override = os.environ.get("WOC_WECHAT_ROOT", "").strip()
    if override:
        return override
    if not os.path.isfile(KEYS_FILE):
        return ""
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            keys = json.load(f)
        wxid_dir_name = keys.get("wxid", "")
        if wxid_dir_name:
            return f"/config/xwechat_files/{wxid_dir_name}"
    except Exception:
        return ""
    return ""


def _get_emoticon_aes_key() -> str:
    override = os.environ.get("WOC_EMOTICON_AES_KEY", "").strip()
    if override:
        return override
    if not os.path.isfile(KEYS_FILE):
        return ""
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            keys = json.load(f)
        return str(keys.get("emoticon_aes_key") or "").strip()
    except Exception:
        return ""


def _load_emoticon_db_index(wechat_root: str) -> dict[str, Any]:
    """
    Lazily decrypt emoticon.db (cached by db+wal mtime/size with TTL eviction) to resolve:
      - store_files: md5 -> {package_id, emoticon_offset, emoticon_size, thumb_offset, thumb_size}
      - non_store: md5 -> {cdn_url, encrypt_url, aes_key, thumb_url, product_id}
      - captions: md5 -> clean caption
    """
    empty = {"store_files": {}, "non_store": {}, "captions": {}}
    now = time.monotonic()
    if not wechat_root or not os.path.isfile(KEYS_FILE):
        _evict_emoticon_cache_if_expired(now=now)
        return empty
    db_root = os.path.join(wechat_root, "db_storage")
    db_file = os.path.join(db_root, "emoticon", "emoticon.db")
    if not os.path.isfile(db_file):
        _evict_emoticon_cache_if_expired(now=now)
        return empty

    def _stat_sig(p: str) -> tuple[int, int]:
        try:
            st = os.stat(p)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    sig = (db_file, _stat_sig(db_file), _stat_sig(db_file + "-wal"))
    ttl = max(0.0, float(EMOTICON_CACHE_TTL_SEC))
    evicted = False
    with _EMOTICON_DB_CACHE_LOCK:
        if _EMOTICON_DB_CACHE["sig"] is not None:
            age = now - float(_EMOTICON_DB_CACHE.get("loaded_at", 0.0))
            if ttl <= 0.0 or age >= ttl:
                _reset_emoticon_cache_locked()
                evicted = True
            elif _EMOTICON_DB_CACHE["sig"] == sig:
                return {
                    "store_files": _EMOTICON_DB_CACHE["store_files"],
                    "non_store": _EMOTICON_DB_CACHE["non_store"],
                    "captions": _EMOTICON_DB_CACHE["captions"],
                }
            else:
                # DB changed; drop stale cache before decrypting refreshed copy
                _reset_emoticon_cache_locked()
                evicted = True
    if evicted:
        gc.collect()

    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            keys = json.load(f)
        emo_key = keys.get("db_keys", {}).get("emoticon/emoticon.db")
        if not emo_key:
            return empty
    except Exception:
        return empty

    store_files: dict[str, dict[str, Any]] = {}
    non_store: dict[str, dict[str, str]] = {}
    captions: dict[str, str] = {}
    work_dir = tempfile.mkdtemp(prefix="woc_mcp_emo_")
    try:
        dec_db = ec.decrypt_db_snapshot(db_root, "emoticon/emoticon.db", emo_key, work_dir)
        captions = ec.load_emoticon_captions(dec_db)
        conn = ec.connect_sqlite_utf8(dec_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "kStoreEmoticonFilesTable" in tables:
                for pkg_id, md5_val, eoff, esz, toff, tsz in conn.execute(
                    "SELECT package_id_, md5_, emoticon_offset_, emoticon_size_, thumb_offset_, thumb_size_ "
                    "FROM kStoreEmoticonFilesTable"
                ):
                    md5l = (md5_val or "").strip().lower()
                    if _SAFE_MD5_RE.match(md5l) and pkg_id:
                        store_files[md5l] = {
                            "package_id": str(pkg_id),
                            "emoticon_offset": int(eoff or 0),
                            "emoticon_size": int(esz or 0),
                            "thumb_offset": int(toff or 0),
                            "thumb_size": int(tsz or 0),
                        }
            if "kNonStoreEmoticonTable" in tables:
                for md5_val, prod, akey, turl, curl, eurl in conn.execute(
                    "SELECT md5, product_id, aes_key, thumb_url, cdn_url, encrypt_url FROM kNonStoreEmoticonTable"
                ):
                    md5l = (md5_val or "").strip().lower()
                    if not _SAFE_MD5_RE.match(md5l):
                        continue
                    entry: dict[str, str] = {}
                    if prod:
                        entry["product_id"] = str(prod).strip()
                    if akey and _SAFE_MD5_RE.match(str(akey).strip()):
                        entry["aes_key"] = str(akey).strip().lower()
                    if turl and str(turl).strip().lower().startswith(("http://", "https://")):
                        entry["thumb_url"] = str(turl).strip()
                    if curl and str(curl).strip().lower().startswith(("http://", "https://")):
                        entry["cdn_url"] = str(curl).strip()
                    if eurl and str(eurl).strip().lower().startswith(("http://", "https://")):
                        entry["encrypt_url"] = str(eurl).strip()
                    if entry:
                        non_store[md5l] = entry
        finally:
            conn.close()
    except Exception:
        return empty
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    loaded_at = time.monotonic()
    with _EMOTICON_DB_CACHE_LOCK:
        if max(0.0, float(EMOTICON_CACHE_TTL_SEC)) > 0.0:
            _EMOTICON_DB_CACHE["sig"] = sig
            _EMOTICON_DB_CACHE["loaded_at"] = loaded_at
            _EMOTICON_DB_CACHE["store_files"] = store_files
            _EMOTICON_DB_CACHE["non_store"] = non_store
            _EMOTICON_DB_CACHE["captions"] = captions
        else:
            _reset_emoticon_cache_locked()
    return {"store_files": store_files, "non_store": non_store, "captions": captions}


def _resolve_live_emoticon_candidates(
    wechat_root: str,
    emo_md5: str,
    emo_ym: str = "",
    emoticon_aes_key: str = "",
    store_entry: dict[str, Any] | None = None,
) -> list[tuple[bytes, str, str]]:
    """
    Locate and decrypt local WeChat 4.1 sticker asset candidates in priority order:
      1. cache/<YYYY-MM>/Emoticon/<md5[:2]>/<md5>  (full asset seen in chat)
      2. business/emoticon/Persist/<md5[:2]>/<md5>  (saved/favorite full asset)
      3. business/emoticon/PersistStore/<pkg_md5[:2]>/<pkg_md5> slice  (store pack full asset)
      4. business/emoticon/Thumb/<md5[:2]>/<md5>.thumb  (static PNG/JPG thumbnail)
      5. business/emoticon/ThumbStore/<pkg_md5[:2]>/<pkg_md5> slice  (store pack PNG thumbnail)
    Returns list of (plain_bytes, fmt, source_label) with strict realpath containment.
    """
    md5l = (emo_md5 or "").strip().lower()
    if not wechat_root or not os.path.isdir(wechat_root) or not _SAFE_MD5_RE.match(md5l):
        return []

    root_real = os.path.realpath(wechat_root)
    prefix = md5l[:2]
    out: list[tuple[bytes, str, str]] = []

    def _try_file(path_cand: str, label: str) -> None:
        rp = os.path.realpath(path_cand)
        if not (rp.startswith(root_real + os.sep) and os.path.isfile(rp)):
            return
        try:
            with open(rp, "rb") as fp:
                raw = fp.read()
        except OSError:
            return
        plain = ec.decrypt_emoticon_bytes(raw, emoticon_aes_key)
        if plain:
            fmt = ec.detect_emoticon_format(plain)
            if fmt:
                out.append((plain, fmt, label))

    # 1. cache/<YYYY-MM>/Emoticon/<prefix>/<md5>
    cache_root = os.path.realpath(os.path.join(root_real, "cache"))
    if cache_root.startswith(root_real + os.sep) and os.path.isdir(cache_root):
        ym_order: list[str] = []
        ym_clean = (emo_ym or "").strip()
        if ym_clean and _SAFE_YM_RE.match(ym_clean):
            ym_order.append(ym_clean)
        try:
            for sub in sorted(os.listdir(cache_root), reverse=True):
                if _SAFE_YM_RE.match(sub) and sub not in ym_order:
                    ym_order.append(sub)
        except OSError:
            pass
        for ym in ym_order:
            cand = os.path.join(cache_root, ym, "Emoticon", prefix, md5l)
            prev_len = len(out)
            _try_file(cand, "cache")
            if len(out) > prev_len:
                break

    # 2. business/emoticon/Persist/<prefix>/<md5>
    emo_base = os.path.join(root_real, "business", "emoticon")
    if not out:
        _try_file(os.path.join(emo_base, "Persist", prefix, md5l), "persist")

    # 3. business/emoticon/PersistStore/<pkg_md5[:2]>/<pkg_md5> slice
    def _try_store(sub_dir: str, off: int, sz: int, label: str) -> None:
        if not store_entry or not store_entry.get("package_id") or sz <= 0 or off < 0:
            return
        pkg_md5 = hashlib.md5(str(store_entry["package_id"]).encode("utf-8")).hexdigest()
        cand = os.path.realpath(os.path.join(emo_base, sub_dir, pkg_md5[:2], pkg_md5))
        if not (cand.startswith(root_real + os.sep) and os.path.isfile(cand)):
            return
        try:
            with open(cand, "rb") as fp:
                raw = fp.read()
        except OSError:
            return
        plain = ec.decrypt_emoticon_bytes(raw, emoticon_aes_key, verify_magic=False)
        if not plain or off + sz > len(plain):
            return
        sliced = plain[off : off + sz]
        fmt = ec.detect_emoticon_format(sliced)
        if fmt:
            out.append((sliced, fmt, label))

    if not out and store_entry:
        _try_store(
            "PersistStore",
            int(store_entry.get("emoticon_offset", 0)),
            int(store_entry.get("emoticon_size", 0)),
            "persist_store",
        )

    # 4. business/emoticon/Thumb/<prefix>/<md5>.thumb (always keep as static fallback!)
    _try_file(os.path.join(emo_base, "Thumb", prefix, f"{md5l}.thumb"), "thumb")

    # 5. business/emoticon/ThumbStore/<pkg_md5[:2]>/<pkg_md5> slice
    if store_entry:
        _try_store(
            "ThumbStore",
            int(store_entry.get("thumb_offset", 0)),
            int(store_entry.get("thumb_size", 0)),
            "thumb_store",
        )

    return out


def _is_allowed_wechat_cdn_url(url: str) -> bool:
    """Strict SSRF guard: only allow official Tencent/WeChat emoticon CDN hosts."""
    s = (url or "").strip()
    if not s:
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host.endswith(suf) for suf in _ALLOWED_EMOJI_CDN_SUFFIXES)


class _SafeWeChatRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed_wechat_cdn_url(newurl):
            raise urllib.error.URLError(f"Blocked redirect to non-WeChat host: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_emoticon_from_cdn(meta: dict[str, str]) -> tuple[bytes | None, str, str]:
    """
    Optional fallback for stickers not yet cached locally on disk.
    Tries cdn_url (plaintext), then encrypt_url (AES-128-CBC with xml/db aes_key), then thumb_url.
    """
    if not meta:
        return None, "", ""
    opener = urllib.request.build_opener(_SafeWeChatRedirectHandler())
    aes_key = (meta.get("aes_key") or "").strip().lower()

    attempts = [
        ("cdn", meta.get("cdn_url", ""), False),
        ("cdn_encrypt", meta.get("encrypt_url", ""), True),
        ("cdn_thumb", meta.get("thumb_url", ""), False),
    ]
    for label, url, is_enc in attempts:
        if not _is_allowed_wechat_cdn_url(url):
            continue
        if is_enc and not _SAFE_MD5_RE.match(aes_key):
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MicroMessenger Client"})
            with opener.open(req, timeout=10) as resp:
                body = resp.read(_MAX_CDN_EMOJI_BYTES + 1)
            if not body or len(body) > _MAX_CDN_EMOJI_BYTES:
                continue
            plain = ec.decrypt_emoticon_bytes(body, aes_key) if is_enc else body
            if not plain:
                continue
            fmt = ec.detect_emoticon_format(plain)
            if fmt:
                return plain, fmt, label
        except Exception:
            continue
    return None, "", ""


def _compute_emoji_frame_indices(total_frames: int, requested: int | None) -> list[int]:
    total = max(1, int(total_frames or 1))
    if requested is not None:
        target = max(1, min(int(requested), 6, total))
    else:
        target = 1 if total <= 1 else min(3, total)
    if target <= 1 or total <= 1:
        return [0]
    raw = [round(i * (total - 1) / (target - 1)) for i in range(target)]
    dedup: list[int] = []
    for idx in raw:
        idx = max(0, min(total - 1, idx))
        if idx not in dedup:
            dedup.append(idx)
    return dedup


def _probe_media_stream(path: str, input_fmt: str = "") -> dict[str, Any]:
    info: dict[str, Any] = {"width": None, "height": None, "total_frames": 1}
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0"]
    if input_fmt:
        cmd.extend(["-f", input_fmt])
    cmd.extend(
        [
            "-show_entries",
            "stream=width,height,nb_read_frames,nb_frames",
            "-count_frames",
            "-of",
            "json",
            path,
        ]
    )
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=15)
        data = json.loads(out)
        streams = data.get("streams") or []
        if streams:
            st = streams[0]
            if st.get("width"):
                info["width"] = int(st["width"])
            if st.get("height"):
                info["height"] = int(st["height"])
            for fk in ("nb_read_frames", "nb_frames"):
                v = st.get(fk)
                if v and str(v).isdigit() and int(v) > 0:
                    info["total_frames"] = int(v)
                    break
    except Exception:
        pass
    return info


def _render_emoticon_frames(
    raw_bytes: bytes,
    fmt: str,
    frames: int | None = None,
    max_width: int = 512,
) -> tuple[list[tuple[bytes, str]], dict[str, Any]]:
    """
    Decode a decrypted sticker (png/jpg/webp/gif/wxgf) into one or more MCP-ready
    (image_bytes, mime_type) pairs plus rendering metadata.
    """
    mw = max(64, min(int(max_width), 1024))
    mime_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}

    # Fast path for static PNG / JPG / WEBP
    if fmt in ("png", "jpg", "webp"):
        with tempfile.TemporaryDirectory(prefix="woc_emo_static_") as tmp:
            src = os.path.join(tmp, f"in.{fmt}")
            with open(src, "wb") as fp:
                fp.write(raw_bytes)
            probe = _probe_media_stream(src)
            w, h = probe["width"], probe["height"]
            if w and w > mw:
                out_ext = "jpg" if fmt == "jpg" else "png"
                out_p = os.path.join(tmp, f"out.{out_ext}")
                cmd = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    src,
                    "-vf",
                    f"scale='min({mw},iw)':-2",
                    "-frames:v",
                    "1",
                    out_p,
                ]
                r = subprocess.run(cmd, capture_output=True, timeout=15)
                if r.returncode == 0 and os.path.isfile(out_p) and os.path.getsize(out_p) > 0:
                    with open(out_p, "rb") as of:
                        scaled = of.read()
                    return [(scaled, mime_map[out_ext])], {
                        "width": w,
                        "height": h,
                        "is_animated": False,
                        "total_frames": 1,
                        "frame_indices": [0],
                    }
            return [(raw_bytes, mime_map[fmt])], {
                "width": w,
                "height": h,
                "is_animated": False,
                "total_frames": 1,
                "frame_indices": [0],
            }

    # Animated / HEVC stickers: GIF and WXGF
    with tempfile.TemporaryDirectory(prefix="woc_emo_dec_") as tmp:
        alpha_p: str | None = None
        input_fmt = ""
        if fmt == "gif":
            color_p = os.path.join(tmp, "in.gif")
            with open(color_p, "wb") as fp:
                fp.write(raw_bytes)
        elif fmt == "wxgf":
            streams = ec.split_wxgf_hevc_streams(raw_bytes)
            if not streams:
                return [], {}
            input_fmt = "hevc"
            color_p = os.path.join(tmp, "color.hevc")
            with open(color_p, "wb") as fp:
                fp.write(streams[-1])
            if len(streams) >= 2:
                alpha_p = os.path.join(tmp, "alpha.hevc")
                with open(alpha_p, "wb") as fp:
                    fp.write(streams[0])
        else:
            return [], {}

        probe = _probe_media_stream(color_p, input_fmt=input_fmt)
        total_frames = max(1, int(probe.get("total_frames") or 1))
        indices = _compute_emoji_frame_indices(total_frames, frames)
        select_expr = "+".join(f"eq(n\\,{idx})" for idx in indices)
        scale_expr = f"scale='min({mw},iw)':-2"

        def _collect_pngs(prefix_name: str) -> list[tuple[bytes, str]]:
            outs = sorted(f for f in os.listdir(tmp) if f.startswith(prefix_name) and f.endswith(".png"))
            res: list[tuple[bytes, str]] = []
            for fn in outs:
                fp = os.path.join(tmp, fn)
                if os.path.getsize(fp) > 0:
                    with open(fp, "rb") as fobj:
                        res.append((fobj.read(), "image/png"))
            return res

        rendered: list[tuple[bytes, str]] = []
        # 1. If dual-stream WXGF (alpha + color), try alphamerge first
        if alpha_p is not None:
            out_pat = os.path.join(tmp, "rgba_%02d.png")
            fc = f"[1:v]format=rgba[c];[0:v]format=gray[a];[c][a]alphamerge,select='{select_expr}',{scale_expr}"
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "hevc",
                "-i",
                alpha_p,
                "-f",
                "hevc",
                "-i",
                color_p,
                "-filter_complex",
                fc,
                "-vsync",
                "0",
                out_pat,
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=20)
                if r.returncode == 0:
                    rendered = _collect_pngs("rgba_")
            except Exception:
                rendered = []

        # 2. Standard single-stream render (GIF, single-stream WXGF, or alpha fallback)
        if not rendered:
            out_pat = os.path.join(tmp, "frame_%02d.png")
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            if input_fmt:
                cmd.extend(["-f", input_fmt])
            cmd.extend(
                [
                    "-i",
                    color_p,
                    "-vf",
                    f"select='{select_expr}',{scale_expr}",
                    "-vsync",
                    "0",
                    out_pat,
                ]
            )
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=20)
                if r.returncode == 0:
                    rendered = _collect_pngs("frame_")
            except Exception:
                rendered = []

        # 3. Last-resort first-frame fallback if select expression returned 0 frames
        if not rendered:
            out_one = os.path.join(tmp, "first_01.png")
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            if input_fmt:
                cmd.extend(["-f", input_fmt])
            cmd.extend(["-i", color_p, "-vf", scale_expr, "-frames:v", "1", out_one])
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=20)
                if r.returncode == 0:
                    rendered = _collect_pngs("first_")
                    if rendered:
                        indices = [0]
            except Exception:
                rendered = []

        if not rendered:
            return [], {}
        return rendered, {
            "width": probe.get("width"),
            "height": probe.get("height"),
            "is_animated": total_frames > 1,
            "total_frames": total_frames,
            "frame_indices": indices[: len(rendered)],
        }


def _find_target_emoji_msg(
    msg_path: str,
    message_id: int | None = None,
    req_md5: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Stream messages.jsonl in O(1) RAM and return (target_msg, last_emoji_msg) with last-match-wins semantics."""
    target_msg: dict[str, Any] | None = None
    last_emoji_msg: dict[str, Any] | None = None
    target_id = int(message_id) if message_id is not None else None
    md5_clean = (req_md5 or "").strip().lower()

    with open(msg_path, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            m = json.loads(line)
            if m.get("type") == "emoji":
                last_emoji_msg = m
                if target_id is not None and m.get("id") == target_id:
                    target_msg = m
                elif md5_clean and (m.get("emoji_md5") or "").strip().lower() == md5_clean:
                    target_msg = m
    return target_msg, last_emoji_msg


@mcp.tool()
def get_emoji(
    contact: str = "",
    message_id: int | None = None,
    emoji_md5: str = "",
    frames: int | None = None,
    max_width: int = 512,
    allow_cdn_fallback: bool = True,
) -> list[TextContent | ImageContent] | dict[str, Any]:
    """
    Inspect a WeChat sticker/emoji (type=47) natively as MCP ImageContent blocks plus JSON metadata.
    Decrypts WeChat 4.1's local AES-128-CBC emoticon cache (cache/*/Emoticon, business/emoticon/Persist,
    Thumb, PersistStore, ThumbStore) on the fly and decodes WXGF (HEVC) / animated GIF stickers into
    crisp PNG keyframes (1 frame for static, up to 3 evenly spaced frames by default for animated stickers).
    If a sticker is not yet cached locally on disk and allow_cdn_fallback=True, falls back to official
    Tencent CDN URLs recorded in emoji_meta.json or emoticon.db.
    Provide either (contact + optional message_id/emoji_md5) or a bare 32-hex emoji_md5.
    If contact is provided with neither message_id nor emoji_md5, inspects the latest emoji for that contact.
    """
    req_md5 = (emoji_md5 or "").strip().lower()
    if req_md5 and not _SAFE_MD5_RE.match(req_md5):
        return {"ok": False, "error": f"Invalid emoji_md5 '{emoji_md5}' (expected 32-char hex MD5)"}

    target_msg: dict[str, Any] | None = None
    bundle_emoji_meta: dict[str, dict[str, str]] = {}
    contact_clean = ec.normalize_unicode_text(contact or "").strip()

    if contact_clean:
        info, err = _resolve_exported_bundle(contact_clean)
        if err or not info:
            return {"ok": False, "error": err}
        bundle_real = os.path.realpath(info["bundle_dir"])
        msg_path = os.path.join(bundle_real, "messages.jsonl")
        if not os.path.isfile(msg_path):
            return {"ok": False, "error": "messages.jsonl not found"}

        emeta_path = os.path.join(bundle_real, "emoji_meta.json")
        if os.path.isfile(emeta_path):
            try:
                with open(emeta_path, "r", encoding="utf-8") as ef:
                    loaded_em = json.load(ef)
                if isinstance(loaded_em, dict):
                    bundle_emoji_meta = loaded_em
            except Exception:
                pass

        target_msg, last_emoji_msg = _find_target_emoji_msg(msg_path, message_id=message_id, req_md5=req_md5)

        if target_msg is None:
            if message_id is not None:
                return {
                    "ok": False,
                    "error": f"No exported emoji message matched message_id={message_id} for contact '{contact_clean}'.",
                }
            if not req_md5:
                if last_emoji_msg is None:
                    return {"ok": False, "error": f"No emoji messages found for contact '{contact_clean}'."}
                target_msg = last_emoji_msg
    elif not req_md5:
        return {"ok": False, "error": "Provide either contact or a 32-char hex emoji_md5."}

    resolved_md5 = ((target_msg.get("emoji_md5") if target_msg else "") or req_md5).strip().lower()
    if not _SAFE_MD5_RE.match(resolved_md5):
        return {
            "ok": False,
            "error": "Target emoji message has no valid 32-char hex emoji_md5.",
        }

    emo_ym = str(target_msg["timestamp"])[:7] if (target_msg and target_msg.get("timestamp")) else ""
    wechat_root = _get_wechat_root()
    emo_aes_key = _get_emoticon_aes_key()
    db_index = _load_emoticon_db_index(wechat_root)
    store_entry = db_index["store_files"].get(resolved_md5)

    # 1. Try local WeChat cache / business/emoticon first (full assets -> static thumbnails)
    candidates = _resolve_live_emoticon_candidates(
        wechat_root=wechat_root,
        emo_md5=resolved_md5,
        emo_ym=emo_ym,
        emoticon_aes_key=emo_aes_key,
        store_entry=store_entry,
    )

    rendered_imgs: list[tuple[bytes, str]] = []
    render_meta: dict[str, Any] = {}
    used_fmt = ""
    used_source = ""
    for plain_bytes, fmt, src_label in candidates:
        imgs, rmeta = _render_emoticon_frames(plain_bytes, fmt, frames=frames, max_width=max_width)
        if imgs:
            rendered_imgs = imgs
            render_meta = rmeta
            used_fmt = fmt
            used_source = src_label
            break

    # 2. Optional CDN fallback when sticker is not yet cached locally on disk
    if not rendered_imgs and allow_cdn_fallback:
        merged_cdn_meta: dict[str, str] = {}
        if resolved_md5 in db_index["non_store"]:
            merged_cdn_meta.update(db_index["non_store"][resolved_md5])
        if resolved_md5 in bundle_emoji_meta and isinstance(bundle_emoji_meta[resolved_md5], dict):
            for fk, fv in bundle_emoji_meta[resolved_md5].items():
                if fv and not merged_cdn_meta.get(fk):
                    merged_cdn_meta[fk] = str(fv)
        if merged_cdn_meta:
            cdn_bytes, cdn_fmt, cdn_src = _fetch_emoticon_from_cdn(merged_cdn_meta)
            if cdn_bytes and cdn_fmt:
                imgs, rmeta = _render_emoticon_frames(cdn_bytes, cdn_fmt, frames=frames, max_width=max_width)
                if imgs:
                    rendered_imgs = imgs
                    render_meta = rmeta
                    used_fmt = cdn_fmt
                    used_source = cdn_src

    if not rendered_imgs:
        hint = (
            "Run ./extract_dat_key.sh to extract emoticon_aes_key into keys.json"
            if not emo_aes_key
            else "Sticker is not in local WeChat cache yet; re-export with sync_contact(incremental=False) "
            "to capture CDN metadata in emoji_meta.json, or view the sticker in WeChat first."
        )
        return {
            "ok": False,
            "emoji_md5": resolved_md5,
            "message_id": target_msg.get("id") if target_msg else None,
            "error": f"Could not resolve or decode sticker {resolved_md5}. {hint}",
        }

    caption = ""
    if target_msg:
        caption = str(target_msg.get("content") or "")
    if (not caption or caption == "[表情]") and resolved_md5 in db_index["captions"]:
        caption = f"[表情] {db_index['captions'][resolved_md5]}"

    meta_payload: dict[str, Any] = {
        "ok": True,
        "emoji_md5": resolved_md5,
        "source": used_source,
        "format": used_fmt,
        "is_animated": bool(render_meta.get("is_animated", False)),
        "total_frames": int(render_meta.get("total_frames", len(rendered_imgs))),
        "frames_returned": len(rendered_imgs),
        "frame_indices": render_meta.get("frame_indices", [0]),
        "width": render_meta.get("width"),
        "height": render_meta.get("height"),
    }
    if target_msg:
        meta_payload["message_id"] = target_msg.get("id")
        meta_payload["timestamp"] = target_msg.get("timestamp")
        meta_payload["sender_name"] = target_msg.get("sender_name")
    if caption:
        meta_payload["content"] = caption

    blocks: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(meta_payload, ensure_ascii=False))
    ]
    for img_bytes, mime in rendered_imgs:
        blocks.append(
            ImageContent(type="image", data=base64.b64encode(img_bytes).decode("ascii"), mimeType=mime)
        )
    return blocks


if __name__ == "__main__":
    print(f"[*] Starting woc-chat-mcp on http://{HOST}:{PORT}/mcp (stateless_http=True)", flush=True)
    run_kwargs: dict[str, Any] = {
        "host": HOST,
        "port": PORT,
        "stateless_http": True,
    }
    if _SECURITY is not None:
        run_kwargs["transport_security"] = _SECURITY
    mcp.run(transport="streamable-http", **run_kwargs)
