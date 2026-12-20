"""采集机本地原图队列。每个采集进程独占一个 SQLite 文件，不连接接收端的数据库。"""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@contextmanager
def open_queue(path: Path, server, stage, simulated):
    """按接收地址、工位、模拟标志隔离。切换配置后不能把原图补传到另一个接收端。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=2)
    try:
        # Windows/Linux 在进程退出后自动释放锁。防止两个同工位进程同时处理同一队列。
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN EXCLUSIVE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS captures(
                    server TEXT NOT NULL, stage TEXT NOT NULL, simulated INTEGER NOT NULL,
                    task_id TEXT NOT NULL, pid TEXT NOT NULL, attempt INTEGER NOT NULL,
                    state TEXT NOT NULL, captured_at TEXT NOT NULL, image BLOB, error TEXT,
                    PRIMARY KEY(server, stage, simulated, task_id)
                )""")
            db.execute("CREATE INDEX IF NOT EXISTS upload_state ON captures(server, stage, simulated, state)")
            queue = Outbox(db, (server, stage, int(simulated)))
            # 断电可能发生在领取任务和存图之间。此时零件可能已移动，禁止重拍其他零件补位。
            db.execute("""UPDATE captures SET state='pending', error='采集进程中断，未能保存完整原图'
                          WHERE server=? AND stage=? AND simulated=? AND state='capturing'""", queue.scope)
        yield queue
    finally:
        db.close()


class Outbox:
    """队列不保存授权令牌。已确认任务保留去重记录，拒收任务连同原图保留供排查。"""

    def __init__(self, db, scope):
        self.db, self.scope = db, scope

    def reserve(self, task):
        """先登记再拍，覆盖重复领取、提交响应丢失和重启后的重放。"""
        with self.db:
            row = self.db.execute("""
                INSERT INTO captures(server, stage, simulated, task_id, pid, attempt, state, captured_at)
                VALUES(?,?,?,?,?,?,'capturing',?) ON CONFLICT DO NOTHING
            """, (*self.scope, task["task_id"], task["pid"], task["attempt"], now()))
        return row.rowcount == 1

    def save(self, task_id, captured_at, image=None, error=None):
        """同一事务提交时间戳和原图。返回之前不允许向接收端发送完成请求。"""
        if bool(image) == bool(error):
            raise ValueError("请保存原图或采集错误，二者只能选一项。")
        with self.db:
            row = self.db.execute("""
                UPDATE captures SET state='pending', captured_at=?, image=?, error=?
                WHERE server=? AND stage=? AND simulated=? AND task_id=? AND state='capturing'
            """, (captured_at, image, error, *self.scope, task_id))
            if row.rowcount != 1:
                raise RuntimeError("本地待拍任务状态异常，未上传")

    def pending(self):
        row = self.db.execute("""
            SELECT task_id, captured_at, image, error FROM captures
            WHERE server=? AND stage=? AND simulated=? AND state='pending' ORDER BY rowid LIMIT 1
        """, self.scope).fetchone()
        return dict(zip(("task_id", "captured_at", "image", "error"), row)) if row else None

    def finish(self, task_id, accepted):
        """仅已确认的原图释放存储空间。超时拒收的原图留在本机，不自动改派给后续任务。"""
        with self.db:
            self.db.execute("""
                UPDATE captures SET state=?, image=CASE WHEN ? THEN NULL ELSE image END
                WHERE server=? AND stage=? AND simulated=? AND task_id=? AND state='pending'
            """, ("sent" if accepted else "rejected", accepted, *self.scope, task_id))
