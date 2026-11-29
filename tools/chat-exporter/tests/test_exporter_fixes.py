#!/usr/bin/env python3
"""
Unit tests for WOC WeChat 4.1.x chat exporter & MCP parsing/integrity fixes:
  1. Account wxid instance-suffix normalization & `is_self` accuracy (1-on-1 & group)
  2. Strict XML parsing for `<refermsg>` (quotes) and `<revokemsg>` (system revokes)
  3. Custom emoji Base64 Protobuf description decoding, noise filtering, and UTF-8 / 4-byte emoji / PUA support
  4. `watermark.last_sort_seq` fallback & strict single-line JSONL + `message_count` verification
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import export_contact as ec  # noqa: E402


def _create_fixture_dbs(
    work_dir: str,
    contacts_rows: list[tuple[str, str, str, str]],
    name2id_rows: list[tuple[int, str]],
    target_wxid: str,
    msg_rows: list[tuple],
) -> tuple[str, str]:
    contact_db = os.path.join(work_dir, "contact.db")
    cconn = sqlite3.connect(contact_db)
    cconn.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
    cconn.executemany("INSERT INTO contact VALUES (?, ?, ?, ?)", contacts_rows)
    cconn.commit()
    cconn.close()

    msg_db = os.path.join(work_dir, "message_0.db")
    tname = "Msg_" + hashlib.md5(target_wxid.encode("utf-8")).hexdigest()
    mconn = sqlite3.connect(msg_db)
    mconn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    for rowid, uname in name2id_rows:
        mconn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)", (rowid, uname))
    mconn.execute(
        f'CREATE TABLE "{tname}" ('
        "local_id INTEGER PRIMARY KEY, "
        "server_id INTEGER, "
        "local_type INTEGER, "
        "sort_seq INTEGER, "
        "real_sender_id INTEGER, "
        "create_time INTEGER, "
        "message_content BLOB, "
        "WCDB_CT_message_content INTEGER, "
        "packed_info_data BLOB)"
    )
    mconn.executemany(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', msg_rows)
    mconn.commit()
    mconn.close()
    return contact_db, msg_db


class TestAccountWxidAndIsSelf(unittest.TestCase):
    def test_normalize_wxid_strips_instance_suffix(self):
        self.assertEqual(ec.normalize_wxid("wxid_test00000001_307e"), "wxid_test00000001")
        self.assertEqual(ec.normalize_wxid("wxid_test00000001_ABCD"), "wxid_test00000001")
        # Pure wxid (even if 4 hex chars after wxid_) must not be stripped
        self.assertEqual(ec.normalize_wxid("wxid_test00000001"), "wxid_test00000001")
        self.assertEqual(ec.normalize_wxid("wxid_307e"), "wxid_307e")
        # Custom alias folder with instance suffix
        self.assertEqual(ec.normalize_wxid("my_wechat_307e"), "my_wechat")

    def test_resolve_account_wxid_prefers_db_exact_match(self):
        contacts = {
            "wxid_test00000001": {"username": "wxid_test00000001"},
            "alice_beef": {"username": "alice_beef"},
        }
        self.assertEqual(
            ec.resolve_account_wxid("wxid_test00000001_307e", contacts=contacts),
            "wxid_test00000001",
        )
        # Genuine custom ID that happens to end in 4 hex chars is preserved when present in DB
        self.assertEqual(ec.resolve_account_wxid("alice_beef", contacts=contacts), "alice_beef")
        # Non-4-hex suffix fallback via unique prefix match in DB
        self.assertEqual(
            ec.resolve_account_wxid("wxid_test00000001_0", contacts=contacts),
            "wxid_test00000001",
        )

    def test_export_marks_is_self_true_in_direct_and_group_chats(self):
        with tempfile.TemporaryDirectory() as tmp:
            contacts_rows = [
                ("wxid_test00000001", "", "TestUser", ""),
                ("wxid_peer_01", "Alice", "Alice 🐑", ""),
                ("12345@chatroom", "Project Group", "Project Group", ""),
            ]
            name2id_rows = [
                (1, "wxid_test00000001"),
                (2, "wxid_peer_01"),
            ]
            # 1-on-1 chat messages
            direct_msgs = [
                (1, 1001, 1, 1700000001000, 2, 1700000001, "你好！".encode("utf-8"), 0, None),
                (2, 1002, 1, 1700000002000, 1, 1700000002, "嗨，收到！".encode("utf-8"), 0, None),
            ]
            contact_db, msg_db = _create_fixture_dbs(
                tmp, contacts_rows, name2id_rows, "wxid_peer_01", direct_msgs
            )
            contacts = ec.load_contacts(contact_db)
            out_dir = os.path.join(tmp, "out")
            bundle_dir, manifest = ec.export_single_contact(
                target_wxid="wxid_peer_01",
                target_info=contacts["wxid_peer_01"],
                msg_db_paths=[msg_db],
                contacts=contacts,
                raw_account_wxid="wxid_test00000001_307e",
                out_root=out_dir,
            )
            self.assertEqual(manifest["account_wxid"], "wxid_test00000001")
            with open(os.path.join(bundle_dir, "messages.jsonl"), "r", encoding="utf-8") as f:
                recs = [json.loads(line) for line in f]
            self.assertEqual(len(recs), 2)
            self.assertFalse(recs[0]["is_self"])
            self.assertEqual(recs[0]["sender"], "wxid_peer_01")
            self.assertTrue(recs[1]["is_self"])
            self.assertEqual(recs[1]["sender"], "wxid_test00000001")

            # Group chat messages (with prefix fallback when real_sender_id is 0)
            group_msgs = [
                (1, 2001, 1, 1700000010000, 0, 1700000010, "wxid_test00000001:\n我发的群消息".encode("utf-8"), 0, None),
                (2, 2002, 1, 1700000011000, 2, 1700000011, "wxid_peer_01:\n群友回复".encode("utf-8"), 0, None),
            ]
            _, group_msg_db = _create_fixture_dbs(
                os.path.join(tmp, "grp") if not os.makedirs(os.path.join(tmp, "grp"), exist_ok=True) else os.path.join(tmp, "grp"),
                contacts_rows,
                name2id_rows,
                "12345@chatroom",
                group_msgs,
            )
            g_bundle, _ = ec.export_single_contact(
                target_wxid="12345@chatroom",
                target_info=contacts["12345@chatroom"],
                msg_db_paths=[group_msg_db],
                contacts=contacts,
                raw_account_wxid="wxid_test00000001_307e",
                out_root=out_dir,
            )
            with open(os.path.join(g_bundle, "messages.jsonl"), "r", encoding="utf-8") as f:
                grecs = [json.loads(line) for line in f]
            self.assertTrue(grecs[0]["is_self"])
            self.assertEqual(grecs[0]["content"], "我发的群消息")
            self.assertFalse(grecs[1]["is_self"])
            self.assertEqual(grecs[1]["content"], "群友回复")


class TestXmlQuoteAndRevokeParsing(unittest.TestCase):
    def test_revoke_system_message_wechat41_content_and_replacemsg(self):
        # WeChat 4.1 local DB format (<content> + <revoketime>0</revoketime>)
        xml_41_self = (
            '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
            "<content>你撤回了一条消息</content><revoketime>0</revoketime>"
            "</revokemsg></sysmsg>"
        )
        self.assertEqual(ec.parse_system_message(xml_41_self), "你撤回了一条消息")

        xml_41_peer = (
            '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
            '<content>"TestPeer 🐑" 撤回了一条消息</content><revoketime>0</revoketime>'
            "</revokemsg></sysmsg>"
        )
        self.assertEqual(ec.parse_system_message(xml_41_peer), '"TestPeer 🐑" 撤回了一条消息')

        # Classic / mobile WeChat format (<replacemsg> alongside <session>/<msgid>/<newmsgid>)
        xml_classic = (
            '<sysmsg type="revokemsg"><revokemsg>'
            "<session>wxid_abc</session><msgid>12345</msgid><newmsgid>987654321</newmsgid>"
            '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg>'
            "</revokemsg></sysmsg>"
        )
        self.assertEqual(ec.parse_system_message(xml_classic), '"张三" 撤回了一条消息')

        # Malformed XML with unescaped '&' in nickname still extracts cleanly without trailing '0'
        xml_malformed = (
            '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
            '<content>"Tom & Jerry" 撤回了一条消息</content><revoketime>0</revoketime>'
            "</revokemsg></sysmsg>"
        )
        self.assertEqual(ec.parse_system_message(xml_malformed), '"Tom & Jerry" 撤回了一条消息')

    def test_quote_plain_text_strips_and_collapses_whitespace(self):
        xml = """<msg><appmsg appid="" sdkver="0">
            <title>好的没问题</title>
            <type>57</type>
            <refermsg>
                <type>1</type>
                <svrid>111</svrid>
                <chatusr>wxid_xxx</chatusr>
                <displayname>张三</displayname>
                <content>  明天上午\n\n\t  十点见  </content>
            </refermsg>
        </appmsg></msg>"""
        parsed = ec.parse_appmsg(xml, 57)
        self.assertEqual(parsed["type"], "text")
        self.assertEqual(parsed["content"], "好的没问题")
        self.assertEqual(parsed["quote"]["content"], "明天上午 十点见")

    def test_quote_image_outputs_clean_placeholder(self):
        img_inner = (
            '<?xml version="1.0"?>\n<msg>\n\t<img aeskey="00112233" cdnthumburl="3000000000" '
            'md5="aaaa1111bbbb2222cccc3333dddd4444" />\n</msg>'
        )
        xml = f"""<msg><appmsg><title>这张好看</title><type>57</type>
            <refermsg>
                <type>3</type><svrid>222</svrid><chatusr>wxid_xxx</chatusr><displayname>TestPeer</displayname>
                <content>{ec.ET.sax.saxutils.escape(img_inner) if hasattr(ec.ET, 'sax') else img_inner.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</content>
            </refermsg>
        </appmsg></msg>"""
        parsed = ec.parse_appmsg(xml, 57)
        self.assertEqual(parsed["quote"]["content"], "[图片]")

    def test_quote_nested_quote_excludes_xml_sibling_noise(self):
        nested_quote_inner = (
            '<msg><appmsg appid="" sdkver="0">'
            "<title>\n\t明天下午开会，\n\n\t记得带上测试报告 </title>"
            "<type>57</type><appattach><cdnthumbaeskey></cdnthumbaeskey><aeskey></aeskey></appattach>"
            "</appmsg><fromusername>wxid_test00000001</fromusername>"
            "<appinfo><version>1</version><appname></appname><isforceupdate>1</isforceupdate></appinfo></msg>"
        )
        escaped_inner = nested_quote_inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        xml = f"""<msg><appmsg><title>哈哈确实</title><type>57</type>
            <refermsg>
                <type>49</type><svrid>333</svrid><chatusr>wxid_test00000001</chatusr><displayname>TestUser</displayname>
                <content>{escaped_inner}</content>
            </refermsg>
        </appmsg></msg>"""
        parsed = ec.parse_appmsg(xml, 57)
        self.assertEqual(parsed["quote"]["content"], "明天下午开会， 记得带上测试报告")
        self.assertNotIn("57wxid_", parsed["quote"]["content"])

    def test_quote_link_file_emoji_and_channels(self):
        # Link
        link_inner = (
            '<?xml version="1.0"?>\n<msg>\n\t<appmsg appid="wx0000000000000001" sdkver="0">\n\t\t'
            "<title>周末徒步路线攻略｜新手友好</title>\n\t\t<des>@TestAuthor 的分享</des>\n\t\t"
            "<type>5</type>\n\t\t<url>https://example.com/article/123</url>\n\t</appmsg>\n</msg>"
        )
        self.assertEqual(ec.format_refer_content("49", link_inner), "[链接] 周末徒步路线攻略｜新手友好")

        # File
        file_inner = "<msg><appmsg><title>2026预算表.xlsx</title><type>6</type></appmsg></msg>"
        self.assertEqual(ec.format_refer_content("49", file_inner), "[文件] 2026预算表.xlsx")

        # Emoji with Base64 Protobuf desc
        emoji_inner = '<msg><emoji md5="11111111111111111111111111111111" desc="ChQKB2RlZmF1bHQSCeWTiOWTiOWTiA=="/></msg>'
        self.assertEqual(ec.format_refer_content("47", emoji_inner), "[表情] 哈哈哈")

        # Channels / finderFeed
        channels_inner = (
            "<msg><appmsg><title>当前微信版本不支持展示该内容，请升级至最新版本。</title><type>51</type>"
            "<url>https://support.weixin.qq.com/update/</url>"
            "<finderFeed><nickname>测试频道</nickname><desc>城市夜景延时</desc></finderFeed></appmsg></msg>"
        )
        self.assertEqual(ec.format_refer_content("49", channels_inner), "[视频号] 测试频道: 城市夜景延时")


class TestEmojiAndUtf8Encoding(unittest.TestCase):
    def test_parse_emoji_decodes_protobuf_and_strips_noise(self):
        # 1. Default locale protobuf ("哈哈哈")
        res1 = ec.parse_emoji(
            '<msg><emoji md5="11111111111111111111111111111111" desc="ChQKB2RlZmF1bHQSCeWTiOWTiOWTiA==" '
            'cdnurl="https://example.com/stodownload?m=1111"/></msg>'
        )
        self.assertEqual(res1, {"type": "emoji", "content": "[表情] 哈哈哈", "emoji_md5": "11111111111111111111111111111111"})

        # 2. Multi-locale protobuf (zh_cn="问号", zh_tw="問號", default="")
        res2 = ec.parse_emoji(
            '<msg><emoji md5="22222222222222222222222222222222" '
            'desc="Cg8KBXpoX2NuEgbpl67lj7cKDwoFemhfdHcSBuWVj+iZnwoLCgdkZWZhdWx0EgA="/></msg>'
        )
        self.assertEqual(res2["content"], "[表情] 问号")

        # 3. Corrupted / truncated Base64 or opaque non-HTTP cdnurl must output clean "[表情]"
        res3 = ec.parse_emoji(
            '<msg><emoji md5="33333333333333333333333333333333" '
            'desc="YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=" '
            'cdnurl="300000000000000000000000"/></msg>'
        )
        self.assertEqual(res3, {"type": "emoji", "content": "[表情]", "emoji_md5": "33333333333333333333333333333333"})

        # 4. Plain text desc
        res4 = ec.parse_emoji('<msg><emoji md5="abcdef0123456789abcdef0123456789" desc="[旺柴]"/></msg>')
        self.assertEqual(res4["content"], "[表情] 旺柴")

    def test_utf8_4byte_emoji_cesu8_and_softbank_pua(self):
        # CESU-8 6-byte surrogate pair for U+1F600 (😀) decodes without U+FFFD
        cesu8_grin = b"\xed\xa0\xbd\xed\xb8\x80"
        self.assertEqual(ec.decode_utf8_bytes(cesu8_grin), "😀")
        self.assertNotIn("\ufffd", ec.decode_utf8_bytes(cesu8_grin))

        # SoftBank PUA emojis in WeChat nicknames / greeting system messages convert to standard 4-byte UTF-8
        raw_greeting = "你已添加了测试好友~\ue513，以上是打招呼的消息。"
        self.assertEqual(ec.normalize_unicode_text(raw_greeting), "你已添加了测试好友~🇨🇳，以上是打招呼的消息。")
        self.assertEqual(ec.normalize_unicode_text("\ue529.小羊"), "🐑.小羊")


class TestWatermarkAndJsonlIntegrity(unittest.TestCase):
    def test_sort_seq_fallback_and_incremental_watermark_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            contacts_rows = [
                ("wxid_me", "", "Me", ""),
                ("wxid_target", "Target 🇨🇳", "TestPeer~\ue513", ""),
            ]
            name2id_rows = [(1, "wxid_me"), (2, "wxid_target")]
            # Rows where sort_seq is 0 / NULL, plus multiline + U+2028 content
            msgs = [
                (1, 5001, 1, 0, 2, 1700000100, "第一行\n第二行\r\n第三行\u2028第四行\u2029第五行".encode("utf-8"), 0, None),
                (2, 5002, 1, None, 1, 1700000106, "回复 🐑🎉".encode("utf-8"), 0, None),
            ]
            contact_db, msg_db = _create_fixture_dbs(tmp, contacts_rows, name2id_rows, "wxid_target", msgs)
            contacts = ec.load_contacts(contact_db)
            out_dir = os.path.join(tmp, "out")

            # 1. Full export with sort_seq=0/None falls back to create_time * 1000
            bundle_dir, mf_full = ec.export_single_contact(
                target_wxid="wxid_target",
                target_info=contacts["wxid_target"],
                msg_db_paths=[msg_db],
                contacts=contacts,
                raw_account_wxid="wxid_me_307e",
                out_root=out_dir,
                incremental=False,
            )
            self.assertEqual(mf_full["watermark"]["last_sort_seq"], 1700000106 * 1000)
            self.assertEqual(mf_full["message_count"], 2)

            # Verify physical lines == splitlines() == message_count == 2
            jsonl_path = os.path.join(bundle_dir, "messages.jsonl")
            self.assertEqual(ec.verify_jsonl_integrity(jsonl_path, 2), 2)
            with open(jsonl_path, "r", encoding="utf-8") as f:
                first_obj = json.loads(f.readline())
            self.assertEqual(first_obj["content"], "第一行\n第二行\r\n第三行\u2028第四行\u2029第五行")

            # 2. Simulate legacy manifest with last_sort_seq: 0 and missing trailing newline in messages.jsonl,
            #    then run incremental sync with 0 new messages -> must heal both!
            manifest_path = os.path.join(bundle_dir, "manifest.json")
            with open(manifest_path, "r", encoding="utf-8") as f:
                mf_legacy = json.load(f)
            mf_legacy["watermark"]["last_sort_seq"] = 0
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(mf_legacy, f)

            _, mf_inc0 = ec.export_single_contact(
                target_wxid="wxid_target",
                target_info=contacts["wxid_target"],
                msg_db_paths=[msg_db],
                contacts=contacts,
                raw_account_wxid="wxid_me_307e",
                out_root=out_dir,
                incremental=True,
            )
            self.assertEqual(mf_inc0["mode"], "incremental")
            self.assertEqual(mf_inc0["last_delta_count"], 0)
            self.assertEqual(mf_inc0["watermark"]["last_sort_seq"], 1700000106 * 1000)
            self.assertEqual(mf_inc0["message_count"], 2)

            # 3. Strip trailing newline from messages.jsonl, add a 3rd message with explicit sort_seq,
            #    and run incremental append -> must heal newline, append cleanly, and update last_sort_seq!
            with open(jsonl_path, "rb") as bf:
                raw_bytes = bf.read().rstrip(b"\n")
            with open(jsonl_path, "wb") as bf:
                bf.write(raw_bytes)

            tname = "Msg_" + hashlib.md5(b"wxid_target").hexdigest()
            mconn = sqlite3.connect(msg_db)
            mconn.execute(
                f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (3, 5003, 1, 1700000200123, 1, 1700000200, "新增增量消息\n第二行".encode("utf-8"), 0, None),
            )
            mconn.commit()
            mconn.close()

            _, mf_inc1 = ec.export_single_contact(
                target_wxid="wxid_target",
                target_info=contacts["wxid_target"],
                msg_db_paths=[msg_db],
                contacts=contacts,
                raw_account_wxid="wxid_me_307e",
                out_root=out_dir,
                incremental=True,
            )
            self.assertEqual(mf_inc1["message_count"], 3)
            self.assertEqual(mf_inc1["last_delta_count"], 1)
            self.assertEqual(mf_inc1["watermark"]["last_sort_seq"], 1700000200123)
            self.assertEqual(ec.verify_jsonl_integrity(jsonl_path, 3), 3)

    def test_verify_jsonl_integrity_rejects_count_mismatch_and_corrupt_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "messages.jsonl")
            ec.write_jsonl_file(p, [{"id": 1, "content": "ok"}])
            with self.assertRaises(RuntimeError):
                ec.verify_jsonl_integrity(p, expected_count=2)

            with open(p, "a", encoding="utf-8") as f:
                f.write("{broken json\n")
            with self.assertRaises(RuntimeError):
                ec.verify_jsonl_integrity(p, expected_count=2)


if __name__ == "__main__":
    unittest.main()
