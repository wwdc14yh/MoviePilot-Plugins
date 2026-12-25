"""同步状态持久化: SQLite (WAL) , 文件放在插件数据目录下, 不写源码目录。

两类记录分开清理 (见 design-v0.1.md 第 6 点):
- sync_state: 增量跳过的依据, 源文件还在就不能按时间删;
  源端消失的先标记 source_gone, 过宽限期才删。
- sync_task: 前端面板的历史, 成功/失败分别按保留天数清理。

v0.7.0 起数据库带 schema 版本 (meta 表 schema_version=2):
- sync_state 新增 file_name (身份校验: 文件名+大小+源/目标路径) 与
  cd2_task_key (提交时已知的 CD2 任务键, 备查) 两列;
- 打开老库 (v1, 无 meta 表) 时自动升级迁移: 先把整库备份到同目录
  *.bak-<时间戳>, 再建新表, 只迁移 status='done' 的 sync_state 与
  sync_task 行 (同步中/失败等行不迁, 源文件还在下次扫描会重新提交),
  旧表重命名为 *_v1 保留。迁移失败抛错, 不写新版本号,
  不静默跑在半迁移的库上。

v0.7.4 起数据库 schema v3: sync_state 新增 delete_due_at 列
(移动模式延时删除源文件的到期时刻, NULL = 无待删源); 打开 v2 库
时先整库备份再加列升级, 数据原样保留; v1 老库仍走只迁 done 的
迁移, 直接落到 v3 结构。

v0.7.1 起: 「源/目标不存在」类失败改判为删除复制任务与同步记录
(不再落 excluded, 防 CD2 误报 not found 误杀); 打开数据库时用
meta 标记一次性清理旧版按该判定落成 excluded 的存量行。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 3

# v0.7.1 一次性清理的 meta 标记 key: 存量误杀清理只执行一次
_CLEANUP_NOTEXIST_KEY = "cleanup_notexist_excluded_v071"
# 旧版「不存在 -> 跳过」写入 last_error 的固定前缀, 是一次性清理的
# 识别标记: 旧 _apply_failed 拼的说明为 "已跳过 (<原因>): <详情>",
# 全代码只有那一处写过这个前缀; 页面手动排除 (set_excluded) 从不
# 写 last_error, 不会命中, 可靠区分两类 excluded。
_NOTEXIST_SKIP_PREFIX = "已跳过 ("

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS sync_state (
    state_key     TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL DEFAULT '',
    source_path   TEXT NOT NULL,
    source_file_id TEXT,
    file_name     TEXT NOT NULL DEFAULT '',
    size          INTEGER NOT NULL DEFAULT 0,
    check_value   TEXT,
    target_path   TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'done',
    retry_count   INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    last_seen_at  REAL NOT NULL,
    submitted_at  REAL,
    finished_at   REAL,
    gone_at       REAL,
    last_error    TEXT,
    cd2_task_key  TEXT,
    delete_due_at REAL
);
CREATE INDEX IF NOT EXISTS idx_sync_state_status ON sync_state(status);
CREATE INDEX IF NOT EXISTS idx_sync_state_delete_due
    ON sync_state(delete_due_at);

CREATE TABLE IF NOT EXISTS sync_task (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       TEXT NOT NULL DEFAULT '',
    file_name     TEXT NOT NULL,
    source_path   TEXT NOT NULL,
    target_path   TEXT NOT NULL,
    size          INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'syncing',
    error         TEXT,
    started_at    REAL NOT NULL,
    finished_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_sync_task_started ON sync_task(started_at);
"""

# v1 (<=0.6.4) sync_state 的列, 迁移时按这些列读旧行
_V1_STATE_COLUMNS = (
    "state_key", "task_id", "source_path", "source_file_id", "size",
    "check_value", "target_path", "status", "retry_count",
    "first_seen_at", "last_seen_at", "submitted_at", "finished_at",
    "gone_at", "last_error",
)


def file_name_of(path):
    """从完整路径取文件名 (身份校验用)。"""
    return str(path or "").rstrip("/").rsplit("/", 1)[-1]


