"""
账号存储（重写版）
==================

上一版的问题：用 email 做主键更新，但账号在拿到 email 之前是 `pending-<ns>` 这种
伪 email，一旦中途失败，状态就再也更新不回去了。这里改成 **id 主键 + email 可空 +
部分唯一索引**，状态更新全部走 id。

另外补了三件批量跑必须有的东西：
  * `attempts` —— 重试计数，main 层用它做退避
  * `last_step` —— 卡在哪一步，失败后能直接定位是选择器问题还是号码问题
  * `resumable()` —— 断点续跑：进程被杀之后把 pending/failed 捞出来继续

WAL 模式 + 单连接 + 锁：多线程 worker 共享一个 store，SQLite 默认的 rollback journal
在并发写下会 `database is locked`。
"""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT,
    password      TEXT NOT NULL,
    first_name    TEXT NOT NULL,
    last_name     TEXT NOT NULL,
    birthday      TEXT NOT NULL,
    gender        TEXT NOT NULL,
    phone         TEXT DEFAULT '',
    country       TEXT DEFAULT '',
    locale        TEXT DEFAULT 'en-US',
    profile_seed  TEXT NOT NULL,
    profile_id    TEXT NOT NULL,
    proxy_session TEXT DEFAULT '',
    proxy_ip      TEXT DEFAULT '',
    status        TEXT DEFAULT 'pending',
    fail_reason   TEXT DEFAULT '',
    attempts      INTEGER DEFAULT 0,
    engine        TEXT DEFAULT '',
    last_step     TEXT DEFAULT '',
    verify_status TEXT DEFAULT '',
    verified_at   TEXT DEFAULT '',
    created_at    TEXT,
    updated_at    TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_uniq ON accounts(email) WHERE email IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_ip_time ON accounts(proxy_ip, created_at);
