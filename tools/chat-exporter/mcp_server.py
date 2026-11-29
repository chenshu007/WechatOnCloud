#!/usr/bin/env python3
"""
woc-chat-mcp: Read-only Streamable HTTP MCP Server for NAS WOC WeChat 4.1.x chat analysis.
Exposes 6 tools:
  - list_contacts
  - sync_contact
  - read_messages
  - search_messages
  - get_image
  - get_video
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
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


@mcp.tool()
def list_contacts(keyword: str = "", limit: int = 50) -> dict[str, Any]:
    """
    Search or list WeChat contacts/groups that have chat messages.
    Returns remark, nick_name, display_name, wxid, message_count, exported status, and last_exported_at.
    """
    limit = max(1, min(int(limit), 200))
    kw = ec.normalize_unicode_text(keyword or "").strip().lower()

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
            contacts = ec.load_contacts(contact_db)

            msg_rels = sorted(r for r in keys["db_keys"] if re.match(r"^message/message_\d+\.db$", r))
            table_counts: dict[str, int] = {}
            for r in msg_rels:
                mdb = ec.decrypt_db_snapshot(db_root, r, keys["db_keys"][r], work_dir)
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
            shutil.rmtree(work_dir, ignore_errors=True)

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

    matched = []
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
            matched.append(obj)

    total = len(matched)
    page = matched[offset : offset + limit]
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

    all_msgs = []
    with open(fpath, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if line:
                all_msgs.append(json.loads(line))

    kwl = kw.lower()
    hits = []
    for idx, msg in enumerate(all_msgs):
        fields = [
            str(msg.get("content", "")),
            str(msg.get("transcript", "")),
            str(msg.get("quote", {}).get("content", "") if isinstance(msg.get("quote"), dict) else ""),
            str(msg.get("meta", {}).get("title", "") if isinstance(msg.get("meta"), dict) else ""),
            str(msg.get("meta", {}).get("description", "") if isinstance(msg.get("meta"), dict) else ""),
        ]
        if any(kwl in fld.lower() for fld in fields):
            hits.append(
                {
                    "index": idx,
                    "message": msg,
                    "context_before": all_msgs[max(0, idx - 2) : idx],
                    "context_after": all_msgs[idx + 1 : min(len(all_msgs), idx + 3)],
                }
            )
            if len(hits) >= limit:
                break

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

    target_msg: dict[str, Any] | None = None
    video_msgs: list[dict[str, Any]] = []
    with open(msg_path, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            m = json.loads(line)
            if m.get("type") == "video":
                video_msgs.append(m)
                if message_id is not None and m.get("id") == int(message_id):
                    target_msg = m
                elif video_key and (
                    m.get("video_key") == video_key.strip() or m.get("video_md5") == video_key.strip().lower()
                ):
                    target_msg = m

    if target_msg is None:
        if message_id is not None or video_key.strip():
            return {
                "ok": False,
                "error": f"No exported video message matched message_id={message_id}, video_key='{video_key}'. "
                "Call sync_contact(incremental=False) if this video was exported before video metadata support.",
            }
        if not video_msgs:
            return {"ok": False, "error": f"No video messages found for contact '{contact}'."}
        target_msg = video_msgs[-1]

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
