from types import SimpleNamespace

import pytest

from finished_video_manager import web
from finished_video_manager.web import (
    captions_match,
    normalize_hashtag,
    type_tiktok_hashtag,
)


class FakeKeyboard:
    def __init__(self):
        self.calls = []

    def type(self, value, delay):
        self.calls.append(("type", value, delay))

    def insert_text(self, value):
        self.calls.append(("insert_text", value))


class FakePage:
    def __init__(self):
        self.keyboard = FakeKeyboard()
        self.waits = []

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)


def test_type_tiktok_hashtag_inserts_accent_as_unicode_text():
    page = FakePage()

    type_tiktok_hashtag(page, "#ca\u0301marahd")

    assert page.keyboard.calls == [
        ("type", "#c", 40),
        ("insert_text", "á"),
        ("type", "marahd", 40),
    ]
    assert page.waits == [40]


def test_hashtag_comparison_normalizes_composed_and_decomposed_accents():
    assert normalize_hashtag(" #CÁMARAhD ") == normalize_hashtag("#ca\u0301marahd")
    assert captions_match("Texto #cámarahd", "Texto #ca\u0301marahd")


@pytest.fixture
def caption_editor(monkeypatch):
    editor = SimpleNamespace(text="Original filename", mentions=[], tried=[], rejected=set())
    editor.evaluate = lambda *_: " ".join(editor.text.split())
    editor.locator = lambda *_: SimpleNamespace(
        all_inner_texts=lambda: editor.mentions.copy(),
        count=lambda: len(editor.mentions),
    )
    page = FakePage()

    def append_text(text):
        editor.text += text

    def replace_text(_page, _locator, text):
        editor.text = text
        return True

    def select_suggestion(_page, _locator, hashtag):
        editor.tried.append(hashtag)
        if hashtag in editor.rejected:
            return False
        editor.mentions.append(hashtag)
        return True

    def remove_tail(_page, _locator, expected_caption, recognized_hashtags, hashtag):
        assert hashtag == editor.tried[-1]
        assert editor.text == f"{expected_caption} {hashtag}"
        assert editor.mentions == list(recognized_hashtags)
        editor.text = expected_caption
        return True

    page.keyboard.press = lambda key: append_text(" ") if key == "Space" else None
    monkeypatch.setattr(web, "visible_tiktok_caption_input", lambda _: editor)
    monkeypatch.setattr(web, "replace_caption_text", replace_text)
    monkeypatch.setattr(web, "focus_tiktok_caption_end", lambda _: None)
    monkeypatch.setattr(web, "type_tiktok_hashtag", lambda _, hashtag: append_text(hashtag))
    monkeypatch.setattr(web, "select_tiktok_hashtag_suggestion", select_suggestion)
    monkeypatch.setattr(web, "remove_unrecognized_tiktok_hashtag", remove_tail)
    return page, editor


TAGS = ["#simc", "#tiktokmalaysia", "#hairmask", "#haircare", "#fyp"]
BODY = "Rambut lebih lembut ✨"


def test_caption_keeps_recognized_tags_after_skipping_unrecognized_tags(caption_editor):
    page, editor = caption_editor
    editor.rejected = {"#tiktokmalaysia", "#fyp"}

    result = web.fill_tiktok_caption(page, " ".join([BODY, *TAGS]))

    assert editor.tried == TAGS
    assert editor.text == f"{BODY} #simc #hairmask #haircare"
    assert result == {"caption": editor.text, "skipped_hashtags": ["#tiktokmalaysia", "#fyp"]}


def test_caption_keeps_intact_body_when_all_five_tags_are_unrecognized(caption_editor):
    page, editor = caption_editor
    editor.rejected = set(TAGS)

    result = web.fill_tiktok_caption(page, " ".join([BODY, *TAGS]))

    assert editor.tried == TAGS
    assert editor.mentions == []
    assert editor.text == BODY
    assert result == {"caption": BODY, "skipped_hashtags": TAGS}


def test_caption_stops_if_failed_tag_cannot_be_safely_removed(caption_editor, monkeypatch):
    page, editor = caption_editor
    editor.rejected = {"#tiktokmalaysia"}
    monkeypatch.setattr(web, "remove_unrecognized_tiktok_hashtag", lambda *_: False)

    result = web.fill_tiktok_caption(page, " ".join([BODY, *TAGS]))

    assert editor.tried == TAGS[:2]
    assert result is None
