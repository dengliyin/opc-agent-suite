from __future__ import annotations

import json
import random
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


ACTIVE_STATUSES = ("pending", "running")
RETRYABLE_STATUSES = ("failed", "needs_review")
REEL_PLATFORMS = ("facebook", "instagram")


def require_tiktok_platform(platform: Any) -> None:
    if platform != "tiktok":
        raise ValueError(f"不支持的发布平台：{platform}")


def require_video_platform(platform: Any) -> None:
    if platform not in REEL_PLATFORMS:
        require_tiktok_platform(platform)


def _validate_queue_target(task: dict[str, Any]) -> None:
    platform = task.get("platform", "tiktok")
    content_type = task.get("content_type") or "video"
    if content_type == "photo":
        require_tiktok_platform(platform)
    elif content_type == "video":
        require_video_platform(platform)
    else:
        raise ValueError("不支持的内容类型")
    if platform in REEL_PLATFORMS and not str(task.get("profile_id") or "").strip():
        raise ValueError(f"请选择发布 {platform.title()} Reel 的比特浏览器窗口")


def now_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _validate_post(post: dict[str, Any]) -> None:
    if not isinstance(post, dict) or not isinstance(post.get("post_url"), str):
        raise ValueError("缺少 TikTok 作品链接")
    match = re.fullmatch(r"https://www\.tiktok\.com/@[A-Za-z0-9._]+/video/([0-9]+)", post["post_url"])
    if not match or match[1] != post.get("post_id"):
        raise ValueError("TikTok 作品链接无效或与作品 ID 不一致")


