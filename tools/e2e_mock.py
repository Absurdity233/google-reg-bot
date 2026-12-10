"""
端到端验证（不碰真实 Google）
============================

两个阶段，都用**真实反检测浏览器 + 真实状态机 + 真实数据库**：

  1. 注册：name → birthday → username → password → phone → code → 成功落库
  2. 存活校验：换一个全新 profile（模拟换设备登录），用注册出来的账号登录

覆盖的能力点：13 分支状态机、脏号被拒后换号、邮箱回填、CSV 导出、登录状态分类。

    python tools/e2e_mock.py
    python tools/e2e_mock.py --engine playwright   # 用回退引擎跑
    python tools/e2e_mock.py --accounts 3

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

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

import yaml
from rich.console import Console
from rich.table import Table

from core.fingerprint import FingerprintProfile
from core.humanize import BehaviorConfig, Humanizer
from core.proxy import ProxyPool
from core.store import AccountStore
from core.verify import AccountVerifier
from main import AccountWorker, VelocityGuard  # main 里已经把 stdout 切成 UTF-8
from tools.mock_signup import serve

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

    srv = serve(args.port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.4)
    console.print(f"[bold]mock signup:[/bold] http://127.0.0.1:{args.port}/signup\n")

    store = AccountStore(cfg["storage"]["db_path"])
    proxies = ProxyPool(cfg.get("proxy", {}))
    guard = VelocityGuard(cfg.get("velocity", {}), store)
    worker = AccountWorker(0, cfg, store, proxies, guard, args.engine, True)

    outcomes = []
    t0 = time.time()
    verify_res = None

    try:
        # ---------- 阶段 1：注册 ----------
        for i in range(args.accounts):
            console.print(f"[bold cyan]=== register {i + 1}/{args.accounts} ===[/bold cyan]")
            outcomes.append(worker.run_task(None))

        # ---------- 阶段 2：存活校验 ----------
        created = [r for r in store.recent(100) if r["status"] == "created"]
        if created:
            console.print("[bold cyan]=== verify (fresh profile) ===[/bold cyan]")
            row = created[0]
            factory = BrowserFactory(cfg, headless=True)
            behavior = BehaviorConfig.from_cfg(cfg.get("behavior", {}))
            # 换设备登录：全新 seed = 全新 profile，不带注册时的 cookie
            fp2 = FingerprintProfile.from_seed(
                f"verify-{row['profile_seed']}", "windows", "UTC", "en-US"
            )
            with factory.launch(fp2, None, engine=args.engine) as sess:
                verifier = AccountVerifier(
                    sess.page, Humanizer(sess.page, behavior),
                    lambda m: console.print(f"  {m}"),
                    login_url=cfg["runtime"]["mock_url"] + "/login",
                )
                verify_res = verifier.run(row["email"], row["password"])
            store.set_verify(row["id"], verify_res.status, verify_res.detail)

    finally:
        srv.shutdown()

    elapsed = time.time() - t0

    # ---------- 断言 ----------
    rows = store.recent(limit=100)
    created = [r for r in rows if r["status"] == "created"]

    t = Table(title=f"e2e result ({elapsed:.1f}s)", show_header=True)
    for c in ("id", "email", "phone", "status", "verify", "last_step"):
        t.add_column(c, overflow="fold")
    for r in rows:
        t.add_row(str(r["id"]), r["email"] or "-", r["phone"] or "-",
                  r["status"], r.get("verify_status") or "-", r["last_step"] or "-")
    console.print(t)

    checks: list[tuple[str, bool, str]] = [
        ("账号数", len(created) == args.accounts, f"{len(created)}/{args.accounts}"),
        ("全部成功", all(o.ok for o in outcomes), ",".join(o.code for o in outcomes)),
        ("邮箱回填", all(r["email"] and r["email"].endswith("@gmail.com") for r in created),
         ",".join(r["email"] or "-" for r in created)),
        ("号码已记录", all(r["phone"] for r in created),
         ",".join(r["phone"] or "-" for r in created)),
        # 第一个账号的第一个号是脏号(9999)，换号后应为 1002 —— 证明换号分支真的走到了
        ("脏号已轮换", bool(created) and "9999" not in (created[-1]["phone"] or ""),
         created[-1]["phone"] if created else "-"),
        ("存活校验", bool(verify_res and verify_res.ok),
         verify_res.status if verify_res else "not run"),
    ]

    exp = store.export(cfg["storage"]["export_dir"], "csv")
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
