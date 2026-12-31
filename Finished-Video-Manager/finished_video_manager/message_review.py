"""Provide anonymised DM contexts to the local Codex job and save current revisions only."""
from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path
import re
import sys

from . import messages, web

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "Auto-Publish-Pipeline"))
from auto_publish_pipeline.domain import COUNTRY_DEFAULT_LANGUAGES


IP_TEXT = "[IP 串，已隐藏]"
CODE_TEXT = "[无说明的编码串，已隐藏]"
PHONE_TEXT = "[已留联系电话，号码已隐藏]"
PHONE = re.compile(r"(?<!\d)\+?\d(?:[\s().-]*\d){6,14}(?!\d)")
CONTACT_CUE = re.compile(
    r"\b(?:pm|dm|wh?ats?app|watssp|wa|contact|inbox|hubungi|chat|message)\b|"
    r"\b(?:bisa|mau|nak|boleh) (?:pesan|order|oder|tempah)\b|"
    r"私信|私聊|联系我|联络我|联系你|联系方式|电话号码|下单|订购|nhắn tin|liên hệ", re.I)
CONTACT_DRAFTS = {
    "ms": "Hai! Terima kasih sebab berminat 😊 Boleh tinggalkan nombor WhatsApp anda di sini? Nanti kami mesej anda untuk kongsi maklumat lanjut.",
    "en": "Hi! 😊 Could you share your WhatsApp number here? We’ll message you on WhatsApp.",
    "id": "Halo, Kak! 😊 Boleh kirim nomor WhatsApp di sini? Nanti kami hubungi lewat WhatsApp, ya.",
    "fil": "Hi po! 😊 Puwede po bang iwan ang WhatsApp number ninyo rito? Kami po ang magme-message sa inyo sa WhatsApp.",
    "vi": "Chào bạn! 😊 Bạn có thể để lại số WhatsApp ở đây được không? Bên mình sẽ chủ động nhắn tin cho bạn qua WhatsApp nhé.",
}
PURCHASE_DRAFTS = {
    "ms": "Boleh terus buat pesanan di Showcase pada profil saya 😊 Kalau nak, boleh juga tinggalkan nombor WhatsApp di sini. Nanti kami hubungi anda.",
    "en": "You can order directly from the Showcase on my profile 😊 If you prefer, leave your WhatsApp number here and we’ll get in touch.",
    "id": "Kak, bisa langsung pesan lewat etalase (Showcase) di profil saya 😊 Kalau mau, boleh juga tinggalkan nomor WhatsApp di sini. Nanti kami hubungi, ya.",
    "fil": "Puwede po kayong umorder sa Showcase sa profile ko 😊 Kung gusto ninyo, puwede rin po ninyong iwan dito ang WhatsApp number ninyo para makontak namin kayo.",
    "vi": "Bạn có thể đặt hàng trực tiếp trong mục Trưng bày (Showcase) trên trang cá nhân của mình 😊 Nếu muốn, bạn cũng có thể để lại số WhatsApp ở đây để bên mình liên hệ nhé.",
}
CALLBACK_DRAFTS = {
    "ms": ("Terima kasih kerana berkongsi nombor telefon anda 😊 Kami akan menghubungi anda{} secepat mungkin.", " melalui WhatsApp"),
    "en": ("Thanks for sharing your number 😊 We’ll contact you{} as soon as possible.", " on WhatsApp"),
    "id": ("Terima kasih sudah memberikan nomor teleponnya 😊 Kami akan segera menghubungi Kakak{}.", " lewat WhatsApp"),
    "fil": ("Salamat po sa pagbibigay ng inyong numero 😊 Makikipag-ugnayan po kami sa inyo{} sa lalong madaling panahon.", " sa WhatsApp"),
    "vi": ("Cảm ơn bạn đã để lại số điện thoại 😊 Bên mình sẽ liên hệ với bạn{} sớm nhất có thể.", " qua WhatsApp"),
}


def model_text(text):
    value = text.strip()
    if is_ip(value):
        return IP_TEXT
    if re.fullmatch(r"#?[A-Za-z0-9+/=_-]{40,}", value):
        return CODE_TEXT
    return PHONE.sub(PHONE_TEXT, text)


