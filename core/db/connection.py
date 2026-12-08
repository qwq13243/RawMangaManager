"""SQLite 连接与事务管理。

重构要点（数据层阶段）：
1. 数据库路径不再依赖当前工作目录，而是锚定程序目录（可被 settings 覆盖）。
2. 每线程一个连接：UI 线程与各 worker 线程互不共享 connection，彻底消除
   "一个连接被多线程无锁读写" 的问题（旧实现是 check_same_thread=False + 只给写加锁）。
3. 统一 PRAGMA：WAL + busy_timeout + synchronous=NORMAL，避免读写互相阻塞与逐次 fsync。
4. 迁移前自动 VACUUM INTO 备份。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

DB_NAME = "manga_manager.db"

# 程序根目录：打包后是 exe 所在目录，开发时是仓库根目录。
# 旧实现直接用相对路径 "manga_manager.db"，换个工作目录启动会创建一个空库。
if getattr(sys, "frozen", False):
    APP_ROOT = Path(sys.executable).resolve().parent
else:
    APP_ROOT = Path(__file__).resolve().parents[2]

PRAGMAS = (
    "PRAGMA journal_mode=WAL",          # 读写不再互相阻塞
    "PRAGMA synchronous=NORMAL",        # WAL 下足够安全，且不再每次 commit 都 fsync
    "PRAGMA busy_timeout=5000",         # 多连接并发时等待而不是立刻报 database is locked
    "PRAGMA foreign_keys=ON",
    "PRAGMA temp_store=MEMORY",
)


def resolve_db_path(db_name: Optional[str] = None) -> str:
    """解析数据库文件位置。

    规则：
    1. 显式传入的路径（绝对或相对）优先；
    2. 程序目录下的 manga_manager.db；
    3. 兼容旧行为：如果程序目录没有、而当前工作目录有同名库，则用工作目录那份。
    """
    if db_name:
        candidate = Path(db_name)
        if candidate.is_absolute():
            return str(candidate)
        return str((APP_ROOT / candidate).resolve())

    app_root_db = APP_ROOT / DB_NAME
    if app_root_db.exists():
        return str(app_root_db)

    cwd_db = Path.cwd() / DB_NAME
    if cwd_db.exists() and cwd_db.resolve() != app_root_db.resolve():
        return str(cwd_db)

    return str(app_root_db)


class Database:
    """连接 + 事务 + 备份。每次取连接都按线程隔离。"""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = resolve_db_path(db_path)
        self._local = threading.local()
        self._write_lock = threading.RLock()      # 兼容旧代码里对 db.lock 的使用
        self._all_conns = []
        self._all_conns_lock = threading.Lock()
        self._closing = False
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        # 立刻建一条连接，确保文件与 PRAGMA 就绪（同时让路径错误尽早暴露）
        self.connection()

    # ---------- 连接 ----------

    def _configure(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            try:
                conn.execute(pragma)
            except sqlite3.DatabaseError:
                pass

    def connection(self) -> sqlite3.Connection:
        """返回当前线程的连接（不存在则创建）。"""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            if self._closing:
                raise RuntimeError("数据库已关闭")
            conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
            self._configure(conn)
            self._local.conn = conn
            with self._all_conns_lock:
                self._all_conns.append(conn)
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        """兼容旧代码：db.conn 仍然可用，但拿到的永远是当前线程的连接。"""
        return self.connection()

    @property
    def lock(self) -> threading.RLock:
        return self._write_lock

    # ---------- 读写辅助 ----------

    def query(self, sql: str, params: tuple = ()):
        return self.connection().execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple = ()):
        return self.connection().execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple = ()):
        """单条写语句（自带提交）。批量写请用 transaction()。"""
        with self.transaction() as cursor:
            return cursor.execute(sql, params)

    def execute_many(self, sql: str, seq) -> None:
        with self.transaction() as cursor:
            cursor.executemany(sql, seq)

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Cursor]:
        """一个事务：正常结束提交，异常回滚。可嵌套（复用最外层）。"""
        conn = self.connection()
        if getattr(self._local, "tx_depth", 0) > 0:
            self._local.tx_depth += 1
            try:
                yield conn.cursor()
            finally:
                self._local.tx_depth -= 1
            return

        with self._write_lock:
            self._local.tx_depth = 1
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                yield cursor
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._local.tx_depth = 0

    # ---------- 备份与关闭 ----------

    def backup(self, tag: str = "backup") -> str:
        """VACUUM INTO 一份完整备份，返回备份文件路径。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = f"{self.db_path}.{tag}-{stamp}"
        if os.path.exists(target):
            target = f"{target}-{int(time.time())}"
        self.connection().execute("VACUUM INTO ?", (target,))
        return target

    def integrity_ok(self) -> bool:
        row = self.query_one("PRAGMA integrity_check")
        return bool(row) and str(row[0]).lower() == "ok"

    def close_thread_connection(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None
            with self._all_conns_lock:
                if conn in self._all_conns:
                    self._all_conns.remove(conn)

    def close_all(self) -> None:
        self._closing = True
        with self._all_conns_lock:
            conns, self._all_conns = self._all_conns, []
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
