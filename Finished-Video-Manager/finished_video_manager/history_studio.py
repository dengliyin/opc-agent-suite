"""Index the signed-in account's title links in Studio's Views column order."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

from . import history_store, post_verification


HEADER = 'button[data-tt="components_PostTableHeader_Clickable"]'
TITLE = 'a[data-tt="components_PostInfoCell_a"]'
# The outer panel contains a virtual list: record every visible href before scrolling.
VISIBLE = """(advance) => {
    const table = [...document.querySelectorAll('[data-tt="components_PostTable_Container"]')]
        .find(x => x.clientHeight > 0 && /auto|scroll/.test(getComputedStyle(x).overflowY));
    if (!table) return [];
    const links = [...table.querySelectorAll('a[data-tt="components_PostInfoCell_a"]')].map(a => a.href);
    if (advance) table.scrollTop += Math.max(1, table.clientHeight * .8);
    return links;
}"""


def _sorted(response):
    query = (response.request.post_data_json or {}).get("query") or {}
    orders = query.get("sort_orders") or []
    return bool(orders and isinstance(orders[0], dict) and orders[0].get("field_name") == "play_count" and
                orders[0].get("order") == 2 and not query.get("conditions"))


def parse_listing(response, profile, offset):
    data = response.json()
    if (not _sorted(response) or not isinstance(data, dict) or data.get("status_code")
            or not isinstance(data.get("item_list"), list) or type(data.get("has_more")) is not bool):
        raise ValueError("无法核实 Studio 播放量降序列表，保留原清单")
    if data.get("is_limited") and not data["item_list"]:
        raise ValueError("Studio 未提供可核实的作品，保留原清单")
    videos = []
    for index, row in enumerate(data["item_list"], offset):
        if not isinstance(row, dict):
            raise ValueError("Studio 作品格式无效")
        if row.get("item_type") != 1:
            continue
        vid = str(row.get("item_id", ""))
        views, count = str(row.get("play_count")), str(row.get("comment_count"))
        if not all(s.isascii() and s.isdigit() for s in (vid, views, count)):
            raise ValueError("Studio 返回的作品编号或计数无效")
        videos.append(dict(id=vid, views=int(views), count=int(count), index=index, photo=False,
                           desc=row.get("desc") or "", private=row.get("visibility") != 1,
                           url=f"https://www.tiktok.com/@{profile['handle']}/video/{vid}"))
    return videos, data["has_more"]


def verify_link(video, actual_href):
    if actual_href != video["url"]:
        raise ValueError("标题链接与账号或原作品不一致")


def scan(page, profile, update, cooldown):
    from .history_collection import _check, verify

    responses = []
    ready = False

    def receive(response):
        nonlocal ready
        u = urlsplit(response.url)
        if u.hostname == "www.tiktok.com" and u.path == post_verification.FEED:
            if (response.request.post_data_json.get("query") or {}).get("is_recent_posts") is False:
                ready = True
            if response.status in (403, 429) or _sorted(response):
                responses.append(response)

    page.on("response", receive)
    try:
        verify(page, profile, post_verification.STUDIO)
        page.locator(TITLE).first.wait_for(state="attached", timeout=30000)
        header = page.locator(HEADER).nth(1)
        # Server-rendered rows appear before the sorting control is interactive.
        for _ in range(45):
            if ready:
                break
            page.wait_for_timeout(300)
        page.wait_for_timeout(500)
        _check(page, responses, cooldown)
        if not responses:
            header.click(timeout=7000)
        videos = {}
        visible = set()
        end = started = False
        cursor = 0
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            page.wait_for_timeout(320)
            if _check(page, responses, cooldown):
                deadline = time.monotonic() + 30
                if not started:
                    header.click(timeout=7000)
            while responses:
                response = responses.pop(0)
                offset = response.request.post_data_json.get("cursor")
                if started and offset == 0:
                    continue  # Studio periodically refreshes the first page.
                if offset != cursor:
                    raise ValueError("Studio 作品列表分页不连续，保留原清单")
                rows, more = parse_listing(response, profile, offset)
                data = response.json()
                cursor = data.get("cursor")
                started = True
                for row in rows:
                    if row["views"] > history_store.MIN_VIEWS:
                        row["studio"] = True
                        videos[row["id"]] = row
                # Confirm a complete page below the cutoff or the end of the list.
                end = not more or bool(rows and max(r["views"] for r in rows) <= history_store.MIN_VIEWS)
                if end and data.get("is_limited") and not any(r["views"] <= history_store.MIN_VIEWS for r in rows):
                    raise ValueError("Studio 未显示到播放量分界，保留原清单")
                update(message=f"Studio 播放量降序，正在核对 {len(videos)} 条过千视频链接")
            if not started:
                continue
            before = len(visible)
            visible.update(page.evaluate(VISIBLE, True))
            if len(visible) > before:
                deadline = time.monotonic() + 25
            if end and all(v["url"] in visible for v in videos.values()):
                for link in visible:
                    vid = link.rsplit("/", 1)[-1]
                    if vid in videos:
                        verify_link(videos[vid], link)
                return videos
        raise RuntimeError(f"Studio 链接清单未核全，已找到 {len(videos)} 条，保留上次进度")
    finally:
        page.remove_listener("response", receive)
