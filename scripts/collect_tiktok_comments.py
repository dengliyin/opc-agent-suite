"""Collect comments through the local console, without approving any actions."""
import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def request(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = Request("http://127.0.0.1:8888/api/comments" + path, data,
                  {"Content-Type": "application/json"})
    with urlopen(req, timeout=500 if data else 30) as response:
        return json.load(response)


def collect():
    if request("")["batch"]["running"]:
        raise SystemExit("正在执行已确认的评论操作，未启动采集")
    profiles = sorted(request("/profiles")["profiles"], key=lambda p: p["seq"])
    if not profiles:
        raise SystemExit("未找到 TikTok 窗口，请检查比特浏览器")
    issues = []
    added = complete = 0
    for profile in profiles:
        seq = profile["seq"]
        try:
            result = request("/sync", {"profile_id": profile["id"]})
            added += result["added"]
            complete += int(result["complete"])
            if not result["complete"] or not result["browser_closed"]:
                issues.append(seq)
            print(f'#{seq} 读取 {result["received"]}，新增 {result["added"]}，'
                  f'完整 {result["complete"]}，已关闭 {result["browser_closed"]}', flush=True)
        except HTTPError as exc:
            issues.append(seq)
            print(f'#{seq} 采集失败：{exc.read().decode()[:300]}', flush=True)
        except (OSError, ValueError) as exc:
            issues.append(seq)
            print(f'#{seq} 采集结果未确认：{exc}', flush=True)
    print(f"完整采集 {complete}/{len(profiles)}，新增 {added} 条，需检查窗口 {issues}")
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(collect())