def context(thread, config, catalog):
    profile = web.parse_bitbrowser_profile_name(thread["name"])
    country = profile["country"]
    links = config.get("product_links") or {}
    products = sorted(code for code in catalog if
                      web.product_id_for_account(config, code, country, profile)
                      or links.get(code, {}).get(country, {}).get(thread["profile_id"]))
    dialogue = [{"speaker": "[客户]" if m["sender"] == "peer" else "[我方]",
                 "type": m["msg_type"], "text": model_text(m["content_text"])} for m in thread["messages"]]
    return {"ref": f'{thread["id"]}:{thread["revision"]}', "market": country,
            "language": COUNTRY_DEFAULT_LANGUAGES.get(country, ""),
            "products": products, "dialogue": dialogue}


def is_ip(text):
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return bool(re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}(?::.*)?", text))


def contact_reply(row, item):
    """Use approved wording for purchase and contact questions in private messages."""
    text = " ".join(row["dialogue"][-1]["text"].casefold().split()).strip(" .!?")
    language = item.get("contact_language", "")
    if row["market"] == "VN" and re.fullmatch(
            r"(?:cho )?chị (?:(?:một|\d+) )?hộp (?:màu )?(?:cape|cafe|cà phê|nâu|đen)(?: (?:e|em))?", text):
        return ("Dạ, chị có thể đặt hàng trực tiếp ở mục Trưng bày trên trang cá nhân của em ạ 😊 "
                "Nếu tiện, chị cũng có thể để lại số WhatsApp ở đây để bên em chủ động liên hệ với chị nhé.",
                "姐姐，您可以直接在我的主页橱窗下单 😊 如果方便，也可以在这里留下 WhatsApp 号码，我们会主动联系您。")
    malay_purchase = row["market"] == "MY" and re.fullmatch(
        r"(?:macam|mcm) (?:mana|mna|mane|mne) (?:(?:nak|nk) )?(?:beli|bli|order|tempah)", text)
    if malay_purchase or (language in PURCHASE_DRAFTS and re.search(
            r"(?:怎么|怎样|如何|哪里|哪儿)(?:样|才能|可以|能|直接)?(?:购买|买|下单|订购)", item["translations"][-1])):
        return PURCHASE_DRAFTS["ms" if malay_purchase else language], "您可以直接在我的主页橱窗下单 😊 也可以在这里留下 WhatsApp 号码，我们会主动联系您。"
    if re.fullmatch(r"(?:(?:saya|sy) )?(?:ber)?minat,? (?:pm|dm)(?: saya| sy)?", text):
        language = "id" if row["market"] == "ID" else "ms"
    elif row["market"] == "MY" and re.fullmatch(
            r"(?:(?:kk|kak),? )?(?:nak (?:order|oder|tempah)|boleh (?:pesan|order|oder|tempah) (?:(?:ke|via|di) )?(?:pm|dm))", text):
        language = "ms"
    elif re.fullmatch(r"(?:(?:u|you) )?send (?:me )?(?:your )?(?:no|number) (?:watssp|whatsapp|wa)", text):
        language = "en"
    elif re.match(r"^(?:pagi,? )?boleh (?:nak )?m[ui]nta (?:no|nombor) (?:whatsapp|wa)\b", text):
        language = "ms"
    elif not CONTACT_CUE.search(text + " " + item["translations"][-1]):
        return None
    if language not in CONTACT_DRAFTS:
        return None
    if language == "ms" and re.search(r"\b(?:pesan|order|oder|tempah)\b", text):
        return ("Hai! 😊 Boleh kongsikan nombor WhatsApp anda di sini? Nanti kami hubungi anda di WhatsApp untuk bantu uruskan pesanan.",
                "您好！😊 方便在这里留下您的 WhatsApp 号码吗？我们会通过 WhatsApp 主动联系您，协助您下单。")
    if language == "ms":
        return CONTACT_DRAFTS[language], "您好！谢谢您的关注 😊 方便在这里留下您的 WhatsApp 号码吗？我们会主动联系您，介绍更多详情。"
    return CONTACT_DRAFTS[language], "您好！😊 方便在这里留下您的 WhatsApp 号码吗？我们会通过 WhatsApp 主动联系您。"


