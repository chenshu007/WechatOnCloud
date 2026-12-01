#!/usr/bin/env python3
"""
Unit tests for Part 3 (`woc-chat-mcp` / `export_contact.py`) RAM optimizations:
  1. Streaming `verify_jsonl_integrity` (O(1) RAM, strict validation semantics)
  2. Immediate temp snapshot cleanup in `decrypt_db_snapshot` and per-DB cleanup in `list_contacts`
  3. Streaming `read_messages` pagination & date/delta filtering
  4. Single-pass streaming `search_messages` with sliding context & early termination
  5. O(1) `get_video` / `get_emoji` last-match-wins selection
  6. `_EMOTICON_DB_CACHE` TTL expiration, eviction, and `gc.collect()`
"""
import dataclasses
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOOLS_DIR)
import export_contact as ec  # noqa: E402


def _load_mcp_server_module():
    """
    Import `mcp_server` directly if `mcp` is installed (e.g. inside the container).
    Otherwise load `mcp_server.py` into an isolated module with lightweight shims so
    all pure-helper and tool-level RAM-optimization tests execute locally without skips
    and without polluting `sys.modules` for other test modules.
    """
    try:
        import mcp_server as real_ms

        return real_ms
    except ImportError:
        pass

    class _DummyMCPServer:
        def __init__(self, name: str):
            self.name = name

        def tool(self):
            def _decorator(fn):
                return fn

            return _decorator

        def run(self, *args, **kwargs):
            return None

    @dataclasses.dataclass
    class _DummyTextContent:
        type: str
        text: str

    @dataclasses.dataclass
    class _DummyImageContent:
        type: str
        data: str
        mimeType: str

    mcp_mod = types.ModuleType("mcp")
    mcp_server_pkg = types.ModuleType("mcp.server")
    mcp_mcpserver_mod = types.ModuleType("mcp.server.mcpserver")
    mcp_mcpserver_mod.MCPServer = _DummyMCPServer
    mcp_types_mod = types.ModuleType("mcp.types")
    mcp_types_mod.ImageContent = _DummyImageContent
    mcp_types_mod.TextContent = _DummyTextContent

    shim_modules = {
        "mcp": mcp_mod,
        "mcp.server": mcp_server_pkg,
        "mcp.server.mcpserver": mcp_mcpserver_mod,
        "mcp.types": mcp_types_mod,
    }
    spec = importlib.util.spec_from_file_location(
        "_mcp_server_ram_test_isolated",
        os.path.join(TOOLS_DIR, "mcp_server.py"),
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, shim_modules):
        spec.loader.exec_module(mod)
    return mod