CREATE INDEX IF NOT EXISTS idx_seed ON accounts(profile_seed);
"""

VALID_STATUS = {"pending", "registering", "created", "failed", "blocked",
                "abandoned", "phone_required"}


@dataclass
class AccountRecord:
    first_name: str
    last_name: str
    birthday: str          # YYYY-MM-DD
    gender: str            # m | f | n
    password: str
    country: str = ""
    locale: str = "en-US"
    profile_seed: str = ""
    profile_id: str = ""
    proxy_session: str = ""
    proxy_ip: str = ""
    email: str = ""
    phone: str = ""
    status: str = "pending"
    fail_reason: str = ""
    engine: str = ""
    last_step: str = ""
    id: int = 0
    attempts: int = 0

    @classmethod
    def from_row(cls, row: dict) -> "AccountRecord":
        return cls(
            id=row.get("id", 0),
            first_name=row.get("first_name", ""),
            last_name=row.get("last_name", ""),
            birthday=row.get("birthday", ""),
            gender=row.get("gender", "n"),
            password=row.get("password", ""),
            country=row.get("country", ""),
            locale=row.get("locale", "en-US"),
            profile_seed=row.get("profile_seed", ""),
            profile_id=row.get("profile_id", ""),
            proxy_session=row.get("proxy_session", ""),
            proxy_ip=row.get("proxy_ip", ""),
            email=row.get("email") or "",
            phone=row.get("phone") or "",
            status=row.get("status", "pending"),
            fail_reason=row.get("fail_reason") or "",
            engine=row.get("engine", ""),
            last_step=row.get("last_step") or "",
            attempts=row.get("attempts", 0),
        )


class AccountStore:
    def __init__(self, db_path: str):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self._ensure_columns()

    def _ensure_columns(self) -> None:
        """老库平滑升级：CREATE TABLE IF NOT EXISTS 不会补列"""
        with self._lock:
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(accounts)")}
            for col, ddl in (
                ("verify_status", "TEXT DEFAULT ''"),
                ("verified_at", "TEXT DEFAULT ''"),
            ):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {ddl}")
            self._conn.commit()

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------
    def insert(self, acc: AccountRecord) -> int:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO accounts
                   (email, password, first_name, last_name, birthday, gender, phone,
                    country, locale, profile_seed, profile_id, proxy_session, proxy_ip,
                    status, fail_reason, attempts, engine, last_step, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    acc.email or None, acc.password, acc.first_name, acc.last_name,
                    acc.birthday, acc.gender, acc.phone, acc.country, acc.locale,
                    acc.profile_seed, acc.profile_id, acc.proxy_session, acc.proxy_ip,
                    acc.status, acc.fail_reason, acc.attempts, acc.engine, acc.last_step,
                    now, now,
                ),
            )
            self._conn.commit()
            acc.id = cur.lastrowid
            return cur.lastrowid

    def update(self, acc_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "email", "password", "phone", "country", "locale", "status", "fail_reason",
            "attempts", "last_step", "proxy_ip", "proxy_session", "engine",
            "verify_status", "verified_at",
        }
        sets, args = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            sets.append(f"{k}=?")
            args.append(v)
        if not sets:
            return
        sets.append("updated_at=?")
        args.append(time.strftime("%Y-%m-%d %H:%M:%S"))
        args.append(acc_id)
        with self._lock:
            self._conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id=?", args)
            self._conn.commit()

    def set_email(self, acc_id: int, email: str) -> bool:
        """email 有全表唯一约束；撞了返回 False（说明这个 Gmail 名已经被占用/重复写库）"""
        try:
            self.update(acc_id, email=email)
            return True
        except sqlite3.IntegrityError:
            return False

    def bump_attempts(self, acc_id: int) -> int:
        with self._lock:
            self._conn.execute(
                "UPDATE accounts SET attempts=attempts+1, updated_at=? WHERE id=?",
                (time.strftime("%Y-%m-%d %H:%M:%S"), acc_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT attempts FROM accounts WHERE id=?", (acc_id,)).fetchone()
            return int(row["attempts"]) if row else 0

    def mark(self, acc_id: int, status: str, reason: str = "", step: str = "") -> None:
        if status not in VALID_STATUS:
            raise ValueError(f"bad status {status}")
        fields: dict[str, Any] = {"status": status, "fail_reason": reason}
        if step:
            fields["last_step"] = step
        self.update(acc_id, **fields)

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    def get(self, acc_id: int) -> Optional[AccountRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
        return AccountRecord.from_row(dict(row)) if row else None

    def recent(self, limit: int = 50, status: Optional[str] = None) -> list[dict]:
        q = "SELECT * FROM accounts"
        args: tuple = ()
        if status:
            q += " WHERE status=?"
            args = (status,)
        q += " ORDER BY id DESC LIMIT ?"
        args += (limit,)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [dict(r) for r in rows]

    def resumable(self, limit: int = 200) -> list[AccountRecord]:
        """未完成的账号：pending / failed / 卡在 registering 的僵尸"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts WHERE status IN "
                "('pending','failed','registering') AND attempts < 3 "
                "ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [AccountRecord.from_row(dict(r)) for r in rows]

    def count_created_since(self, hours: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM accounts WHERE status='created' "
                "AND created_at > datetime('now', ?)",
                (f"-{hours} hours",),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_ip_since(self, ip: str, hours: int, exclude_id: int = 0) -> int:
        """exclude_id：续跑时不要把账号自己那行算进配额"""
        if not ip:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM accounts WHERE proxy_ip=? "
                "AND created_at > datetime('now', ?) AND id<>?",
                (ip, f"-{hours} hours", exclude_id),
            ).fetchone()
        return int(row["n"]) if row else 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM accounts GROUP BY status"
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    # ------------------------------------------------------------------
    # 存活校验
    # ------------------------------------------------------------------
    def set_verify(self, acc_id: int, status: str, detail: str = "") -> None:
        self.update(acc_id, verify_status=status)
        with self._lock:
            self._conn.execute(
                "UPDATE accounts SET verified_at=?, fail_reason=COALESCE(NULLIF(?,''), fail_reason) "
                "WHERE id=?",
                (time.strftime("%Y-%m-%d %H:%M:%S"), detail, acc_id),
            )
            self._conn.commit()

    def need_verify(self, limit: int = 500, recheck: bool = False) -> list[AccountRecord]:
        """待校验：created 且从未校验过（recheck=True 时连上次出错的也重查）"""
        cond = "verify_status IS NULL OR verify_status=''" if not recheck \
            else "(verify_status IS NULL OR verify_status='' OR verify_status='error')"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM accounts WHERE status='created' AND ({cond}) "
                "ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [AccountRecord.from_row(dict(r)) for r in rows]

    def verify_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(NULLIF(verify_status,''),'(unchecked)') AS v, COUNT(*) AS n "
                "FROM accounts WHERE status='created' GROUP BY v"
            ).fetchall()
        return {r["v"]: int(r["n"]) for r in rows}

    # ------------------------------------------------------------------
    def export(self, out_dir: str, fmt: str = "csv", only_created: bool = True) -> str:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        rows = self.recent(limit=1000000, status="created" if only_created else None)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if fmt == "json":
            p = out / f"accounts-{stamp}.json"
            p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            return str(p)

        p = out / f"accounts-{stamp}.csv"
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["email", "password", "phone", "country", "profile_id",
                        "proxy_ip", "created_at"])
            for r in rows:
                w.writerow([
                    r["email"], r["password"], r["phone"], r["country"],
                    r["profile_id"], r["proxy_ip"], r["created_at"],
                ])
        return str(p)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