def suggestion(row, item):
    turns = row["dialogue"]
    translated = item["translations"]
    if not isinstance(translated, list) or len(translated) != len(turns) or not all(
            isinstance(s, str) and s.strip() for s in translated):
        raise ValueError("译文不完整")
    intent, action = item["intent"], item["suggested_action"]
    last = turns[-1]
    text = last["text"].strip()
    # Guard risky categories even when the model proposes a reply.
    if last["speaker"] == "[我方]" or last["type"] != "text":
        action = "review"
    elif intent == "达人合作" or re.search(
            r"退款|退货|投诉|客诉|索赔|达人合作|商务合作|\b(refund\w*|complaint\w*|collab\w*|affiliate|"
            r"bayaran balik|pengembalian dana|komplain|hoàn tiền|khiếu nại|hợp tác)\b",
            text + " " + translated[-1], re.I):
        action = "review"
    elif intent == "垃圾广告" or text in (IP_TEXT, CODE_TEXT) or is_ip(text) or re.fullmatch(r"[\W_]*", text):
        action = "ignore"
    elif PHONE_TEXT in text or (item.get("contact_language") and any(
            t["speaker"] == "[客户]" and PHONE_TEXT in t["text"] for t in turns[:-1])):
        language = item.get("contact_language")
        request = translated[-1]
        if (action == "reply" and language in CALLBACK_DRAFTS and intent != "物流售后"
                and re.search(r"联系我|联络我|给我发消息|回电|下单|订购", request)
                and not re.search(r"不要|不用|不想|不愿|无需|勿|拒绝|别联系|别打|他人|别人|第三方|不是我", request)):
            template, channel = CALLBACK_DRAFTS[language]
            whatsapp = re.search(r"wh?att?s+app|watssp|\bwa\b", text + " " + request, re.I)
            zh = "谢谢您留下电话号码 😊 我们会尽快" + ("通过 WhatsApp " if whatsapp else "") + "联系您。"
            return dict(intent=intent, suggested_action="reply", translations=translated,
                        draft_reply=template.format(channel if whatsapp else ""), draft_reply_zh=zh)
        action = "review"
    elif contact := contact_reply(row, item):
        already_asked = any(turn["speaker"] == "[我方]" and re.search(r"\b(?:whatsapp|wa)\b", turn["text"], re.I)
                            for turn in turns[:-1])
        already_shared = any(PHONE_TEXT in turn["text"] for turn in turns[:-1])
        declined = re.search(r"不想|不愿|不要|别联系|不方便|已经?(?:发|给|留|提供|告诉)", translated[-1])
        if intent == "物流售后" or already_asked or already_shared or declined:
            action = "review"
        else:
            return dict(intent=intent, suggested_action="reply", translations=translated,
                        draft_reply=contact[0], draft_reply_zh=contact[1])
    elif action == "reply" and (not row["language"] or item["product"] not in row["products"]
                                or re.search(r"\bwhatsapp\b", item["draft_reply"], re.I)):
        action = "review"
    return dict(intent=intent, suggested_action=action, translations=translated,
                draft_reply=item["draft_reply"] if action == "reply" else "",
                draft_reply_zh=item["draft_reply_zh"] if action == "reply" else "")


def review(path, seq=None, items=None):
    pending = [t for t in messages.history(path, pending=True)["threads"] if seq is None or t["seq"] == seq]
    config = web.load_publish_config() if pending else {}
    catalog = {p.name.split("-", 1)[0]: p for p in web.PRODUCT_INFO_ROOT.glob("*-产品信息.md") if p.is_file()}
    rows = [context(thread, config, catalog) for thread in pending]
    if items is None:
        codes = {code for r in rows for code in r["products"]}
        return {"rows": rows, "products": {code: catalog[code].read_text(encoding="utf-8") for code in codes}}

    by_ref = {item["ref"]: item for item in items}
    saved = failed = 0
    for thread, row in zip(pending, rows):
        item = by_ref.get(row["ref"])
        if item is None:
            continue
        try:
            messages.suggest(path, thread, suggestion(row, item))
            saved += 1
        except (KeyError, TypeError, ValueError):
            with messages.database(path) as db:
                failed += db.execute("""UPDATE dm_threads SET last_error=?,revision=revision+1,
                    status=CASE WHEN status='pending' THEN 'review' ELSE status END,intent='其他'
                    WHERE id=? AND revision=?""", ("建议生成失败，请检查 Codex 或重新生成",
                    thread["id"], thread["revision"])).rowcount
    return {"saved": saved, "failed": failed}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("list", "save"))
    parser.add_argument("--seq", type=int)
    args = parser.parse_args()
    data = json.load(sys.stdin) if args.action == "save" else None
    print(json.dumps(review(web.DATA_ROOT / "comments.sqlite3", args.seq, data), ensure_ascii=False))