def _write_bundle(out_root: str, wxid: str, display_name: str, messages: list[dict], delta: list[dict] | None = None) -> str:
    bdir = os.path.join(out_root, f"{display_name}_123456")
    os.makedirs(bdir, exist_ok=True)
    with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "contact": {
                    "username": wxid,
                    "display_name": display_name,
                    "nick_name": display_name,
                    "remark": "",
                    "alias": "",
                }
            },
            f,
            ensure_ascii=False,
        )
    with open(os.path.join(bdir, "messages.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for m in messages:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    if delta is not None:
        with open(os.path.join(bdir, "latest_delta.jsonl"), "w", encoding="utf-8", newline="\n") as f:
            for m in delta:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
    return bdir


class TestStreamingVerifyJsonlIntegrity(unittest.TestCase):
    def test_valid_and_empty_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "messages.jsonl")
            # Empty file matches expected_count=0, rejects expected_count=1
            with open(p, "wb") as f:
                pass
            self.assertEqual(ec.verify_jsonl_integrity(p, expected_count=0), 0)
            with self.assertRaises(RuntimeError):
                ec.verify_jsonl_integrity(p, expected_count=1)

            # Valid file with escaped newlines, U+2028/U+2029, and 4-byte emoji
            records = [
                {"id": 1, "content": "line1\nline2\r\nline3\u2028line4\u2029🎉"},
                {"id": 2, "content": "hello"},
            ]
            ec.write_jsonl_file(p, records)
            self.assertEqual(ec.verify_jsonl_integrity(p, expected_count=2), 2)

            # Count mismatch (both too low and too high)
            with self.assertRaises(RuntimeError):
                ec.verify_jsonl_integrity(p, expected_count=1)
            with self.assertRaises(RuntimeError):
                ec.verify_jsonl_integrity(p, expected_count=3)

    def test_rejects_missing_trailing_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "no_nl.jsonl")
            with open(p, "wb") as f:
                f.write(b'{"id": 1}\n{"id": 2}')
            with self.assertRaisesRegex(RuntimeError, "does not end with newline"):
                ec.verify_jsonl_integrity(p, expected_count=2)

    def test_rejects_embedded_cr_and_unicode_line_separators(self):
        with tempfile.TemporaryDirectory() as tmp:
            # CRLF line ending
            p_crlf = os.path.join(tmp, "crlf.jsonl")
            with open(p_crlf, "wb") as f:
                f.write(b'{"id": 1}\r\n')
            with self.assertRaisesRegex(RuntimeError, "CR-containing"):
                ec.verify_jsonl_integrity(p_crlf, expected_count=1)

            # Bare CR inside line
            p_cr = os.path.join(tmp, "cr.jsonl")
            with open(p_cr, "wb") as f:
                f.write(b'{"id": 1, "c": "a\rb"}\n')
            with self.assertRaisesRegex(RuntimeError, "CR-containing"):
                ec.verify_jsonl_integrity(p_cr, expected_count=1)

            # Raw U+2028 / U+2029 / U+0085 inside line or right before LF
            for name, payload in (
                ("ls_mid.jsonl", '{"id": 1, "c": "a\u2028b"}\n'),
                ("ps_mid.jsonl", '{"id": 1, "c": "a\u2029b"}\n'),
                ("nel_mid.jsonl", '{"id": 1, "c": "a\x85b"}\n'),
                ("ls_end.jsonl", '{"id": 1}\u2028\n'),
            ):
                p = os.path.join(tmp, name)
                with open(p, "wb") as f:
                    f.write(payload.encode("utf-8"))
                with self.assertRaisesRegex(RuntimeError, "unescaped line separator"):
                    ec.verify_jsonl_integrity(p, expected_count=1)

    def test_rejects_corrupt_non_dict_blank_and_invalid_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Corrupt JSON
            p_bad = os.path.join(tmp, "bad.jsonl")
            with open(p_bad, "wb") as f:
                f.write(b'{"id": 1}\n{not json\n')
            with self.assertRaisesRegex(RuntimeError, "Invalid JSON"):
                ec.verify_jsonl_integrity(p_bad, expected_count=2)

            # Non-dict JSON (list, string, int)
            for idx, raw in enumerate((b"[1, 2, 3]\n", b'"hello"\n', b"42\n", b"null\n")):
                p_nd = os.path.join(tmp, f"nondict_{idx}.jsonl")
                with open(p_nd, "wb") as f:
                    f.write(raw)
                with self.assertRaisesRegex(RuntimeError, "not a JSON object"):
                    ec.verify_jsonl_integrity(p_nd, expected_count=1)

            # Blank line
            p_blank = os.path.join(tmp, "blank.jsonl")
            with open(p_blank, "wb") as f:
                f.write(b'{"id": 1}\n\n')
            with self.assertRaisesRegex(RuntimeError, "empty"):
                ec.verify_jsonl_integrity(p_blank, expected_count=2)

            # Invalid UTF-8 bytes
            p_utf8 = os.path.join(tmp, "badutf8.jsonl")
            with open(p_utf8, "wb") as f:
                f.write(b'{"id": 1, "c": "\xff\xfe"}\n')
            with self.assertRaises(UnicodeDecodeError):
                ec.verify_jsonl_integrity(p_utf8, expected_count=1)


