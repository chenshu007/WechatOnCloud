#!/usr/bin/env python3
"""
Manual, read-only, specified-contact WeChat 4.1.x chat exporter for AI Agent analysis.
Supports full export, --incremental (single contact), and --incremental-all (all existing contacts).
Outputs self-contained contact bundle:
  /output/<safe_name>_<short_id>/
    messages.jsonl
    latest_delta.jsonl   (in incremental mode: only newly appended messages)
    images/
    manifest.json
Directory permissions: 750, file permissions: 640, owner: EXPORT_UID:EXPORT_GID (default 1000:10).
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Any

try:
    import pilk
except ImportError:  # pragma: no cover - optional in host unit-test env
    pilk = None

try:
    import zstandard

    ZSTD = zstandard.ZstdDecompressor()
except ImportError:  # pragma: no cover - optional in host unit-test env
    zstandard = None
    ZSTD = None

try:
    from Crypto.Cipher import AES
except ImportError:  # pragma: no cover - optional in host unit-test env
    AES = None

TZ_SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))

# Official Unicode EmojiSources.txt mapping for legacy WeChat / SoftBank PUA emojis (U+E001..U+E537)
_SOFTBANK_PUA_SPEC = (
    "e001:1f466,e002:1f467,e003:1f48b,e004:1f468,e005:1f469,e006:1f455,e007:1f45f,e008:1f4f7,e009:260"
    "e,e00a:1f4f1,e00b:1f4e0,e00c:1f4bb,e00d:1f44a,e00e:1f44d,e00f:261d,e010:270a,e011:270c,e012:270b"
    ",e013:1f3bf,e014:26f3,e015:1f3be,e016:26be,e017:1f3c4,e018:26bd,e019:1f41f,e01a:1f434,e01b:1f697"
    ",e01c:26f5,e01d:2708,e01e:1f683,e01f:1f685,e020:2753,e021:2757,e022:2764,e023:1f494,e024:1f550,e"
    "025:1f551,e026:1f552,e027:1f553,e028:1f554,e029:1f555,e02a:1f556,e02b:1f557,e02c:1f558,e02d:1f55"
    "9,e02e:1f55a,e02f:1f55b,e030:1f338,e031:1f531,e032:1f339,e033:1f384,e034:1f48d,e035:1f48e,e036:1"
    "f3e0,e037:26ea,e038:1f3e2,e039:1f689,e03a:26fd,e03b:1f5fb,e03c:1f3a4,e03d:1f3a5,e03e:1f3b5,e03f:"
    "1f511,e040:1f3b7,e041:1f3b8,e042:1f3ba,e043:1f374,e044:1f378,e045:2615,e046:1f370,e047:1f37a,e04"
    "8:26c4,e049:2601,e04a:2600,e04b:2614,e04c:1f319,e04d:1f304,e04e:1f47c,e04f:1f431,e050:1f42f,e051"
    ":1f43b,e052:1f436,e053:1f42d,e054:1f433,e055:1f427,e056:1f60a,e057:1f603,e058:1f61e,e059:1f620,e"
    "05a:1f4a9,e101:1f4eb,e102:1f4ee,e103:1f4e9,e104:1f4f2,e105:1f61c,e106:1f60d,e107:1f631,e108:1f61"
    "3,e109:1f435,e10a:1f419,e10b:1f437,e10c:1f47d,e10d:1f680,e10e:1f451,e10f:1f4a1,e110:1f340,e111:1"
    "f48f,e112:1f381,e113:1f52b,e114:1f50d,e115:1f3c3,e116:1f528,e117:1f386,e118:1f341,e119:1f342,e11"
    "a:1f47f,e11b:1f47b,e11c:1f480,e11d:1f525,e11e:1f4bc,e11f:1f4ba,e120:1f354,e121:26f2,e122:26fa,e1"
    "23:2668,e124:1f3a1,e125:1f3ab,e126:1f4bf,e127:1f4c0,e128:1f4fb,e129:1f4fc,e12a:1f4fa,e12b:1f47e,"
    "e12c:303d,e12d:1f004,e12e:1f19a,e12f:1f4b0,e130:1f3af,e131:1f3c6,e132:1f3c1,e133:1f3b0,e134:1f40"
    "e,e135:1f6a4,e136:1f6b2,e137:1f6a7,e138:1f6b9,e139:1f6ba,e13a:1f6bc,e13b:1f489,e13c:1f4a4,e13d:2"
    "6a1,e13e:1f460,e13f:1f6c0,e140:1f6bd,e141:1f50a,e142:1f4e2,e143:1f38c,e144:1f512,e145:1f513,e146"
    ":1f306,e147:1f373,e148:1f4d6,e149:1f4b1,e14a:1f4b9,e14b:1f4e1,e14c:1f4aa,e14d:1f3e6,e14e:1f6a5,e"
    "14f:1f17f,e150:1f68f,e151:1f6bb,e152:1f46e,e153:1f3e3,e154:1f3e7,e155:1f3e5,e156:1f3ea,e157:1f3e"
    "b,e158:1f3e8,e159:1f68c,e15a:1f695,e201:1f6b6,e202:1f6a2,e203:1f201,e204:1f49f,e205:2734,e206:27"
    "33,e207:1f51e,e208:1f6ad,e209:1f530,e20a:267f,e20b:1f4f6,e20c:2665,e20d:2666,e20e:2660,e20f:2663"
    ",e210:0023+20e3,e212:1f195,e213:1f199,e214:1f192,e215:1f236,e216:1f21a,e217:1f237,e218:1f238,e21"
    "9:1f534,e21a:1f532,e21b:1f533,e21c:0031+20e3,e21d:0032+20e3,e21e:0033+20e3,e21f:0034+20e3,e220:0"
    "035+20e3,e221:0036+20e3,e222:0037+20e3,e223:0038+20e3,e224:0039+20e3,e225:0030+20e3,e226:1f250,e"
    "227:1f239,e228:1f202,e229:1f194,e22a:1f235,e22b:1f233,e22c:1f22f,e22d:1f23a,e22e:1f446,e22f:1f44"
    "7,e230:1f448,e231:1f449,e232:2b06,e233:2b07,e234:27a1,e235:2b05,e236:2197,e237:2196,e238:2198,e2"
    "39:2199,e23a:25b6,e23b:25c0,e23c:23e9,e23d:23ea,e23e:1f52f,e23f:2648,e240:2649,e241:264a,e242:26"
    "4b,e243:264c,e244:264d,e245:264e,e246:264f,e247:2650,e248:2651,e249:2652,e24a:2653,e24b:26ce,e24"
    "c:1f51d,e24d:1f197,e24e:00a9,e24f:00ae,e250:1f4f3,e251:1f4f4,e252:26a0,e253:1f481,e301:1f4dd,e30"
    "2:1f454,e303:1f33a,e304:1f337,e305:1f33b,e306:1f490,e307:1f334,e308:1f335,e309:1f6be,e30a:1f3a7,"
    "e30b:1f376,e30c:1f37b,e30d:3297,e30e:1f6ac,e30f:1f48a,e310:1f388,e311:1f4a3,e312:1f389,e313:2702"
    ",e314:1f380,e315:3299,e316:1f4bd,e317:1f4e3,e318:1f452,e319:1f457,e31a:1f461,e31b:1f462,e31c:1f4"
    "84,e31d:1f485,e31e:1f486,e31f:1f487,e320:1f488,e321:1f458,e322:1f459,e323:1f45c,e324:1f3ac,e325:"
    "1f514,e326:1f3b6,e327:1f493,e328:1f497,e329:1f498,e32a:1f499,e32b:1f49a,e32c:1f49b,e32d:1f49c,e3"
    "2e:2728,e32f:2b50,e330:1f4a8,e331:1f4a6,e332:2b55,e333:274c,e334:1f4a2,e335:1f31f,e336:2754,e337"
    ":2755,e338:1f375,e339:1f35e,e33a:1f366,e33b:1f35f,e33c:1f361,e33d:1f358,e33e:1f35a,e33f:1f35d,e3"
    "40:1f35c,e341:1f35b,e342:1f359,e343:1f362,e344:1f363,e345:1f34e,e346:1f34a,e347:1f353,e348:1f349"
    ",e349:1f345,e34a:1f346,e34b:1f382,e34c:1f371,e34d:1f372,e401:1f625,e402:1f60f,e403:1f614,e404:1f"
    "601,e405:1f609,e406:1f623,e407:1f616,e408:1f62a,e409:1f61d,e40a:1f60c,e40b:1f628,e40c:1f637,e40d"
    ":1f633,e40e:1f612,e40f:1f630,e410:1f632,e411:1f62d,e412:1f602,e413:1f622,e414:263a,e415:1f604,e4"
    "16:1f621,e417:1f61a,e418:1f618,e419:1f440,e41a:1f443,e41b:1f442,e41c:1f444,e41d:1f64f,e41e:1f44b"
    ",e41f:1f44f,e420:1f44c,e421:1f44e,e422:1f450,e423:1f645,e424:1f646,e425:1f491,e426:1f647,e427:1f"
    "64c,e428:1f46b,e429:1f46f,e42a:1f3c0,e42b:1f3c8,e42c:1f3b1,e42d:1f3ca,e42e:1f699,e42f:1f69a,e430"
    ":1f692,e431:1f691,e432:1f693,e433:1f3a2,e434:1f687,e435:1f684,e436:1f38d,e437:1f49d,e438:1f38e,e"
    "439:1f393,e43a:1f392,e43b:1f38f,e43c:1f302,e43d:1f492,e43e:1f30a,e43f:1f367,e440:1f387,e441:1f41"
    "a,e442:1f390,e443:1f300,e444:1f33e,e445:1f383,e446:1f391,e447:1f343,e448:1f385,e449:1f305,e44a:1"
    "f307,e44b:1f303,e44c:1f308,e501:1f3e9,e502:1f3a8,e503:1f3a9,e504:1f3ec,e505:1f3ef,e506:1f3f0,e50"
    "7:1f3a6,e508:1f3ed,e509:1f5fc,e50b:1f1ef+1f1f5,e50c:1f1fa+1f1f8,e50d:1f1eb+1f1f7,e50e:1f1e9+1f1e"
    "a,e50f:1f1ee+1f1f9,e510:1f1ec+1f1e7,e511:1f1ea+1f1f8,e512:1f1f7+1f1fa,e513:1f1e8+1f1f3,e514:1f1f"
    "0+1f1f7,e515:1f471,e516:1f472,e517:1f473,e518:1f474,e519:1f475,e51a:1f476,e51b:1f477,e51c:1f478,"
    "e51d:1f5fd,e51e:1f482,e51f:1f483,e520:1f42c,e521:1f426,e522:1f420,e523:1f424,e524:1f439,e525:1f4"
    "1b,e526:1f418,e527:1f428,e528:1f412,e529:1f411,e52a:1f43a,e52b:1f42e,e52c:1f430,e52d:1f40d,e52e:"
    "1f414,e52f:1f417,e530:1f42b,e531:1f438,e532:1f170,e533:1f171,e534:1f18e,e535:1f17e,e536:1f463,e5"
    "37:2122"
)

_SOFTBANK_PUA_TRANS = str.maketrans(
    {
        int(k, 16): "".join(chr(int(cp, 16)) for cp in v.split("+"))
        for item in _SOFTBANK_PUA_SPEC.split(",")
        for k, v in (item.split(":"),)
    }
)

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def get_owner_ids() -> tuple[int, int]:
    return int(os.environ.get("EXPORT_UID", "1000")), int(os.environ.get("EXPORT_GID", "10"))


def apply_perms(path: str, is_dir: bool = False) -> None:
    uid, gid = get_owner_ids()
    try:
        os.chown(path, uid, gid)
    except PermissionError:
        pass
    os.chmod(path, 0o750 if is_dir else 0o640)


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    apply_perms(path, is_dir=True)


# ---------------------------------------------------------------------------
# UTF-8 / Emoji / Account WXID Normalization
# ---------------------------------------------------------------------------


def decode_utf8_bytes(data: bytes | bytearray) -> str:
    """
    Decode bytes as UTF-8 (full 4-byte supplementary plane / utf8mb4 support),
    automatically recombining CESU-8 / UTF-16 surrogate pairs before replacing invalid bytes.
    """
    b = bytes(data)
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        s = b.decode("utf-8", errors="surrogatepass")
        return s.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="replace")
    except Exception:
        return b.decode("utf-8", errors="replace")


def normalize_unicode_text(text: str | None) -> str:
    """
    Ensure valid UTF-8 string (no lone surrogates) and convert legacy WeChat/SoftBank
    PUA emoji code points (U+E001..U+E537) into standard 4-byte UTF-8 emojis.
    """
    if not text:
        return ""
    s = text
    if _SURROGATE_RE.search(s):
        s = s.encode("utf-16", errors="surrogatepass").decode("utf-16", errors="replace")
    return s.translate(_SOFTBANK_PUA_TRANS)


def connect_sqlite_utf8(db_path: str) -> sqlite3.Connection:
    """Open SQLite database with surrogate-safe, 4-byte UTF-8 text_factory."""
    conn = sqlite3.connect(db_path)
    conn.text_factory = lambda b: normalize_unicode_text(decode_utf8_bytes(b))
    return conn


def collapse_whitespace(text: str | None) -> str:
    """Normalize Unicode text, collapse runs of whitespace/newlines/tabs to single spaces, and strip."""
    if not text:
        return ""
    s = normalize_unicode_text(text)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_wxid(raw_wxid: str | None) -> str:
    """
    Strip WeChat 4.x xwechat_files account instance suffix (`_<4-hex>`, e.g. `wxid_xxx_a1b2` -> `wxid_xxx`).
    Leaves pure `wxid_xxx` (single underscore) untouched.
    """
    s = (raw_wxid or "").strip()
    if not s:
        return ""
    if s.startswith("wxid_"):
        m = re.match(r"^(wxid_.+)_[0-9a-fA-F]{4}$", s)
        return m.group(1) if m else s
    m = re.match(r"^(.+)_[0-9a-fA-F]{4}$", s)
    return m.group(1) if m else s


def resolve_account_wxid(
    raw_wxid: str | None,
    contacts: dict[str, Any] | None = None,
    known_users: set[str] | None = None,
) -> str:
    """
    Resolve canonical pure account wxid by checking contact.db / Name2Id entries first,
    then stripping the `_[0-9a-f]{4}` xwechat instance suffix.
    """
    s = (raw_wxid or "").strip()
    if not s:
        return ""
    pool: set[str] = set()
    if contacts:
        pool.update(u for u in contacts.keys() if u)
    if known_users:
        pool.update(u for u in known_users if u)

    if pool and s in pool:
        return s
    stripped = normalize_wxid(s)
    if pool and stripped in pool:
        return stripped
    if pool:
        prefix_hits = [u for u in pool if s.startswith(u + "_")]
        if len(prefix_hits) == 1:
            return prefix_hits[0]
    return stripped


def is_self_sender(sender_wxid: str | None, account_wxid: str | None, raw_account_wxid: str | None = "") -> bool:
    """Return True if sender_wxid matches the current account wxid (pure or with instance suffix)."""
    sender = (sender_wxid or "").strip()
    if not sender:
        return False
    targets = {
        x
        for x in (
            (account_wxid or "").strip(),
            (raw_account_wxid or "").strip(),
            normalize_wxid(account_wxid),
            normalize_wxid(raw_account_wxid),
        )
        if x
    }
    if not targets:
        return False
    return sender in targets or normalize_wxid(sender) in targets


# ---------------------------------------------------------------------------
# Database Snapshot & Field Decompression
# ---------------------------------------------------------------------------


def decrypt_db_snapshot(db_root: str, rel_path: str, key_hex: str, work_dir: str) -> str:
    src = os.path.join(db_root, rel_path)
    if not os.path.exists(src):
        return ""
    safe_base = rel_path.replace("/", "__")
    snap_dir = os.path.join(work_dir, "snap")
    plain_dir = os.path.join(work_dir, "plain")
    os.makedirs(snap_dir, exist_ok=True)
    os.makedirs(plain_dir, exist_ok=True)

    dst_snap = os.path.join(snap_dir, safe_base)
    try:
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(src + ext):
                shutil.copy2(src + ext, dst_snap + ext)

        with open(dst_snap, "rb") as f:
            salt_hex = f.read(16).hex()
        dst_plain = os.path.join(plain_dir, safe_base)
        sql = (
            f'PRAGMA key = "x\'{key_hex}{salt_hex}\'";\n'
            "PRAGMA cipher_compatibility = 4;\n"
            f"ATTACH DATABASE '{dst_plain}' AS plaintext KEY '';\n"
            "SELECT sqlcipher_export('plaintext');\n"
            "DETACH DATABASE plaintext;\n"
        )
        proc = subprocess.run(
            ["sqlcipher", dst_snap],
            input=sql,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        if proc.returncode != 0 or not os.path.exists(dst_plain):
            raise RuntimeError(f"Failed to decrypt {rel_path}: {proc.stderr.strip()}")
        return dst_plain
    finally:
        for ext in ("", "-wal", "-shm"):
            snap_file = dst_snap + ext
            if os.path.exists(snap_file):
                try:
                    os.remove(snap_file)
                except OSError:
                    pass


def decompress_field(val: Any, ct_flag: int | None) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return normalize_unicode_text(val)
    if isinstance(val, (bytes, bytearray)):
        raw = bytes(val)
        if ct_flag == 4 and ZSTD is not None:
            try:
                raw = ZSTD.decompress(raw)
            except Exception:
                pass
        # Strip trailing NUL bytes sometimes present in WCDB blobs
        raw = raw.rstrip(b"\x00")
        return normalize_unicode_text(decode_utf8_bytes(raw))
    return normalize_unicode_text(str(val))


# ---------------------------------------------------------------------------
# Image Decryption
# ---------------------------------------------------------------------------


def detect_img_ext(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


def detect_emoticon_format(data: bytes) -> str:
    """Detect decoded WeChat sticker container format: png, jpg, gif, webp, wxgf, or ''."""
    if not data or len(data) < 4:
        return ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"wxgf"):
        return "wxgf"
    return ""


def decrypt_emoticon_bytes(data: bytes, aes_key_hex: str | None, verify_magic: bool = True) -> bytes | None:
    """
    Decrypt WeChat 4.x local emoticon files (business/emoticon/* and cache/YYYY-MM/Emoticon/*).
    WeChat 4.1 encrypts local emoticon files using AES-128-CBC (IV = Key) with PKCS7 padding.
    Returns plaintext sticker bytes (png/jpg/gif/webp/wxgf), or None if decryption fails.
    """
    if not data or len(data) < 12:
        return None
    if verify_magic and detect_emoticon_format(data):
        return data
    if not aes_key_hex or AES is None or len(data) < 16 or (len(data) % 16) != 0:
        return None
    khex = aes_key_hex.strip()
    if khex.startswith("hex:"):
        khex = khex[4:]
    if not re.fullmatch(r"[0-9a-fA-F]{32}", khex):
        return None
    try:
        key_bytes = bytes.fromhex(khex)
        plain = AES.new(key_bytes, AES.MODE_CBC, iv=key_bytes).decrypt(data)
    except Exception:
        return None
    pad_len = plain[-1]
    if 1 <= pad_len <= 16 and plain.endswith(bytes([pad_len]) * pad_len):
        plain = plain[:-pad_len]
    if verify_magic and not detect_emoticon_format(plain):
        return None
    return plain


def split_wxgf_hevc_streams(data: bytes) -> list[bytes]:
    """
    Extract Annex-B HEVC stream(s) from a WeChat WXGF container by locating VPS NAL start codes
    (00 00 00 01 40 01). Single-stream WXGF returns [color_stream]; dual-stream WXGF returns
    [alpha_mask_stream, color_stream].
    """
    if not data or not data.startswith(b"wxgf"):
        return []
    starts = [m.start() for m in re.finditer(b"\x00\x00\x00\x01\x40\x01", data)]
    if not starts:
        return []
    streams: list[bytes] = []
    for idx, st in enumerate(starts):
        en = starts[idx + 1] if idx + 1 < len(starts) else len(data)
        if en > st:
            streams.append(data[st:en])
    return streams


def decrypt_dat_bytes(data: bytes, aes_key_str: str | None, xor_key: int | None) -> bytes | None:
    if len(data) < 16:
        return None
    if detect_img_ext(data) != ".bin":
        return data
    if data[:6] == b"\x07\x08\x56\x32\x08\x07":
        if not aes_key_str or xor_key is None or AES is None:
            return None
        aes_key = bytes.fromhex(aes_key_str[4:]) if aes_key_str.startswith("hex:") else aes_key_str.encode("ascii")
        aes_size = int.from_bytes(data[6:10], "little")
        xor_size = int.from_bytes(data[10:14], "little")
        aes_padded = (aes_size // 16 + 1) * 16
        body = data[15:]
        if len(body) < aes_padded:
            return None
        aes_dec = AES.new(aes_key, AES.MODE_ECB).decrypt(body[:aes_padded])
        pad_len = aes_dec[-1]
        if 1 <= pad_len <= 16 and aes_dec.endswith(bytes([pad_len]) * pad_len):
            aes_plain = aes_dec[:-pad_len]
        else:
            aes_plain = aes_dec[:aes_size]
        rem = body[aes_padded:]
        if xor_size > 0 and len(rem) >= xor_size:
            plain_mid = rem[:-xor_size]
            xor_tail = bytes(b ^ xor_key for b in rem[-xor_size:])
        else:
            plain_mid = rem
            xor_tail = b""
        out = aes_plain + plain_mid + xor_tail
        return out if detect_img_ext(out) != ".bin" else None

    if xor_key is not None:
        out = bytes(b ^ xor_key for b in data)
        if detect_img_ext(out) != ".bin":
            return out
    for magic in (b"\xff\xd8\xff", b"\x89PNG", b"GIF8"):
        k = data[0] ^ magic[0]
        if all((data[i] ^ k) == magic[i] for i in range(len(magic))):
            return bytes(b ^ k for b in data)
    return None


# ---------------------------------------------------------------------------
# Strict XML / Emoji / Quote / System Message Parsers
# ---------------------------------------------------------------------------


def parse_xml_safe(xml_str: str | None) -> ET.Element | None:
    if not xml_str:
        return None
    s = xml_str.strip()
    idx = s.find("<")
    if idx > 0:
        s = s[idx:]
    elif idx < 0:
        return None
    # Strip illegal XML 1.0 control chars (except \t, \n, \r)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    try:
        return ET.fromstring(s)
    except ET.ParseError:
        return None


def _elem_text(elem: ET.Element | None, tag: str) -> str:
    if elem is None:
        return ""
    child = elem.find(tag)
    return normalize_unicode_text(child.text or "").strip() if child is not None else ""


def _extract_xml_tag_fallback(xml_str: str, tag: str) -> str:
    """Targeted single-tag regex extraction used only when XML is truncated or malformed."""
    pat = rf"<{re.escape(tag)}>\s*(?:<!\[CDATA\[(.*?)\]\]>|([^<]*))\s*</{re.escape(tag)}>"
    m = re.search(pat, xml_str, flags=re.DOTALL)
    if not m:
        return ""
    raw = m.group(1) if m.group(1) is not None else (m.group(2) or "")
    return collapse_whitespace(raw)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int] | None:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            return None
    return None


def _parse_protobuf_fields(buf: bytes) -> list[tuple[int, bytes]] | None:
    pos = 0
    fields: list[tuple[int, bytes]] = []
    while pos < len(buf):
        tag_res = _read_varint(buf, pos)
        if tag_res is None:
            return None
        tag, pos = tag_res
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no <= 0:
            return None
        if wire_type == 2:
            len_res = _read_varint(buf, pos)
            if len_res is None:
                return None
            length, pos = len_res
            if length < 0 or pos + length > len(buf):
                return None
            fields.append((field_no, buf[pos : pos + length]))
            pos += length
        elif wire_type == 0:
            v_res = _read_varint(buf, pos)
            if v_res is None:
                return None
            _, pos = v_res
        elif wire_type == 1:
            if pos + 8 > len(buf):
                return None
            pos += 8
        elif wire_type == 5:
            if pos + 4 > len(buf):
                return None
            pos += 4
        else:
            return None
    return fields


def _try_decode_protobuf_emoji_desc(raw_desc: str) -> str | None:
    """
    Decode WeChat 4.x Base64-encoded Protobuf EmojiDesc:
      repeated LangItem (field 1) { string lang = 1; string text = 2; }
    Returns decoded string (possibly "" if all locale texts are empty), or None if not valid EmojiDesc.
    """
    s = raw_desc.strip()
    if len(s) < 4 or not re.fullmatch(r"[A-Za-z0-9+/=_-]+", s):
        return None
    if len(s) % 4 == 1:
        return None
    padded = s + ("=" * ((-len(s)) % 4))
    try:
        decoder = base64.urlsafe_b64decode if ("-" in s or "_" in s) else base64.b64decode
        raw = decoder(padded)
    except Exception:
        return None
    if not raw:
        return None

    outer = _parse_protobuf_fields(raw)
    if not outer:
        return None

    lang_map: dict[str, str] = {}
    ordered_texts: list[str] = []
    valid_entries = 0
    for fno, payload in outer:
        if fno != 1:
            continue
        inner = _parse_protobuf_fields(payload)
        if inner is None:
            return None
        lang = ""
        val = ""
        for ifno, ipayload in inner:
            try:
                decoded = ipayload.decode("utf-8")
            except UnicodeDecodeError:
                return None
            if ifno == 1:
                lang = decoded.strip()
            elif ifno == 2:
                val = collapse_whitespace(decoded)
        if not lang or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", lang):
            return None
        if "\ufffd" in val:
            return None
        valid_entries += 1
        lang_key = lang.lower()
        if val and lang_key not in lang_map:
            lang_map[lang_key] = val
            ordered_texts.append(val)

    if valid_entries == 0:
        return None

    for pref in ("zh_cn", "zh_tw", "zh_hk", "zh", "default", "en"):
        if pref in lang_map and lang_map[pref]:
            return lang_map[pref]
    return ordered_texts[0] if ordered_texts else ""


def _looks_like_opaque_noise(s: str) -> bool:
    """Detect URLs, hex hashes, or undecodable Base64/Protobuf ASCII noise tokens."""
    if not s:
        return True
    if "\ufffd" in s or any(ord(c) < 32 for c in s):
        return True
    low = s.lower()
    if low.startswith(("http://", "https://", "weixin://")):
        return True
    if re.fullmatch(r"[0-9a-fA-F]{16,}", s):
        return True
    # Base64 / token noise: pure base64 alphabet with length >= 12, padding '=', or mixed-case+digits
    if re.fullmatch(r"[A-Za-z0-9+/=_-]{8,}", s):
        if len(s) >= 12 or "=" in s or "+" in s or "/" in s:
            return True
        has_upper = any(c.isupper() for c in s)
        has_lower = any(c.islower() for c in s)
        has_digit = any(c.isdigit() for c in s)
        if (has_upper and has_lower and has_digit) or (has_digit and (has_upper or has_lower)):
            return True
    return False


def decode_emoji_desc(raw_desc: str | None) -> str:
    """Extract human-readable sticker description, or return '' if empty/binary/noise."""
    s = collapse_whitespace(raw_desc)
    if not s:
        return ""
    pb_desc = _try_decode_protobuf_emoji_desc(s)
    if pb_desc is not None:
        clean = pb_desc.strip("[]").strip()
        return clean if (clean and not _looks_like_opaque_noise(clean)) else ""
    if _looks_like_opaque_noise(s):
        return ""
    clean = s.strip("[]").strip()
    if len(clean) > 32:
        return ""
    return clean


def parse_emoji(xml_str: str) -> dict[str, Any]:
    root = parse_xml_safe(xml_str)
    raw_desc = ""
    md5 = ""
    if root is not None:
        em = root if root.tag == "emoji" else root.find(".//emoji")
        if em is not None:
            md5 = em.attrib.get("md5", "").strip().lower()
            # Never fall back to cdnurl; only inspect human/protobuf description attributes
            raw_desc = em.attrib.get("desc", "") or em.attrib.get("meaning", "")
    else:
        m_md5 = re.search(r'\bmd5\s*=\s*"([0-9a-fA-F]{32})"', xml_str or "")
        if m_md5:
            md5 = m_md5.group(1).lower()
        m_desc = re.search(r'\bdesc\s*=\s*"([^"]*)"', xml_str or "")
        if m_desc:
            raw_desc = m_desc.group(1)

    clean_desc = decode_emoji_desc(raw_desc)
    content = f"[表情] {clean_desc}" if clean_desc else "[表情]"
    return {"type": "emoji", "content": content, "emoji_md5": md5}


def parse_emoji_meta(xml_str: str) -> dict[str, str]:
    """
    Extract lightweight sticker lookup metadata (md5, product_id, cdn/encrypt/thumb URLs, aes_key)
    from a WeChat type=47 XML payload for sidecar emoji_meta.json (never placed into messages.jsonl).
    """
    root = parse_xml_safe(xml_str)
    attrs: dict[str, str] = {}
    if root is not None:
        em = root if root.tag == "emoji" else root.find(".//emoji")
        if em is not None:
            attrs = dict(em.attrib)
    else:
        for key in ("md5", "productid", "cdnurl", "encrypturl", "aeskey", "thumburl"):
            m = re.search(rf'\b{key}\s*=\s*"([^"]*)"', xml_str or "")
            if m:
                attrs[key] = m.group(1)

    md5 = attrs.get("md5", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return {}
    out: dict[str, str] = {"md5": md5}
    prod = attrs.get("productid", "").strip()
    if prod:
        out["product_id"] = prod
    for src_key, dst_key in (
        ("cdnurl", "cdn_url"),
        ("encrypturl", "encrypt_url"),
        ("thumburl", "thumb_url"),
    ):
        u = attrs.get(src_key, "").strip()
        if u.lower().startswith(("http://", "https://")):
            out[dst_key] = u
    ak = attrs.get("aeskey", "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", ak):
        out["aes_key"] = ak
    return out


def load_emoticon_captions(emoticon_db_path: str) -> dict[str, str]:
    """
    Load human-readable sticker captions (md5 -> clean caption) from decrypted emoticon.db
    (kStoreEmoticonCaptionsTable + kNonStoreEmoticonTable) to enrich emojis missing XML desc.
    """
    captions: dict[str, str] = {}
    if not emoticon_db_path or not os.path.isfile(emoticon_db_path):
        return captions
    conn = connect_sqlite_utf8(emoticon_db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "kStoreEmoticonCaptionsTable" in tables:
            lang_prio = {"zh_cn": 0, "zh_tw": 1, "zh_hk": 2, "zh": 3, "default": 4, "en": 5}
            best: dict[str, tuple[int, str]] = {}
            for md5_val, lang_val, cap_val in conn.execute(
                "SELECT md5_, language_, caption_ FROM kStoreEmoticonCaptionsTable"
            ):
                md5l = (md5_val or "").strip().lower()
                clean = decode_emoji_desc(cap_val)
                if not re.fullmatch(r"[0-9a-f]{32}", md5l) or not clean:
                    continue
                prio = lang_prio.get((lang_val or "").strip().lower(), 10)
                if md5l not in best or prio < best[md5l][0]:
                    best[md5l] = (prio, clean)
            for md5l, (_, clean) in best.items():
                captions[md5l] = clean
        if "kNonStoreEmoticonTable" in tables:
            for md5_val, cap_val in conn.execute("SELECT md5, caption FROM kNonStoreEmoticonTable"):
                md5l = (md5_val or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{32}", md5l) or md5l in captions:
                    continue
                clean = decode_emoji_desc(cap_val)
                if clean:
                    captions[md5l] = clean
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return captions


def parse_system_message(raw_text: str | None) -> str:
    """
    Strictly parse WeChat system / revoke messages (base_type == 10000):
    - <sysmsg type="revokemsg"> / <revokemsg>: extract ONLY <replacemsg> (or <content> in WeChat 4.1),
      ignoring <revoketime>0</revoketime>, <msgid>, <session>, etc.
    - <sysmsg type="sysmsgtemplate">: render <template> replacing $link_name$ placeholders from <link_list>.
    - Plain system notices: strip inline <a ...> / <img .../> markup while keeping visible text.
    """
    s = normalize_unicode_text(raw_text or "").strip()
    if not s:
        return ""

    if "<revokemsg" in s or "<sysmsg" in s or s.startswith("<?xml"):
        root = parse_xml_safe(s)
        if root is not None:
            rev = root if root.tag == "revokemsg" else root.find(".//revokemsg")
            if rev is not None:
                replace_txt = collapse_whitespace(_elem_text(rev, "replacemsg"))
                if replace_txt:
                    return replace_txt
                content_txt = collapse_whitespace(_elem_text(rev, "content"))
                if content_txt:
                    return content_txt

            # sysmsgtemplate (e.g. group invite / recall / pat template)
            tmpl_elem = root.find(".//content_template/template")
            if tmpl_elem is None:
                tmpl_elem = root.find(".//template")
            if tmpl_elem is not None and (tmpl_elem.text or "").strip():
                tmpl = normalize_unicode_text(tmpl_elem.text or "")
                links: dict[str, str] = {}
                for link in root.findall(".//link_list/link"):
                    lname = link.attrib.get("name", "")
                    if not lname:
                        continue
                    # Collect member nicknames or title
                    names = [
                        collapse_whitespace(n.text)
                        for n in link.findall(".//member/nickname")
                        if collapse_whitespace(n.text)
                    ]
                    if not names:
                        t = collapse_whitespace(_elem_text(link, "title")) or collapse_whitespace(_elem_text(link, "nickname"))
                        if t:
                            names = [t]
                    sep = _elem_text(link, "separator") or "、"
                    links[lname] = sep.join(names)
                for k, v in links.items():
                    tmpl = tmpl.replace(f"${k}$", v)
                tmpl = re.sub(r"\$[A-Za-z0-9_]+\$", "", tmpl)
                return collapse_whitespace(tmpl)

            plain_elem = root.find(".//plain")
            if plain_elem is not None and collapse_whitespace(plain_elem.text):
                return collapse_whitespace(plain_elem.text)

            direct_content = collapse_whitespace(_elem_text(root, "content"))
            if direct_content:
                return direct_content

        # Malformed XML fallback for revokemsg: extract ONLY <replacemsg> or <revokemsg>...<content>
        rep_fb = _extract_xml_tag_fallback(s, "replacemsg")
        if rep_fb:
            return rep_fb
        m_rev = re.search(r"<revokemsg\b[^>]*>(.*?)</revokemsg>", s, flags=re.DOTALL)
        if m_rev:
            cnt_fb = _extract_xml_tag_fallback(m_rev.group(1), "content")
            if cnt_fb:
                return cnt_fb

    # Plain system text with optional inline <a href="...">label</a> or <img .../>
    cleaned = re.sub(r"<img\b[^>]*>", "", s, flags=re.IGNORECASE)
    cleaned = re.sub(r"</?a\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    return collapse_whitespace(cleaned)


def _format_finder_feed(appmsg: ET.Element, fallback_title: str = "") -> str:
    finder = appmsg.find("finderFeed")
    if finder is not None:
        nick = collapse_whitespace(_elem_text(finder, "nickname"))
        desc = collapse_whitespace(_elem_text(finder, "desc"))
        if nick and desc:
            return f"[视频号] {nick}: {desc}"
        if desc:
            return f"[视频号] {desc}"
        if nick:
            return f"[视频号] {nick}"
    if fallback_title and "当前微信版本不支持" not in fallback_title:
        return f"[视频号] {fallback_title}"
    return "[视频号]"


def _format_appmsg_summary(xml_str: str, fallback_sub_type: int = 0) -> str:
    """Summarize an <appmsg> XML payload cleanly into a single-line human-readable placeholder."""
    root = parse_xml_safe(xml_str)
    appmsg = None
    if root is not None:
        appmsg = root if root.tag == "appmsg" else root.find(".//appmsg")

    if appmsg is None:
        # Truncated/malformed XML inside <refermsg><content>: extract only <title> & <type>, never raw XML
        title_fb = _extract_xml_tag_fallback(xml_str, "title")
        type_fb = _extract_xml_tag_fallback(xml_str, "type") or (str(fallback_sub_type) if fallback_sub_type else "")
        if type_fb == "57":
            return title_fb or "[引用]"
        if type_fb == "6":
            return f"[文件] {title_fb}".strip() if title_fb else "[文件]"
        if type_fb == "51":
            nick_fb = _extract_xml_tag_fallback(xml_str, "nickname")
            desc_fb = _extract_xml_tag_fallback(xml_str, "desc")
            if nick_fb and desc_fb:
                return f"[视频号] {nick_fb}: {desc_fb}"
            if nick_fb:
                return f"[视频号] {nick_fb}"
            return "[视频号]"
        if type_fb in ("5", "4") or "<url>" in xml_str:
            return f"[链接] {title_fb}".strip() if title_fb else "[链接]"
        return title_fb or "[卡片]"

    title = collapse_whitespace(_elem_text(appmsg, "title"))
    url = collapse_whitespace(_elem_text(appmsg, "url"))
    app_type = collapse_whitespace(_elem_text(appmsg, "type")) or (str(fallback_sub_type) if fallback_sub_type else "")

    # Nested quote reply (57): <title> holds the quoted message's own reply text
    if app_type == "57":
        return title or "[引用]"
    if app_type == "6":
        return f"[文件] {title}" if title else "[文件]"
    if app_type == "51":
        return _format_finder_feed(appmsg, title)
    if app_type == "2000":
        wcpay = appmsg.find("wcpayinfo")
        fee = collapse_whitespace(_elem_text(wcpay, "feedesc"))
        detail = f"{title} {fee}".strip() if (title and fee and fee not in title) else (title or fee)
        return f"[转账] {detail}" if detail and not detail.startswith("[转账]") else (detail or "[转账]")
    if app_type == "2001":
        wcpay = appmsg.find("wcpayinfo")
        st = collapse_whitespace(_elem_text(wcpay, "sendertitle")) or title
        return f"[红包] {st}" if st and not st.startswith("[红包]") else (st or "[红包]")
    if app_type in ("19", "24"):
        return f"[聊天记录] {title}" if title else "[聊天记录]"
    if app_type in ("33", "36"):
        return f"[小程序] {title}" if title else "[小程序]"
    if app_type in ("5", "4") or url:
        return f"[链接] {title}" if title else "[链接]"
    return f"[卡片] {title}" if title else "[卡片]"


def format_refer_content(msg_type_str: str | None, raw_content: str | None) -> str:
    """
    Format <refermsg> quoted content cleanly according to <type>:
    - 1 (text): clean collapsed plain text
    - 3 (image): [图片]
    - 34 (voice): [语音]
    - 43 / 62 (video): [视频]
    - 47 (emoji): [表情] <desc> or [表情]
    - 48 (location): [位置] <label>
    - 42 / 66 (contact card): [名片] <nickname>
    - 49 (appmsg: link, file, nested quote 57, finderFeed 51, etc.): structured placeholder
    - 10000 (system/revoke): clean system text
    """
    raw = normalize_unicode_text(raw_content or "")
    t_str = (msg_type_str or "").strip()
    try:
        t_int = int(t_str)
        base_t = t_int & 0xFFFFFFFF
        sub_t = t_int >> 32
    except ValueError:
        base_t = 0
        sub_t = 0

    if base_t == 1:
        # Guard against rare cases where XML was placed in type=1
        if raw.lstrip().startswith("<msg") or raw.lstrip().startswith("<?xml"):
            summary = _format_appmsg_summary(raw)
        else:
            summary = collapse_whitespace(raw)
    elif base_t == 3:
        summary = "[图片]"
    elif base_t == 34:
        summary = "[语音]"
    elif base_t in (43, 62):
        summary = "[视频]"
    elif base_t == 47:
        summary = parse_emoji(raw)["content"]
    elif base_t == 48:
        loc_root = parse_xml_safe(raw)
        loc = loc_root.find(".//location") if loc_root is not None else None
        poi = ""
        if loc is not None:
            poi = collapse_whitespace(loc.attrib.get("poiname", "") or loc.attrib.get("label", ""))
        summary = f"[位置] {poi}" if poi else "[位置]"
    elif base_t in (42, 66):
        card_root = parse_xml_safe(raw)
        nick = ""
        if card_root is not None:
            msg_el = card_root if card_root.tag == "msg" else card_root.find(".//msg")
            if msg_el is not None:
                nick = collapse_whitespace(msg_el.attrib.get("nickname", "") or msg_el.attrib.get("alias", ""))
        summary = f"[名片] {nick}" if nick else "[名片]"
    elif base_t == 49:
        summary = _format_appmsg_summary(raw, fallback_sub_type=sub_t)
    elif base_t == 10000:
        summary = parse_system_message(raw)
    else:
        stripped = raw.lstrip()
        if stripped.startswith("<?xml") or stripped.startswith("<msg") or stripped.startswith("<appmsg"):
            if "<img" in stripped:
                summary = "[图片]"
            elif "<emoji" in stripped:
                summary = parse_emoji(raw)["content"]
            elif "<appmsg" in stripped:
                summary = _format_appmsg_summary(raw, fallback_sub_type=sub_t)
            else:
                summary = _extract_xml_tag_fallback(raw, "title") or f"[消息:{t_str or 'unknown'}]"
        else:
            summary = collapse_whitespace(raw)

    return collapse_whitespace(summary)[:500]


def parse_refermsg(refer: ET.Element | None) -> dict[str, str]:
    if refer is None:
        return {}
    msg_type = collapse_whitespace(_elem_text(refer, "type"))
    raw_content = _elem_text(refer, "content")
    return {
        "sender_name": collapse_whitespace(_elem_text(refer, "displayname")),
        "sender": collapse_whitespace(_elem_text(refer, "chatusr")),
        "msg_type": msg_type,
        "svr_id": collapse_whitespace(_elem_text(refer, "svrid")),
        "content": format_refer_content(msg_type, raw_content),
    }


def parse_appmsg(xml_str: str, sub_type: int) -> dict[str, Any]:
    root = parse_xml_safe(xml_str)
    appmsg = None
    if root is not None:
        appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        title_fb = _extract_xml_tag_fallback(xml_str or "", "title")
        return {
            "type": "appmsg",
            "sub_type": sub_type,
            "content": title_fb or f"[卡片:{sub_type}]",
        }

    title = _elem_text(appmsg, "title")
    des = _elem_text(appmsg, "des")
    url = _elem_text(appmsg, "url")
    app_type = _elem_text(appmsg, "type") or str(sub_type)

    if str(app_type) == "57" or sub_type == 57:
        refer = appmsg.find("refermsg")
        quote = parse_refermsg(refer) if refer is not None else {}
        return {"type": "text", "content": title, "quote": quote}

    if str(app_type) == "2000":
        wcpay = appmsg.find("wcpayinfo")
        return {
            "type": "transfer",
            "content": collapse_whitespace(title) or "[转账]",
            "transfer": {
                "fee_desc": _elem_text(wcpay, "feedesc"),
                "pay_memo": _elem_text(wcpay, "pay_memo"),
                "pay_subtype": _elem_text(wcpay, "paysubtype"),
            },
        }
    if str(app_type) == "2001":
        wcpay = appmsg.find("wcpayinfo")
        return {
            "type": "red_envelope",
            "content": collapse_whitespace(_elem_text(wcpay, "sendertitle") or title) or "[红包]",
        }

    if str(app_type) == "6":
        attach = appmsg.find("appattach")
        clean_title = collapse_whitespace(title)
        return {
            "type": "file",
            "content": f"[文件] {clean_title}".strip() if clean_title else "[文件]",
            "file_name": clean_title,
            "file_size": _elem_text(attach, "totallen"),
            "file_ext": _elem_text(attach, "fileext"),
        }

    if str(app_type) == "51":
        finder_text = _format_finder_feed(appmsg, collapse_whitespace(title))
        finder = appmsg.find("finderFeed")
        meta: dict[str, Any] = {"app_type": app_type, "title": collapse_whitespace(title)}
        if finder is not None:
            meta["nickname"] = collapse_whitespace(_elem_text(finder, "nickname"))
            meta["description"] = collapse_whitespace(_elem_text(finder, "desc"))
        return {"type": "channels", "content": finder_text, "meta": meta}

    clean_title = collapse_whitespace(title)
    clean_des = collapse_whitespace(des)
    meta = {"app_type": app_type, "title": clean_title}
    if clean_des:
        meta["description"] = clean_des
    if url:
        meta["url"] = url
    if url:
        content = f"[链接] {clean_title}" if clean_title else "[链接]"
        return {"type": "link", "content": content, "meta": meta}
    return {"type": "appmsg", "content": clean_title or f"[卡片:{app_type}]", "meta": meta}


def parse_image_xml(xml_str: str) -> dict[str, str]:
    root = parse_xml_safe(xml_str)
    md5 = ""
    if root is not None:
        img = root if root.tag == "img" else root.find(".//img")
        if img is not None:
            md5 = img.attrib.get("md5", "").strip().lower()
    return {"md5": md5}


def parse_voice_xml(xml_str: str) -> int:
    root = parse_xml_safe(xml_str)
    if root is not None:
        vm = root if root.tag == "voicemsg" else root.find(".//voicemsg")
        if vm is not None:
            try:
                return int(vm.attrib.get("voicelength", "0"))
            except ValueError:
                pass
    return 0


def parse_video_xml(xml_str: str) -> dict[str, Any]:
    root = parse_xml_safe(xml_str)
    info: dict[str, Any] = {
        "md5": "",
        "newmd5": "",
        "rawmd5": "",
        "duration_sec": 0,
        "length": 0,
    }
    if root is not None:
        vm = root if root.tag == "videomsg" else root.find(".//videomsg")
        if vm is not None:
            info["md5"] = vm.attrib.get("md5", "").strip().lower()
            info["newmd5"] = vm.attrib.get("newmd5", "").strip().lower()
            info["rawmd5"] = vm.attrib.get("rawmd5", "").strip().lower()
            for attr, key in (("playlength", "duration_sec"), ("length", "length")):
                try:
                    info[key] = int(vm.attrib.get(attr, "0") or 0)
                except ValueError:
                    info[key] = 0
    return info


# ---------------------------------------------------------------------------
# Watermark Sort-Key & Strict Single-Line JSONL Serialization / Verification
# ---------------------------------------------------------------------------


def effective_sort_seq(sort_seq: int | None, create_time: int | None) -> int:
    """
    Return message sort key, falling back to `create_time * 1000` when `sort_seq` is 0 or NULL.
    """
    if sort_seq is not None:
        try:
            ss = int(sort_seq)
            if ss > 0:
                return ss
        except (TypeError, ValueError):
            pass
    if create_time is not None:
        try:
            ct = int(create_time)
            if ct > 0:
                return ct * 1000
        except (TypeError, ValueError):
            pass
    return 0


def _sanitize_for_json(obj: Any) -> Any:
    if isinstance(obj, str):
        return normalize_unicode_text(obj)
    if isinstance(obj, dict):
        return {normalize_unicode_text(str(k)): _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(v) for v in obj]
    return obj


def serialize_jsonl_line(record: dict[str, Any]) -> str:
    """
    Strictly serialize a record to a single-line UTF-8 JSON string:
    - Escapes '\\n' and '\\r' via json.dumps
    - Also escapes Unicode line separators U+2028, U+2029, and U+0085 so universal-newline /
      splitlines() readers never split a JSONL record across multiple lines.
    """
    clean = _sanitize_for_json(record)
    line = json.dumps(clean, ensure_ascii=False)
    line = (
        line.replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .replace("\x85", "\\u0085")
    )
    if "\n" in line or "\r" in line:
        raise ValueError("Serialized JSONL record unexpectedly contains raw newline")
    return line


def write_jsonl_file(path: str, records: list[dict[str, Any]], append: bool = False) -> None:
    if append and os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, "rb+") as bf:
            bf.seek(-1, os.SEEK_END)
            if bf.read(1) != b"\n":
                bf.write(b"\n")
    mode = "a" if append else "w"
    with open(path, mode, encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(serialize_jsonl_line(r) + "\n")
    apply_perms(path, is_dir=False)


def verify_jsonl_integrity(jsonl_path: str, expected_count: int) -> int:
    """
    Validate that `jsonl_path` is strict UTF-8, every physical line is a single valid JSON object
    with no blank/broken lines, and physical line count equals `expected_count`.
    Streams line-by-line in binary mode so RAM stays O(1) regardless of file size.
    """
    if not os.path.isfile(jsonl_path):
        raise RuntimeError(f"JSONL file missing: {jsonl_path}")

    actual = 0
    with open(jsonl_path, "rb") as bf:
        for idx, raw_line in enumerate(bf, start=1):
            line_with_nl = raw_line.decode("utf-8")  # Raises UnicodeDecodeError if any invalid UTF-8 / surrogates
            if not line_with_nl.endswith("\n"):
                raise RuntimeError(f"JSONL file does not end with newline: {jsonl_path}")
            line = line_with_nl[:-1]
            if not line or "\r" in line:
                raise RuntimeError(f"Invalid empty or CR-containing JSONL line at {jsonl_path}:{idx}")
            if len(line_with_nl.splitlines()) != 1:
                raise RuntimeError(
                    f"JSONL contains unescaped line separator characters at {jsonl_path}:{idx}"
                )
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Invalid JSON at {jsonl_path}:{idx}: {e}") from e
            if not isinstance(obj, dict):
                raise RuntimeError(f"JSONL line {jsonl_path}:{idx} is not a JSON object")
            actual = idx

    if actual != expected_count:
        raise RuntimeError(
            f"JSONL line count mismatch for {jsonl_path}: actual={actual}, expected={expected_count}"
        )
    return actual


# ---------------------------------------------------------------------------
# Voice STT
# ---------------------------------------------------------------------------


class GeminiSTT:
    def __init__(self, cache_path: str, enabled: bool = True):
        self.cache_path = cache_path
        self.enabled = enabled
        self.model = os.environ.get("GEMINI_STT_MODEL", "gemini-2.5-flash")
        self.api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.cache: dict[str, Any] = {}
        self.client = None
        self.stats = {"cached": 0, "transcribed": 0, "skipped": 0, "failed": 0}
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    self.cache = json.load(f)
            except Exception:
                self.cache = {}
        if self.enabled and self.api_key:
            from google import genai

            self.client = genai.Client(api_key=self.api_key)
        elif self.enabled and not self.api_key:
            print("[WARN] GEMINI_API_KEY not set; voice STT will be skipped.", file=sys.stderr, flush=True)
            self.enabled = False

    def save_cache(self) -> None:
        ensure_dir(os.path.dirname(self.cache_path))
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(_sanitize_for_json(self.cache), f, ensure_ascii=False, indent=2)
        apply_perms(self.cache_path, is_dir=False)

    def transcribe_silk(self, silk_bytes: bytes | None, tmp_dir: str) -> tuple[str | None, str]:
        if not silk_bytes:
            self.stats["skipped"] += 1
            return None, "missing_audio"
        h = hashlib.sha256(silk_bytes).hexdigest()
        if h in self.cache:
            self.stats["cached"] += 1
            return normalize_unicode_text(self.cache[h].get("text", "")), self.cache[h].get("model", self.model)
        if not self.enabled or not self.client or pilk is None:
            self.stats["skipped"] += 1
            return None, "stt_disabled"

        silk_p = os.path.join(tmp_dir, f"{h}.silk")
        pcm_p = os.path.join(tmp_dir, f"{h}.pcm")
        wav_p = os.path.join(tmp_dir, f"{h}.wav")
        try:
            with open(silk_p, "wb") as f:
                f.write(silk_bytes)
            pilk.decode(silk_p, pcm_p)
            subprocess.run(
                ["ffmpeg", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", pcm_p, "-ar", "16000", wav_p],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(wav_p, "rb") as wf:
                wav_bytes = wf.read()
            from google.genai import types

            resp = self.client.models.generate_content(
                model=self.model,
                contents=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    "请准确逐字转写这段微信语音消息（中文或中英混合），补充自然标点，只输出转写文本本身，不要添加任何解释或前缀。",
                ],
            )
            text = normalize_unicode_text(resp.text or "").strip()
            self.cache[h] = {
                "text": text,
                "model": self.model,
                "ts": datetime.datetime.now(TZ_SHANGHAI).isoformat(),
            }
            self.stats["transcribed"] += 1
            return text, self.model
        except Exception as e:
            print(f"[WARN] STT failed for {h[:12]}: {e}", file=sys.stderr, flush=True)
            self.stats["failed"] += 1
            return None, f"stt_error:{type(e).__name__}"
        finally:
            for p in (silk_p, pcm_p, wav_p):
                if os.path.exists(p):
                    os.remove(p)


# ---------------------------------------------------------------------------
# Contacts, Hardlink Index & Bundle State
# ---------------------------------------------------------------------------


def load_contacts(contact_db: str) -> dict[str, dict[str, str]]:
    conn = connect_sqlite_utf8(contact_db)
    contacts: dict[str, dict[str, str]] = {}
    try:
        for row in conn.execute("SELECT username, remark, nick_name, alias FROM contact"):
            u, remark, nick, alias = [normalize_unicode_text(x or "") for x in row]
            display = remark or nick or alias or u
            contacts[u] = {
                "username": u,
                "remark": remark,
                "nick_name": nick,
                "alias": alias,
                "display_name": display,
            }
    finally:
        conn.close()
    return contacts


def build_hardlink_index(hardlink_db: str, attach_root: str) -> dict[str, list[str]]:
    if not hardlink_db or not os.path.exists(hardlink_db):
        return {}
    conn = connect_sqlite_utf8(hardlink_db)
    idx: dict[str, list[str]] = {}
    try:
        dir_map = {r[0]: r[1] for r in conn.execute("SELECT rowid, username FROM dir2id")}
        for md5, _ftype, fname, d1, d2 in conn.execute(
            "SELECT md5, type, file_name, dir1, dir2 FROM image_hardlink_info_v4"
        ):
            if not md5 or not fname:
                continue
            p1 = dir_map.get(d1, "")
            p2 = dir_map.get(d2, "")
            if p1 and p2:
                full = os.path.join(attach_root, p1, p2, "Img", fname)
                idx.setdefault(md5.lower(), []).append(full)
    finally:
        conn.close()
    return idx


def find_image_dat_candidates(
    md5: str,
    packed_hashes: list[str],
    chat_username: str,
    create_time: int,
    hardlink_idx: dict[str, list[str]],
    attach_root: str,
) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path: str, status: str) -> None:
        if path not in seen and os.path.exists(path) and os.path.getsize(path) > 16:
            seen.add(path)
            candidates.append((path, status))

    chat_hash = hashlib.md5(chat_username.encode("utf-8")).hexdigest()
    ym = datetime.datetime.fromtimestamp(create_time, TZ_SHANGHAI).strftime("%Y-%m")
    chat_dir = os.path.join(attach_root, chat_hash)
    ym_dirs = [os.path.join(chat_dir, ym, "Img")]
    if os.path.isdir(chat_dir):
        for sub in sorted(os.listdir(chat_dir), reverse=True):
            d = os.path.join(chat_dir, sub, "Img")
            if d not in ym_dirs and os.path.isdir(d):
                ym_dirs.append(d)

    for h in packed_hashes:
        for img_dir in ym_dirs:
            add(os.path.join(img_dir, f"{h}_h.dat"), "original")
            add(os.path.join(img_dir, f"{h}.dat"), "original")
            add(os.path.join(img_dir, f"{h}_t.dat"), "thumbnail")

    if md5 and md5 in hardlink_idx:
        for p in hardlink_idx[md5]:
            stem, ext = os.path.splitext(p)
            if stem.endswith("_t"):
                base = stem[:-2]
                add(base + "_h" + ext, "original")
                add(base + ext, "original")
                add(p, "thumbnail")
            elif stem.endswith("_h"):
                base = stem[:-2]
                add(p, "original")
                add(base + ext, "original")
                add(base + "_t" + ext, "thumbnail")
            else:
                add(stem + "_h" + ext, "original")
                add(p, "original")
                add(stem + "_t" + ext, "thumbnail")

    if md5:
        for img_dir in ym_dirs[:2]:
            add(os.path.join(img_dir, f"{md5}_h.dat"), "original")
            add(os.path.join(img_dir, f"{md5}.dat"), "original")
            add(os.path.join(img_dir, f"{md5}_t.dat"), "thumbnail")

    return candidates


def build_video_hardlink_index(hardlink_db: str, video_root: str) -> dict[str, list[str]]:
    if not hardlink_db or not os.path.exists(hardlink_db) or not video_root:
        return {}
    conn = connect_sqlite_utf8(hardlink_db)
    idx: dict[str, list[str]] = {}
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "video_hardlink_info_v4" not in tables or "dir2id" not in tables:
            return {}
        dir_map = {r[0]: r[1] for r in conn.execute("SELECT rowid, username FROM dir2id")}
        for md5, fname, d1 in conn.execute(
            "SELECT md5, file_name, dir1 FROM video_hardlink_info_v4"
        ):
            if not md5 or not fname:
                continue
            p1 = dir_map.get(d1, "")
            if p1:
                full = os.path.join(video_root, p1, fname)
                idx.setdefault(md5.lower(), []).append(full)
    finally:
        conn.close()
    return idx


def find_video_files(
    md5: str,
    packed_hashes: list[str],
    create_time: int,
    video_hardlink_idx: dict[str, list[str]] | None,
    video_root: str,
    newmd5: str = "",
) -> dict[str, str | None]:
    """Locate unencrypted WeChat video (.mp4) and cover thumbnail (.jpg / _thumb.jpg) under msg/video/."""
    video_hardlink_idx = video_hardlink_idx or {}
    ym = datetime.datetime.fromtimestamp(create_time, TZ_SHANGHAI).strftime("%Y-%m") if create_time > 0 else ""
    mp4_path: str | None = None
    thumb_path: str | None = None
    matched_key: str | None = None
    matched_ym: str | None = ym or None

    if not video_root or not os.path.isdir(video_root):
        fallback_key = (packed_hashes[0] if packed_hashes else (md5 or newmd5 or "")) or None
        return {"mp4": None, "thumb": None, "video_key": fallback_key, "video_ym": matched_ym}

    ym_dirs: list[tuple[str, str]] = []
    if ym:
        ym_dirs.append((ym, os.path.join(video_root, ym)))
    for sub in sorted(os.listdir(video_root), reverse=True):
        if not re.match(r"^\d{4}-\d{2}$", sub):
            continue
        full = os.path.join(video_root, sub)
        if os.path.isdir(full) and all(sub != existing_ym for existing_ym, _ in ym_dirs):
            ym_dirs.append((sub, full))

    def _probe_stem(dir_path: str, stem: str, dir_ym: str) -> None:
        nonlocal mp4_path, thumb_path, matched_key, matched_ym
        if not stem:
            return
        cand_mp4 = os.path.join(dir_path, f"{stem}.mp4")
        if mp4_path is None and os.path.isfile(cand_mp4) and os.path.getsize(cand_mp4) > 0:
            mp4_path = cand_mp4
            matched_key = stem
            matched_ym = dir_ym
        if thumb_path is None:
            for suffix in (".jpg", "_thumb.jpg"):
                cand_jpg = os.path.join(dir_path, f"{stem}{suffix}")
                if os.path.isfile(cand_jpg) and os.path.getsize(cand_jpg) > 0:
                    thumb_path = cand_jpg
                    if matched_key is None:
                        matched_key = stem
                        matched_ym = dir_ym
                    break

    # 1. Packed hashes (most reliable for both downloaded mp4 and pre-download _thumb.jpg)
    for h in packed_hashes:
        for dir_ym, dpath in ym_dirs:
            _probe_stem(dpath, h, dir_ym)
            if mp4_path and thumb_path:
                break

    # 2. hardlink.db video_hardlink_info_v4 index (maps XML md5 -> disk filename)
    for m in (md5, newmd5):
        if m and m in video_hardlink_idx:
            for full_p in video_hardlink_idx[m]:
                dpath = os.path.dirname(full_p)
                stem = os.path.splitext(os.path.basename(full_p))[0]
                dir_ym = os.path.basename(dpath)
                _probe_stem(dpath, stem, dir_ym)

    # 3. Direct md5 / newmd5 filename fallback in nearest month folders
    for m in (md5, newmd5):
        if m:
            for dir_ym, dpath in ym_dirs[:2]:
                _probe_stem(dpath, m, dir_ym)

    if matched_key is None:
        matched_key = (packed_hashes[0] if packed_hashes else (md5 or newmd5 or "")) or None

    return {
        "mp4": mp4_path,
        "thumb": thumb_path,
        "video_key": matched_key,
        "video_ym": matched_ym,
    }


def sanitize_filename(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", normalize_unicode_text(name)).strip("_")
    return s[:40] or "contact"


def resolve_bundle_dir(out_root: str, target_wxid: str, display_name: str) -> str:
    """Reuse existing bundle directory if already exported for target_wxid; otherwise compute canonical path."""
    if os.path.isdir(out_root):
        for entry in sorted(os.listdir(out_root)):
            cand = os.path.join(out_root, entry)
            mp = os.path.join(cand, "manifest.json")
            if os.path.isfile(mp):
                try:
                    with open(mp, "r", encoding="utf-8") as f:
                        mf = json.load(f)
                    if mf.get("contact", {}).get("username") == target_wxid:
                        return cand
                except Exception:
                    continue
    short_id = hashlib.md5(target_wxid.encode("utf-8")).hexdigest()[:6]
    return os.path.join(out_root, f"{sanitize_filename(display_name)}_{short_id}")


def parse_date_ts(date_str: str | None, end_of_day: bool = False) -> int | None:
    if not date_str:
        return None
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=TZ_SHANGHAI)
    if end_of_day:
        dt = dt + datetime.timedelta(days=1) - datetime.timedelta(seconds=1)
    return int(dt.timestamp())


def load_existing_state(bundle_dir: str) -> dict[str, Any]:
    state: dict[str, Any] = {
        "exists": False,
        "last_create_time": 0,
        "last_sort_seq": 0,
        "last_local_id": 0,
        "last_img_seq": 0,
        "last_vid_seq": 0,
        "existing_ids": set(),
        "prev_msg_count": 0,
        "prev_img_stats": {"original": 0, "thumbnail": 0, "not_downloaded": 0, "decrypt_failed": 0},
        "prev_vid_stats": {"original": 0, "thumbnail_only": 0, "not_downloaded": 0},
    }
    jsonl_path = os.path.join(bundle_dir, "messages.jsonl")
    manifest_path = os.path.join(bundle_dir, "manifest.json")
    if not os.path.exists(jsonl_path):
        return state

    state["exists"] = True
    with open(jsonl_path, "r", encoding="utf-8", newline="\n") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            obj = json.loads(line)
            lid = obj.get("id")
            if lid is not None:
                state["existing_ids"].add(lid)
                if lid > state["last_local_id"]:
                    state["last_local_id"] = lid
            ts_val = 0
            ts_str = obj.get("timestamp")
            if ts_str:
                try:
                    ts_val = int(datetime.datetime.fromisoformat(ts_str).timestamp())
                    if ts_val > state["last_create_time"]:
                        state["last_create_time"] = ts_val
                except ValueError:
                    pass
            rec_ss = effective_sort_seq(obj.get("sort_seq"), ts_val)
            if rec_ss > state["last_sort_seq"]:
                state["last_sort_seq"] = rec_ss
            img_p = obj.get("image_path", "")
            m = re.match(r"^images/(\d+)_", img_p)
            if m:
                seq = int(m.group(1))
                if seq > state["last_img_seq"]:
                    state["last_img_seq"] = seq
            vid_p = obj.get("video_thumb_path", "")
            mv = re.match(r"^videos/(\d+)_", vid_p)
            if mv:
                vseq = int(mv.group(1))
                if vseq > state["last_vid_seq"]:
                    state["last_vid_seq"] = vseq
            state["prev_msg_count"] += 1

    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                mf = json.load(f)
            wm = mf.get("watermark", {})
            state["last_create_time"] = max(state["last_create_time"], int(wm.get("last_create_time") or 0))
            state["last_sort_seq"] = max(state["last_sort_seq"], int(wm.get("last_sort_seq") or 0))
            state["last_local_id"] = max(state["last_local_id"], int(wm.get("last_local_id") or 0))
            state["last_img_seq"] = max(state["last_img_seq"], int(wm.get("last_img_seq") or 0))
            state["last_vid_seq"] = max(state["last_vid_seq"], int(wm.get("last_vid_seq") or 0))
            for k in state["prev_img_stats"]:
                state["prev_img_stats"][k] = int(mf.get("images", {}).get(k, 0) or 0)
            for k in state["prev_vid_stats"]:
                state["prev_vid_stats"][k] = int(mf.get("videos", {}).get(k, 0) or 0)
        except Exception:
            pass

    if state["last_sort_seq"] <= 0 and state["last_create_time"] > 0:
        state["last_sort_seq"] = state["last_create_time"] * 1000

    return state


def discover_exported_wxids(out_root: str) -> list[str]:
    wxids: list[str] = []
    if not os.path.isdir(out_root):
        return wxids
    for name in sorted(os.listdir(out_root)):
        mp = os.path.join(out_root, name, "manifest.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    mf = json.load(f)
                u = mf.get("contact", {}).get("username")
                if u:
                    wxids.append(u)
            except Exception:
                continue
    return wxids


# ---------------------------------------------------------------------------
# Core Contact Export Pipeline
# ---------------------------------------------------------------------------


def export_single_contact(
    *,
    target_wxid: str,
    target_info: dict[str, str],
    msg_db_paths: list[str],
    contacts: dict[str, dict[str, str]],
    raw_account_wxid: str,
    out_root: str,
    attach_root: str = "",
    hardlink_idx: dict[str, list[str]] | None = None,
    video_root: str = "",
    video_hardlink_idx: dict[str, list[str]] | None = None,
    voice_by_svrid: dict[int, bytes] | None = None,
    voice_by_chat_local: dict[tuple[str, int], bytes] | None = None,
    stt: GeminiSTT | None = None,
    dat_aes: str | None = None,
    dat_xor: int | None = None,
    emoticon_captions: dict[str, str] | None = None,
    incremental: bool = False,
    since: str | None = None,
    until: str | None = None,
    work_dir: str = "/tmp",
) -> tuple[str, dict[str, Any]]:
    hardlink_idx = hardlink_idx or {}
    video_hardlink_idx = video_hardlink_idx or {}
    voice_by_svrid = voice_by_svrid or {}
    voice_by_chat_local = voice_by_chat_local or {}
    emoticon_captions = emoticon_captions or {}
    since_ts = parse_date_ts(since, end_of_day=False)
    until_ts = parse_date_ts(until, end_of_day=True)

    target_table = "Msg_" + hashlib.md5(target_wxid.encode("utf-8")).hexdigest()
    is_group = target_wxid.endswith("@chatroom")
    bundle_dir = resolve_bundle_dir(out_root, target_wxid, target_info["display_name"])
    images_dir = os.path.join(bundle_dir, "images")
    videos_dir = os.path.join(bundle_dir, "videos")
    ensure_dir(out_root)
    ensure_dir(bundle_dir)
    ensure_dir(images_dir)

    inc_state = (
        load_existing_state(bundle_dir)
        if incremental
        else {
            "exists": False,
            "last_create_time": 0,
            "last_sort_seq": 0,
            "last_local_id": 0,
            "last_img_seq": 0,
            "last_vid_seq": 0,
            "existing_ids": set(),
            "prev_msg_count": 0,
            "prev_img_stats": {"original": 0, "thumbnail": 0, "not_downloaded": 0, "decrypt_failed": 0},
            "prev_vid_stats": {"original": 0, "thumbnail_only": 0, "not_downloaded": 0},
        }
    )
    use_inc = bool(incremental and inc_state["exists"])
    mode_str = (
        f"incremental (from ts={inc_state['last_create_time']}, prev={inc_state['prev_msg_count']})"
        if use_inc
        else "full"
    )
    print(f"[*] Exporting: {target_info['display_name']} ({target_wxid}), group={is_group}, mode={mode_str}", flush=True)

    raw_msgs: list[tuple[tuple[Any, ...], dict[int, str]]] = []
    known_name2id_users: set[str] = set()
    boundary_ct = inc_state["last_create_time"] if use_inc else 0
    boundary_ss = inc_state["last_sort_seq"] if use_inc else 0
    boundary_lid = inc_state["last_local_id"] if use_inc else 0

    for mdb in msg_db_paths:
        conn = connect_sqlite_utf8(mdb)
        try:
            id_to_user = {r[0]: r[1] for r in conn.execute("SELECT rowid, user_name FROM Name2Id")}
            known_name2id_users.update(u for u in id_to_user.values() if u)
            q = (
                f'SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, '
                f'message_content, WCDB_CT_message_content, packed_info_data '
                f'FROM "{target_table}" WHERE 1=1'
            )
            params: list[Any] = []
            if use_inc:
                q += " AND create_time >= ?"
                params.append(inc_state["last_create_time"])
            if since_ts is not None:
                q += " AND create_time >= ?"
                params.append(since_ts)
            if until_ts is not None:
                q += " AND create_time <= ?"
                params.append(until_ts)
            q += " ORDER BY create_time ASC, sort_seq ASC, local_id ASC"
            for row in conn.execute(q, params):
                row_lid = int(row[0] or 0)
                row_ct = int(row[5] or 0)
                row_eff_ss = effective_sort_seq(row[3], row_ct)
                if use_inc and row_lid in inc_state["existing_ids"]:
                    # Even when skipping already-exported rows at the watermark boundary,
                    # capture their authoritative DB sort_seq so last_sort_seq is never left at 0.
                    if (row_ct, row_eff_ss, row_lid) >= (boundary_ct, boundary_ss, boundary_lid):
                        boundary_ct = max(boundary_ct, row_ct)
                        boundary_ss = max(boundary_ss, row_eff_ss)
                        boundary_lid = max(boundary_lid, row_lid)
                    continue
                raw_msgs.append((row, id_to_user))
        finally:
            conn.close()

    account_wxid = resolve_account_wxid(raw_account_wxid, contacts=contacts, known_users=known_name2id_users)
    raw_msgs.sort(key=lambda x: (int(x[0][5] or 0), effective_sort_seq(x[0][3], x[0][5]), int(x[0][0] or 0)))

    img_stats = {"original": 0, "thumbnail": 0, "not_downloaded": 0, "decrypt_failed": 0}
    vid_stats = {"original": 0, "thumbnail_only": 0, "not_downloaded": 0}
    emoji_meta_map: dict[str, dict[str, str]] = {}
    out_records: list[dict[str, Any]] = []
    img_seq = inc_state["last_img_seq"] if use_inc else 0
    vid_seq = inc_state.get("last_vid_seq", 0) if use_inc else 0
    max_ct = boundary_ct
    max_ss = boundary_ss
    max_lid = boundary_lid

    for (local_id, server_id, local_type, sort_seq, real_sender_id, create_time, msg_content, ct_flag, packed_info), id_to_user in raw_msgs:
        ct_int = int(create_time or 0)
        lid_int = int(local_id or 0)
        eff_ss = effective_sort_seq(sort_seq, ct_int)

        if ct_int > max_ct:
            max_ct = ct_int
        if eff_ss > max_ss:
            max_ss = eff_ss
        if lid_int > max_lid:
            max_lid = lid_int

        base_type = int(local_type or 0) & 0xFFFFFFFF
        sub_type = int(local_type or 0) >> 32
        text = decompress_field(msg_content, ct_flag)

        sender_wxid = (id_to_user.get(real_sender_id, "") or "").strip()
        if is_group and ":\n" in text and not sender_wxid:
            prefix, rest = text.split(":\n", 1)
            if len(prefix) < 64 and "\n" not in prefix:
                sender_wxid = prefix.strip()
                text = rest
        elif is_group and sender_wxid and text.startswith(sender_wxid + ":\n"):
            text = text[len(sender_wxid) + 2 :]

        is_self = is_self_sender(sender_wxid, account_wxid, raw_account_wxid)
        if not sender_wxid and not is_group:
            sender_wxid = target_wxid
        elif is_self and sender_wxid != account_wxid and account_wxid:
            sender_wxid = account_wxid

        sender_name = contacts.get(sender_wxid, {}).get("display_name", sender_wxid)

        rec: dict[str, Any] = {
            "id": lid_int,
            "server_id": server_id,
            "timestamp": datetime.datetime.fromtimestamp(ct_int, TZ_SHANGHAI).isoformat(),
            "sender": sender_wxid,
            "sender_name": sender_name,
            "is_self": is_self,
        }

        if base_type == 1:
            rec["type"] = "text"
            rec["content"] = text
        elif base_type == 3:
            rec["type"] = "image"
            rec["content"] = "[图片]"
            info = parse_image_xml(text)
            packed_hashes = (
                [m.decode("ascii") for m in re.findall(rb"[0-9a-f]{32}", bytes(packed_info))]
                if packed_info
                else []
            )
            cands = find_image_dat_candidates(
                info["md5"], packed_hashes, target_wxid, ct_int, hardlink_idx, attach_root
            )
            if not cands:
                rec["image_status"] = "not_downloaded"
                img_stats["not_downloaded"] += 1
            else:
                saved = False
                saw_wxgf = False
                for dat_path, status in cands:
                    with open(dat_path, "rb") as df:
                        raw_dat = df.read()
                    dec = decrypt_dat_bytes(raw_dat, dat_aes, dat_xor)
                    if dec:
                        img_seq += 1
                        ext = detect_img_ext(dec)
                        fname = f"{img_seq:04d}_{lid_int}{ext}"
                        fpath = os.path.join(images_dir, fname)
                        with open(fpath, "wb") as f:
                            f.write(dec)
                        apply_perms(fpath, is_dir=False)
                        final_status = "thumbnail_wxgf_fallback" if (saw_wxgf and status == "thumbnail") else status
                        rec["image_path"] = f"images/{fname}"
                        rec["image_status"] = final_status
                        img_stats[status] += 1
                        saved = True
                        break
                    else:
                        saw_wxgf = True
                if not saved:
                    rec["image_status"] = "decrypt_failed"
                    img_stats["decrypt_failed"] += 1
        elif base_type == 34:
            rec["type"] = "voice"
            dur_ms = parse_voice_xml(text)
            rec["duration_ms"] = dur_ms
            silk = voice_by_svrid.get(server_id) or voice_by_chat_local.get((target_wxid, lid_int))
            if stt is not None:
                transcript, stt_status = stt.transcribe_silk(silk, work_dir)
            else:
                transcript, stt_status = None, "stt_disabled"
            if transcript is not None:
                rec["transcript"] = transcript
                rec["content"] = f"[语音] {transcript}"
                rec["stt_model"] = stt_status
            else:
                rec["content"] = "[语音]"
                rec["stt_status"] = stt_status
        elif base_type in (43, 62):
            rec["type"] = "video"
            rec["content"] = "[视频]"
            vinfo = parse_video_xml(text)
            if vinfo["duration_sec"] > 0:
                rec["duration_sec"] = vinfo["duration_sec"]
            if vinfo["length"] > 0:
                rec["video_size"] = vinfo["length"]
            if vinfo["md5"]:
                rec["video_md5"] = vinfo["md5"]
            packed_hashes = (
                [m.decode("ascii") for m in re.findall(rb"[0-9a-f]{32}", bytes(packed_info))]
                if packed_info
                else []
            )
            found = find_video_files(
                vinfo["md5"],
                packed_hashes,
                ct_int,
                video_hardlink_idx,
                video_root,
                newmd5=vinfo["newmd5"],
            )
            if found["video_key"]:
                rec["video_key"] = found["video_key"]
            if found["video_ym"]:
                rec["video_ym"] = found["video_ym"]
            if found["thumb"]:
                ensure_dir(videos_dir)
                vid_seq += 1
                vfname = f"{vid_seq:04d}_{lid_int}.jpg"
                vfpath = os.path.join(videos_dir, vfname)
                shutil.copyfile(found["thumb"], vfpath)
                apply_perms(vfpath, is_dir=False)
                rec["video_thumb_path"] = f"videos/{vfname}"
            if found["mp4"]:
                rec["video_status"] = "original"
                vid_stats["original"] += 1
            elif found["thumb"]:
                rec["video_status"] = "thumbnail_only"
                vid_stats["thumbnail_only"] += 1
            else:
                rec["video_status"] = "not_downloaded"
                vid_stats["not_downloaded"] += 1
        elif base_type == 47:
            ep = parse_emoji(text)
            emd5 = ep.get("emoji_md5", "")
            if ep.get("content") == "[表情]" and emd5 and emd5 in emoticon_captions:
                ep["content"] = f"[表情] {emoticon_captions[emd5]}"
            rec.update(ep)
            emeta = parse_emoji_meta(text)
            if emeta and emeta.get("md5"):
                md5_k = emeta["md5"]
                entry = emoji_meta_map.setdefault(md5_k, {})
                for fk in ("product_id", "cdn_url", "encrypt_url", "aes_key", "thumb_url"):
                    if emeta.get(fk) and not entry.get(fk):
                        entry[fk] = emeta[fk]
        elif base_type == 49:
            rec.update(parse_appmsg(text, sub_type))
        elif base_type == 10000:
            rec["type"] = "system"
            rec["content"] = parse_system_message(text)
        else:
            rec["type"] = f"other_{base_type}"
            rec["content"] = collapse_whitespace(text)[:500]

        out_records.append(rec)

    # Ensure last_sort_seq reflects the final message's sort key (or create_time * 1000 fallback)
    if raw_msgs:
        last_row = raw_msgs[-1][0]
        last_row_ss = effective_sort_seq(last_row[3], last_row[5])
        max_ss = max(max_ss, last_row_ss)
    if max_ss <= 0 and max_ct > 0:
        max_ss = max_ct * 1000

    jsonl_path = os.path.join(bundle_dir, "messages.jsonl")
    delta_path = os.path.join(bundle_dir, "latest_delta.jsonl")
    if use_inc:
        if out_records:
            write_jsonl_file(jsonl_path, out_records, append=True)
        write_jsonl_file(delta_path, out_records, append=False)
        verify_jsonl_integrity(delta_path, expected_count=len(out_records))
        total_msg_count = inc_state["prev_msg_count"] + len(out_records)
        total_img_stats = {k: inc_state["prev_img_stats"][k] + img_stats[k] for k in img_stats}
        prev_vid = inc_state.get("prev_vid_stats", {"original": 0, "thumbnail_only": 0, "not_downloaded": 0})
        total_vid_stats = {k: prev_vid.get(k, 0) + vid_stats[k] for k in vid_stats}
    else:
        write_jsonl_file(jsonl_path, out_records, append=False)
        if os.path.exists(delta_path):
            os.remove(delta_path)
        total_msg_count = len(out_records)
        total_img_stats = img_stats
        total_vid_stats = vid_stats

    # Persist lightweight sidecar emoji_meta.json (CDN/product_id metadata for get_emoji fallback)
    emoji_meta_path = os.path.join(bundle_dir, "emoji_meta.json")
    merged_emoji_meta: dict[str, dict[str, str]] = {}
    if use_inc and os.path.isfile(emoji_meta_path):
        try:
            with open(emoji_meta_path, "r", encoding="utf-8") as ef:
                existing_em = json.load(ef)
            if isinstance(existing_em, dict):
                merged_emoji_meta.update(existing_em)
        except Exception:
            pass
    for md5_k, entry in emoji_meta_map.items():
        if entry:
            cur_entry = merged_emoji_meta.setdefault(md5_k, {})
            for fk, fv in entry.items():
                if fv:
                    cur_entry[fk] = fv
    if merged_emoji_meta:
        with open(emoji_meta_path, "w", encoding="utf-8") as ef:
            json.dump(_sanitize_for_json(merged_emoji_meta), ef, ensure_ascii=False, indent=2)
        apply_perms(emoji_meta_path, is_dir=False)

    # Strict post-export check: physical single-line JSON count in messages.jsonl must match manifest message_count
    verified_count = verify_jsonl_integrity(jsonl_path, expected_count=total_msg_count)

    stt_stats = stt.stats if stt is not None else {"cached": 0, "transcribed": 0, "skipped": 0, "failed": 0}
    manifest = {
        "exported_at": datetime.datetime.now(TZ_SHANGHAI).isoformat(),
        "account_wxid": account_wxid,
        "contact": target_info,
        "is_group": is_group,
        "mode": "incremental" if use_inc else "full",
        "filter": {"since": since, "until": until},
        "message_count": verified_count,
        "last_delta_count": len(out_records),
        "images": total_img_stats,
        "last_delta_images": img_stats,
        "videos": total_vid_stats,
        "last_delta_videos": vid_stats,
        "voice_stt": stt_stats,
        "watermark": {
            "last_create_time": max_ct,
            "last_sort_seq": max_ss,
            "last_local_id": max_lid,
            "last_img_seq": img_seq,
            "last_vid_seq": vid_seq,
        },
        "files": {
            "messages": "messages.jsonl",
            "latest_delta": "latest_delta.jsonl" if use_inc else None,
            "images_dir": "images/",
            "videos_dir": "videos/",
        },
    }
    manifest_path = os.path.join(bundle_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(_sanitize_for_json(manifest), f, ensure_ascii=False, indent=2)
    apply_perms(manifest_path, is_dir=False)

    print(f"[+] Export complete: {bundle_dir}", flush=True)
    print(
        f"    total_messages={verified_count} (+{len(out_records)} new), "
        f"images={total_img_stats} (+{img_stats}), voice_stt={stt_stats}",
        flush=True,
    )
    return bundle_dir, manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Export WeChat 4.1.x chat history for specified contacts")
    parser.add_argument("--list-contacts", nargs="?", const="", help="List contacts matching optional keyword")
    parser.add_argument("--contact", help="Target contact remark, nickname, alias, or wxid")
    parser.add_argument("--since", help="Start date YYYY-MM-DD (inclusive)")
    parser.add_argument("--until", help="End date YYYY-MM-DD (inclusive)")
    parser.add_argument("--no-stt", action="store_true", help="Skip Gemini voice STT transcription")
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Append only new messages since last export (auto-full if first time)",
    )
    parser.add_argument(
        "--incremental-all",
        action="store_true",
        help="Incrementally update all contacts already exported in /output",
    )
    args = parser.parse_args()

    keys_path = os.environ.get("KEYS_FILE", "/secrets/keys.json")
    out_root = os.environ.get("EXPORT_OUT", "/output")
    with open(keys_path, "r", encoding="utf-8") as kf:
        keys = json.load(kf)
    wxid_dir_name = keys["wxid"]
    raw_account_wxid = keys.get("account_wxid") or wxid_dir_name
    wxid_dir = f"/config/xwechat_files/{wxid_dir_name}"
    db_root = os.path.join(wxid_dir, "db_storage")
    attach_root = os.path.join(wxid_dir, "msg", "attach")
    video_root = os.path.join(wxid_dir, "msg", "video")

    work_dir = tempfile.mkdtemp(prefix="woc_export_")
    try:
        contact_db = decrypt_db_snapshot(db_root, "contact/contact.db", keys["db_keys"]["contact/contact.db"], work_dir)
        contacts = load_contacts(contact_db)

        msg_rels = sorted(r for r in keys["db_keys"] if re.match(r"^message/message_\d+\.db$", r))
        msg_dbs = [decrypt_db_snapshot(db_root, r, keys["db_keys"][r], work_dir) for r in msg_rels]

        table_to_db: dict[str, list[str]] = {}
        table_counts: dict[str, int] = {}
        for mdb in msg_dbs:
            conn = connect_sqlite_utf8(mdb)
            try:
                for (tname,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                    cnt = conn.execute(f'SELECT count(*) FROM "{tname}"').fetchone()[0]
                    table_to_db.setdefault(tname, []).append(mdb)
                    table_counts[tname] = table_counts.get(tname, 0) + cnt
            finally:
                conn.close()

        user_msg_counts: dict[str, int] = {}
        for u in contacts:
            tname = "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()
            if tname in table_counts:
                user_msg_counts[u] = table_counts[tname]

        if args.list_contacts is not None:
            kw = args.list_contacts.lower()
            rows = []
            for u, cnt in sorted(user_msg_counts.items(), key=lambda x: -x[1]):
                c = contacts[u]
                if not kw or kw in c["display_name"].lower() or kw in c["nick_name"].lower() or kw in u.lower():
                    rows.append((cnt, c["display_name"], c["nick_name"], u))
            print(f"{'COUNT':>7}  {'DISPLAY_NAME':<24}  {'NICK_NAME':<20}  WXID")
            for cnt, disp, nick, u in rows[:50]:
                print(f"{cnt:>7}  {disp:<24}  {nick:<20}  {u}")
            print(f"\nTotal matched chats with messages: {len(rows)}")
            return

        if not args.contact and not args.incremental_all:
            parser.error("Specify --list-contacts, --contact <name/wxid>, or --incremental-all")

        target_wxids: list[str] = []
        if args.incremental_all:
            args.incremental = True
            target_wxids = discover_exported_wxids(out_root)
            if not target_wxids:
                print(f"[*] No existing exported contacts found in {out_root}.")
                return
            print(f"[*] Incremental-all: found {len(target_wxids)} existing contact(s)", flush=True)
        else:
            target_q = normalize_unicode_text(args.contact).strip()
            matches = []
            for u, c in contacts.items():
                if u == target_q or c["remark"] == target_q or c["nick_name"] == target_q or c["alias"] == target_q:
                    matches.append(u)
            if not matches:
                for u, c in contacts.items():
                    if target_q.lower() in c["display_name"].lower() or target_q.lower() in c["nick_name"].lower():
                        if u in user_msg_counts:
                            matches.append(u)
            if not matches:
                print(f"ERROR: No contact found matching '{target_q}'. Run --list-contacts first.", file=sys.stderr)
                sys.exit(1)
            if len(matches) > 1:
                print(f"ERROR: Multiple contacts match '{target_q}'. Please specify exact wxid:", file=sys.stderr)
                for u in matches:
                    print(f"  - {contacts[u]['display_name']} ({u}, msgs={user_msg_counts.get(u, 0)})", file=sys.stderr)
                sys.exit(1)
            target_wxids = [matches[0]]

        hardlink_db = decrypt_db_snapshot(
            db_root, "hardlink/hardlink.db", keys["db_keys"]["hardlink/hardlink.db"], work_dir
        )
        hardlink_idx = build_hardlink_index(hardlink_db, attach_root)
        video_hardlink_idx = build_video_hardlink_index(hardlink_db, video_root)

        emoticon_captions: dict[str, str] = {}
        if "emoticon/emoticon.db" in keys.get("db_keys", {}):
            try:
                emo_db = decrypt_db_snapshot(
                    db_root, "emoticon/emoticon.db", keys["db_keys"]["emoticon/emoticon.db"], work_dir
                )
                emoticon_captions = load_emoticon_captions(emo_db)
            except Exception as e:
                print(f"[!] Warning: could not load emoticon.db captions: {e}", file=sys.stderr)

        media_rels = sorted(r for r in keys["db_keys"] if re.match(r"^message/media_\d+\.db$", r))
        voice_by_svrid: dict[int, bytes] = {}
        voice_by_chat_local: dict[tuple[str, int], bytes] = {}
        target_set = set(target_wxids)
        for mrel in media_rels:
            vdb = decrypt_db_snapshot(db_root, mrel, keys["db_keys"][mrel], work_dir)
            vconn = connect_sqlite_utf8(vdb)
            try:
                id_to_chat = {r[0]: r[1] for r in vconn.execute("SELECT rowid, user_name FROM Name2Id")}
                for cid, _ctime, lid, svrid, vdata in vconn.execute(
                    "SELECT chat_name_id, create_time, local_id, svr_id, voice_data FROM VoiceInfo"
                ):
                    if vdata:
                        if svrid:
                            voice_by_svrid[svrid] = bytes(vdata)
                        cname = id_to_chat.get(cid, "")
                        if cname in target_set:
                            voice_by_chat_local[(cname, lid)] = bytes(vdata)
            finally:
                vconn.close()

        stt = GeminiSTT(os.path.join(out_root, ".stt_cache.json"), enabled=not args.no_stt)
        dat_aes = keys.get("dat_aes_key")
        dat_xor = keys.get("dat_xor_key")
        ensure_dir(out_root)

        for target_wxid in target_wxids:
            target_info = contacts.get(
                target_wxid,
                {
                    "username": target_wxid,
                    "remark": "",
                    "nick_name": "",
                    "alias": "",
                    "display_name": target_wxid,
                },
            )
            target_table = "Msg_" + hashlib.md5(target_wxid.encode("utf-8")).hexdigest()
            if target_table not in table_to_db:
                print(
                    f"ERROR: No message table found for {target_info['display_name']} ({target_wxid})",
                    file=sys.stderr,
                )
                if len(target_wxids) == 1:
                    sys.exit(1)
                continue

            export_single_contact(
                target_wxid=target_wxid,
                target_info=target_info,
                msg_db_paths=table_to_db[target_table],
                contacts=contacts,
                raw_account_wxid=raw_account_wxid,
                out_root=out_root,
                attach_root=attach_root,
                hardlink_idx=hardlink_idx,
                video_root=video_root,
                video_hardlink_idx=video_hardlink_idx,
                voice_by_svrid=voice_by_svrid,
                voice_by_chat_local=voice_by_chat_local,
                stt=stt,
                dat_aes=dat_aes,
                dat_xor=dat_xor,
                emoticon_captions=emoticon_captions,
                incremental=args.incremental,
                since=args.since,
                until=args.until,
                work_dir=work_dir,
            )

        stt.save_cache()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
