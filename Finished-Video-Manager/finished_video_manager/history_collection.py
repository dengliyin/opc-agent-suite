"""Read-only history batches via the selected BitBrowser profile's TikTok pages."""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, deque
from contextlib import closing
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from math import ceil
from urllib.parse import parse_qs, urlsplit

from . import comments, history_store, history_studio


POSTS = "/api/post/item_list/"
TOP = "/api/comment/list/"
REPLIES = "/api/comment/list/reply/"


class SiteMaintenance(RuntimeError):
    def __init__(self, remaining=None):
        super().__init__("TikTok 显示维护页")
        self.remaining = remaining
        self.keep_open = False


class RateLimited(RuntimeError):
    def __init__(self, seconds, remaining):
        super().__init__("TikTok 限流 (429)")
        self.seconds = seconds
        self.remaining = remaining


def account(path, profile_id):
    with closing(comments.database(path)) as db:
        rows = db.execute("SELECT *, profile_id AS id FROM accounts WHERE profile_id=?", (profile_id,)).fetchall()
    if len(rows) != 1 or not re.fullmatch(r"[\w.-]+", rows[0]["handle"] or ""):
        raise ValueError("请先采集该窗口的近期评论，确认唯一账号")
    return dict(rows[0])


def verify(page, profile, url=comments.STUDIO):
    def identity(r):
        url = urlsplit(r.url)
        return url.hostname == "www.tiktok.com" and url.path == comments.USER
    with page.expect_response(identity, timeout=35000) as response:
        nav = page.goto(url, wait_until="domcontentloaded", timeout=40000)
        if nav and nav.status in (403, 429):
            _check(page, [nav])
        if "Site Maintenance" in page.title():
            raise SiteMaintenance()
    data = response.value.json()
    user = data.get("userBaseInfo", {}).get("UserProfile", {}).get("UserBase", {})
    if str(data.get("userId")) != str(profile["owner"]) or user.get("UniqId") != profile["handle"]:
        raise ValueError("当前登录账号与采集账号不符")