class TestDecryptDbSnapshotCleanup(unittest.TestCase):
    def test_decrypt_db_snapshot_removes_snap_files_immediately_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_root = os.path.join(tmp, "db_storage")
            work_dir = os.path.join(tmp, "work")
            os.makedirs(os.path.join(db_root, "message"))
            src_base = os.path.join(db_root, "message", "message_0.db")
            for ext, data in (("", b"0123456789abcdef" + b"X" * 32), ("-wal", b"waldata"), ("-shm", b"shmdata")):
                with open(src_base + ext, "wb") as f:
                    f.write(data)

            snap_base = os.path.join(work_dir, "snap", "message__message_0.db")
            plain_base = os.path.join(work_dir, "plain", "message__message_0.db")
            saw_snap_during_export = {}

            def _fake_sqlcipher(cmd, input=None, **kwargs):
                saw_snap_during_export["cmd"] = cmd
                for ext in ("", "-wal", "-shm"):
                    saw_snap_during_export[ext] = os.path.exists(snap_base + ext)
                with open(plain_base, "wb") as pf:
                    pf.write(b"SQLite format 3\x00")
                return mock.Mock(returncode=0, stderr="", stdout="")

            with mock.patch.object(ec.subprocess, "run", side_effect=_fake_sqlcipher):
                out_plain = ec.decrypt_db_snapshot(db_root, "message/message_0.db", "aa" * 32, work_dir)

            self.assertEqual(out_plain, plain_base)
            self.assertTrue(os.path.isfile(plain_base))
            # Snap + WAL + SHM were present during sqlcipher_export
            self.assertTrue(saw_snap_during_export[""])
            self.assertTrue(saw_snap_during_export["-wal"])
            self.assertTrue(saw_snap_during_export["-shm"])
            # All 3 snap files must be deleted immediately after decrypt_db_snapshot returns
            for ext in ("", "-wal", "-shm"):
                self.assertFalse(os.path.exists(snap_base + ext), f"snap{ext} was not removed")

    def test_decrypt_db_snapshot_removes_snap_files_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_root = os.path.join(tmp, "db_storage")
            work_dir = os.path.join(tmp, "work")
            os.makedirs(os.path.join(db_root, "message"))
            src_base = os.path.join(db_root, "message", "message_0.db")
            for ext in ("", "-wal", "-shm"):
                with open(src_base + ext, "wb") as f:
                    f.write(b"0123456789abcdef")

            snap_base = os.path.join(work_dir, "snap", "message__message_0.db")
            with mock.patch.object(
                ec.subprocess,
                "run",
                return_value=mock.Mock(returncode=1, stderr="bad key", stdout=""),
            ):
                with self.assertRaises(RuntimeError):
                    ec.decrypt_db_snapshot(db_root, "message/message_0.db", "bb" * 32, work_dir)

            for ext in ("", "-wal", "-shm"):
                self.assertFalse(os.path.exists(snap_base + ext))


