"""Refresh published TikTok video counters through the local OPC console."""
import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


CONSOLE = "http://127.0.0.1:8888"
BEIJING = ZoneInfo("Asia/Shanghai")


def request(path, profile_id=None, scheduled=False):
    data = json.dumps({"profile_id": profile_id, "scheduled": scheduled}).encode() if profile_id else None
    req = Request(CONSOLE + "/api/" + path, data,
                  {"Content-Type": "application/json", "Origin": CONSOLE})
    with urlopen(req, timeout=500 if data else 30) as response:
        return json.load(response)


def snapshot(rows):
    videos = defaultdict(dict)
    for row in rows:
        if row["post_id"]:
            videos[row["profile_id"]][row["post_id"]] = row.get("collected_at")
    return videos


def daily_report(rows):
    day = datetime.now(BEIJING).date().isoformat()
    rows = [r for r in rows if r.get("due", True) or (r.get("collected_at") or "")[:10] == day]
    targets = {(r["profile_id"], r["post_id"]): r for r in rows if r["post_id"]}
    if not targets:
        print("今天没有到期或已更新的作品")
        return
    today = {k: r for k, r in targets.items() if (r.get("collected_at") or "")[:10] == day}
    accounts = {p for p, _ in targets}
    incomplete = {p for p, _ in targets.keys() - today.keys()}
    times = [r["collected_at"][11:16] for r in today.values()]
    period = f"{min(times)}–{max(times)}" if times else "—"
    status = "全部更新" if not incomplete else "部分更新" if today else "尚未更新"
    print(f"\n{day} 视频数据日报（北京时间） · {status}")
    print(f"采集时间    {period}")
    print(f"完整账号    {len(accounts) - len(incomplete)}/{len(accounts)}")
    print(f"更新视频    {len(today):,}/{len(targets):,}（{len(today)/len(targets):.2%}）")
    fields = [("新增播放量", "play_delta"), ("新增点赞", "like_delta"), ("新增评论", "comment_delta")]
    comparable = [r for r in today.values() if all(r.get(k) is not None for _, k in fields)]
    for label, key in fields:
        n = sum(r[key] for r in comparable)
        value = format(n, "+,") if n else "0" if comparable else "—"
        print(f"{label}    {value}")
    print(f"共 {len(comparable):,} 条可与昨天对比，按两天最后一次采集的差值计算。")
    spans = [r for r in today.values() if (r.get("span_days") or 0) > 1]
    if spans:
        print(f"跨日回补 {len(spans)} 条，播放变化 {sum(r['span_play'] for r in spans):+,}，不计入当日增量")
    print(CONSOLE + "/video-stats")


def scheduled(config):
    import fcntl
    from collect_tiktok_comments import save_log

    with (config / "video-schedule.last").open("a+") as last:
        fcntl.flock(last, fcntl.LOCK_EX)
        schedule = request("video-stats/schedule")
        if not schedule["due"]:
            return 0
        path = config / "video-collections" / f"{time.time_ns()}.json"
        path.parent.mkdir(exist_ok=True)
        run = dict(started_at=int(time.time()), running=True, total=0, videos=0, windows=[])
        save_log(path, run)
        last.seek(0)
        last.truncate()
        last.write(schedule["date"])
    try:
        return collect(run=run, save=lambda: save_log(path, run))
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        run["error"] = str(exc) or "采集中断"
        raise
    finally:
        run["running"] = False
        run.pop("seq", None)
        save_log(path, run)


