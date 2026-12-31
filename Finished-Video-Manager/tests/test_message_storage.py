import tempfile
import unittest
from pathlib import Path

from finished_video_manager import messages


APP_NOTICES = (
    "This message type isn’t supported. Download TikTok app to view this message.",
    "Loại tin nhắn này không được hỗ trợ. Hãy tải về ứng dụng TikTok để xem tin nhắn này.",
    "Hindi sinusuportahan ang ganitong uri ng mensahe. I-download ang TikTok app para tingnan ang mensaheng ito.",
    "Jenis pesan ini tidak didukung. Unduh aplikasi TikTok untuk melihat pesan ini.",
)

MEDIA = (
    ("image", "[图片]", "[图片]"),
    ("shared_video", "Shared a video", "[分享视频]"),
    ("unsupported", "[分享直播]", "[分享直播]"),
)


def bubble(key, sender="peer", stamp=100):
    return dict(msg_hash=key, sender=sender, sent_at=stamp, msg_type="text", content_text=key, media_ref="")


class MessageStorageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "comments.sqlite3"
        messages.bind(self.path, dict(seq=325, id="window", name="MY-test"), "123", "shop")

    def collect(self, *rows):
        chat = dict(peer_handle="@guest", peer_name="Guest", conv_id="0:0:123:765", messages=rows)
        messages.save(self.path, "123", "shop", chat)
        return self.thread()

    def thread(self):
        return messages.history(self.path)["threads"][0]

    def submit(self):
        t = self.collect(bubble("price?"))
        messages.suggest(self.path, t, dict(suggested_action="reply", intent="询价", translations=["多少钱？"],
                                           draft_reply="Hai", draft_reply_zh="你好"))
        with messages.database(self.path) as db:
            messages.update(db, self.thread(), status="review", needs_sync=2, last_error="回执待核实")

    def test_app_notices_stay_ignored_until_new_customer_message(self):
        for notice in APP_NOTICES:
            for text in (notice, f"[{notice}]"):
                with self.subTest(text=text):
                    row = dict(bubble(text), msg_type="unsupported")
                    first = self.collect(row)
                    again = self.collect(row)
                    self.assertEqual((first["status"], again["status"]), ("ignored", "ignored"))
                    self.assertFalse(messages.history(self.path, pending=True)["threads"])
        self.assertEqual(self.collect(row, bubble("Harga?"))["status"], "pending")

    def test_app_notice_rule_excludes_unknown_messages_quotes_and_our_messages(self):
        unknown = dict(bubble("[不支持的消息]"), msg_type="unsupported")
        self.assertNotEqual(self.collect(unknown)["status"], "ignored")
        self.assertEqual(self.collect(bubble(f"Why do I see [{APP_NOTICES[0]}]?"))["status"], "pending")
        ours = dict(bubble(APP_NOTICES[0], "self"), msg_type="unsupported")
        self.assertEqual(self.collect(ours)["status"], "replied")

    def test_app_notice_does_not_clear_unconfirmed_submission(self):
        self.submit()
        row = dict(bubble(APP_NOTICES[0]), msg_type="unsupported")
        self.assertEqual(self.collect(bubble("price?"), row)["status"], "review")

    def test_incoming_media_stays_ignored_until_new_text(self):
        for kind, text, translation in MEDIA:
            with self.subTest(kind=kind):
                media = dict(bubble(kind), msg_type=kind, content_text=text)
                for _ in range(2):
                    t = self.collect(media)
                    self.assertEqual(t["status"], "ignored")
                    self.assertEqual(t["messages"][-1]["content_zh"], translation)
                    self.assertFalse(messages.history(self.path, pending=True)["threads"])
                self.assertEqual(self.collect(media, bubble("Harga?"))["status"], "pending")

    def test_media_rule_excludes_literal_text_and_uncertain_receipts(self):
        for kind, text, _ in MEDIA:
            with self.subTest(kind=kind):
                self.assertEqual(self.collect(bubble(text))["status"], "pending")
                self.submit()
                media = dict(bubble(kind), msg_type=kind, content_text=text)
                self.assertEqual(self.collect(bubble("price?"), media)["status"], "review")

    def test_outgoing_media_is_replied(self):
        for kind, text, _ in MEDIA:
            with self.subTest(kind=kind):
                ours = dict(bubble(kind, "self"), msg_type=kind, content_text=text)
                self.assertEqual(self.collect(ours)["status"], "replied")

    def test_older_context_does_not_reset_edit_or_ignore(self):
        t = self.collect(bubble("price?"))
        messages.edit(self.path, dict(t, action="save", draft_reply="Hai", draft_reply_zh="你好"))
        t = self.collect(bubble("Hi"), bubble("price?"))
        self.assertEqual(t["draft_reply"], "Hai")
        self.assertEqual(len(t["messages"]), 2)
        messages.edit(self.path, dict(t, action="ignore"))
        self.assertEqual(self.collect(bubble("price?"))["status"], "ignored")
        self.assertEqual(self.collect(bubble("price?"), bubble("new"))["status"], "pending")

    def test_followup_within_same_minute_and_retracted_message(self):
        self.collect(bubble("Hai", "self"))
        t = self.collect(bubble("Hai", "self"), bubble("Hi"), bubble("price?"))
        self.assertEqual((t["status"], t["replied_at"]), ("pending", 100))
        self.assertEqual(self.collect(bubble("Hai", "self"), bubble("Hi"))["status"], "review")
        self.assertEqual(self.collect(bubble("old", stamp=90))["status"], "review")

    def test_unconfirmed_rescan_without_new_bubble_requires_manual_action(self):
        self.submit()
        t = self.collect(bubble("price?"))
        self.assertEqual((t["status"], t["needs_sync"]), ("review", 0))
        self.assertFalse(messages.history(self.path, pending=True)["threads"])
        with self.assertRaises(ValueError):
            messages.plan(self.path, [dict(id=t["id"], revision=t["revision"])])
        messages.edit(self.path, dict(t, action="ignore"))
        self.assertEqual(self.thread()["status"], "ignored")

    def test_earlier_outgoing_bubble_is_not_proof_of_submission(self):
        self.submit()
        t = self.collect(bubble("old", "self"), bubble("price?"), bubble("new"))
        self.assertEqual(t["status"], "review")

    def test_confirmed_outgoing_bubble_preserves_translation_and_intent(self):
        self.submit()
        t = self.collect(bubble("price?"), bubble("Hai", "self"))
        self.assertEqual((t["status"], t["intent"]), ("replied", "询价"))
        self.assertEqual(t["messages"][-1]["content_zh"], "你好")
        self.assertFalse(messages.history(self.path, pending=True)["threads"])

    def test_followup_after_missed_receipt(self):
        self.submit()
        t = self.collect(bubble("price?"), bubble("Hai", "self"), bubble("new"))
        self.assertEqual((t["status"], t["replied_at"], t["needs_sync"]), ("pending", 100, 0))