class PublishQueue:
    def __init__(
        self,
        db_path: Path,
        executor: Callable[[dict[str, Any]], dict[str, Any]],
        interval_seconds: int = 10,
        profile_closer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        video_path_resolver: Callable[[str], str] | None = None,
    ) -> None:
        self.db_path = db_path
        self.executor = executor
        self.interval_seconds = interval_seconds
        self.profile_closer = profile_closer
        self.video_path_resolver = video_path_resolver
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT 'tiktok',
                    facebook_page_key TEXT NOT NULL DEFAULT '',
                    facebook_page_name TEXT NOT NULL DEFAULT '',
                    position INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    video_path TEXT NOT NULL,
                    video_name TEXT NOT NULL,
                    product_code TEXT NOT NULL,
                    country TEXT NOT NULL,
                    profile_id TEXT NOT NULL,
                    profile_name TEXT NOT NULL,
                    caption TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    product_short_name TEXT NOT NULL,
                    attach_product INTEGER NOT NULL DEFAULT 1,
                    ai_generated INTEGER NOT NULL DEFAULT 1,
                    visibility TEXT NOT NULL DEFAULT 'public',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    result_url TEXT NOT NULL DEFAULT '',
                    skipped_hashtags TEXT NOT NULL DEFAULT '[]',
                    content_type TEXT NOT NULL DEFAULT 'video',
                    photo_paths TEXT NOT NULL DEFAULT '[]',
                    photo_title TEXT NOT NULL DEFAULT ''
                )
                """
            )
            columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(queue_tasks)")}
            if "execution_mode_override" not in columns:
                connection.execute(
                    "ALTER TABLE queue_tasks ADD COLUMN execution_mode_override TEXT NOT NULL DEFAULT ''"
                )
            if "attach_product" not in columns:
                connection.execute(
                    "ALTER TABLE queue_tasks ADD COLUMN attach_product INTEGER NOT NULL DEFAULT 1"
                )
            if "skipped_hashtags" not in columns:
                connection.execute(
                    "ALTER TABLE queue_tasks ADD COLUMN skipped_hashtags TEXT NOT NULL DEFAULT '[]'"
                )
            for column, default in (
                ("platform", "tiktok"), ("content_type", "video"), ("photo_paths", "[]"), ("photo_title", ""),
                ("facebook_page_key", ""), ("facebook_page_name", ""),
            ):
                if column not in columns:
                    connection.execute(f"ALTER TABLE queue_tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_verifications (
                    task_id INTEGER PRIMARY KEY REFERENCES queue_tasks(id),
                    post_id TEXT UNIQUE,
                    post_url TEXT NOT NULL,
                    verification_status TEXT NOT NULL,
                    verification_message TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    verification_candidates TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute("INSERT OR IGNORE INTO queue_meta(key, value) VALUES('paused', '1')")
            connection.execute("INSERT OR IGNORE INTO queue_meta(key, value) VALUES('next_run_at', '0')")
            connection.execute("INSERT OR IGNORE INTO queue_meta(key, value) VALUES('execution_mode', 'visible')")
            connection.execute("INSERT OR IGNORE INTO queue_meta(key, value) VALUES('scheduled_at', '0')")
            interrupted = connection.execute(
                "UPDATE queue_tasks SET status='needs_review', completed_at=?, error=? WHERE status='running'",
                (now_text(), "服务在发布过程中重启，请先在目标平台确认是否已经发布，再决定是否重试。"),
            ).rowcount
            if interrupted:
                self._set_meta(connection, "paused", "1")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="tiktok-publish-queue", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _get_meta(self, connection: sqlite3.Connection, key: str, default: str = "") -> str:
        row = connection.execute("SELECT value FROM queue_meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def _set_meta(self, connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute(
            "INSERT INTO queue_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def _resolve_content_path(self, content_type: str, value: str) -> str:
        if content_type != "video" or not self.video_path_resolver:
            return value
        try:
            return str(self.video_path_resolver(value))
        except Exception:
            return value

    @staticmethod
    def _reject_existing_task(content_type: str, content_path: str, status: str | None) -> None:
        if not status:
            return
        name = Path(content_path).name
        label = "图文" if content_type == "photo" else "视频"
        if status == "needs_review":
            raise ValueError(f"{label}发布结果待核对，不能再次入队：{name}")
        if status == "published":
            raise ValueError(f"{label}已发布，不能重复入队：{name}")
        raise ValueError(f"{label}已在队列中：{name}")

    def _stage_reels(self, connection: sqlite3.Connection) -> None:
        if float(self._get_meta(connection, "scheduled_at", "0")):
            raise ValueError("请先取消当前预约，再添加或重试 Reel 任务")
        self._set_meta(connection, "paused", "1")

    def enqueue(self, tasks: list[dict[str, Any]]) -> list[int]:
        if not tasks:
            raise ValueError("请至少选择一个视频")
        batch_id = uuid.uuid4().hex
        created_at = now_text()
        inserted: list[int] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            has_reel = any(task.get("platform") in REEL_PLATFORMS for task in tasks)
            if has_reel:
                self._stage_reels(connection)
            next_position = int(connection.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM queue_tasks").fetchone()[0])
            occupied_paths = {
                (row["platform"], row["content_type"], self._resolve_content_path(row["content_type"], row["video_path"])): row["status"]
                for row in connection.execute(
                    """
                    SELECT platform, content_type, video_path, status FROM queue_tasks
                    WHERE status IN ('pending', 'running')
                       OR ((content_type='photo' OR (? AND platform IN ('facebook', 'instagram'))) AND status IN ('needs_review', 'published'))
                    """,
                    (has_reel,),
                )
            }
            for task in tasks:
                platform = task.get("platform", "tiktok")
                _validate_queue_target(task)
                content_type = str(task.get("content_type") or "video")
                video_path = self._resolve_content_path(content_type, str(task.get("video_path", "")).strip())
                identity = (platform, content_type, video_path)
                self._reject_existing_task(content_type, video_path, occupied_paths.get(identity))
                photo_paths = (task.get("photo_paths") or []) if content_type == "photo" else []
                photo_title = str(task.get("photo_title") or "").strip() if content_type == "photo" else ""
                cursor = connection.execute(
                    """
                    INSERT INTO queue_tasks (
                        batch_id, position, status, video_path, video_name, product_code, country,
                        profile_id, profile_name, caption, product_id, product_short_name,
                        attach_product, ai_generated, visibility, created_at, content_type, photo_paths, photo_title, platform
                    ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        next_position,
                        video_path,
                        str(task.get("video_name", "")).strip() or Path(video_path).name,
                        str(task.get("product_code", "")).strip(),
                        str(task.get("country", "")).strip(),
                        str(task.get("profile_id", "")).strip(),
                        str(task.get("profile_name", "")).strip(),
                        str(task.get("caption", "")).strip(),
                        str(task.get("product_id", "")).strip() if platform == "tiktok" else "",
                        str(task.get("product_short_name", "")).strip() if platform == "tiktok" else "",
                        1 if platform == "tiktok" and task.get("attach_product", True) else 0,
                        1 if task.get("ai_generated", True) else 0,
                        str(task.get("visibility", "public")).strip() or "public",
                        created_at,
                        content_type,
                        json.dumps(photo_paths, ensure_ascii=False),
                        photo_title,
                        platform,
                    ),
                )
                inserted.append(int(cursor.lastrowid))
                occupied_paths[identity] = "pending"
                next_position += 1
            self._set_meta(connection, "paused", "1")
        self._wake_event.set()
        return inserted

    def payload(self) -> dict[str, Any]:
        with self._connect() as connection:
            rows = [dict(row) for row in connection.execute(
                """
                SELECT t.*, COALESCE(v.post_id, '') AS post_id, COALESCE(v.post_url, '') AS post_url,
                       COALESCE(v.verification_status, '') AS verification_status,
                       COALESCE(v.verification_message, '') AS verification_message,
                       COALESCE(v.verified_at, '') AS verified_at,
                       COALESCE(v.verification_candidates, '[]') AS verification_candidates
                FROM queue_tasks t LEFT JOIN queue_verifications v ON v.task_id=t.id
                ORDER BY t.position, t.id
                """
            )]
            paused = self._get_meta(connection, "paused", "0") == "1"
            next_run_at = float(self._get_meta(connection, "next_run_at", "0") or 0)
            execution_mode = self._get_meta(connection, "execution_mode", "visible")
            execution_order = self._get_meta(connection, "execution_order", "sequential")
            scheduled_at = float(self._get_meta(connection, "scheduled_at", "0") or 0)
        counts: dict[str, int] = {}
        for row in rows:
            if row.get("status") in (*ACTIVE_STATUSES, *RETRYABLE_STATUSES):
                row["video_path"] = self._resolve_content_path(row["content_type"], row["video_path"])
            row["ai_generated"] = bool(row.get("ai_generated"))
            row["attach_product"] = bool(row.get("attach_product"))
            row["skipped_hashtags"] = json.loads(row["skipped_hashtags"])
            row["photo_paths"] = json.loads(row["photo_paths"])
            row["verification_candidates"] = json.loads(row["verification_candidates"])
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {
            "tasks": rows,
            "counts": counts,
            "paused": paused,
            "execution_mode": execution_mode,
            "execution_order": execution_order,
            "interval_seconds": self.interval_seconds,
            "next_run_at": next_run_at,
            "scheduled_at": scheduled_at,
            "server_time": time.time(),
        }

    def save_verification(self, task_id: int, result: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_verification(connection, task_id, result)

    def confirm_verification(self, task_id: int, post_id: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT verification_candidates FROM queue_verifications WHERE task_id=? AND verification_status='ambiguous'",
                (task_id,),
            ).fetchone()
            candidates = json.loads(row[0]) if row else []
            for candidate in candidates:
                if candidate["post_id"] == post_id:
                    self._write_verification(connection, task_id, {
                        "verification_status": "matched", "verification_message": "已人工确认",
                        "post_id": post_id, "post_url": candidate["post_url"],
                    })
                    return
            raise ValueError("请选择此任务当前核对出的候选作品")

    def _write_verification(self, connection: sqlite3.Connection, task_id: int, result: dict[str, Any]) -> None:
        row = connection.execute(
            """
            SELECT v.post_id FROM queue_tasks t LEFT JOIN queue_verifications v ON v.task_id=t.id
            WHERE t.id=? AND t.platform='tiktok' AND t.content_type='video' AND t.status='published'
            """, (task_id,),
        ).fetchone()
        if not row:
            raise ValueError("只能核对已发布的 TikTok 视频")
        if row["post_id"]:
            raise ValueError("此任务已有作品 ID，不能覆盖")

        status = result.get("verification_status")
        candidates = result.get("verification_candidates", [])
        if status not in ("matched", "not_found", "ambiguous", "error"):
            raise ValueError("核对状态无效")
        if status == "matched":
            _validate_post(result)
        elif result.get("post_id") or result.get("post_url"):
            raise ValueError("未匹配时不能写入作品 ID 或链接")
        if not isinstance(candidates, list) or bool(candidates) != (status == "ambiguous"):
            raise ValueError("待确认的核对结果需包含候选作品")
        for candidate in candidates:
            _validate_post(candidate)
        try:
            connection.execute(
                """
                INSERT INTO queue_verifications (
                    task_id, post_id, post_url, verification_status, verification_message, verified_at, verification_candidates
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    post_id=excluded.post_id, post_url=excluded.post_url, verification_status=excluded.verification_status,
                    verification_message=excluded.verification_message, verified_at=excluded.verified_at,
                    verification_candidates=excluded.verification_candidates
                """,
                (task_id, result.get("post_id") or None, result.get("post_url") or "", status,
                 result.get("verification_message") or "", now_text(), json.dumps(candidates, ensure_ascii=False)),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("该作品 ID 已关联其他任务") from exc

    def control(
        self, action: str, execution_mode: str = "", scheduled_at: float = 0, execution_order: str = "sequential",
    ) -> dict[str, Any]:
        with self._connect() as connection:
            if action in ("resume", "schedule"):
                if execution_order not in ("sequential", "random"):
                    raise ValueError("不支持的执行顺序")
                self._set_meta(connection, "execution_order", execution_order)
            if action == "pause":
                self._set_meta(connection, "paused", "1")
                self._set_meta(connection, "scheduled_at", "0")
            elif action == "resume":
                execution_mode = execution_mode.strip() or "visible"
                if execution_mode not in ("visible", "headless"):
                    raise ValueError("不支持的执行方式")
                self._set_meta(connection, "execution_mode", execution_mode)
                self._set_meta(connection, "paused", "0")
                self._set_meta(connection, "scheduled_at", "0")
            elif action == "schedule":
                execution_mode = execution_mode.strip() or "visible"
                if execution_mode not in ("visible", "headless"):
                    raise ValueError("不支持的执行方式")
                if scheduled_at <= time.time():
                    raise ValueError("预约时间必须晚于当前时间")
                pending = int(
                    connection.execute("SELECT COUNT(*) FROM queue_tasks WHERE status='pending'").fetchone()[0]
                )
                running = int(
                    connection.execute("SELECT COUNT(*) FROM queue_tasks WHERE status='running'").fetchone()[0]
                )
                if not pending:
                    raise ValueError("当前没有等待执行的任务")
                if running:
                    raise ValueError("已有任务正在执行，不能设置预约")
                self._set_meta(connection, "execution_mode", execution_mode)
                self._set_meta(connection, "paused", "1")
                self._set_meta(connection, "scheduled_at", str(scheduled_at))
            elif action == "cancel_schedule":
                self._set_meta(connection, "scheduled_at", "0")
                self._set_meta(connection, "paused", "1")
            elif action == "clear_pending":
                connection.execute(
                    "UPDATE queue_tasks SET status='canceled', completed_at=?, error='' WHERE status='pending'",
                    (now_text(),),
                )
                self._set_meta(connection, "scheduled_at", "0")
            else:
                raise ValueError("不支持的队列操作")
        self._wake_event.set()
        return self.payload()

    def delete_canceled(self, task_ids: list[int]) -> int:
        return self._delete_tasks(task_ids, "canceled")

    def delete_published(self, task_ids: list[int]) -> int:
        return self._delete_tasks(task_ids, "published")

    def _delete_tasks(self, task_ids: list[int], status: str) -> int:
        label = {"canceled": "已取消", "published": "已发布"}[status]
        if (not isinstance(task_ids, list) or not task_ids
                or any(type(i) is not int or not 0 < i < 2**63 for i in task_ids)
                or len(set(task_ids)) != len(task_ids)):
            raise ValueError(f"请选择要删除的{label}任务，任务 ID 必须有效且不能重复")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if status == "published":
                connection.executemany(
                    "DELETE FROM queue_verifications WHERE task_id=?",
                    ((task_id,) for task_id in task_ids),
                )
            deleted = connection.executemany(
                "DELETE FROM queue_tasks WHERE id=? AND status=?",
                ((task_id, status) for task_id in task_ids),
            ).rowcount
            if deleted != len(task_ids):
                raise ValueError(f"部分任务不存在或不是{label}状态，本次未删除任何记录，请刷新后重试")
        return deleted

    def task_action(self, task_id: int, action: str) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM queue_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise ValueError("队列任务不存在")
            status = str(row["status"])
            if action == "cancel" and status in ("pending", "failed", "needs_review"):
                connection.execute(
                    "UPDATE queue_tasks SET status='canceled', completed_at=?, error='' WHERE id=?",
                    (now_text(), task_id),
                )
            elif action == "retry" and status in RETRYABLE_STATUSES:
                _validate_queue_target(dict(row))
                if row["platform"] in REEL_PLATFORMS:
                    if status == "needs_review":
                        raise ValueError(f"{row['platform'].title()} Reel 提交结果待核对，不能直接重试，请先在发布窗口核对。")
                    self._stage_reels(connection)
                if row["content_type"] == "photo":
                    if status == "needs_review":
                        raise ValueError("图文提交结果待核对，不能直接重试，请先查看 TikTok 发布记录。")
                    existing = connection.execute(
                        """
                        SELECT status FROM queue_tasks WHERE platform=? AND content_type='photo' AND video_path=?
                        AND status IN ('pending', 'running', 'needs_review', 'published') LIMIT 1
                        """,
                        (row["platform"], row["video_path"]),
                    ).fetchone()
                    self._reject_existing_task("photo", row["video_path"], existing["status"] if existing else None)
                else:
                    retry_path = self._resolve_content_path("video", row["video_path"])
                    for active in connection.execute(
                        """SELECT video_path, status FROM queue_tasks WHERE platform=? AND content_type='video'
                           AND (status IN ('pending', 'running')
                                OR (platform IN ('facebook', 'instagram') AND status IN ('needs_review', 'published')))""",
                        (row["platform"],),
                    ):
                        if self._resolve_content_path("video", active["video_path"]) == retry_path:
                            self._reject_existing_task("video", retry_path, active["status"])
                next_position = int(connection.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM queue_tasks").fetchone()[0])
                connection.execute(
                    """
                    UPDATE queue_tasks
                    SET status='pending', position=?, started_at='', completed_at='', error='', result_url='',
                        execution_mode_override='visible', skipped_hashtags='[]'
                    WHERE id=?
                    """,
                    (next_position, task_id),
                )
            elif action in ("move_up", "move_down") and status == "pending":
                operator = "<" if action == "move_up" else ">"
                order = "DESC" if action == "move_up" else "ASC"
                neighbor = connection.execute(
                    f"SELECT id, position FROM queue_tasks WHERE status='pending' AND position {operator} ? ORDER BY position {order} LIMIT 1",
                    (row["position"],),
                ).fetchone()
                if neighbor:
                    connection.execute("UPDATE queue_tasks SET position=? WHERE id=?", (neighbor["position"], task_id))
                    connection.execute("UPDATE queue_tasks SET position=? WHERE id=?", (row["position"], neighbor["id"]))
            else:
                raise ValueError("当前状态不允许这个操作")
        self._wake_event.set()
        return self.payload()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._execute_next()
            except Exception:
                pass
            self._wake_event.wait(timeout=1)
            self._wake_event.clear()

    def _execute_next(self) -> None:
        with self._connect() as connection:
            # Read the pause/schedule flags under the same lock as the claim:
            # staging a Reel must not race an idle worker into publishing it.
            connection.execute("BEGIN IMMEDIATE")
            if self._get_meta(connection, "paused", "0") == "1":
                scheduled_at = float(self._get_meta(connection, "scheduled_at", "0") or 0)
                if not scheduled_at or scheduled_at > time.time():
                    return
                self._set_meta(connection, "paused", "0")
                self._set_meta(connection, "scheduled_at", "0")
            next_run_at = float(self._get_meta(connection, "next_run_at", "0") or 0)
            if next_run_at > time.time():
                return
            execution_mode = self._get_meta(connection, "execution_mode", "visible")
            random_order = self._get_meta(connection, "execution_order") == "random"
            if random_order:
                pending_ids = [r["id"] for r in connection.execute(
                    "SELECT id FROM queue_tasks WHERE status='pending' ORDER BY position, id"
                )]
                if not pending_ids:
                    return
                row = connection.execute(
                    "SELECT * FROM queue_tasks WHERE id=?", (random.choice(pending_ids),)
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM queue_tasks WHERE status='pending' ORDER BY position, id LIMIT 1"
                ).fetchone()
            if not row:
                return
            started_at = now_text()
            connection.execute(
                "UPDATE queue_tasks SET status='running', started_at=?, attempts=attempts+1, error='' WHERE id=?",
                (started_at, row["id"]),
            )
            task = dict(row)
            task["video_path"] = self._resolve_content_path(task["content_type"], task["video_path"])
            task["photo_paths"] = json.loads(task["photo_paths"])
            task["ai_generated"] = bool(task.get("ai_generated"))
            task["attach_product"] = bool(task.get("attach_product"))
            retry_visible = str(task.get("execution_mode_override", "")) == "visible"
            task["execution_mode"] = "visible" if retry_visible else execution_mode

        status = "published"
        error = ""
        result_url = ""
        skipped_hashtags: list[str] = []
        close_failed = False
        try:
            _validate_queue_target(task)
            if task["platform"] == "tiktok" and retry_visible and self.profile_closer:
                try:
                    self.profile_closer(task)
                except Exception:
                    pass
            result = self.executor(task)
            if task["platform"] in REEL_PLATFORMS and (not isinstance(result, dict) or result.get("published") is not True):
                raise RuntimeError(f"{task['platform'].title()} Reel 发布后没有返回成功状态，请先在发布窗口核对。")
            result_url = str(result.get("url") or result.get("tiktok_upload_url") or "")
            skipped_hashtags = result.get("skipped_hashtags") or []
        except Exception as exc:
            error = str(exc)
            status = "needs_review" if "发布后没有返回成功状态" in error else "failed"

        # Photo completion means the Post click finished, not that the network request finished.
        if (status == "published" and task["platform"] == "tiktok" and task["content_type"] == "video"
                and self.profile_closer and (random_order or self._profile_block_complete(task))):
            try:
                self.profile_closer(task)
            except Exception as exc:
                close_failed = True
                error = f"视频已发布，但关闭比特浏览器失败：{exc}"

        with self._connect() as connection:
            connection.execute(
                "UPDATE queue_tasks SET status=?, completed_at=?, error=?, result_url=?, skipped_hashtags=? WHERE id=?",
                (status, now_text(), error, result_url, json.dumps(skipped_hashtags, ensure_ascii=False), task["id"]),
            )
            interval = random.randint(10, 30) if random_order else self.interval_seconds
            self._set_meta(connection, "next_run_at", str(time.time() + interval))
            if status == "needs_review" or close_failed:
                self._set_meta(connection, "paused", "1")

    def _profile_block_complete(self, task: dict[str, Any]) -> bool:
        with self._connect() as connection:
            paused = self._get_meta(connection, "paused", "0") == "1"
            next_task = connection.execute(
                "SELECT platform, profile_id FROM queue_tasks WHERE status='pending' ORDER BY position, id LIMIT 1"
            ).fetchone()
        if not next_task or next_task["profile_id"] != task["profile_id"]:
            return True
        if next_task["platform"] in REEL_PLATFORMS:
            return False
        return paused or next_task["platform"] != task["platform"]