def state_key_of(task_id, source_file_id, source_path):
    """增量唯一键: 任务内唯一 = task_id + (CD2 文件 ID, 没有时退回路径)。

    多任务下同一文件可以被不同任务各同步一份, 状态互不干扰。
    """
    base = source_file_id if source_file_id else "path:" + source_path
    return "%s|%s" % (task_id or "", base)


class SyncStore:
    """线程安全的 SQLite 存储 (插件进程内单例使用)。"""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn_real = None
        # 本次打开若执行了老库迁移, 这里记录明细 (备份路径/迁移与
        # 丢弃行数), 供插件层打日志; 没有迁移时为 None
        self.migration_info = None
        # 本次打开若执行了 v0.7.1 一次性存量清理, 这里记录删除行数,
        # 供插件层打日志; 没删到行时为 0
        self.notexist_cleanup_count = 0
        with self._lock:
            _ = self._conn  # 触发首次打开

    @property
    def _conn(self):
        # 所有调用点都持有 _lock; 连接被 close 后自动重开,
        # 避免插件重初始化与正在运行的轮次并发时报
        # "Cannot operate on a closed database"
        if self._conn_real is None:
            self._open_locked()
        return self._conn_real

    @_conn.setter
    def _conn(self, value):
        self._conn_real = value

    def _open_locked(self):
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self._conn_real = conn
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._ensure_schema_locked(conn)
        self._cleanup_notexist_excluded_locked(conn)
        conn.commit()

    # ---------- schema 版本与老库迁移 ----------

    def _ensure_schema_locked(self, conn):
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "meta" in tables:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            version = int(row[0]) if row and row[0] else 0
            if version == 2:
                self._migrate_v2_locked(conn)
                return
            if version != SCHEMA_VERSION:
                raise RuntimeError(
                    "数据库 schema 版本不受支持: %s (期望 %d), "
                    "请用备份恢复或删除数据库重建"
                    % (version, SCHEMA_VERSION)
                )
            conn.executescript(_SCHEMA)
            return
        if "sync_state" not in tables and "sync_task" not in tables:
            # 全新安装: 直接建新结构
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            return
        self._migrate_v1_locked(conn, tables)

    def _backup_db_file_locked(self, conn):
        """迁移前把整库备份到同目录 *.bak-<时间戳> (走 sqlite backup
        接口, WAL 里未落盘的数据也不会漏), 返回备份路径。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bak_path = self.db_path.with_name(
            self.db_path.name + ".bak-" + stamp)
        bak = sqlite3.connect(str(bak_path))
        try:
            conn.backup(bak)
        finally:
            bak.close()
        return bak_path

    def _migrate_v2_locked(self, conn):
        """v2 升级到 v3: sync_state 加 delete_due_at 列, 数据原样保留。

        先整库备份再加列; 任一步失败抛错且不写新版本号, 备份还在,
        可恢复。已排队的待删源在 v2 里不存在, 新列全为 NULL,
        升级前的 done 行保持原有补删行为。
        """
        bak_path = self._backup_db_file_locked(conn)
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
        }
        if "delete_due_at" not in columns:
            conn.execute(
                "ALTER TABLE sync_state ADD COLUMN delete_due_at REAL")
        conn.executescript(_SCHEMA)
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION),),
        )
        info = {
            "backup_path": str(bak_path),
            "from_version": 2,
            "state_migrated": conn.execute(
                "SELECT COUNT(*) FROM sync_state").fetchone()[0],
            "state_dropped": 0, "task_migrated": 0, "task_dropped": 0,
        }
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) "
            "VALUES ('migration_info', ?)",
            (json.dumps(info, ensure_ascii=False),),
        )
        conn.commit()
        self.migration_info = info

    def _migrate_v1_locked(self, conn, tables):
        """v1 老库升级到 v2: 只迁移同步成功 (done) 的数据。

        步骤: 备份整库 -> 旧表改名 *_v1 -> 建新表 -> 只拷 done 行
        (sync_state 补 file_name 列) -> 写 schema_version。
        任一步失败都抛错且不写版本号, 备份与旧表都还在, 可恢复。
        """
        bak_path = self._backup_db_file_locked(conn)
        info = {
            "backup_path": str(bak_path),
            "from_version": 1,
            "state_migrated": 0, "state_dropped": 0,
            "task_migrated": 0, "task_dropped": 0,
        }
        if "sync_state" in tables:
            conn.execute("ALTER TABLE sync_state RENAME TO sync_state_v1")
        if "sync_task" in tables:
            conn.execute("ALTER TABLE sync_task RENAME TO sync_task_v1")
        conn.executescript(_SCHEMA)
        if "sync_state" in tables:
            total = conn.execute(
                "SELECT COUNT(*) FROM sync_state_v1").fetchone()[0]
            rows = conn.execute(
                "SELECT %s FROM sync_state_v1 WHERE status = 'done'"
                % ", ".join(_V1_STATE_COLUMNS)
            ).fetchall()
            new_cols = _V1_STATE_COLUMNS + ("file_name", "cd2_task_key")
            sql = "INSERT INTO sync_state (%s) VALUES (%s)" % (
                ", ".join(new_cols), ", ".join("?" * len(new_cols)))
            for row in rows:
                values = [row[c] for c in _V1_STATE_COLUMNS]
                values.append(file_name_of(row["source_path"]))
                values.append(None)
                conn.execute(sql, values)
            info["state_migrated"] = len(rows)
            info["state_dropped"] = int(total) - len(rows)
        if "sync_task" in tables:
            total = conn.execute(
                "SELECT COUNT(*) FROM sync_task_v1").fetchone()[0]
            cur = conn.execute(
                "INSERT INTO sync_task (id, task_id, file_name, "
                "source_path, target_path, size, status, error, "
                "started_at, finished_at) "
                "SELECT id, task_id, file_name, source_path, target_path, "
                "size, status, error, started_at, finished_at "
                "FROM sync_task_v1 WHERE status = 'done'"
            )
            info["task_migrated"] = cur.rowcount
            info["task_dropped"] = int(total) - cur.rowcount
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('migration_info', ?)",
            (json.dumps(info, ensure_ascii=False),),
        )
        conn.commit()
        self.migration_info = info

    def _cleanup_notexist_excluded_locked(self, conn):
        """v0.7.1 一次性存量清理: 删掉旧版因「源/目标不存在」判定
        被落成 excluded 的同步记录 (可能误杀, 如源文件实际存在而
        CD2 报了 not found)。删行后下次扫描会重新评估这些文件,
        不用人工处理。只删这一类: status='excluded' 且 last_error
        带 _NOTEXIST_SKIP_PREFIX 前缀的行; 页面手动排除的行
        (set_excluded 从不写 last_error) 一律保留。
        用 meta 标记保证只执行一次, 删除行数记到
        self.notexist_cleanup_count 供插件层打日志。"""
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (_CLEANUP_NOTEXIST_KEY,),
        ).fetchone()
        if row:
            return
        rows = conn.execute(
            "SELECT state_key, last_error FROM sync_state "
            "WHERE status = 'excluded'"
        ).fetchall()
        keys = [r[0] for r in rows
                if (r[1] or "").startswith(_NOTEXIST_SKIP_PREFIX)]
        for key in keys:
            conn.execute(
                "DELETE FROM sync_state WHERE state_key = ?", (key,))
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            (_CLEANUP_NOTEXIST_KEY, str(len(keys))),
        )
        self.notexist_cleanup_count = len(keys)

    def close(self):
        with self._lock:
            if self._conn_real is not None:
                try:
                    self._conn_real.close()
                finally:
                    self._conn_real = None

    def purge_task(self, task_id):
        """删除某个同步任务的全部状态与历史记录 (删任务时连带清理)。"""
        with self._lock:
            self._conn.execute(
                "DELETE FROM sync_state WHERE task_id = ?", (task_id,)
            )
            self._conn.execute(
                "DELETE FROM sync_task WHERE task_id = ?", (task_id,)
            )
            self._conn.commit()

    # ---------- sync_state ----------

    def get_state(self, state_key):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sync_state WHERE state_key = ?", (state_key,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_done(self, *, state_key, source_path, source_file_id, size,
                    check_value, target_path, task_id="", now=None,
                    delete_due_at=None):
        """记同步成功。delete_due_at 是移动模式延时删源的到期时刻
        (完成时刻 + 任务配置的延时分钟数, 由引擎算好传入);
        None = 无待删源 (非移动模式, 或延时为 0 立即删)。"""
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state
                    (state_key, task_id, source_path, source_file_id,
                     file_name, size,
                     check_value, target_path, status, retry_count,
                     first_seen_at, last_seen_at, finished_at, gone_at,
                     last_error, delete_due_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'done', 0, ?, ?, ?, NULL, NULL, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    source_path = excluded.source_path,
                    file_name = excluded.file_name,
                    size = excluded.size,
                    check_value = excluded.check_value,
                    target_path = excluded.target_path,
                    status = 'done',
                    retry_count = 0,
                    last_seen_at = excluded.last_seen_at,
                    submitted_at = NULL,
                    finished_at = excluded.finished_at,
                    gone_at = NULL,
                    last_error = NULL,
                    delete_due_at = excluded.delete_due_at
                """,
                (state_key, task_id, source_path, source_file_id,
                 file_name_of(source_path), size,
                 check_value, target_path, now, now, now, delete_due_at),
            )
            self._conn.commit()

    def upsert_copying(self, *, state_key, source_path, source_file_id, size,
                       check_value, target_path, task_id="", now=None,
                       cd2_task_key=None):
        """记录已提交 CD2 异步复制、尚未校验完成的状态。

        重复提交同一文件时保留最早的 submitted_at, 超时判断以它为准。
        cd2_task_key 是提交时按 源路径:目标目录 拼的任务键 (备查;
        CD2 实际记录的 destPath 可能不同, 对账仍以实时列表匹配为准)。
        """
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state
                    (state_key, task_id, source_path, source_file_id,
                     file_name, size,
                     check_value, target_path, status, retry_count,
                     first_seen_at, last_seen_at, submitted_at, finished_at,
                     gone_at, last_error, cd2_task_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'copying', 0, ?, ?, ?, NULL, NULL, NULL, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    source_path = excluded.source_path,
                    file_name = excluded.file_name,
                    size = excluded.size,
                    check_value = excluded.check_value,
                    target_path = excluded.target_path,
                    status = 'copying',
                    last_seen_at = excluded.last_seen_at,
                    submitted_at = COALESCE(sync_state.submitted_at,
                                            excluded.submitted_at),
                    finished_at = NULL,
                    gone_at = NULL,
                    last_error = NULL,
                    delete_due_at = NULL,
                    cd2_task_key = COALESCE(excluded.cd2_task_key,
                                            sync_state.cd2_task_key)
                """,
                (state_key, task_id, source_path, source_file_id,
                 file_name_of(source_path), size,
                 check_value, target_path, now, now, now, cd2_task_key),
            )
            self._conn.commit()

    def list_states_by_status(self, status, task_id=None):
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM sync_state WHERE status = ?", (status,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_state WHERE status = ? AND task_id = ?",
                    (status, task_id),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_due_deletes(self, now=None):
        """到期 (含已过期) 的待删源记录: done 且 delete_due_at <= now,
        按到期时刻升序。轮询每轮扫它驱动延时删源, 不依赖扫描间隔。"""
        now = now if now is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_state WHERE status = 'done' "
                "AND delete_due_at IS NOT NULL AND delete_due_at <= ? "
                "ORDER BY delete_due_at ASC",
                (now,),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_delete_due_at(self, state_key, delete_due_at):
        """写/清待删源到期时刻 (删源成功、源已变化或已不存在时清)。"""
        with self._lock:
            self._conn.execute(
                "UPDATE sync_state SET delete_due_at = ? "
                "WHERE state_key = ?",
                (delete_due_at, state_key),
            )
            self._conn.commit()

    def count_pending_deletes(self, task_id=None):
        """待删源 (已排队未到期或到期未删成) 条数, 给前端展示。"""
        with self._lock:
            if task_id is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM sync_state "
                    "WHERE status = 'done' AND delete_due_at IS NOT NULL"
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM sync_state "
                    "WHERE status = 'done' AND delete_due_at IS NOT NULL "
                    "AND task_id = ?",
                    (task_id,),
                ).fetchone()
        return int(row[0] or 0)

    def delete_state(self, state_key):
        with self._lock:
            self._conn.execute(
                "DELETE FROM sync_state WHERE state_key = ?", (state_key,)
            )
            self._conn.commit()

    def delete_failed_states(self, task_id=None):
        """批量删除失败状态行 (一键全部重试用), 单事务。

        task_id 给定只删该任务的, 不传删全部任务的。只动 status='failed'
        的行, done/copying/excluded/source_gone 不受影响。返回
        (删除条数, 涉及的 task_id 列表), task_id 列表去重并保持稳定顺序,
        NULL task_id (旧数据) 以 None 保留在列表中。
        """
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT DISTINCT task_id FROM sync_state "
                    "WHERE status = 'failed'"
                ).fetchall()
                cur = self._conn.execute(
                    "DELETE FROM sync_state WHERE status = 'failed'"
                )
            else:
                rows = self._conn.execute(
                    "SELECT DISTINCT task_id FROM sync_state "
                    "WHERE status = 'failed' AND task_id = ?",
                    (task_id,),
                ).fetchall()
                cur = self._conn.execute(
                    "DELETE FROM sync_state "
                    "WHERE status = 'failed' AND task_id = ?",
                    (task_id,),
                )
            self._conn.commit()
        task_ids = sorted({r[0] for r in rows}, key=lambda v: (v is None, v or ""))
        return int(cur.rowcount or 0), task_ids

    def mark_copying(self, state_key, now=None):
        """把状态打回 copying 并刷新提交时间 (RestartCopyTask 成功后用)。"""
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE sync_state SET status = 'copying', "
                "submitted_at = ?, last_seen_at = ?, last_error = NULL "
                "WHERE state_key = ?",
                (now, now, state_key),
            )
            self._conn.commit()

    def set_excluded(self, state_key, now=None):
        """把某个文件标记为 excluded: 该任务以后不再同步它。"""
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE sync_state SET status = 'excluded', "
                "last_seen_at = ?, delete_due_at = NULL "
                "WHERE state_key = ?",
                (now, state_key),
            )
            self._conn.commit()

    def list_states(self, task_id=None, status=None, limit=200, offset=0):
        """按任务 (可再按状态) 列出文件级状态, 最近更新的在前。支持分页。"""
        sql = "SELECT * FROM sync_state"
        conds, params = [], []
        if task_id is not None:
            conds.append("task_id = ?")
            params.append(task_id)
        if status:
            conds.append("status = ?")
            params.append(status)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY last_seen_at DESC LIMIT ? OFFSET ?"
        params.append(int(limit))
        params.append(int(offset))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_states_filtered(self, task_id=None, status=None):
        """与 list_states 同条件的总数, 给前端分页用。"""
        sql = "SELECT COUNT(*) FROM sync_state"
        conds, params = [], []
        if task_id is not None:
            conds.append("task_id = ?")
            params.append(task_id)
        if status:
            conds.append("status = ?")
            params.append(status)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return int(row[0] or 0)

    def sum_done_size(self, task_id=None):
        with self._lock:
            if task_id is None:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM sync_state "
                    "WHERE status = 'done'"
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM sync_state "
                    "WHERE status = 'done' AND task_id = ?",
                    (task_id,),
                ).fetchone()
        return int(row[0] or 0)

    def record_failure(self, *, state_key, source_path, source_file_id, size,
                       check_value, target_path, error, task_id="", now=None):
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state
                    (state_key, task_id, source_path, source_file_id,
                     file_name, size,
                     check_value, target_path, status, retry_count,
                     first_seen_at, last_seen_at, finished_at, gone_at,
                     last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'failed', 1, ?, ?, NULL, NULL, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    status = 'failed',
                    file_name = excluded.file_name,
                    retry_count = sync_state.retry_count + 1,
                    last_seen_at = excluded.last_seen_at,
                    last_error = excluded.last_error,
                    delete_due_at = NULL
                """,
                (state_key, task_id, source_path, source_file_id,
                 file_name_of(source_path), size,
                 check_value, target_path, now, now, error),
            )
            row = self._conn.execute(
                "SELECT retry_count FROM sync_state WHERE state_key = ?",
                (state_key,),
            ).fetchone()
            self._conn.commit()
        return int(row[0] or 0) if row else 0

    def touch_seen(self, state_key, now=None):
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE sync_state SET last_seen_at = ? WHERE state_key = ?",
                (now, state_key),
            )
            self._conn.commit()

    def mark_missing_as_gone(self, seen_keys, task_id=None, now=None,
                             statuses=("done", "failed")):
        """本轮没见到的 done/failed 记录标记 source_gone, 返回标记条数。

        statuses 可收窄: 移动模式的 done 行源是插件按规则删的
        (不是异常消失), 应继续留在「已同步」里, 只标记 failed 行,
        调用方传 statuses=("failed",)。
        """
        now = now if now is not None else time.time()
        with self._lock:
            placeholders = ", ".join("?" * len(statuses))
            sql = (
                "SELECT state_key FROM sync_state "
                "WHERE status IN (%s)" % placeholders
            )
            params = list(statuses)
            if task_id is None:
                rows = self._conn.execute(sql, params).fetchall()
            else:
                rows = self._conn.execute(
                    sql + " AND task_id = ?", params + [task_id]
                ).fetchall()
            missing = [r[0] for r in rows if r[0] not in seen_keys]
            for key in missing:
                self._conn.execute(
                    "UPDATE sync_state SET status = 'source_gone', "
                    "gone_at = ?, delete_due_at = NULL "
                    "WHERE state_key = ?",
                    (now, key),
                )
            self._conn.commit()
        return len(missing)

    # ---------- sync_task (面板历史) ----------

    def begin_task(self, *, file_name, source_path, target_path, size,
                   task_id="", now=None):
        now = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sync_task (task_id, file_name, source_path, "
                "target_path, size, status, started_at) "
                "VALUES (?, ?, ?, ?, ?, 'syncing', ?)",
                (task_id, file_name, source_path, target_path, size, now),
            )
            self._conn.commit()
            return cur.lastrowid

    def finish_task(self, task_id, status, error=None, now=None):
        now = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE sync_task SET status = ?, error = ?, finished_at = ? "
                "WHERE id = ?",
                (status, error, now, task_id),
            )
            self._conn.commit()

    def finish_open_task(self, source_path, status, error=None, task_id=None,
                         now=None):
        """把某个源文件还处于 syncing 的面板任务结掉 (跨轮校验完成时用)。"""
        now = now if now is not None else time.time()
        with self._lock:
            if task_id is None:
                self._conn.execute(
                    "UPDATE sync_task SET status = ?, error = ?, "
                    "finished_at = ? WHERE source_path = ? "
                    "AND status = 'syncing'",
                    (status, error, now, source_path),
                )
            else:
                self._conn.execute(
                    "UPDATE sync_task SET status = ?, error = ?, "
                    "finished_at = ? WHERE source_path = ? "
                    "AND task_id = ? AND status = 'syncing'",
                    (status, error, now, source_path, task_id),
                )
            self._conn.commit()

    def list_tasks(self, limit=50, task_id=None):
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM sync_task ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_task WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def count_states(self, task_id=None):
        with self._lock:
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT status, COUNT(*) AS n FROM sync_state "
                    "GROUP BY status"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT status, COUNT(*) AS n FROM sync_state "
                    "WHERE task_id = ? GROUP BY status",
                    (task_id,),
                ).fetchall()
        return {r[0]: r[1] for r in rows}

    # ---------- 清理 ----------

    def cleanup(self, *, history_retention_days, failed_retention_days,
                state_tombstone_days, now=None):
        """按 design-v0.1 的规则清理, 返回各类删除条数。"""
        now = now if now is not None else time.time()
        day = 86400.0
        result = {"tasks_done": 0, "tasks_failed": 0, "states_gone": 0}
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM sync_task WHERE status = 'done' "
                "AND finished_at IS NOT NULL AND finished_at < ?",
                (now - history_retention_days * day,),
            )
            result["tasks_done"] = cur.rowcount
            cur = self._conn.execute(
                "DELETE FROM sync_task WHERE status = 'failed' "
                "AND finished_at IS NOT NULL AND finished_at < ?",
                (now - failed_retention_days * day,),
            )
            result["tasks_failed"] = cur.rowcount
            cur = self._conn.execute(
                "DELETE FROM sync_state WHERE status = 'source_gone' "
                "AND gone_at IS NOT NULL AND gone_at < ?",
                (now - state_tombstone_days * day,),
            )
            result["states_gone"] = cur.rowcount
            self._conn.commit()
            if sum(result.values()):
                self._conn.execute("VACUUM")
        return result
