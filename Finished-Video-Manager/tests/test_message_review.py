from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from finished_video_manager import message_review as review


class MessageReviewTest(unittest.TestCase):
    def setUp(self):
        self.thread = dict(id=9, revision=3, name="MY-shop-A-main-account", profile_id="browser",
                           messages=[dict(sender="self", msg_type="text", content_text="Hai"),
                                     dict(sender="peer", msg_type="text", content_text="Berapa harga?")])
        self.config = dict(product_links_by_store={"P": {"MY": {"shop-A": {"main": "123"}}}},
                           product_links={"Q": {"MY": {"browser": "456"}}, "R": {"MY": {"other": "789"}}})
        self.row = review.context(self.thread, self.config, ["P", "Q", "R"])
        self.item = dict(ref="9:3", intent="询价", product="P", translations=["您好", "多少钱？"],
                         suggested_action="reply", draft_reply="Sila semak di kedai.", draft_reply_zh="请查看店铺。")

    def test_market_products_and_dialogue_without_account_identifiers(self):
        self.assertEqual(self.row["ref"], "9:3")
        self.assertEqual(self.row["products"], ["P", "Q"])
        self.assertEqual([t["speaker"] for t in self.row["dialogue"]], ["[我方]", "[客户]"])
        self.assertNotIn("browser", str(self.row))
        for country, language in (("MY", "马来语"), ("ID", "印尼语"), ("PH", "菲律宾语"), ("VN", "越南语")):
            self.thread["name"] = country + "-shop-A-main-account"
            self.assertEqual(review.context(self.thread, self.config, [])["language"], language)
        self.assertEqual(review.suggestion(self.row, self.item)["draft_reply"], self.item["draft_reply"])

    def test_safety_overrides_cannot_carry_a_reply(self):
        for text, kind, expected in (("192.168.0.1", "text", "ignore"), ("...!", "text", "ignore"),
                                     ("Shared a video", "shared_video", "review"), ("refund", "text", "review"),
                                     ("collaboration", "text", "review"), ("hoàn tiền", "text", "review")):
            self.row["dialogue"][-1].update(type=kind, text=text)
            result = review.suggestion(self.row, self.item)
            self.assertEqual(result["suggested_action"], expected)
            self.assertEqual((result["draft_reply"], result["draft_reply_zh"]), ("", ""))

    def test_contact_requests_use_local_whatsapp_draft_without_product_or_model_claims(self):
        for market, language, text, marker in (
            ("MY", "", "Minat pm", "nombor"),
            ("MY", "", "Kk boleh pesan ke dm", "pesanan"),
            ("MY", "", "Nak oder", "pesanan"),
            ("ID", "id", "Bisa pesan sampo anti uban y", "nomor"),
            ("MY", "", "u send no watssp", "your"),
            ("MY", "", "Pagi, boleh nak munta no whatsapp. Saya mau pesan penghitam rambut", "nombor"),
            ("VN", "vi", "Cho mình xin số WhatsApp để đặt hàng", "số"),
        ):
            with self.subTest(text=text):
                self.thread["name"] = market + "-shop-A-main-account"
                self.thread["messages"][-1]["content_text"] = text
                row = review.context(self.thread, {}, [])
                item = dict(self.item, product="", intent="其他", suggested_action="review",
                            contact_language=language, translations=["您好", "想联系你"],
                            draft_reply="RM999 +1 202-555-0134", draft_reply_zh="999 令吉，电话 202-555-0134")
                result = review.suggestion(row, item)
                self.assertEqual(result["suggested_action"], "reply")
                self.assertIn("WhatsApp", result["draft_reply"])
                self.assertIn(marker, result["draft_reply"].lower())
                self.assertRegex(result["draft_reply_zh"], r"[\u4e00-\u9fff]")
                self.assertNotRegex(result["draft_reply"] + result["draft_reply_zh"], r"999|555|0134")

    def test_how_to_buy_offers_profile_showcase_and_optional_whatsapp(self):
        for market, language, text, zh in (
            ("MY", "", "Mcm mna nk bli", "[客户] 怎么购买？"),
            ("MY", "", "Macam mana nak beli?", "如何购买？"),
            ("PH", "en", "How can I buy?", "怎么买？"),
        ):
            with self.subTest(text=text):
                self.thread["name"] = market + "-shop-A-main-account"
                self.thread["messages"] = [dict(sender="peer", msg_type="text", content_text=text)]
                row = review.context(self.thread, {}, [])
                item = dict(self.item, product="", intent="其他", suggested_action="review",
                            contact_language=language, translations=[zh], draft_reply="", draft_reply_zh="")
                result = review.suggestion(row, item)
                self.assertEqual(result["suggested_action"], "reply")
                self.assertIn("Showcase", result["draft_reply"])
                self.assertIn("WhatsApp", result["draft_reply"])
                self.assertIn("主页橱窗", result["draft_reply_zh"])
                self.assertIn("WhatsApp", result["draft_reply_zh"])

    def test_vietnamese_short_order_offers_both_options_without_confirming_details(self):
        self.thread["name"] = "VN-shop-A-main-account"
        for text, zh, language, expected in (
            ("Chị hộp cape e", "我要一盒咖啡色的。（原文简略，疑似订购）", "", "reply"),
            ("Cho chị 1 hộp màu nâu em", "给我一盒棕色的。", "vi", "reply"),
            ("Hộp màu nâu bao nhiêu?", "棕色的多少钱？", "", "review"),
            ("Chị hộp cape e", "我想退货。", "vi", "review"),
        ):
            with self.subTest(text=text, zh=zh):
                self.thread["messages"][-1]["content_text"] = text
                row = review.context(self.thread, {}, [])
                item = dict(self.item, product="", intent="其他", suggested_action="review",
                            translations=["您好", zh], contact_language=language)
                result = review.suggestion(row, item)
                self.assertEqual(result["suggested_action"], expected)
                if expected == "reply":
                    self.assertIn("Trưng bày", result["draft_reply"])
                    self.assertIn("WhatsApp", result["draft_reply"])
                    self.assertIn("主页橱窗", result["draft_reply_zh"])
                    self.assertNotRegex(result["draft_reply"], r"hộp|cape|màu|đã đặt")

    def test_how_to_buy_respects_contact_history_refusals_and_complaints(self):
        for sender, previous, zh in (
            ("peer", "0123456789", "怎么买？"),
            ("self", "Boleh tinggalkan nombor WhatsApp?", "怎么买？"),
            ("self", "Hai", "怎么买？我不想留号码。"),
            ("self", "Hai", "我要退款，怎么买？"),
        ):
            with self.subTest(previous=previous, zh=zh):
                self.thread["messages"][0].update(sender=sender, content_text=previous)
                self.thread["messages"][1]["content_text"] = "Mcm mna nk bli"
                row = review.context(self.thread, {}, [])
                item = dict(self.item, product="", intent="其他", contact_language="ms", translations=["前文", zh])
                result = review.suggestion(row, item)
                self.assertNotIn("WhatsApp", result["draft_reply"])
                self.assertNotIn("WhatsApp", result["draft_reply_zh"])

    def test_customer_leaves_number_and_requests_whatsapp_callback(self):
        self.thread["messages"][-1]["content_text"] = "Nama\n0123456789\nSilawhattsappsyizat"
        row = review.context(self.thread, {}, [])
        item = dict(self.item, intent="其他", product="", contact_language="ms",
                    translations=["您好", "已留电话，请通过 WhatsApp 联系我。"])
        result = review.suggestion(row, item)
        self.assertEqual(result["suggested_action"], "reply")
        self.assertIn("melalui WhatsApp secepat mungkin", result["draft_reply"])
        self.assertIn("尽快通过 WhatsApp 联系您", result["draft_reply_zh"])
        self.assertNotRegex(str(result), r"0123456789|[?？]")
        for zh in ("请不要通过 WhatsApp 联系我", "这是别人的号码", "请退款并联系我"):
            risk = dict(item, translations=["您好", zh])
            self.assertEqual(review.suggestion(row, risk)["suggested_action"], "review")

    def test_callback_for_an_earlier_number_does_not_assume_whatsapp(self):
        self.thread["messages"][0].update(sender="peer", content_text="0123456789")
        self.thread["messages"][1]["content_text"] = "Please contact me"
        row = review.context(self.thread, {}, [])
        for language in ("ms", "en", "id", "fil", "vi"):
            item = dict(self.item, intent="其他", product="", contact_language=language,
                        translations=["已留电话号码", "请联系我。"])
            result = review.suggestion(row, item)
            self.assertEqual(result["suggested_action"], "reply")
            self.assertIn("尽快联系您", result["draft_reply_zh"])
            self.assertNotRegex(str(result), r"0123456789|WhatsApp|[?？]")

    def test_phone_in_current_or_earlier_turn_is_hidden_and_not_requested_again(self):
        for index in (0, 1):
            with self.subTest(index=index):
                earlier, latest = self.thread["messages"]
                earlier.update(sender="peer", content_text="Hai")
                latest["content_text"] = "Minat pm"
                source = self.thread["messages"][index]
                source["content_text"] += " 0123456789"
                row = review.context(self.thread, {}, [])
                self.assertNotIn("0123456789", str(row))
                self.assertIn("0123456789", source["content_text"])
                result = review.suggestion(row, dict(self.item, intent="其他", contact_language="ms",
                                                     suggested_action="review", product=""))
                self.assertEqual(result["suggested_action"], "review")
                self.assertEqual((result["draft_reply"], result["draft_reply_zh"]), ("", ""))

    def test_contact_rule_excludes_risky_outgoing_and_ambiguous_messages(self):
        for sender, text, intent, language in (
            ("self", "Minat pm", "其他", "ms"),
            ("peer", "Minat pm refund", "物流售后", "ms"),
            ("peer", "Nak oder refund", "物流售后", "ms"),
            ("peer", "Nak oder 0123456789", "询价", "ms"),
            ("peer", "Minat pm", "达人合作", "ms"),
            ("peer", "Minat pm", "垃圾广告", "ms"),
            ("peer", "Berapa harga?", "询价", ""),
            ("peer", "Berapa harga?", "询价", "ms"),
            ("peer", "Wp yah", "其他", ""),
        ):
            with self.subTest(sender=sender, text=text, intent=intent):
                self.thread["messages"][-1].update(sender=sender, content_text=text)
                row = review.context(self.thread, self.config, ["P"])
                result = review.suggestion(row, dict(self.item, intent=intent, contact_language=language))
                self.assertNotIn("whatsapp", result["draft_reply"].lower())

    def test_no_repeat_request_or_refusal_override(self):
        for previous, latest, zh in (
            ("Boleh tinggalkan nombor WhatsApp?", "Minat pm", "有兴趣，请私信我。"),
            ("Hai", "Don't contact me on WhatsApp", "请不要通过 WhatsApp 联系我。"),
            ("Hai", "I already sent my number, contact me", "我已经发了号码，请联系我。"),
        ):
            with self.subTest(latest=latest):
                self.row["dialogue"][0]["text"] = previous
                self.row["dialogue"][1]["text"] = latest
                result = review.suggestion(self.row, dict(self.item, contact_language="en", translations=["你好", zh]))
                self.assertEqual((result["suggested_action"], result["draft_reply"]), ("review", ""))

    def test_ip_strings_and_opaque_codes_stay_out_of_model_input(self):
        for source in ("192.0.2.1:1234:example:private", "#" + "a1B/" * 12):
            self.thread["messages"][-1]["content_text"] = source
            row = review.context(self.thread, self.config, ["P"])
            self.assertNotIn(source, str(row))
            self.assertEqual(review.suggestion(row, self.item)["suggested_action"], "ignore")
            self.assertEqual(self.thread["messages"][-1]["content_text"], source)

    def test_unsupported_product_and_outgoing_message_translation_only(self):
        self.assertEqual(review.suggestion(self.row, dict(self.item, product="R"))["suggested_action"], "review")
        self.row["dialogue"][-1]["speaker"] = "[我方]"
        self.assertEqual(review.suggestion(self.row, self.item)["draft_reply"], "")
        for translations in (["您好"], ["您好", ""], "您好", ["您好", 123]):
            with self.assertRaises(ValueError):
                review.suggestion(self.row, dict(self.item, translations=translations))

    def test_review_reads_bound_products_and_saves_each_revision_only_once(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(review.web, "load_publish_config", return_value=self.config), \
                patch.object(review.web, "PRODUCT_INFO_ROOT", Path(tmp)):
            db = Path(tmp) / "comments.sqlite3"
            (Path(tmp) / "P-商品-产品信息.md").write_text("资料")
            (Path(tmp) / "R-其他-产品信息.md").write_text("无关")
            for seq in (325, 326):
                profile = dict(name=self.thread["name"], id=str(seq), seq=seq)
                review.messages.bind(db, profile, str(seq), "shop")
                rows = [dict(m, msg_hash=str(i), sent_at=i, media_ref="")
                        for i, m in enumerate(self.thread["messages"], 1)]
                review.messages.save(db, str(seq), "shop", dict(peer_name="guest", peer_handle="guest",
                                                             conv_id="c", messages=rows))
            data = review.review(db, 325)
            self.assertEqual(data["products"], {"P": "资料"})
            row, = data["rows"]
            item = dict(self.item, ref=row["ref"])
            self.assertEqual(review.review(db, 325, [item]), {"saved": 1, "failed": 0})
            self.assertEqual(review.review(db, 325, [item]), {"saved": 0, "failed": 0})
            error, = review.review(db, 326)["rows"]
            self.assertEqual(review.review(db, 326, [{"ref": error["ref"]}]), {"saved": 0, "failed": 1})
            self.assertEqual(review.review(db)["rows"], [])
            threads = {t["seq"]: t for t in review.messages.history(db)["threads"]}
            self.assertEqual(threads[325]["draft_reply"], self.item["draft_reply"])
            self.assertEqual([m["content_zh"] for m in threads[325]["messages"]], self.item["translations"])
            self.assertEqual(threads[326]["status"], "review")
