"""Collect comments through the local console, without approving any actions."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def request(path, body=None, *, module="comments"):
    data = json.dumps(body).encode() if body is not None else None
    origin = "http://127.0.0.1:8888"
    req = Request(f"{origin}/api/{module}" + path, data, {"Content-Type": "application/json"})
    if module == "messages":
        req.add_header("Origin", origin)
    with urlopen(req, timeout=500 if data else 30) as response:
        return json.load(response)


def log_directory():
    root = os.environ.get("OPC_DOCKER_DATA_ROOT")
    if not root:
        for line in (Path(__file__).resolve().parents[1] / ".env").read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "OPC_DOCKER_DATA_ROOT":
                root = value.strip().strip("'").strip('"')
                break
    if not root:
        raise ValueError("未配置 OPC_DOCKER_DATA_ROOT，无法记录采集日志")
    return Path(root).expanduser() / "config" / "comment-collections"


def save_log(path, run):
    run["updated_at"] = int(time.time())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def claim_daily_run(kind="comment", load=None, *, start=None):
    import fcntl
    marker = log_directory().parent / f"{kind}-schedule.last"
    with marker.open("a+") as last:
        fcntl.flock(last, fcntl.LOCK_EX)
        schedule = (load or request)("/schedule")
        if not schedule["due"]:
            return False
        # An asynchronous collector may be refused while another task owns the windows.
        if start is not None:
            start()
        last.seek(0)
        last.truncate()
        last.write(schedule["date"])
        return True


def collect():
    started = datetime.now()
    print(f"[{started:%Y-%m-%d %H:%M:%S}] 开始采集 TikTok 评论", flush=True)
    path = log_directory() / f"{time.time_ns()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    run = dict(started_at=int(started.timestamp()), running=True, total=0, windows=[])
    save_log(path, run)
    try:
        if request("")["batch"]["running"]:
            raise ValueError("正在执行已确认的评论操作，未启动采集")
        profiles = sorted(request("/profiles")["profiles"], key=lambda p: p["seq"])
        if not profiles:
            raise ValueError("未找到 TikTok 窗口，请检查比特浏览器")
        run["total"] = len(profiles)
        for profile in profiles:
            seq = profile["seq"]
            run["seq"] = seq
            save_log(path, run)
            row = {"seq": seq}
            try:
                result = request("/sync", {"profile_id": profile["id"]})
                row.update({k: result[k] for k in ("received", "added", "complete", "browser_closed")})
                print(f'#{seq} 读取 {row["received"]}，新增 {row["added"]}，'
                      f'完整 {row["complete"]}，已关闭 {row["browser_closed"]}', flush=True)
            except HTTPError as exc:
                row["error"] = "采集失败：" + exc.read().decode(errors="replace")[:300]
            except (OSError, ValueError) as exc:
                row["error"] = f"采集结果未确认：{exc}"
            if "error" in row:
                print(f'#{seq} {row["error"]}', flush=True)
            run["windows"].append(row)
    except (OSError, ValueError, KeyError, KeyboardInterrupt) as exc:
        run["error"] = str(exc) or "采集中断"
        raise
    finally:
        run["running"] = False
        run.pop("seq", None)
        save_log(path, run)

    rows = run["windows"]
    issues = [w["seq"] for w in rows if not w.get("complete") or not w.get("browser_closed")]
    complete = sum(w.get("complete", False) for w in rows)
    added = sum(w.get("added", 0) for w in rows)
    received = sum(w.get("received", 0) for w in rows)
    closed = sum(w.get("browser_closed", False) for w in rows)
    total = len(profiles)
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 采集结束，开始于 {started:%H:%M:%S}，"
          f"完整采集 {complete}/{total}（{complete / total:.1%}），已关闭 {closed}/{total}，"
          f"读取 {received} 条，新增 {added} 条，需检查窗口 {issues}")
    return int(bool(issues))


if __name__ == "__main__":
    try:
        if "--scheduled" in sys.argv and not claim_daily_run():
            sys.exit(3)
        sys.exit(collect())
    except (OSError, ValueError) as exc:
        sys.exit(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 采集中止：{exc}")
