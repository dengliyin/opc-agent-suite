"""Read the signed-in window's Studio content list without invoking a publisher."""

from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import NamedTuple
from urllib.parse import urlsplit

from .comments import USER
from .post_match import TIME_FORMAT, earliest_time, match_posts


STUDIO = "https://www.tiktok.com/tiktokstudio/content"
FEED = "/tiktok/creator/manage/item_list/v1/"


class StudioScan(NamedTuple):
    handle: str
    posts: list[dict]
    oldest: int = 0
    error: str = ""


def read_studio(page, since, stopped, *, counters=(), target_ids=None):
    from playwright.sync_api import Error as PlaywrightError

    # Studio virtualizes the rows and rounds dates to minutes. Use its own list
    # responses for full captions and second-resolution dates, not the row order.
    responses = []

    def receive(response):
        url = urlsplit(response.url)
        if (url.hostname == "www.tiktok.com" and url.path in (USER, FEED)
                and response.request.resource_type in ("fetch", "xhr")):
            responses.append((url.path, response))

    page.on("response", receive)
    page.goto(STUDIO, wait_until="domcontentloaded", timeout=35000)
    handle = ""
    posts = {}
    complete = False
    oldest = 0
    error = ""
    deadline = time.monotonic() + 30
    limit = time.monotonic() + 180
    while not stopped():
        while responses:
            path, response = responses.pop(0)
            if path == FEED and (complete or error):
                continue
            try:
                data = response.json()
            except (ValueError, PlaywrightError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            if path == USER:
                name = data.get("userBaseInfo", {}).get("UserProfile", {}).get("UserBase", {}).get("UniqId")
                if not re.fullmatch(r"[A-Za-z0-9._]+", name or "") or (handle and handle != name):
                    raise ValueError("无法确认 Studio 登录账号，请检查该窗口")
                handle = name
                continue
            if data.get("is_limited"):
                error = "Studio 作品列表访问受限，请查看窗口提示后重新核对"
                continue
            rows = data.get("item_list")
            if (data.get("status_code") or not isinstance(rows, list)
                    or not isinstance(data.get("has_more"), bool)):
                error = "Studio 未返回有效作品列表，请检查页面提示后重新核对"
                continue
            page_oldest = oldest
            page_posts = {}
            for row in rows:
                timestamp = int(row.get("post_time") or row.get("create_time") or 0)
                if timestamp > 0 and not row.get("is_pinned"):
                    page_oldest = min(page_oldest or timestamp, timestamp)
                if row.get("item_type") != 1:
                    continue
                post_id = str(row.get("item_id", ""))
                if not re.fullmatch(r"[0-9]+", post_id) or timestamp <= 0:
                    error = "Studio 作品 ID 或发布时间缺失，请重新核对"
                    break
                if timestamp >= since:
                    page_posts[post_id] = dict(post_id=post_id, timestamp=timestamp, caption=row.get("desc") or "",
                                               duration=float(row.get("duration") or 0) / 1000)
                    if counters:
                        page_posts[post_id].update({k: row.get(k) for k in counters})
            if error:
                continue
            posts.update(page_posts)
            # Studio refreshes the first page in the background, even when scrolling stalls.
            if page_oldest != oldest:
                oldest = page_oldest
                deadline = time.monotonic() + 20
            complete = not data["has_more"] or 0 < oldest < since or (target_ids is not None and target_ids <= posts.keys())
        if time.monotonic() >= min(deadline, limit) and not (handle and complete):
            error = error or "Studio 作品列表加载超时，请检查登录或网络后重新核对"
        if error and not (handle and oldest):
            raise ValueError(error)
        if handle and (complete or error):
            for post in posts.values():
                post["post_url"] = f"https://www.tiktok.com/@{handle}/video/{post['post_id']}"
            return StudioScan(handle, list(posts.values()), oldest if error else 0, error)
        if not complete:
            page.evaluate("""() => {
              const table = [...document.querySelectorAll('[data-tt="components_PostTable_Container"]')]
                .find(el => el.clientHeight > 0 && el.scrollHeight > el.clientHeight &&
                  ['auto', 'scroll'].includes(getComputedStyle(el).overflowY));
              if (table) table.scrollTop = table.scrollHeight;
            }""")
        page.wait_for_timeout(350)
    return StudioScan("", [])


def age_days(task, day):
    try:
        published = datetime.strptime(task.get("completed_at") or "", TIME_FORMAT)
    except ValueError:
        return 0
    return (day - published.astimezone(ZoneInfo("Asia/Shanghai")).date()).days


def select_tasks(snapshot, payload, *, scheduled=False):
    history = defaultdict(list)
    eligible = {}
    for task in snapshot["tasks"]:
        if task["platform"] == "tiktok" and task["status"] == "published" and task["content_type"] == "video":
            history[task["profile_id"]].append(task)
            if not task["post_id"]:
                eligible[task["id"]] = task
    if scheduled:
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        eligible = {i: t for i, t in eligible.items() if age_days(t, today) <= 7}
        if not eligible:
            return {}, history
        ids = list(eligible)
    elif set(payload) == {"all_unverified", "expected_count"} and payload["all_unverified"] is True:
        if type(payload["expected_count"]) is not int or payload["expected_count"] != len(eligible):
            raise ValueError("待核对数量已变化，请刷新后重新确认")
        ids = list(eligible)
    elif set(payload) == {"task_ids"}:
        ids = payload["task_ids"]
    else:
        raise ValueError("核对范围无效")
    if (not isinstance(ids, list) or not ids or any(type(i) is not int or i not in eligible for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("请选择尚无作品 ID 的已发布 TikTok 视频")
    groups = defaultdict(list)
    for i in ids:
        task = eligible[i]
        groups[task["profile_id"]].append(task)
    return groups, history


def failure(message):
    return {"verification_status": "error", "verification_message": message}


def verify_window(tasks, history, open_page, duration, stopped):
    since = earliest_time(tasks)
    if not since:
        return match_posts(tasks, history, [])
    with open_page(tasks[0]["profile_id"]) as page:
        scan = read_studio(page, since, stopped)
    results = {}
    matching = []
    for task in tasks:
        if stopped():
            return {}
        # Only the structured channel naming convention explicitly identifies
        # a handle. Older free-form profile names may end in a sequence number.
        account = re.search(r"-渠道\d+号-@?([\w.]+)$", task["profile_name"], re.ASCII)
        if account and account[1].lower() != scan.handle.lower():
            results[task["id"]] = failure(f"窗口登录账号 @{scan.handle} 与发布时的 @{account[1]} 不一致")
        # Even the manual review margin must be covered; ties can span two pages.
        elif scan.error and earliest_time([task]) <= scan.oldest:
            results[task["id"]] = failure(scan.error)
        else:
            matching.append(dict(task, duration=duration(task["video_path"])))
    if matching:
        results.update(match_posts(matching, history, scan.posts))
    return results


class VerificationBusy(ValueError):
    """A scheduled check may retry when the shared browser is available."""


class Verification:
    """One cancellable read-only Studio traversal, grouped by BitBrowser window."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.progress = {"running": False}

    def status(self):
        with self.lock:
            return self.progress.copy()

    def request(self, action, payload, queue, browser_lock, publish_lock, open_page, duration):
        if not isinstance(payload, dict):
            raise ValueError("需要 JSON 对象")
        with self.lock:
            if action == "stop":
                if self.progress["running"]:
                    self.stop.set()
                    self.progress["stopping"] = True
                return self.progress.copy()
            if self.progress["running"]:
                raise VerificationBusy("已有核对任务正在执行")
            if action == "confirm":
                if type(payload.get("task_id")) is not int or not isinstance(payload.get("post_id"), str):
                    raise ValueError("请选择待确认的作品")
                queue.confirm_verification(payload["task_id"], payload["post_id"])
                self.progress = {"running": False}
                return self.progress.copy()
            snapshot = queue.payload()
            counts = snapshot["counts"]
            if (publish_lock.locked() or counts.get("running") or snapshot["scheduled_at"]
                    or (counts.get("pending") and not snapshot["paused"])):
                raise VerificationBusy("发布队列正在执行或已预约，请在空闲或暂停时核对")
            groups, history = select_tasks(snapshot, payload, scheduled=action == "scheduled")
            if not groups:
                return dict(total=0, done=0, message="没有需要核对的 TikTok 视频")
            if not browser_lock.acquire(blocking=False):
                raise VerificationBusy("浏览器正在处理其他任务，请稍后再试")
            self.stop.clear()
            self.progress = dict(running=True, stopping=False, total=sum(map(len, groups.values())),
                                 done=0, matched=0, not_found=0, ambiguous=0, errors=0,
                                 profile_name="", message="")
            args = groups, history, queue, browser_lock, publish_lock, open_page, duration
            if action != "scheduled":
                try:
                    threading.Thread(target=self._run, daemon=True, args=args).start()
                except Exception:
                    browser_lock.release()
                    self.progress = {"running": False}
                    raise
                return self.progress.copy()
        # The daily worker needs its own final result, even if a manual check starts immediately after.
        return self._run(*args)

    def _run(self, groups, history, queue, browser_lock, publish_lock, open_page, duration):
        def stopped():
            if publish_lock.locked():
                self.stop.set()
            return self.stop.is_set()

        message = "核对完成"
        windows = []
        try:
            for profile_id, tasks in groups.items():
                if stopped():
                    break
                window = dict(profile_name=tasks[0]["profile_name"], total=len(tasks),
                              done=0, matched=0, not_found=0, ambiguous=0, errors=0)
                windows.append(window)
                with self.lock:
                    self.progress["profile_name"] = tasks[0]["profile_name"]
                try:
                    results = verify_window(tasks, history[profile_id], open_page, duration, stopped)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, ValueError) else "读取失败，请检查比特浏览器、Studio 登录或网络"
                    results = {task["id"]: failure(reason) for task in tasks}
                for task in tasks:
                    if stopped():
                        break
                    result = results[task["id"]]
                    try:
                        queue.save_verification(task["id"], result)
                    except ValueError as exc:
                        result = failure(str(exc))
                        queue.save_verification(task["id"], result)
                    status = result["verification_status"]
                    key = "errors" if status == "error" else status
                    window["done"] += 1
                    window[key] += 1
                    with self.lock:
                        self.progress["done"] += 1
                        self.progress[key] += 1
            if self.progress["errors"]:
                message = "有任务核对失败，请查看作品 ID 栏的提示"
        except Exception:
            message = "核对中断，请检查队列存储后重试"
            raise
        finally:
            with self.lock:
                browser_lock.release()
                self.progress.update(running=False, stopping=False, profile_name="",
                                     message="已停止核对" if self.stop.is_set() else message)
                summary = dict(self.progress, windows=windows)
        return summary