def _retry_seconds(response):
    value = response.headers.get("retry-after", "").strip()
    if re.fullmatch(r"[0-9]+", value):
        return max(1, int(value))
    try:
        return max(1, ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return 300


def _check(page, responses, cooldown=None):
    if any(r.status == 403 for r in responses):
        raise RuntimeError("TikTok 限制访问，已暂停，请稍后续采")
    if page.locator('#captcha_container, iframe[src*="captcha"]').first.is_visible():
        raise RuntimeError("TikTok 要求验证，已暂停")
    limited = [r for r in responses if r.status == 429]
    if not limited:
        return False
    if cooldown is None:
        raise RuntimeError("TikTok 限流 (429)，已暂停，请稍后续采")
    responses[:] = [r for r in responses if r.status != 429]
    cooldown(page, max(map(_retry_seconds, limited)))
    _check(page, responses)
    return True


def _latest_control(page):
    return page.locator("#user-post-sort-control button").nth(0)


def _profile_pages(page, profile, *, latest=False, cooldown=None):
    """Collect history from Latest, leaving approved single-post lookups unchanged."""
    responses = []

    def receive(r):
        url = urlsplit(r.url)
        if url.hostname == "www.tiktok.com" and url.path == POSTS:
            responses.append(r)

    page.on("response", receive)
    try:
        home = "https://www.tiktok.com/@" + profile["handle"]
        nav = page.goto(home, wait_until="domcontentloaded", timeout=45000)
        if "Site Maintenance" in page.title():
            raise SiteMaintenance()
        if nav and nav.status in (403, 429):
            _check(page, [nav], cooldown)
            raise RuntimeError("主页暂不可用，已保留进度")
        if page.url.split("?")[0].rstrip("/") != home:
            raise ValueError("账号主页无法核实")
        # Video thumbnails appear before the profile player is interactive.
        edit = page.get_by_text(re.compile(r"^(Edit profile|编辑资料|編輯個人資料|Edit profil|Sunting profil|Sửa hồ sơ)$", re.I))
        entrance = page.locator('[data-e2e="edit-profile-entrance"]').or_(edit).first
        entrance.wait_for(timeout=30000)
        if latest:
            button = _latest_control(page)
            button.wait_for(timeout=10000)
            _check(page, responses, cooldown)
            if button.get_attribute("data-active") != "true":
                # Returning from a player can finish requests from the old grid.
                responses.clear()
                button.click(timeout=7000)
        seen = set()
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            page.wait_for_timeout(1800 if latest else 2800)
            if _check(page, responses, cooldown):
                deadline = time.monotonic() + 25
                page.evaluate("window.scrollBy(0,-window.innerHeight)")
                page.wait_for_timeout(500)
            if latest and button.get_attribute("data-active") != "true":
                raise ValueError("未能确认主页 Latest 排序，保留原进度")
            while responses:
                response = responses.pop(0)
                # Default Latest requests can omit the sort parameter.
                if latest and parse_qs(urlsplit(response.url).query).get("post_item_list_request_type", ["0"]) != ["0"]:
                    continue
                data = response.json()
                if data.get("status_code") != 0 or not isinstance(data.get("hasMore"), bool):
                    raise RuntimeError("未能读取主页作品列表")
                items = {}
                for x in data["itemList"]:
                    if x["author"]["uniqueId"] != profile["handle"] or str(x["author"]["id"]) != profile["owner"]:
                        raise ValueError("作品与采集账号不一致")
                    vid = str(x["id"])
                    item = dict(id=vid, count=int(x["stats"]["commentCount"]), desc=x.get("desc", ""),
                                private=bool(x.get("privateItem")), photo="imagePost" in x)
                    if latest:
                        if item["photo"]:
                            continue
                        views = str(x["stats"].get("playCount", ""))
                        if not vid.isdigit() or not views.isdigit():
                            raise ValueError("未能核实主页作品编号或播放量")
                        item.update(views=int(views), time=int(x["createTime"]), url=f"{home}/video/{vid}")
                    items[vid] = item
                ids = {str(x["id"]) for x in data["itemList"]}
                if ids - seen:
                    seen.update(ids)
                    deadline = time.monotonic() + 22
                yield items
                if not data["hasMore"]:
                    return
            page.evaluate("window.scrollTo(0,document.scrollingElement.scrollHeight)")
            page.mouse.move(670, 540)
            page.mouse.wheel(0, 3500)
        raise RuntimeError("作品列表未加载完整，已保留原进度")
    finally:
        page.remove_listener("response", receive)


def _latest_batch(page, path, profile, size, queue, update, cooldown):
    """Load this batch before opening a player, which may reset grid pagination."""
    update(message="正在账号主页按 Latest 筛选播放量超过 1,000 的视频")
    wanted = {v["id"] for v in queue} if queue is not None else None
    tried = history_store.attempted(path, profile) if wanted is None else set()
    eligible = set()
    with closing(_profile_pages(page, profile, latest=True, cooldown=cooldown)) as pages:
        for items in pages:
            # Never replace an entire account's index with a partial grid.
            history_store.register(path, profile, items)
            eligible.update(vid for vid, v in items.items() if v["views"] > history_store.MIN_VIEWS)
            update(message=f"Latest 已找到 {len(eligible)} 个过千视频，正在定位未完成作品")
            if wanted is not None:
                if wanted.issubset(eligible):
                    break
            elif size > 0 and len(eligible - tried) >= size:
                break
    pending = [v for v in history_store.queue(path, profile, -1) if v["id"] in eligible]
    if queue is not None:
        by_id = {v["id"]: v for v in pending}
        return [by_id[v["id"]] for v in queue if v["id"] in by_id]
    return pending[:size] if size > 0 else pending


def _back_to_grid(page, profile):
    page.keyboard.press("Escape")
    page.wait_for_timeout(950)
    exit_button = page.locator('[data-e2e="cinema-mode-exit"]').first
    if exit_button.is_visible():
        exit_button.click(timeout=8000)
        exit_button.wait_for(state="hidden", timeout=8000)
    page.locator('[data-testid="cinema-side-panel-comment-scroll-content"]').first.wait_for(
        state="hidden", timeout=8000)
    home = "https://www.tiktok.com/@" + profile["handle"]
    # The modal can close while the address bar still contains the video URL.
    current = page.url.split("?")[0].rstrip("/")
    button = _latest_control(page)
    return ((current == home or current.startswith(home + "/video/"))
            and button.is_visible() and button.get_attribute("data-active") == "true")


def _click(page, profile, vid):
    from playwright.sync_api import TimeoutError

    if not vid.isdigit():
        raise ValueError("无效作品编号")
    paths = [f'/@{profile["handle"]}/{kind}/{vid}' for kind in ("video", "photo")]
    link = page.locator(", ".join(f'a[href$="{path}"]' for path in paths)).first
    link.evaluate('x=>x.scrollIntoView({block:"center",behavior:"instant"})', timeout=3500)
    page.wait_for_timeout(320)
    try:
        link.click(timeout=5000)
    except TimeoutError as exc:
        if "TUXTopToast" not in str(exc):
            raise
        link.evaluate("x=>x.click()", timeout=2500)
    page.wait_for_url(lambda s: urlsplit(s).hostname == "www.tiktok.com" and urlsplit(s).path in paths,
                      wait_until="commit", timeout=15000)


def open_video(page, profile, vid):
    if not re.fullmatch(r"[\w.-]+", profile["handle"]) or not vid.isdigit():
        raise ValueError("无法核实账号和作品")
    with closing(_profile_pages(page, profile)) as pages:
        item = next((items[vid] for items in pages if vid in items), None)
    if not item or item["private"]:
        raise ValueError("未在主页找到原作品")
    _click(page, profile, vid)
    return item


def _merge(out, response, vid, profile):
    url = urlsplit(response.url)
    data = response.json()
    if data.get("status_code") != 0:
        raise RuntimeError("TikTok 评论列表暂不可用")
    rows = data.get("comments") or []
    if not rows:
        params = parse_qs(url.query)
        if (url.path == TOP and params.get("aweme_id") == [vid] and params.get("cursor", ["0"]) == ["0"]
                and "comments" in data and data.get("total") == 0 and data.get("has_more") == 0
                and not out["rows"] and not out["total"]):
            out.update(complete=True, confirmed_empty=True)
        return
    if any(str(x.get("aweme_id")) != vid for x in rows):
        return
    out.pop("confirmed_empty", None)
    for x in rows:
        for r in [x] + (x.get("reply_comment") or []):
            if str(r.get("aweme_id", vid)) != vid:
                continue
            user = r["user"]
            cid = str(r["cid"])
            author = user.get("unique_id") or ""
            parent = str(r.get("reply_id") or "0") if r is x else str(x["cid"])
            if not cid.isdigit() or not r.get("create_time") or (url.path == REPLIES and parent == "0"):
                raise ValueError("历史评论缺少标识或父级")
            out["rows"][cid] = dict(cid=cid, author=author, parent=parent, text=r.get("text") or "",
                                    own=str(user.get("uid")) == profile["owner"] or author == profile["handle"],
                                    created=int(r["create_time"]), n=int(r.get("reply_comment_total") or 0),
                                    replied=bool(r.get("is_author_replied")),
                                    media=bool(r.get("image_list") or r.get("comment_post_item_ids")))
    if url.path == TOP:
        out["total"] = int(data.get("total") or 0)
        if data.get("has_more") == 0:
            out["complete"] = True
    elif url.path == REPLIES:
        parent = parse_qs(url.query).get("comment_id", [""])[0]
        top = out["rows"].get(parent)
        if top and top["parent"] == "0":
            top["n"] = max(top["n"], int(data.get("total") or 0))


SCROLL = """(reset) => {
  let el = document.querySelector('[data-e2e="comment-level-1"]');
  while (el && !(el.scrollHeight > el.clientHeight + 3 && el.clientHeight > 100 &&
         /auto|scroll/.test(getComputedStyle(el).overflowY))) el = el.parentElement;
  if (!el) return false;
  const before = el.scrollTop;
  el.scrollTop = reset ? 0 : before + el.clientHeight * .7;
  return reset || el.scrollTop > before;
}"""


def _read(page, profile, video, responses, out, cooldown=None):
    vid = video["id"]
    idle = 0
    for _ in range(180):
        page.wait_for_timeout(500)
        if _check(page, responses, cooldown):
            idle = 0
        before = len(out["rows"])
        while responses:
            response = responses.pop(0)
            if parse_qs(urlsplit(response.url).query).get("aweme_id", [vid])[0] == vid:
                _merge(out, response, vid, profile)
        rows = out["rows"]
        counts = Counter(x["parent"] for x in rows.values())
        pending = any(x["parent"] == "0" and counts[x["cid"]] < x["n"] for x in rows.values())
        if out["complete"] and not pending:
            if out.get("confirmed_empty"):
                return "done"
            return "done" if len(rows) >= max(video["count"], out["total"]) else "partial"
        idle = 0 if len(rows) > before else idle + 1
        if idle > (28 if rows else 65):
            break
        if pending:
            button = page.locator('[data-key-interaction="comment_view_replies"]').filter(
                has_text=re.compile(r"^View (?:[\d,]+ )?(?:more\b|repl)", re.I)).first
            if button.count():
                button.click(timeout=3000)
                page.wait_for_timeout(600)
                continue
        if rows:
            page.evaluate(SCROLL)
    return "partial" if out["rows"] else "failed"


def collect(page, path, profile, limit, update, *, batches=1, queue=None, processed=0, added=0, rotate=False):
    """One account, fixed snapshot of eligible IDs, checkpoint before leaving each video."""
    from playwright.sync_api import Error

    waited = False
    size = -1 if rotate else limit * batches
    offset = 0

    tail = []

    def cooldown(page, seconds):
        nonlocal waited
        if waited or seconds > 900:
            raise RuntimeError("TikTok 限流 (429)，已暂停并保存进度，请稍后续采")
        if rotate:
            raise RateLimited(seconds, (queue[offset:] if queue else []) + tail or None)
        waited = True
        original = page.url
        update(message=f"TikTok 限流 (429)，保留当前页，等待 {seconds} 秒后尝试续采")
        page.wait_for_timeout(seconds * 1000)
        if page.url != original:
            raise ValueError("等待期间页面已切换，已保留进度")
        update(message="等待结束，正在原页续采")

    # On later turns only locate this window's next batch, not its entire backlog.
    if rotate and queue:
        queue, tail = queue[:limit], queue[limit:]
    queue = _latest_batch(page, path, profile, size, queue, update, cooldown)
    if not queue:
        return tail or None
    if rotate and not tail:
        queue, tail = queue[:limit], queue[limit:]
    update(message=f"本轮准备从 Latest 主页逐个点开 {min(limit, len(queue))} 个视频")

    def receive(r):
        url = urlsplit(r.url)
        blocked = r.status in (403, 429) and (url.path == POSTS or r.request.resource_type == "document")
        if url.hostname == "www.tiktok.com" and (url.path in (TOP, REPLIES) or blocked):
            responses.append(r)

    failures = 0
    while offset < len(queue):
        if offset and offset % limit == 0:
            page.wait_for_timeout(10000)
        video = queue[offset]
        vid = video["id"]
        if not vid.isdigit() or video["views"] <= history_store.MIN_VIEWS or video["photo"]:
            raise ValueError("作品编号或播放量无法核实")
        history_studio.verify_link(video, f"https://www.tiktok.com/@{profile['handle']}/video/{vid}")
        responses = []
        page.on("response", receive)
        out = dict(rows={}, complete=False, total=0)
        state = "failed"
        try:
            for attempt in range(2):
                _click(page, profile, vid)
                if "Site Maintenance" in page.title():
                    raise SiteMaintenance(queue[offset:] + tail)
                history_studio.verify_link(video, page.url.split("?")[0])
                state = _read(page, profile, video, responses, out, cooldown)
                # The first player can remain a skeleton without requesting comments.
                if state != "failed" or offset or attempt or waited or not _back_to_grid(page, profile):
                    break
                update(message="首个视频评论未加载，已回到 Latest，重新点开一次")
                _check(page, responses, cooldown)
        except SiteMaintenance:
            raise
        except RateLimited:
            if out["rows"]:
                added += history_store.checkpoint(path, profile, vid, out, "partial")
                update(added=added)
            raise
        except RuntimeError:
            history_store.checkpoint(path, profile, vid, out, state)
            raise
        except Error:
            if page.is_closed():
                raise
            if "Site Maintenance" in page.title():
                raise SiteMaintenance(queue[offset:] + tail)
            _check(page, responses, cooldown)
        finally:
            page.remove_listener("response", receive)
        added += history_store.checkpoint(path, profile, vid, out, state)
        offset += 1
        detail = {"done": "已采集", "partial": "已保存部分评论", "failed": "视频未能读取，保留待重试"}[state]
        if out.get("confirmed_empty"):
            detail = "原视频无评论，已跳过"
        update(processed=processed + offset, added=added,
               message=f"已检查 {processed + offset}/{processed + len(queue)} 个作品，{detail}")
        failures = failures + 1 if state == "failed" else 0
        if failures >= 3:
            raise RuntimeError(f"连续三个视频未能读取，已暂停。{detail}")
        on_grid = _back_to_grid(page, profile)
        if offset < len(queue):
            # A player can reset the grid to its first page without changing the sort.
            href = f'/@{profile["handle"]}/video/{queue[offset]["id"]}'
            if not on_grid or not page.locator(f'a[href$="{href}"]').count():
                queue[offset:] = _latest_batch(page, path, profile, size, queue[offset:], update, cooldown)
    return tail or None


@dataclass
class _Turn:
    profile: dict
    status: dict
    remaining: list | None = None
    keep_open: bool = False
    ready: float = 0
    attempts: int = 0
    limited: bool = False


class Batch:
    def __init__(self):
        self.current = {}
        self.states = {}

    def status(self, path, profile_id):
        profile = account(path, profile_id)
        history_store.ensure(path, profile)
        status = dict(seq=profile["seq"], running=False, processed=0, added=0, message="")
        status.update(self.states.get(profile_id, {}))
        return {**status, **history_store.stats(path, profile)}

    def start(self, path, payload, lock, window):
        limit = payload.get("limit")
        ids = payload.get("profile_ids", [payload.get("profile_id")])
        if (type(limit) is not int or not 1 <= limit <= 20 or not isinstance(ids, list) or not ids
                or not all(isinstance(k, str) and k.strip() for k in ids) or len(set(ids)) != len(ids)
                or ("profile_ids" in payload and "profile_id" in payload)):
            raise ValueError("请指定不重复的窗口和每批 1 至 20 个作品")
        profiles = [account(path, k) for k in ids]
        if not lock.acquire(blocking=False):
            raise ValueError("已有任务运行中，请稍后再试")
        try:
            for profile in profiles:
                history_store.ensure(path, profile)
            self.states = {k: dict(profile_id=k, running=True, processed=0, added=0, message="等待本轮采集") for k in ids}
            self.current = self.states[ids[0]]
            status = self.status(path, ids[0])
            threading.Thread(target=self._run, args=(path, profiles, limit, lock, window), daemon=True).start()
            return status
        except Exception:
            self.states.clear()
            lock.release()
            raise

    def _run(self, path, profiles, limit, lock, window):
        if isinstance(profiles, dict):
            profiles = [profiles]
        rotate = len(profiles) > 1
        turns = deque(_Turn(p, self.states.get(p["id"], self.current)) for p in profiles)
        try:
            while turns:
                turn = turns.popleft()
                status = turn.status
                wait = ceil(turn.ready - time.monotonic())
                if wait > 0:
                    time.sleep(wait)
                status.update(message="正在核对窗口")
                processed = status.get("processed", 0)
                try:
                    with window(turn.profile, keep_open=turn.keep_open) as browser:
                        page = browser.contexts[0].new_page()
                        try:
                            turn.remaining = collect(page, path, turn.profile, limit, status.update,
                                                     queue=turn.remaining, processed=processed,
                                                     added=status.get("added", 0), rotate=rotate)
                        finally:
                            comments.close_collection_page(page)
                    if not turn.remaining:
                        status.update(running=False, message="本批已结束，进度已保存")
                        continue
                    turn.attempts = 0
                    turn.ready = 0
                    status.update(message="本轮已保存，等待下一轮")
                except SiteMaintenance as exc:
                    turn.attempts = 1 if status.get("processed", 0) > processed else turn.attempts + 1
                    if turn.attempts >= 3:
                        status.update(running=False, message="连续三次遇到维护页，已关闭窗口并暂停，保留当前进度")
                        continue
                    turn.keep_open = exc.keep_open
                    if exc.remaining is not None:
                        turn.remaining = exc.remaining
                    turn.ready = time.monotonic() + 120
                    when = "下一轮续采，至少等待 2 分钟" if rotate else "2 分钟后重开并续采"
                    status.update(message=f"TikTok 维护，已关闭 #{turn.profile['seq']}，{when}")
                except RateLimited as exc:
                    if turn.limited:
                        status.update(running=False, message="TikTok 再次限流 (429)，已暂停并保存进度")
                        continue
                    turn.limited = True
                    turn.remaining = exc.remaining
                    turn.ready = time.monotonic() + max(120, exc.seconds)
                    status.update(message=f"TikTok 限流 (429)，至少等待 {max(120, exc.seconds)} 秒，下一轮续采")
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "页面读取中断，已保留进度"
                    status.update(running=False, message=reason)
                    continue
                turns.append(turn)
        finally:
            for turn in turns:
                turn.status.update(running=False)
            self.current.update(running=False)
            lock.release()
