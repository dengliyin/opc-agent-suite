"""Local comment decisions and explicitly requested draft generation. Never posts to TikTok."""
from __future__ import annotations

import json
import secrets
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import comments


@contextmanager
def locked_drafts(path):
    # Use the skill's lock and atomic replacement so scheduled additions survive page edits.
    import fcntl

    target = path.with_name("comment_suggestions.json")
    with target.with_suffix(".lock").open("a") as lock, closing(comments.database(path)) as db, db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.execute("BEGIN IMMEDIATE")
        saved = comments.read_suggestions(path)
        rows = comments.history(path, suggestions=saved)["comments"]
        changes = {}
        yield db, rows, changes
        if changes:
            for key, value in changes.items():
                if value:
                    saved[key] = value
                else:
                    saved.pop(key, None)
            out = tempfile.NamedTemporaryFile("w", dir=target.parent, encoding="utf-8", delete=False)
            try:
                with out:
                    json.dump(saved, out, ensure_ascii=False, indent=2)
                Path(out.name).replace(target)
            finally:
                Path(out.name).unlink(missing_ok=True)


def editable(row):
    return ((row["execution"] or {}).get("state") in (None, "skipped", "ignored")
            and not row.get("history", {}).get("replied"))


def draft(fields, *, generated=False):
    action = fields.get("action")
    if action not in ("reply", "delete", "review") or (not generated and action == "review"):
        raise ValueError("请选择回复或标记删除")
    if not all(isinstance(fields.get(k, ""), str) for k in ("reply", "reply_zh", "reason")):
        raise ValueError("草稿格式错误")
    reply, zh, reason = (fields.get(k, "").strip() for k in ("reply", "reply_zh", "reason"))
    if action == "reply":
        if not reply or (generated and not zh):
            raise ValueError("请输入回复正文")
        if len(reply.encode("utf-16-le")) > 300:
            raise ValueError("回复超过 Studio 的 150 字符限制")
        if not generated:
            reason = "手动编辑的回复草稿"
    elif reply or zh:
        raise ValueError("非回复操作不能包含回复正文或译文")
    if not reason:
        raise ValueError("请填写处理理由")
    return dict(action=action, reply=reply, reply_zh=zh, reason=reason, generated_at=int(time.time()))


def change(path, operation, payload):
    if not isinstance(payload, dict) or operation not in ("ignore", "edit", "regenerate"):
        raise ValueError("请选择一条评论")
    with locked_drafts(path) as (db, rows, changes):
        row = next((r for r in rows if r["owner"] == payload.get("owner")
                    and r["cid"] == payload.get("cid")), None)
        if not row or payload.get("revision") != row["revision"]:
            raise ValueError("评论或草稿已变化，请刷新后重试")
        if not editable(row):
            raise ValueError("已处理或待核实的评论不能修改")
        key = comments.review_key(row)
        old = row["suggestion"] or {}
        ids = row["owner"], row["cid"]
        state = (row["execution"] or {}).get("state")
        if state == "ignored" and operation != "edit":
            raise ValueError("已忽略的评论可通过编辑草稿恢复")
        if operation == "ignore":
            db.execute("""INSERT OR REPLACE INTO comment_actions VALUES
                          (?,?,'ignore','','ignored','已在本地忽略',?)""", (*ids, int(time.time())))
            if old.get("regenerating"):
                changes[key] = {k: v for k, v in old.items() if k != "regenerating"}
        elif operation == "regenerate":
            if old.get("regenerating"):
                raise ValueError("正在生成建议")
            changes[key] = dict(old, regenerating=secrets.token_hex(6))
            changes[key].pop("generation_error", None)
        else:
            changes[key] = {k: old.get(k, "") for k in ("translation", "product", "product_name")}
            changes[key].update(draft(payload))
        if operation != "ignore" and state in ("ignored", "skipped"):
            db.execute("DELETE FROM comment_actions WHERE owner=? AND cid=?", ids)
    return {"ok": True}


def requested(row):
    if editable(row) and (row["execution"] or {}).get("state") != "ignored":
        return (row["suggestion"] or {}).get("regenerating")


def pending(path):
    from . import web

    saved = comments.read_suggestions(path)
    if not any(s.get("regenerating") for s in saved.values()):
        return []
    data = comments.history(path, suggestions=saved)
    accounts = {a["owner"]: a for a in data["accounts"]}
    config = web.read_json_file(web.PRODUCT_MAPPINGS_PATH, {})
    links = config.get("product_links", {})
    codes = set(config.get("product_links_by_store", {})) | set(links)
    result = []
    for row in data["comments"]:
        ref = requested(row)
        if not ref:
            continue
        account = accounts[row["owner"]]
        profile = web.parse_bitbrowser_profile_name(account["name"])
        country = profile["country"]
        products = sorted(code for code in codes if web.product_id_for_account(config, code, country, profile)
                          or links.get(code, {}).get(country, {}).get(account["profile_id"]))
        result.append(dict(ref=ref, seq=account["seq"], market=country, products=products, body=row["body"],
                           caption=row["caption"], replies=row["replies"],
                           previous_reply=row["suggestion"].get("reply", "")))
    return result


def finish(path, items, catalog):
    by_ref = {item["ref"]: item for item in items}
    saved = failed = 0
    with locked_drafts(path) as (_, rows, changes):
        for row in rows:
            ref = requested(row)
            if not ref or ref not in by_ref:
                continue  # An edit, ignore, or a newer request supersedes a late answer.
            key = comments.review_key(row)
            item = by_ref[ref]
            try:
                entry = draft(item, generated=True)
                product = item["product"].strip()
                translation = item["translation"].strip()
                if not translation or (product and product not in catalog):
                    raise ValueError("无效的产品或译文")
                changes[key] = dict(entry, translation=translation, product=product,
                                    product_name=catalog.get(product, ""))
                saved += 1
            except (KeyError, ValueError, AttributeError):
                changes[key] = dict(row["suggestion"], generation_error="生成失败，请重试或手动编辑草稿")
                del changes[key]["regenerating"]
                failed += 1
    return {"saved": saved, "failed": failed}


if __name__ == "__main__":
    from . import web

    products = {p.name.split("-", 1)[0]: p.stem.split("-", 1)[1].removesuffix("-产品信息")
                for p in web.PRODUCT_INFO_ROOT.glob("*-产品信息.md") if p.is_file()}
    print(json.dumps(finish(web.DATA_ROOT / "comments.sqlite3", json.load(sys.stdin), products)))