class TestMcpServerRamOptimizations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ms = _load_mcp_server_module()

    def setUp(self):
        # Reset emoticon cache cleanly before every test
        with self.ms._EMOTICON_DB_CACHE_LOCK:
            self.ms._reset_emoticon_cache_locked()

    def test_streaming_read_messages_pagination_filtering_and_delta(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            msgs = [
                {"id": i + 1, "type": "text", "timestamp": f"2026-11-{10 + i:02d}T12:00:00+08:00", "content": f"msg {i + 1}"}
                for i in range(6)
            ]
            delta = msgs[-2:]
            _write_bundle(tmp, "wxid_peer", "Peer", msgs, delta=delta)

            with mock.patch.object(ms, "EXPORT_OUT", tmp):
                # Page 1: offset=0, limit=2
                r1 = ms.read_messages(contact="wxid_peer", offset=0, limit=2)
                self.assertTrue(r1["ok"])
                self.assertEqual(
                    set(r1.keys()),
                    {
                        "ok",
                        "bundle_name",
                        "contact",
                        "only_delta",
                        "total_matched",
                        "offset",
                        "limit",
                        "returned",
                        "has_more",
                        "messages",
                    },
                )
                self.assertEqual(r1["total_matched"], 6)
                self.assertEqual(r1["offset"], 0)
                self.assertEqual(r1["limit"], 2)
                self.assertEqual(r1["returned"], 2)
                self.assertTrue(r1["has_more"])
                self.assertEqual([m["id"] for m in r1["messages"]], [1, 2])

                # Middle page: offset=2, limit=2
                r2 = ms.read_messages(contact="wxid_peer", offset=2, limit=2)
                self.assertEqual([m["id"] for m in r2["messages"]], [3, 4])
                self.assertEqual(r2["total_matched"], 6)
                self.assertTrue(r2["has_more"])

                # Final exact page: offset=4, limit=2
                r3 = ms.read_messages(contact="wxid_peer", offset=4, limit=2)
                self.assertEqual([m["id"] for m in r3["messages"]], [5, 6])
                self.assertEqual(r3["returned"], 2)
                self.assertFalse(r3["has_more"])

                # Past end: offset=10, limit=2
                r4 = ms.read_messages(contact="wxid_peer", offset=10, limit=2)
                self.assertEqual(r4["total_matched"], 6)
                self.assertEqual(r4["returned"], 0)
                self.assertFalse(r4["has_more"])
                self.assertEqual(r4["messages"], [])

                # Date range filter + pagination (Nov 11..Nov 14 => ids 2,3,4,5)
                r5 = ms.read_messages(contact="wxid_peer", since="2026-11-11", until="2026-11-14", offset=1, limit=2)
                self.assertEqual(r5["total_matched"], 4)
                self.assertEqual(r5["returned"], 2)
                self.assertTrue(r5["has_more"])
                self.assertEqual([m["id"] for m in r5["messages"]], [3, 4])

                # only_delta=True
                r6 = ms.read_messages(contact="wxid_peer", only_delta=True, offset=0, limit=1)
                self.assertTrue(r6["only_delta"])
                self.assertEqual(r6["total_matched"], 2)
                self.assertEqual(r6["returned"], 1)
                self.assertTrue(r6["has_more"])
                self.assertEqual([m["id"] for m in r6["messages"]], [5])

    def test_streaming_search_messages_boundaries_overlapping_and_early_stop(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            msgs = [
                {"id": 0, "content": "ALPHA at start"},
                {"id": 1, "content": "plain 1"},
                {"id": 2, "content": "plain 2", "transcript": "voice alpha overlap A"},
                {"id": 3, "content": "plain 3", "quote": {"content": "quoted Alpha overlap B"}},
                {"id": 4, "content": "plain 4"},
                {"id": 5, "content": "plain 5", "meta": {"title": "link alpha", "description": ""}},
                {"id": 6, "content": "plain 6", "meta": {"title": "", "description": "desc alpha at end"}},
            ]
            bdir = _write_bundle(tmp, "wxid_peer", "Peer", msgs)

            with mock.patch.object(ms, "EXPORT_OUT", tmp):
                res = ms.search_messages(contact="wxid_peer", keyword="alpha", limit=10)
                self.assertTrue(res["ok"])
                self.assertEqual(
                    set(res.keys()),
                    {"ok", "bundle_name", "contact", "keyword", "returned", "hits"},
                )
                self.assertEqual(res["returned"], 5)
                hits = res["hits"]

                # Hit at index 0: empty context_before, 2 context_after
                self.assertEqual(hits[0]["index"], 0)
                self.assertEqual([m["id"] for m in hits[0]["context_before"]], [])
                self.assertEqual([m["id"] for m in hits[0]["context_after"]], [1, 2])

                # Overlapping hits at index 2 and index 3
                self.assertEqual(hits[1]["index"], 2)
                self.assertEqual([m["id"] for m in hits[1]["context_before"]], [0, 1])
                self.assertEqual([m["id"] for m in hits[1]["context_after"]], [3, 4])

                self.assertEqual(hits[2]["index"], 3)
                self.assertEqual([m["id"] for m in hits[2]["context_before"]], [1, 2])
                self.assertEqual([m["id"] for m in hits[2]["context_after"]], [4, 5])

                # Hit at index N-2 (5): 2 context_before, 1 context_after
                self.assertEqual(hits[3]["index"], 5)
                self.assertEqual([m["id"] for m in hits[3]["context_before"]], [3, 4])
                self.assertEqual([m["id"] for m in hits[3]["context_after"]], [6])

                # Hit at index N-1 (6): 2 context_before, 0 context_after
                self.assertEqual(hits[4]["index"], 6)
                self.assertEqual([m["id"] for m in hits[4]["context_before"]], [4, 5])
                self.assertEqual([m["id"] for m in hits[4]["context_after"]], [])

            # Early termination proof: append an unparseable sentinel line after index 4;
            # searching with limit=2 (hits at 0 and 2) must stop right after reading index 4
            # and never reach the corrupt line!
            p_early = os.path.join(bdir, "early_stop.jsonl")
            with open(p_early, "w", encoding="utf-8", newline="\n") as f:
                for m in msgs[:5]:  # indices 0..4; hits at 0, 2, 3 -> limit=2 hits are 0 and 2
                    f.write(json.dumps(m, ensure_ascii=False) + "\n")
                f.write("{CORRUPT_SENTINEL_MUST_NOT_BE_READ\n")

            early_hits = ms._stream_search_messages(p_early, "alpha", limit=2)
            self.assertEqual(len(early_hits), 2)
            self.assertEqual([h["index"] for h in early_hits], [0, 2])
            self.assertEqual([m["id"] for m in early_hits[0]["context_after"]], [1, 2])
            self.assertEqual([m["id"] for m in early_hits[1]["context_before"]], [0, 1])
            self.assertEqual([m["id"] for m in early_hits[1]["context_after"]], [3, 4])

    def test_o1_video_and_emoji_last_match_semantics(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            vkey_dup = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            vkey_last = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            md5_dup = "11111111111111111111111111111111"
            md5_last = "22222222222222222222222222222222"
            msgs = [
                {"id": 1, "type": "text", "content": "hi"},
                {"id": 2, "type": "video", "video_key": vkey_dup, "video_md5": vkey_dup, "tag": "first_dup_vid"},
                {"id": 3, "type": "emoji", "emoji_md5": md5_dup, "tag": "first_dup_emo"},
                {"id": 4, "type": "video", "video_key": vkey_dup, "video_md5": vkey_dup, "tag": "second_dup_vid"},
                {"id": 5, "type": "emoji", "emoji_md5": md5_dup, "tag": "second_dup_emo"},
                {"id": 6, "type": "video", "video_key": vkey_last, "video_md5": vkey_last, "tag": "latest_vid"},
                {"id": 7, "type": "emoji", "emoji_md5": md5_last, "tag": "latest_emo"},
            ]
            bdir = _write_bundle(tmp, "wxid_peer", "Peer", msgs)
            msg_path = os.path.join(bdir, "messages.jsonl")

            # Video: no filter -> target is None, last_video is id=6
            t, last = ms._find_target_video_msg(msg_path)
            self.assertIsNone(t)
            self.assertEqual(last["id"], 6)
            # Video: duplicate key -> last match wins (id=4)
            t, last = ms._find_target_video_msg(msg_path, video_key=vkey_dup)
            self.assertEqual(t["id"], 4)
            self.assertEqual(t["tag"], "second_dup_vid")
            self.assertEqual(last["id"], 6)
            # Video: exact message_id -> id=2
            t, _ = ms._find_target_video_msg(msg_path, message_id=2)
            self.assertEqual(t["id"], 2)
            # Video: unmatched id -> None
            t, _ = ms._find_target_video_msg(msg_path, message_id=999)
            self.assertIsNone(t)

            # Emoji: no filter -> target is None, last_emoji is id=7
            t, last = ms._find_target_emoji_msg(msg_path)
            self.assertIsNone(t)
            self.assertEqual(last["id"], 7)
            # Emoji: duplicate md5 -> last match wins (id=5)
            t, last = ms._find_target_emoji_msg(msg_path, req_md5=md5_dup.upper())
            self.assertEqual(t["id"], 5)
            self.assertEqual(t["tag"], "second_dup_emo")
            self.assertEqual(last["id"], 7)
            # Emoji: exact message_id -> id=3
            t, _ = ms._find_target_emoji_msg(msg_path, message_id=3)
            self.assertEqual(t["id"], 3)

            # Verify get_video / get_emoji tool-level fallback selects last video / last emoji
            os.makedirs(os.path.join(bdir, "videos"), exist_ok=True)
            with open(os.path.join(bdir, "videos", "0001_6.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0thumb")
            msgs[5]["video_thumb_path"] = "videos/0001_6.jpg"
            _write_bundle(tmp, "wxid_peer", "Peer", msgs)

            with mock.patch.object(ms, "EXPORT_OUT", tmp), mock.patch.object(ms, "_get_wechat_video_root", return_value=""):
                vres = ms.get_video(contact="wxid_peer")
                self.assertIsInstance(vres, list)
                vmeta = json.loads(vres[0].text)
                self.assertEqual(vmeta["message_id"], 6)
                self.assertEqual(vmeta["video_key"], vkey_last)

    def test_emoticon_db_cache_ttl_expiration_and_gc_eviction(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            wx_root = os.path.join(tmp, "wx")
            emo_dir = os.path.join(wx_root, "db_storage", "emoticon")
            os.makedirs(emo_dir)
            emo_db_src = os.path.join(emo_dir, "emoticon.db")

            # Create a real plain SQLite emoticon.db to return from mocked decrypt_db_snapshot
            conn = sqlite3.connect(emo_db_src)
            conn.execute(
                "CREATE TABLE kStoreEmoticonCaptionsTable (package_id_ TEXT, md5_ TEXT, language_ TEXT, caption_ TEXT)"
            )
            conn.execute(
                "INSERT INTO kStoreEmoticonCaptionsTable VALUES ('pkg1', '11223344556677889900aabbccddeeff', 'zh_cn', '加油')"
            )
            conn.commit()
            conn.close()

            keys_path = os.path.join(tmp, "keys.json")
            with open(keys_path, "w", encoding="utf-8") as f:
                json.dump({"wxid": "wxid_me", "db_keys": {"emoticon/emoticon.db": "00" * 32}}, f)

            decrypt_calls = []

            def _fake_decrypt(db_root, rel_path, key_hex, work_dir):
                decrypt_calls.append(rel_path)
                dst = os.path.join(work_dir, "emoticon.db")
                with open(emo_db_src, "rb") as sf, open(dst, "wb") as df:
                    df.write(sf.read())
                return dst

            fake_now = [1000.0]

            with mock.patch.object(ms, "KEYS_FILE", keys_path), mock.patch.object(
                ms, "EMOTICON_CACHE_TTL_SEC", 60.0
            ), mock.patch.object(ms.time, "monotonic", side_effect=lambda: fake_now[0]), mock.patch.object(
                ec, "decrypt_db_snapshot", side_effect=_fake_decrypt
            ), mock.patch.object(ms.gc, "collect") as mock_gc:
                # 1. Cold miss -> decrypts once and caches
                idx1 = ms._load_emoticon_db_index(wx_root)
                self.assertEqual(idx1["captions"]["11223344556677889900aabbccddeeff"], "加油")
                self.assertEqual(len(decrypt_calls), 1)
                self.assertEqual(mock_gc.call_count, 0)

                # 2. Within TTL (+30s) -> cache hit, no decrypt, no gc
                fake_now[0] = 1030.0
                idx2 = ms._load_emoticon_db_index(wx_root)
                self.assertEqual(idx2["captions"]["11223344556677889900aabbccddeeff"], "加油")
                self.assertEqual(len(decrypt_calls), 1)
                self.assertEqual(mock_gc.call_count, 0)

                # 3. Past TTL (+61s) -> evicted + gc.collect() + refreshed
                fake_now[0] = 1061.0
                idx3 = ms._load_emoticon_db_index(wx_root)
                self.assertEqual(idx3["captions"]["11223344556677889900aabbccddeeff"], "加油")
                self.assertEqual(len(decrypt_calls), 2)
                self.assertEqual(mock_gc.call_count, 1)

                # 4. Direct eviction after TTL expires clears dicts and calls gc.collect()
                fake_now[0] = 1200.0
                self.assertTrue(ms._evict_emoticon_cache_if_expired())
                self.assertEqual(mock_gc.call_count, 2)
                self.assertIsNone(ms._EMOTICON_DB_CACHE["sig"])
                self.assertEqual(ms._EMOTICON_DB_CACHE["captions"], {})
                self.assertEqual(ms._EMOTICON_DB_CACHE["store_files"], {})
                self.assertEqual(ms._EMOTICON_DB_CACHE["non_store"], {})

                # 5. Calling eviction when already empty is a no-op (no extra gc.collect)
                self.assertFalse(ms._evict_emoticon_cache_if_expired())
                self.assertEqual(mock_gc.call_count, 2)

    def test_list_contacts_deletes_each_decrypted_msg_db_immediately_and_runs_gc(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            keys_path = os.path.join(tmp, "keys.json")
            out_dir = os.path.join(tmp, "out")
            os.makedirs(out_dir)
            with open(keys_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "wxid": "wxid_me",
                        "db_keys": {
                            "contact/contact.db": "00" * 32,
                            "message/message_0.db": "11" * 32,
                            "message/message_1.db": "22" * 32,
                        },
                    },
                    f,
                )

            target_wxid = "wxid_peer"
            tname = "Msg_" + hashlib.md5(target_wxid.encode("utf-8")).hexdigest()
            plain_files_seen_at_decrypt: dict[str, list[str]] = {}

            def _fake_decrypt(db_root, rel_path, key_hex, work_dir):
                plain_dir = os.path.join(work_dir, "plain")
                os.makedirs(plain_dir, exist_ok=True)
                plain_files_seen_at_decrypt[rel_path] = sorted(os.listdir(plain_dir))
                out_db = os.path.join(plain_dir, rel_path.replace("/", "__"))
                conn = sqlite3.connect(out_db)
                if rel_path == "contact/contact.db":
                    conn.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
                    conn.execute("INSERT INTO contact VALUES (?, ?, ?, ?)", (target_wxid, "Peer", "Peer", ""))
                else:
                    conn.execute(f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY)')
                    conn.execute(f'INSERT INTO "{tname}" VALUES (1)')
                    conn.execute(f'INSERT INTO "{tname}" VALUES (2)')
                conn.commit()
                conn.close()
                return out_db

            with mock.patch.object(ms, "KEYS_FILE", keys_path), mock.patch.object(
                ms, "EXPORT_OUT", out_dir
            ), mock.patch.object(ec, "decrypt_db_snapshot", side_effect=_fake_decrypt), mock.patch.object(
                ms.gc, "collect"
            ) as mock_gc:
                res = ms.list_contacts()

            # When message_0.db is decrypted, contact.db is already deleted;
            # when message_1.db is decrypted, message_0.db is already deleted!
            self.assertEqual(plain_files_seen_at_decrypt["contact/contact.db"], [])
            self.assertEqual(plain_files_seen_at_decrypt["message/message_0.db"], [])
            self.assertEqual(plain_files_seen_at_decrypt["message/message_1.db"], [])
            self.assertEqual(res["total_matched"], 1)
            self.assertEqual(res["contacts"][0]["message_count"], 4)
            self.assertGreaterEqual(mock_gc.call_count, 1)


if __name__ == "__main__":
    unittest.main()
