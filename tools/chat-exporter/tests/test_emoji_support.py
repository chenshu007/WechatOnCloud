#!/usr/bin/env python3
"""Unit tests for WeChat 4.1.x emoticon/sticker decryption, metadata export, and get_emoji MCP tool."""
import base64
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import export_contact as ec  # noqa: E402
from tests.test_exporter_fixes import _create_fixture_dbs  # noqa: E402


TEST_AES_KEY_HEX = "00112233445566778899aabbccddeeff"
SAMPLE_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
SAMPLE_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
SAMPLE_EMOJI_XML = (
    '<?xml version="1.0"?>'
    '<msg><emoji md5="11223344556677889900aabbccddeeff" '
    'productid="com.tencent.xin.emoticon.person.stiker_test1" '
    'cdnurl="http://vweixinf.tc.qq.com/110/20401/stodownload?m=11223344556677889900aabbccddeeff" '
    'encrypturl="http://vweixinf.tc.qq.com/110/20402/stodownload?m=enc123" '
    f'aeskey="{TEST_AES_KEY_HEX}" /></msg>'
)


def _aes_cbc_encrypt_pkcs7(plain: bytes, key_hex: str) -> bytes:
    from Crypto.Cipher import AES

    kb = bytes.fromhex(key_hex)
    pad_len = 16 - (len(plain) % 16)
    padded = plain + bytes([pad_len]) * pad_len
    return AES.new(kb, AES.MODE_CBC, iv=kb).encrypt(padded)


