import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import unittest

import voucher_bot as vb


class VoucherBotTests(unittest.TestCase):
    def test_parse_vietnamese_voucher_details(self) -> None:
        v = vb.build_voucher(
            "Shopee Mall giảm 25% tối đa 100k đơn từ 250k - Mã: SHP25NOW",
            url="https://shopee.vn/m/voucher",
            source_name="unit",
        )
        self.assertEqual(v.platform, "shopee")
        self.assertEqual(v.code, "SHP25NOW")
        self.assertEqual(v.discount_percent, 25)
        self.assertEqual(v.discount_vnd, 100_000)
        self.assertEqual(v.min_spend_vnd, 250_000)
        self.assertIn("Giảm 25%", v.discount_text)
        self.assertIn("Tối đa 100k", v.discount_text)

    def test_detect_lazada_and_sendo_platforms(self) -> None:
        self.assertEqual(vb.detect_platform("Sale lớn cuối tháng", "https://lzd.co/abc"), "lazada")
        self.assertEqual(vb.detect_platform("Ưu đãi ví SenPay giảm 20k", ""), "sendo")
        self.assertEqual(vb.detect_platform("Không rõ sàn", "https://example.com"), "unknown")

    def test_filter_rules(self) -> None:
        flt = vb.FilterConfig(
            platforms=["shopee", "lazada"],
            include_keywords=["mall"],
            exclude_keywords=["hết hạn"],
            min_discount_percent=15,
            min_discount_vnd=50_000,
        )
        ok = vb.build_voucher("Shopee Mall giảm 20% tối đa 50k - Mã: OK123", platform="shopee")
        wrong_plat = vb.build_voucher("Sendo Mall giảm 30% tối đa 60k - Mã: SD123", platform="sendo")
        expired = vb.build_voucher("Shopee Mall giảm 50% hết hạn - Mã: EXP123", platform="shopee")
        low_disc = vb.build_voucher("Shopee Mall giảm 5% tối đa 10k - Mã: LOW123", platform="shopee")

        self.assertTrue(flt.matches(ok))
        self.assertFalse(flt.matches(wrong_plat))
        self.assertFalse(flt.matches(expired))
        self.assertFalse(flt.matches(low_disc))

        strict_flt = vb.FilterConfig(require_code=True, exclude_url_hosts=["noti.sale"])
        no_code = vb.build_voucher("Shopee giảm 20% trên banner", platform="shopee", url="https://shp.ee/abc")
        noti_link = vb.build_voucher("Shopee giảm 20% - Mã: SP20OK", platform="shopee", url="https://noti.sale/deal/1")
        good_direct = vb.build_voucher("Shopee giảm 20% - Mã: SP20OK", platform="shopee", url="https://shp.ee/abc")
        self.assertFalse(strict_flt.matches(no_code))
        self.assertFalse(strict_flt.matches(noti_link))
        self.assertTrue(strict_flt.matches(good_direct))

    def test_sqlite_dedup_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "test.db")
            try:
                v1 = vb.build_voucher("Lazada giảm 40k - Mã: LZD40", platform="lazada", url="https://lazada.vn/a")
                v2 = vb.build_voucher("Lazada giảm 40k - Mã: LZD40", platform="lazada", url="https://lazada.vn/a?utm=1")
                self.assertEqual(v1.fingerprint, v2.fingerprint)
                self.assertFalse(store.is_seen(v1.fingerprint))
                store.mark_seen(v1, notified=True)
                self.assertTrue(store.is_seen(v2.fingerprint))
                self.assertEqual(store.stats_by_platform(), {"lazada": 1})
            finally:
                store.close()

    def test_rss_and_atom_parsing(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Deals</title>
        <item>
          <title>Sendo gi&#7843;m 30k &#273;&#417;n t&#7915; 100k - M&#227;: SD30K</title>
          <link>https://www.sendo.vn/deal</link>
          <description>Freeship to&#224;n qu&#7889;c</description>
        </item>
        </channel></rss>"""
        rss_items = vb.parse_rss_or_atom(rss_xml, "rss-test")
        self.assertEqual(len(rss_items), 1)
        self.assertEqual(rss_items[0].platform, "sendo")
        self.assertEqual(rss_items[0].code, "SD30K")

        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Lazada gi&#7843;m 50k - M&#227;: LZD50X</title>
            <link href="https://www.lazada.vn/x" />
            <summary>Don tu 200k</summary>
          </entry>
        </feed>"""
        atom_items = vb.parse_rss_or_atom(atom_xml, "atom-test")
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0].platform, "lazada")
        self.assertEqual(atom_items[0].code, "LZD50X")

    def test_json_feed_parsing(self) -> None:
        payload = {
            "data": {
                "items": [
                    {
                        "title": "Shopee Live giảm 50% tối đa 40k",
                        "code": "live50",
                        "platform": "shopee",
                        "url": "https://shopee.vn/live",
                    }
                ]
            }
        }
        items = vb.parse_json_feed(payload, "json-test", items_path="data.items")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].code, "LIVE50")
        self.assertEqual(items[0].discount_percent, 50)

    def test_signing_formulas(self) -> None:
        payload = json.dumps({"query": "{x}", "variables": {}}, separators=(",", ":"))
        got_sp = vb.sign_shopee_affiliate("APP1", 1700000000, payload, "SEC1")
        exp_sp = hashlib.sha256(f"APP11700000000{payload}SEC1".encode("utf-8")).hexdigest()
        self.assertEqual(got_sp, exp_sp)

        params = {"timestamp": "1700000000000", "app_key": "K1", "sign": "IGNORE"}
        got_lz = vb.sign_lazada_open_api("/marketing/voucher/list", params, "SECRET")
        exp_lz = hmac.new(
            b"SECRET",
            b"/marketing/voucher/listapp_keyK1timestamp1700000000000",
            hashlib.sha256,
        ).hexdigest().upper()
        self.assertEqual(got_lz, exp_lz)

    def test_telegram_escaping_and_discord_payload(self) -> None:
        raw_v = vb.Voucher(
            platform="shopee",
            title="Shopee <test> giảm 10% & freeship",
            code="SAFE10",
            url="https://shopee.vn/?a=1&b=2",
            source_name="unit",
        )
        tg_raw = vb.format_telegram_html(raw_v)
        self.assertIn("&lt;test&gt;", tg_raw)
        self.assertIn("<code>SAFE10</code>", tg_raw)
        self.assertIn("a=1&amp;b=2", tg_raw)

        built_v = vb.build_voucher(
            "Shopee <script>alert(1)</script> giảm 10% & freeship - Mã: SAFE10",
            platform="shopee",
            url="https://shopee.vn/?a=1&b=2",
            source_name="unit",
        )
        self.assertNotIn("<script>", built_v.title)
        dc = vb.build_discord_payload(built_v)
        self.assertEqual(dc["embeds"][0]["color"], 0xEE4D2D)
        self.assertEqual(dc["embeds"][0]["fields"][0]["value"], "`SAFE10`")

    def test_telegram_public_channel_parser(self) -> None:
        sample_html = (
            '<div class="tgme_widget_message_wrap js-widget_message_wrap">'
            '<div class="tgme_widget_message_text js-message_text">'
            'Shopee gi&#7843;m 30% t&#7889;i &#273;a 80k &#273;&#417;n t&#7915; 150k - M&#227;: SP30LIVE'
            '<br/><a href="https://s.shopee.vn/demo123">Lay ma</a>'
            '</div>'
            '<a class="tgme_widget_message_date" href="https://t.me/demo_voucher/42">12:00</a>'
            '</div>'
            '<div class="tgme_widget_message_wrap js-widget_message_wrap">'
            '<div class="tgme_widget_message_text js-message_text">Chao buoi sang ca nha</div>'
            '</div>'
        ).encode("utf-8")
        items = vb.parse_telegram_public_channel(sample_html, "tg:demo_voucher")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].platform, "shopee")
        self.assertEqual(items[0].code, "SP30LIVE")
        self.assertEqual(items[0].url, "https://s.shopee.vn/demo123")

    def test_telegram_commands_and_group_capture(self) -> None:
        sent_msgs = []

        def fake_send(token: str, chat_id: str, text_html: str) -> bool:
            sent_msgs.append((chat_id, text_html))
            return True

        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "cmd.db")
            try:
                flt = vb.FilterConfig()
                updates = [
                    {
                        "update_id": 10,
                        "message": {
                            "chat": {"id": -100999, "title": "Nhóm Săn Sale"},
                            "text": "Lazada giảm 40k đơn từ 199k - Mã: LZD40GRP https://lzd.co/grp",
                        },
                    },
                    {
                        "update_id": 11,
                        "message": {"chat": {"id": 123456789}, "text": "/lazada"},
                    },
                    {
                        "update_id": 12,
                        "message": {"chat": {"id": 123456789}, "text": "/stats"},
                    },
                ]
                count = vb.process_telegram_updates(
                    "FAKE_TOKEN",
                    "123456789",
                    store,
                    [],
                    flt,
                    [],
                    send_fn=fake_send,
                    updates_override=updates,
                )
                self.assertEqual(count, 3)
                # Group voucher captured & pushed to owner chat
                self.assertEqual(sent_msgs[0][0], "123456789")
                self.assertIn("LZD40GRP", sent_msgs[0][1])
                # /lazada returned the captured voucher
                self.assertIn("LZD40GRP", sent_msgs[1][1])
                # /stats shows 1 Lazada voucher
                self.assertIn("Lazada: <b>1</b>", sent_msgs[2][1])
            finally:
                store.close()

    def test_demo_cycle_deduplicates_on_second_run(self) -> None:
        class CaptureNotifier(vb.Notifier):
            name = "capture"

            def __init__(self) -> None:
                self.items = []

            def send(self, v: vb.Voucher) -> bool:
                self.items.append(v)
                return True

        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "demo.db")
            try:
                cap = CaptureNotifier()
                flt = vb.FilterConfig()
                r1 = vb.run_cycle([vb.DemoSource()], store, flt, [cap])
                self.assertEqual(r1.fetched, 5)
                self.assertEqual(r1.sent, 3)       # Shopee + Lazada + Sendo
                self.assertEqual(r1.duplicates, 1) # Duplicate SHP20MALL caught

                r2 = vb.run_cycle([vb.DemoSource()], store, flt, [cap])
                self.assertEqual(r2.sent, 0)
                self.assertEqual(r2.duplicates, 5)
                self.assertEqual(len(cap.items), 3)
            finally:
                store.close()

    def test_shopee_link_inspector_and_ssrf_allowlist(self) -> None:
        self.assertTrue(vb.is_allowed_shopee_url("https://shopee.vn/product/123/456"))
        self.assertTrue(vb.is_allowed_shopee_url("https://s.shopee.vn/abcXYZ"))
        self.assertFalse(vb.is_allowed_shopee_url("https://evil.com/shopee.vn"))
        self.assertFalse(vb.is_allowed_shopee_url("http://127.0.0.1:8080/"))

        extracted = vb.extract_first_shopee_url("Xem deal này https://shopee.vn/Tai-nghe-i.111.222?sp_atk=xyz nha")
        self.assertEqual(extracted, "https://shopee.vn/Tai-nghe-i.111.222?sp_atk=xyz")

        parsed = vb.parse_shopee_product_url(extracted)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["shop_id"], "111")
        self.assertEqual(parsed["item_id"], "222")
        self.assertEqual(parsed["canonical_url"], "https://shopee.vn/product/111/222")

    def test_zero_deals_watchlist_and_shopee_link_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "tg_up.db")
            sent = []

            def fake_send(token: str, cid: str, text_html: str) -> bool:
                sent.append((cid, text_html))
                return True

            try:
                updates = [
                    {
                        "update_id": 10,
                        "message": {
                            "chat": {"id": 123456789},
                            "text": "/adddeal Tai nghe 0Đ | 0Đ | https://shopee.vn/product/11/22",
                        },
                    },
                    {"update_id": 11, "message": {"chat": {"id": 123456789}, "text": "/0d"}},
                    {"update_id": 12, "message": {"chat": {"id": 123456789}, "text": "/voucher"}},
                    {"update_id": 13, "message": {"chat": {"id": 123456789}, "text": "/track tai nghe 0d"}},
                    {"update_id": 14, "message": {"chat": {"id": 123456789}, "text": "/mytracks"}},
                    {"update_id": 15, "message": {"chat": {"id": 123456789}, "text": "/untrack 1"}},
                    {
                        "update_id": 16,
                        "message": {
                            "chat": {"id": 123456789},
                            "text": "Check link https://shopee.vn/Cap-sac-i.777.888?utm_source=junk",
                        },
                    },
                ]
                count = vb.process_telegram_updates(
                    "dummy-token",
                    "123456789",
                    store,
                    [],
                    vb.FilterConfig(),
                    [],
                    send_fn=fake_send,
                    updates_override=updates,
                )
                self.assertEqual(count, 7)
                self.assertIn("Đã lưu deal mới", sent[0][1])
                self.assertIn("Tai nghe 0Đ", sent[1][1])
                self.assertIn("KHUNG GIỜ VÀNG", sent[2][1])
                self.assertIn("Đã thêm theo dõi #1", sent[3][1])
                self.assertIn("tai nghe 0d", sent[4][1])
                self.assertIn("Đã xóa theo dõi #1", sent[5][1])
                self.assertIn("https://shopee.vn/product/777/888", sent[6][1])
            finally:
                store.close()

    def test_code_extraction_and_detail_command(self) -> None:
        self.assertEqual(vb.extract_code("Bào 30% giảm 200K gấp Sếp ơi NGON"), "")
        self.assertEqual(vb.extract_code("mở ra các mã 20K-160K/0Đ hơn đó"), "")
        self.assertEqual(vb.extract_code("Mã: SHP99VIP áp toàn sàn"), "SHP99VIP")
        self.assertEqual(
            vb.extract_code("Voucher Shopee", raw_html="Lưu ngay <code>LIVE50K</code> nhé"),
            "LIVE50K",
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "detail.db")
            sent = []

            def fake_send(token: str, cid: str, text_html: str) -> bool:
                sent.append((cid, text_html))
                return True

            try:
                v = vb.build_voucher(
                    "Shopee Mall giảm 50K - Mã: SHP50VIP",
                    platform="shopee",
                    code="SHP50VIP",
                    url="https://shopee.vn/m/ma-giam-gia",
                    source_name="nghiensandeal",
                )
                store.mark_seen(v, notified=True)
                fp8 = v.fingerprint[:8]
                updates = [
                    {"update_id": 20, "message": {"chat": {"id": 123456789}, "text": f"/detail_{fp8}"}}
                ]
                count = vb.process_telegram_updates(
                    "dummy-token",
                    "123456789",
                    store,
                    [],
                    vb.FilterConfig(),
                    [],
                    send_fn=fake_send,
                    updates_override=updates,
                )
                self.assertEqual(count, 1)
                self.assertIn("SHP50VIP", sent[0][1])
                self.assertIn("nghiensandeal", sent[0][1])
            finally:
                store.close()

    def test_group_capture_with_inline_keyboard_and_code_entity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = vb.VoucherStore(Path(tmp) / "grp_kb.db")
            sent = []

            def fake_send(token: str, cid: str, text_html: str) -> bool:
                sent.append((cid, text_html))
                return True

            try:
                msg_text = "Deal HOT 0Đ! Nhập mã SHP0DVIP để chốt đơn ngay"
                code_off = msg_text.index("SHP0DVIP")
                updates = [
                    {
                        "update_id": 30,
                        "message": {
                            "chat": {"id": -5497316536, "title": "Nhóm Săn Voucher"},
                            "text": msg_text,
                            "entities": [{"type": "code", "offset": code_off, "length": 8}],
                            "reply_markup": {
                                "inline_keyboard": [[{"text": "Mở Shopee", "url": "https://shp.ee/test0d"}]]
                            },
                        },
                    }
                ]
                count = vb.process_telegram_updates(
                    "dummy-token",
                    "123456789",
                    store,
                    [],
                    vb.FilterConfig(),
                    [],
                    send_fn=fake_send,
                    updates_override=updates,
                )
                self.assertEqual(count, 1)
                self.assertEqual(sent[0][0], "123456789")
                self.assertIn("SHP0DVIP", sent[0][1])
                self.assertIn("https://shp.ee/test0d", sent[0][1])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
