"""
端到端验证（不碰真实 Google）
============================

拉起本地仿真注册服务 → 用**真实反检测浏览器 + 真实状态机 + 真实数据库**
跑完整注册 → 断言账号、邮箱、号码轮换、导出文件。

验证的是一条完整链路，不是单测：
  BrowserFactory → FingerprintProfile → Humanizer → Registrar 13 分支
  → MockSms 号码轮换 → AccountStore → export

    python tools/e2e_mock.py
    python tools/e2e_mock.py --engine playwright   # 用回退引擎跑

退出码 0 = 全链路通过。
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml
from rich.console import Console
from rich.table import Table

from core.proxy import ProxyPool
from core.store import AccountStore
from main import AccountWorker, VelocityGuard  # main 里已经把 stdout 切成 UTF-8
from tools.mock_signup import serve  # 先导入，确保它在 main 之前不依赖 rich

console = Console(force_terminal=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.mock.yaml")
    ap.add_argument("--engine", choices=["camoufox", "playwright"], default="camoufox")
    ap.add_argument("--accounts", type=int, default=2)
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    cfg["runtime"]["mock_url"] = f"http://127.0.0.1:{args.port}"
    cfg["runtime"]["engine"] = args.engine

    db = Path(cfg["storage"]["db_path"])
    for p in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if p.exists():
            os.remove(p)

    try:
        from core.browser import BrowserFactory  # noqa: F401
        if args.engine == "camoufox":
            import camoufox  # noqa: F401
    except ImportError as exc:
        console.print(f"[red]缺少引擎依赖: {exc}[/red]\n"
                      f"  pip install 'camoufox[geoip]'  (或 --engine playwright)")
        return 2

    # 1) 起本地仿真服务
    srv = serve(args.port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.4)
    console.print(f"[bold]mock signup:[/bold] http://127.0.0.1:{args.port}/signup\n")

    store = AccountStore(cfg["storage"]["db_path"])
    proxies = ProxyPool(cfg.get("proxy", {}))
    guard = VelocityGuard(cfg.get("velocity", {}), store)
    w = AccountWorker(0, cfg, store, proxies, guard, args.engine, True)

    outcomes = []
    t0 = time.time()
    try:
        for i in range(args.accounts):
            console.print(f"[bold cyan]=== account {i + 1}/{args.accounts} ===[/bold cyan]")
            outcomes.append(w.run_task(None))
    finally:
        srv.shutdown()

    elapsed = time.time() - t0

    # 2) 断言
    rows = store.recent(limit=100)
    created = [r for r in rows if r["status"] == "created"]

    t = Table(title=f"e2e result ({elapsed:.1f}s)", show_header=True)
    for c in ("id", "email", "phone", "status", "attempts", "last_step"):
        t.add_column(c, overflow="fold")
    for r in rows:
        t.add_row(str(r["id"]), r["email"] or "-", r["phone"] or "-",
                  r["status"], str(r["attempts"]), r["last_step"] or "-")
    console.print(t)

    checks: list[tuple[str, bool, str]] = []
    checks.append(("账号数", len(created) == args.accounts, f"{len(created)}/{args.accounts}"))
    checks.append(("全部成功", all(o.ok for o in outcomes),
                   ",".join(o.code for o in outcomes)))

    emails_ok = all(r["email"] and r["email"].endswith("@gmail.com") for r in created)
    checks.append(("邮箱回填", emails_ok,
                   ",".join(r["email"] or "-" for r in created)))

    phones = [r["phone"] for r in created]
    checks.append(("号码已记录", all(phones), ",".join(p or "-" for p in phones)))

    # 第一个账号的第一个号是脏号(9999)，换号后应为 1002 —— 证明换号分支真的走到了
    rotated = bool(phones) and "9999" not in (phones[0] or "")
    checks.append(("脏号已轮换", rotated, phones[0] if phones else "-"))

    export_dir = cfg["storage"]["export_dir"]
    exp = store.export(export_dir, "csv")
    checks.append(("导出文件", Path(exp).exists() and Path(exp).stat().st_size > 0, exp))

    tc = Table(title="assertions", show_header=True)
    tc.add_column("check")
    tc.add_column("result")
    tc.add_column("detail", overflow="fold")
    for name, ok, detail in checks:
        color = "green" if ok else "red"
        tc.add_row(name, f"[{color}]{'PASS' if ok else 'FAIL'}[/{color}]", str(detail))
    console.print(tc)

    store.close()
    return 0 if all(c[1] for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
