"""核对同一比特浏览器窗口的 TikTok 视频，区分自动匹配和人工候选的时间范围。"""

from collections import Counter, defaultdict
from datetime import datetime
import re
import unicodedata


TIME_FORMAT = "%Y-%m-%d %H:%M:%S %z"
AUTO_MATCH_MARGIN = 5
REVIEW_MARGIN = 90
HASHTAG = re.compile(r"(?<!\S)#[^\s#]+")


def _window(task):
    try:
        start = datetime.strptime(task.get("started_at") or "", TIME_FORMAT)
        end = datetime.strptime(task.get("completed_at") or "", TIME_FORMAT)
    except ValueError:
        return None
    return (start, end) if start <= end else None


def earliest_time(tasks: list[dict]) -> int:
    return min((int(w[0].timestamp()) - REVIEW_MARGIN for task in tasks if (w := _window(task))), default=0)


def _caption(text, skipped=()):
    # fill_tiktok_caption 先写正文，再依次添加识别成功的标签。
    text = unicodedata.normalize("NFC", text or "")
    body = " ".join(HASHTAG.sub("", text).split())
    tags = [tag.casefold() for tag in HASHTAG.findall(text)]
    for tag in skipped:
        tag = unicodedata.normalize("NFC", tag).casefold()
        if tag in tags:
            tags.remove(tag)
    return body, tags


def match_posts(tasks: list[dict], history: list[dict], posts: list[dict]) -> dict[int, dict]:
    occupied = {t["post_id"] for t in history if t.get("post_id")}
    by_title = defaultdict(list)
    for post in posts:
        if post["post_id"] not in occupied:
            body, tags = _caption(post["caption"])
            by_title[body.casefold()].append((body, tags, post))

    # 即使只勾选一条，也要排除同一作品可能属于未勾选任务的情况。
    claims = Counter()
    candidates = defaultdict(list)
    exact = {}
    selected = {t["id"] for t in tasks}
    groups = defaultdict(list)
    for task in {t["id"]: t for t in [*history, *tasks]}.values():
        window = _window(task)
        if not window or task.get("post_id"):
            continue
        start, end = window
        lo, hi = start.timestamp(), end.timestamp()
        body, tags = _caption(task["caption"], task.get("skipped_hashtags") or [])
        if task["id"] in selected and start.date() == end.date():
            key = (task.get("profile_id"), start.date(), body, tuple(tags))
            groups[key].append((start, task["id"]))
        for title, hashtags, post in by_title[body.casefold()]:
            when = post["timestamp"]
            if not lo - REVIEW_MARGIN <= when <= hi + REVIEW_MARGIN:
                continue
            if not body and (not tags or tags != hashtags):
                continue
            candidate = {
                "post_id": post["post_id"], "post_url": post["post_url"], "caption": post["caption"],
                "created_at": datetime.fromtimestamp(when, start.tzinfo).strftime(TIME_FORMAT),
                "duration": round(post.get("duration") or 0, 2),
            }
            claims[post["post_id"]] += 1
            candidates[task["id"]].append(candidate)
            if body == title and tags == hashtags and lo - AUTO_MATCH_MARGIN <= when <= hi + AUTO_MATCH_MARGIN:
                if not task.get("duration") or not post.get("duration") or abs(task["duration"] - post["duration"]) <= 1:
                    exact[task["id"], post["post_id"]] = candidate

    matches = {tid: post for (tid, pid), post in exact.items() if len(candidates[tid]) == 1 and claims[pid] == 1}
    # 连续发布同文案时，相邻任务的 90 秒候选可能重叠。只在整组能按时间一一对应时消除歧义。
    times = {post["post_id"]: post["timestamp"] for post in posts}
    for group in groups.values():
        if len(group) < 2 or len({start for start, _ in group}) != len(group):
            continue
        local = Counter(c["post_id"] for _, tid in group for c in candidates[tid])
        if len(local) != len(group) or any(claims[pid] != count for pid, count in local.items()):
            continue
        if len({times[pid] for pid in local}) != len(group):
            continue
        ordered = {}
        for (start, tid), pid in zip(sorted(group), sorted(local, key=times.get)):
            if (tid, pid) not in exact or datetime.fromtimestamp(times[pid], start.tzinfo).date() != start.date():
                break
            ordered[tid] = exact[tid, pid]
        else:
            matches.update(ordered)

    results = {}
    for task in tasks:
        task_id = task["id"]
        options = candidates[task_id]
        if not _window(task):
            result = {"verification_status": "error", "verification_message": "缺少有效的发布起止时间"}
        elif not options:
            result = {"verification_status": "not_found", "verification_message": "发布时间附近未找到未关联的同文案作品"}
        elif task_id in matches:
            post = matches[task_id]
            result = {
                "verification_status": "matched", "verification_message": f"Studio {post['created_at']}",
                "post_id": post["post_id"], "post_url": post["post_url"],
            }
        else:
            result = {
                "verification_status": "ambiguous", "verification_message": "存在重复或仅部分匹配，请人工确认",
                "verification_candidates": options,
            }
        results[task_id] = result
    return results