def collect(seq=None, run=None, save=lambda: None):
    print(f"[{datetime.now(BEIJING):%Y-%m-%d %H:%M:%S}] 开始采集 TikTok 视频数据", flush=True)
    initial = request("video-stats")["videos"]
    if run is not None:
        initial = [r for r in initial if r.get("due", True) and r["post_id"]]
        run["tiered"] = True
        if not initial:
            print("今天没有到期作品")
            return 0
    before = snapshot(initial)
    profiles = {p["id"]: p["seq"] for p in request("comments/profiles")["profiles"]}
    targets = sorted((p for p in before if seq is None or profiles.get(p) == seq),
                     key=lambda p: profiles.get(p, 0))
    if not targets:
        raise SystemExit("未找到有作品 ID 的账号，请检查窗口编号和发布队列")
    print(f"准备采集 {len(targets)} 个账号，{sum(len(before[p]) for p in targets)} 条作品", flush=True)
    windows = {p: dict(seq=profiles.get(p, p), updated=0, total=len(before[p])) for p in targets}
    if run is not None:
        run.update(total=len(targets), videos=sum(len(before[p]) for p in targets))
    pending = targets
    for label in ("采集", "补采"):
        retry = []
        for i, p in enumerate(pending, 1):
            window = windows[p]
            if run is not None:
                run["seq"] = window["seq"]
                if label == "补采":
                    window["retry"] = True
                else:
                    run["windows"].append(window)
                save()
            if p not in profiles:
                window["error"] = "比特浏览器未找到窗口"
                print(f"比特浏览器未找到窗口 {p}，已跳过", flush=True)
                continue
            print(f"{label} {i}/{len(pending)} 窗口 #{profiles[p]}", flush=True)
            try:
                result = request("video-stats/sync", p, run is not None)
                print(f'更新 {result["updated"]}/{result["total"]} {result["warning"]}', flush=True)
                window.update(updated=result["updated"], error=result["warning"])
                if result["updated"] < result["total"]:
                    retry.append(p)
            except HTTPError as exc:
                error = exc.read().decode(errors="replace")
                window["error"] = error[:300]
                print(error[:300], flush=True)
                if "发布队列" in error or "浏览器正在处理" in error:
                    raise SystemExit("请等当前任务结束后再运行")
                if "超时" in error or "未返回有效作品列表" in error:
                    retry.append(p)
            except (OSError, ValueError) as exc:
                window["error"] = str(exc)[:300]
                print(f"采集结果未确认，{exc}", flush=True)
        pending = retry

    rows = request("video-stats")["videos"]
    after = snapshot(rows)
    issues = []
    total = updated = 0
    for p in targets:
        total += len(before[p])
        missing = [k for k, old in before[p].items() if not after[p].get(k) or after[p][k] == old]
        windows[p]["updated"] = len(before[p]) - len(missing)
        updated += windows[p]["updated"]
        if missing:
            issues.append(profiles.get(p, p))
            print(f"窗口 #{issues[-1]} 未更新 {len(missing)} 条，作品 ID {', '.join(missing)}")
    print(f"完整采集 {len(targets)-len(issues)}/{len(targets)} 个账号，更新 {updated}/{total} 条作品")
    selected = [r for r in rows if r["profile_id"] in targets and r["post_id"] in before[r["profile_id"]]]
    if run is not None:
        keys = ("play_delta", "like_delta", "comment_delta")
        active = {(r["profile_id"], r["post_id"]) for r in initial if r.get("collect_tier", "L1") == "L1"}
        changed = [r for r in selected if r.get("collected_at") and
                   r["collected_at"] != before[r["profile_id"]][r["post_id"]]]
        comparable = [r for r in changed if (r["profile_id"], r["post_id"]) in active
                      and all(r.get(k) is not None for k in keys)]
        inspections = [r for r in changed if (r["profile_id"], r["post_id"]) not in active
                       and r.get("span_play") is not None]
        run.update(inspected=len(inspections), inspection_play=sum(r["span_play"] for r in inspections),
                   baseline=len(changed)-len(comparable)-len(inspections))
        run["comparable"] = len(comparable)
        run.update({k: sum(r[k] for r in comparable) for k in keys})
    if selected:
        daily_report(selected)
    return int(bool(issues))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="采集 TikTok 视频数据，默认采集全部已匹配作品 ID 的账号")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--seq", type=int, help="仅采集指定比特浏览器窗口")
    mode.add_argument("--report", action="store_true", help="只查看今天的视频数据，不打开窗口采集")
    mode.add_argument("--check", action="store_true", help="本机检查是否到达控制台设置的时间")
    mode.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.check:
            if request("video-stats/schedule")["due"]:
                sys.exit(subprocess.call(["/usr/local/bin/docker", "exec", "opc-agent-suite-console-1",
                                          "python3", "-u", "/workspace/scripts/collect_tiktok_video_stats.py",
                                          "--scheduled"]))
        elif args.scheduled:
            sys.exit(scheduled(Path("/config")))
        elif args.report:
            daily_report(request("video-stats")["videos"])
        else:
            sys.exit(collect(args.seq))
    except (OSError, ValueError) as exc:
        sys.exit(f"无法读取采集数据，请检查 OPC 控制台和比特浏览器。{exc}")
