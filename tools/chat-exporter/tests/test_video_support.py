#!/usr/bin/env python3
"""Unit tests for WeChat 4.1.x video metadata export and get_video MCP tool."""
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import export_contact as ec  # noqa: E402
from tests.test_exporter_fixes import _create_fixture_dbs  # noqa: E402


SAMPLE_VIDEO_XML = (
    '<?xml version="1.0"?>'
    '<msg><videomsg length="123456" playlength="7" '
    'md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" '
    'newmd5="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" '
    'fromusername="wxid_peer" /></msg>'
)


class TestVideoExport(unittest.TestCase):
    def test_parse_video_xml(self):
        info = ec.parse_video_xml(SAMPLE_VIDEO_XML)
        self.assertEqual(info["md5"], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(info["newmd5"], "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
        self.assertEqual(info["duration_sec"], 7)
        self.assertEqual(info["length"], 123456)

        empty = ec.parse_video_xml("not xml")
        self.assertEqual(empty["md5"], "")
        self.assertEqual(empty["duration_sec"], 0)

    def test_find_video_files_prefers_hd_cover_and_resolves_hardlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            vroot = os.path.join(tmp, "video")
            ym_dir = os.path.join(vroot, "2026-11")
            os.makedirs(ym_dir)
            stem = "cccccccccccccccccccccccccccccccc"
            mp4 = os.path.join(ym_dir, f"{stem}.mp4")
            hd_jpg = os.path.join(ym_dir, f"{stem}.jpg")
            sm_jpg = os.path.join(ym_dir, f"{stem}_thumb.jpg")
            for p, data in ((mp4, b"fake-mp4-data"), (hd_jpg, b"hd-jpg-bytes"), (sm_jpg, b"sm")):
                with open(p, "wb") as f:
                    f.write(data)

            # 1. Packed hash lookup
            res = ec.find_video_files(
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                [stem],
                1793505600,
                {},
                vroot,
            )
            self.assertEqual(res["mp4"], mp4)
            self.assertEqual(res["thumb"], hd_jpg)
            self.assertEqual(res["video_key"], stem)
            self.assertEqual(res["video_ym"], "2026-11")

            # 2. Hardlink index lookup when packed_hashes is empty
            hl_db = os.path.join(tmp, "hardlink.db")
            conn = sqlite3.connect(hl_db)
            conn.execute("CREATE TABLE dir2id (username TEXT)")
            conn.execute("INSERT INTO dir2id (rowid, username) VALUES (50, '2026-11')")
            conn.execute(
                "CREATE TABLE video_hardlink_info_v4 (md5 TEXT, file_name TEXT, dir1 INTEGER)"
            )
            conn.execute(
                "INSERT INTO video_hardlink_info_v4 VALUES (?, ?, 50)",
                ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", f"{stem}.mp4"),
            )
            conn.commit()
            conn.close()
            vidx = ec.build_video_hardlink_index(hl_db, vroot)
            res2 = ec.find_video_files(
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                [],
                1793505600,
                vidx,
                vroot,
            )
            self.assertEqual(res2["mp4"], mp4)
            self.assertEqual(res2["thumb"], hd_jpg)

            # 3. Thumbnail-only fallback when .mp4 is absent
            os.remove(mp4)
            os.remove(hd_jpg)
            res3 = ec.find_video_files("", [stem], 1793505600, {}, vroot)
            self.assertIsNone(res3["mp4"])
            self.assertEqual(res3["thumb"], sm_jpg)

    def test_export_single_contact_video_metadata_and_thumb(self):
        with tempfile.TemporaryDirectory() as tmp:
            vroot = os.path.join(tmp, "video")
            ym_dir = os.path.join(vroot, "2026-11")
            os.makedirs(ym_dir)
            stem = "cccccccccccccccccccccccccccccccc"
            with open(os.path.join(ym_dir, f"{stem}.mp4"), "wb") as f:
                f.write(b"0" * 128)
            with open(os.path.join(ym_dir, f"{stem}.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0dummyjpg")

            target = "wxid_peer"
            me = "wxid_me"
            _, msg_db = _create_fixture_dbs(
                tmp,
                contacts_rows=[
                    (me, "", "Me", ""),
                    (target, "", "Peer", ""),
                ],
                name2id_rows=[(1, me), (2, target)],
                target_wxid=target,
                msg_rows=[
                    (
                        10,
                        100010,
                        43,
                        1793505600000,
                        2,
                        1793505600,
                        SAMPLE_VIDEO_XML.encode("utf-8"),
                        0,
                        b"\x0a\x20" + stem.encode("ascii"),
                    )
                ],
            )
            out_root = os.path.join(tmp, "out")
            bundle_dir, manifest = ec.export_single_contact(
                target_wxid=target,
                target_info={"username": target, "remark": "", "nick_name": "Peer", "alias": "", "display_name": "Peer"},
                msg_db_paths=[msg_db],
                contacts={
                    me: {"username": me, "display_name": "Me"},
                    target: {"username": target, "display_name": "Peer"},
                },
                raw_account_wxid=me,
                out_root=out_root,
                video_root=vroot,
            )
            self.assertEqual(manifest["videos"], {"original": 1, "thumbnail_only": 0, "not_downloaded": 0})
            self.assertEqual(manifest["watermark"]["last_vid_seq"], 1)
            with open(os.path.join(bundle_dir, "messages.jsonl"), "r", encoding="utf-8") as f:
                rec = json.loads(f.readline())
            self.assertEqual(rec["type"], "video")
            self.assertEqual(rec["duration_sec"], 7)
            self.assertEqual(rec["video_key"], stem)
            self.assertEqual(rec["video_ym"], "2026-11")
            self.assertEqual(rec["video_status"], "original")
            self.assertTrue(rec["video_thumb_path"].startswith("videos/0001_10.jpg"))
            self.assertTrue(os.path.isfile(os.path.join(bundle_dir, rec["video_thumb_path"])))
            # Zero mp4 duplication by default during sync_contact
            self.assertFalse(os.path.exists(os.path.join(bundle_dir, "videos", f"{stem}.mp4")))


class TestGetVideoMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import mcp_server as ms

            cls.ms = ms
        except ImportError:
            cls.ms = None

    def setUp(self):
        if self.ms is None:
            self.skipTest("mcp package not installed in local python environment")

    def test_frame_count_and_timestamps(self):
        ms = self.ms
        self.assertEqual(ms._compute_frame_count(3.0, None), 4)
        self.assertEqual(ms._compute_frame_count(7.0, None), 5)
        self.assertEqual(ms._compute_frame_count(30.0, None), 6)
        self.assertEqual(ms._compute_frame_count(7.0, 20), 12)
        self.assertEqual(ms._compute_frame_count(7.0, 0), 1)

        ts = ms._compute_sample_timestamps(10.0, 5)
        self.assertEqual(len(ts), 5)
        self.assertTrue(all(0.0 < t < 10.0 for t in ts))
        self.assertEqual(ts, sorted(ts))

    def test_resolve_live_video_blocks_traversal(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            mp4, thumb = ms._resolve_live_video_files(tmp, "../../etc/passwd", "../2026-11")
            self.assertIsNone(mp4)
            self.assertIsNone(thumb)

    def test_get_video_thumbnail_fallback_and_ffmpeg_extraction(self):
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            out_root = os.path.join(tmp, "out")
            vroot = os.path.join(tmp, "wechat_video")
            os.makedirs(os.path.join(vroot, "2026-11"))
            bdir = os.path.join(out_root, "Peer_123456")
            os.makedirs(os.path.join(bdir, "videos"))
            stem = "cccccccccccccccccccccccccccccccc"
            with open(os.path.join(bdir, "videos", "0001_101.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0thumb")
            with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"contact": {"username": "wxid_peer", "display_name": "Peer", "nick_name": "Peer", "remark": "", "alias": ""}},
                    f,
                )
            with open(os.path.join(bdir, "messages.jsonl"), "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "id": 101,
                            "type": "video",
                            "timestamp": "2026-11-01T12:00:00+08:00",
                            "sender_name": "Peer",
                            "content": "[视频]",
                            "duration_sec": 7,
                            "video_key": stem,
                            "video_ym": "2026-11",
                            "video_thumb_path": "videos/0001_101.jpg",
                            "video_status": "thumbnail_only",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

            with mock.patch.object(ms, "EXPORT_OUT", out_root), mock.patch.dict(os.environ, {"WOC_VIDEO_ROOT": vroot}):
                # 1. No mp4 on disk -> thumbnail_only graceful fallback
                res = ms.get_video(contact="wxid_peer", message_id=101)
                self.assertIsInstance(res, list)
                self.assertEqual(len(res), 2)
                meta = json.loads(res[0].text)
                self.assertEqual(meta["video_status"], "thumbnail_only")
                self.assertEqual(base64.b64decode(res[1].data), b"\xff\xd8\xff\xe0thumb")

                # 2. Live mp4 appears -> real-time extraction without re-syncing
                mp4_path = os.path.join(vroot, "2026-11", f"{stem}.mp4")
                with open(mp4_path, "wb") as f:
                    f.write(b"fake-mp4")
                with mock.patch.object(
                    ms, "_probe_video_meta", return_value={"size_bytes": 8, "duration_sec": 7.0, "width": 720, "height": 1280}
                ), mock.patch.object(
                    ms,
                    "_extract_video_frames",
                    return_value=[(0.56, b"\xff\xd8frame1"), (3.5, b"\xff\xd8frame2"), (6.44, b"\xff\xd8frame3")],
                ):
                    res2 = ms.get_video(contact="wxid_peer", frames=3, save_mp4=True)
                    self.assertIsInstance(res2, list)
                    self.assertEqual(len(res2), 4)
                    meta2 = json.loads(res2[0].text)
                    self.assertEqual(meta2["video_status"], "original")
                    self.assertEqual(meta2["frames_returned"], 3)
                    self.assertEqual(meta2["saved_mp4_path"], f"videos/{stem}.mp4")
                    self.assertTrue(os.path.isfile(os.path.join(bdir, "videos", f"{stem}.mp4")))


if __name__ == "__main__":
    unittest.main()