class TestEmojiExportAndCrypto(unittest.TestCase):
    def test_detect_emoticon_format_and_split_wxgf(self):
        self.assertEqual(ec.detect_emoticon_format(SAMPLE_PNG), "png")
        self.assertEqual(ec.detect_emoticon_format(SAMPLE_JPG), "jpg")
        self.assertEqual(ec.detect_emoticon_format(SAMPLE_GIF), "gif")
        self.assertEqual(ec.detect_emoticon_format(b"RIFF\x12\x00\x00\x00WEBPVP8 "), "webp")
        self.assertEqual(ec.detect_emoticon_format(b"wxgf\x12\x00\x00\x01"), "wxgf")
        self.assertEqual(ec.detect_emoticon_format(b"randombytes"), "")

        wxgf_dual = (
            b"wxgf\x13\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x01\x40\x01ALPHA_STREAM"
            b"\x00\x00\x00\x01\x40\x01COLOR_STREAM"
        )
        streams = ec.split_wxgf_hevc_streams(wxgf_dual)
        self.assertEqual(len(streams), 2)
        self.assertTrue(streams[0].endswith(b"ALPHA_STREAM"))
        self.assertTrue(streams[1].endswith(b"COLOR_STREAM"))

    def test_decrypt_emoticon_bytes(self):
        if ec.AES is None:
            self.skipTest("pycryptodome not installed in local python environment")
        # Plaintext passthrough
        self.assertEqual(ec.decrypt_emoticon_bytes(SAMPLE_PNG, None), SAMPLE_PNG)
        # AES-128-CBC (IV=Key) + PKCS7
        enc = _aes_cbc_encrypt_pkcs7(SAMPLE_PNG, TEST_AES_KEY_HEX)
        self.assertNotEqual(enc[:8], SAMPLE_PNG[:8])
        self.assertEqual(ec.decrypt_emoticon_bytes(enc, TEST_AES_KEY_HEX), SAMPLE_PNG)
        # Wrong key must return None
        self.assertIsNone(ec.decrypt_emoticon_bytes(enc, "ff" * 16))
        # Non-block-aligned ciphertext returns None
        self.assertIsNone(ec.decrypt_emoticon_bytes(enc[:-3], TEST_AES_KEY_HEX))

    def test_parse_emoji_meta_and_backward_compat(self):
        # parse_emoji must preserve exact 3-key schema
        pe = ec.parse_emoji(SAMPLE_EMOJI_XML)
        self.assertEqual(
            pe,
            {"type": "emoji", "content": "[表情]", "emoji_md5": "11223344556677889900aabbccddeeff"},
        )
        meta = ec.parse_emoji_meta(SAMPLE_EMOJI_XML)
        self.assertEqual(meta["md5"], "11223344556677889900aabbccddeeff")
        self.assertEqual(meta["product_id"], "com.tencent.xin.emoticon.person.stiker_test1")
        self.assertTrue(meta["cdn_url"].startswith("http://vweixinf.tc.qq.com/"))
        self.assertTrue(meta["encrypt_url"].startswith("http://vweixinf.tc.qq.com/"))
        self.assertEqual(meta["aes_key"], TEST_AES_KEY_HEX)

    def test_load_emoticon_captions_and_sidecar_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            emo_db = os.path.join(tmp, "emoticon.db")
            conn = sqlite3.connect(emo_db)
            conn.execute(
                "CREATE TABLE kStoreEmoticonCaptionsTable (package_id_ TEXT, md5_ TEXT, language_ TEXT, caption_ TEXT)"
            )
            conn.execute(
                "INSERT INTO kStoreEmoticonCaptionsTable VALUES ('pkg1', '11223344556677889900aabbccddeeff', 'en', 'Cheers')"
            )
            conn.execute(
                "INSERT INTO kStoreEmoticonCaptionsTable VALUES ('pkg1', '11223344556677889900aabbccddeeff', 'zh_cn', '干杯')"
            )
            conn.execute("CREATE TABLE kNonStoreEmoticonTable (md5 TEXT, caption TEXT)")
            conn.execute(
                "INSERT INTO kNonStoreEmoticonTable VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '点赞')"
            )
            conn.commit()
            conn.close()

            caps = ec.load_emoticon_captions(emo_db)
            self.assertEqual(caps["11223344556677889900aabbccddeeff"], "干杯")
            self.assertEqual(caps["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], "点赞")

            target = "wxid_peer"
            me = "wxid_me"
            _, msg_db = _create_fixture_dbs(
                tmp,
                contacts_rows=[(me, "", "Me", ""), (target, "", "Peer", "")],
                name2id_rows=[(1, me), (2, target)],
                target_wxid=target,
                msg_rows=[
                    (
                        20,
                        200020,
                        47,
                        1793505600000,
                        2,
                        1793505600,
                        SAMPLE_EMOJI_XML.encode("utf-8"),
                        0,
                        b"",
                    )
                ],
            )
            out_root = os.path.join(tmp, "out")
            bundle_dir, _manifest = ec.export_single_contact(
                target_wxid=target,
                target_info={"username": target, "remark": "", "nick_name": "Peer", "alias": "", "display_name": "Peer"},
                msg_db_paths=[msg_db],
                contacts={
                    me: {"username": me, "display_name": "Me"},
                    target: {"username": target, "display_name": "Peer"},
                },
                raw_account_wxid=me,
                out_root=out_root,
                emoticon_captions=caps,
            )
            with open(os.path.join(bundle_dir, "messages.jsonl"), "r", encoding="utf-8") as f:
                rec = json.loads(f.readline())
            # Enriched caption from emoticon.db, zero CDN URL bloat in messages.jsonl
            self.assertEqual(rec["type"], "emoji")
            self.assertEqual(rec["content"], "[表情] 干杯")
            self.assertEqual(rec["emoji_md5"], "11223344556677889900aabbccddeeff")
            self.assertNotIn("cdn_url", rec)

            # Sidecar emoji_meta.json written with CDN fallback info
            emeta_path = os.path.join(bundle_dir, "emoji_meta.json")
            self.assertTrue(os.path.isfile(emeta_path))
            with open(emeta_path, "r", encoding="utf-8") as ef:
                emeta = json.load(ef)
            self.assertIn("11223344556677889900aabbccddeeff", emeta)
            self.assertEqual(emeta["11223344556677889900aabbccddeeff"]["aes_key"], TEST_AES_KEY_HEX)


class TestGetEmojiMCP(unittest.TestCase):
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

    def test_cdn_url_ssrf_guard(self):
        ms = self.ms
        self.assertTrue(ms._is_allowed_wechat_cdn_url("http://vweixinf.tc.qq.com/110/20401/stodownload?m=abc"))
        self.assertTrue(ms._is_allowed_wechat_cdn_url("https://wxapp.tc.qq.com/275/stodownload"))
        self.assertTrue(ms._is_allowed_wechat_cdn_url("https://mmbiz.qpic.cn/foo.png"))
        self.assertFalse(ms._is_allowed_wechat_cdn_url("http://127.0.0.1:8080/secret"))
        self.assertFalse(ms._is_allowed_wechat_cdn_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(ms._is_allowed_wechat_cdn_url("http://evil.tc.qq.com.attacker.com/x"))
        self.assertFalse(ms._is_allowed_wechat_cdn_url("http://user:pass@vweixinf.tc.qq.com/x"))
        self.assertFalse(ms._is_allowed_wechat_cdn_url("file:///etc/passwd"))

    def test_frame_indices_sampling(self):
        ms = self.ms
        self.assertEqual(ms._compute_emoji_frame_indices(1, None), [0])
        self.assertEqual(ms._compute_emoji_frame_indices(30, None), [0, 14, 29])
        self.assertEqual(ms._compute_emoji_frame_indices(30, 5), [0, 7, 14, 22, 29])
        self.assertEqual(ms._compute_emoji_frame_indices(30, 99), [0, 6, 12, 17, 23, 29])
        self.assertEqual(ms._compute_emoji_frame_indices(2, None), [0, 1])

    def test_resolve_live_emoticon_cache_store_and_traversal_block(self):
        if ec.AES is None:
            self.skipTest("pycryptodome not installed in local python environment")
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            # Traversal rejected
            self.assertEqual(ms._resolve_live_emoticon_candidates(tmp, "../../etc/passwd"), [])

            # 1. Local cache/2026-11/Emoticon + Thumb
            md5_a = "11223344556677889900aabbccddeeff"
            cache_dir = os.path.join(tmp, "cache", "2026-11", "Emoticon", md5_a[:2])
            thumb_dir = os.path.join(tmp, "business", "emoticon", "Thumb", md5_a[:2])
            os.makedirs(cache_dir)
            os.makedirs(thumb_dir)
            with open(os.path.join(cache_dir, md5_a), "wb") as f:
                f.write(_aes_cbc_encrypt_pkcs7(SAMPLE_PNG, TEST_AES_KEY_HEX))
            with open(os.path.join(thumb_dir, f"{md5_a}.thumb"), "wb") as f:
                f.write(_aes_cbc_encrypt_pkcs7(SAMPLE_JPG, TEST_AES_KEY_HEX))

            cands = ms._resolve_live_emoticon_candidates(
                tmp, md5_a, emo_ym="2026-11", emoticon_aes_key=TEST_AES_KEY_HEX
            )
            self.assertEqual(len(cands), 2)
            self.assertEqual(cands[0][2], "cache")
            self.assertEqual(cands[0][1], "png")
            self.assertEqual(cands[0][0], SAMPLE_PNG)
            self.assertEqual(cands[1][2], "thumb")
            self.assertEqual(cands[1][1], "jpg")

            # 2. PersistStore / ThumbStore slicing
            pkg_id = "com.tencent.xin.emoticon.person.stiker_unit"
            pkg_md5 = hashlib.md5(pkg_id.encode("utf-8")).hexdigest()
            ps_dir = os.path.join(tmp, "business", "emoticon", "PersistStore", pkg_md5[:2])
            os.makedirs(ps_dir)
            blob = b"PREFIX" + SAMPLE_GIF + b"SUFFIX"
            with open(os.path.join(ps_dir, pkg_md5), "wb") as f:
                f.write(_aes_cbc_encrypt_pkcs7(blob, TEST_AES_KEY_HEX))

            md5_b = "abcdef0123456789abcdef0123456789"
            cands_store = ms._resolve_live_emoticon_candidates(
                tmp,
                md5_b,
                emoticon_aes_key=TEST_AES_KEY_HEX,
                store_entry={
                    "package_id": pkg_id,
                    "emoticon_offset": 6,
                    "emoticon_size": len(SAMPLE_GIF),
                    "thumb_offset": 0,
                    "thumb_size": 0,
                },
            )
            self.assertEqual(len(cands_store), 1)
            self.assertEqual(cands_store[0][2], "persist_store")
            self.assertEqual(cands_store[0][1], "gif")
            self.assertEqual(cands_store[0][0], SAMPLE_GIF)

    def test_get_emoji_local_and_cdn_fallback(self):
        if ec.AES is None:
            self.skipTest("pycryptodome not installed in local python environment")
        ms = self.ms
        with tempfile.TemporaryDirectory() as tmp:
            out_root = os.path.join(tmp, "out")
            wx_root = os.path.join(tmp, "wx_root")
            bdir = os.path.join(out_root, "Peer_123456")
            os.makedirs(bdir)
            md5_local = "11223344556677889900aabbccddeeff"
            md5_cdn = "22334455667788990011aabbccddeeff"

            cdir = os.path.join(wx_root, "cache", "2026-11", "Emoticon", md5_local[:2])
            os.makedirs(cdir)
            with open(os.path.join(cdir, md5_local), "wb") as f:
                f.write(_aes_cbc_encrypt_pkcs7(SAMPLE_PNG, TEST_AES_KEY_HEX))

            with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"contact": {"username": "wxid_peer", "display_name": "Peer", "nick_name": "Peer", "remark": "", "alias": ""}},
                    f,
                )
            with open(os.path.join(bdir, "messages.jsonl"), "w", encoding="utf-8") as f:
                for mid, md5v, content in (
                    (201, md5_local, "[表情] 开心"),
                    (202, md5_cdn, "[表情]"),
                ):
                    f.write(
                        json.dumps(
                            {
                                "id": mid,
                                "type": "emoji",
                                "timestamp": "2026-11-15T12:00:00+08:00",
                                "sender_name": "Peer",
                                "content": content,
                                "emoji_md5": md5v,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            with open(os.path.join(bdir, "emoji_meta.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {md5_cdn: {"cdn_url": "http://vweixinf.tc.qq.com/110/20401/stodownload?m=test"}},
                    f,
                )

            env = {"WOC_WECHAT_ROOT": wx_root, "WOC_EMOTICON_AES_KEY": TEST_AES_KEY_HEX}
            with mock.patch.object(ms, "EXPORT_OUT", out_root), mock.patch.dict(os.environ, env), mock.patch.object(
                ms, "_load_emoticon_db_index", return_value={"store_files": {}, "non_store": {}, "captions": {}}
            ):
                # 1. Local cache hit by contact + message_id
                res1 = ms.get_emoji(contact="wxid_peer", message_id=201)
                self.assertIsInstance(res1, list)
                self.assertEqual(len(res1), 2)
                meta1 = json.loads(res1[0].text)
                self.assertTrue(meta1["ok"])
                self.assertEqual(meta1["source"], "cache")
                self.assertEqual(meta1["format"], "png")
                self.assertEqual(meta1["content"], "[表情] 开心")
                self.assertEqual(base64.b64decode(res1[1].data), SAMPLE_PNG)

                # 2. Bare emoji_md5 lookup without contact
                res_bare = ms.get_emoji(emoji_md5=md5_local)
                self.assertIsInstance(res_bare, list)
                self.assertEqual(json.loads(res_bare[0].text)["source"], "cache")

                # 3. Uncached sticker -> CDN fallback
                with mock.patch.object(ms, "_fetch_emoticon_from_cdn", return_value=(SAMPLE_JPG, "jpg", "cdn")):
                    res2 = ms.get_emoji(contact="wxid_peer", message_id=202)
                    self.assertIsInstance(res2, list)
                    meta2 = json.loads(res2[0].text)
                    self.assertEqual(meta2["source"], "cdn")
                    self.assertEqual(meta2["format"], "jpg")
                    self.assertEqual(base64.b64decode(res2[1].data), SAMPLE_JPG)


if __name__ == "__main__":
    unittest.main()
