"""
google-reg-bot 入口（完整版）
=============================

    python main.py doctor                          # 环境自检
    python main.py run --count 20 --concurrency 3
    python main.py resume                          # 续跑未完成的账号
    python main.py export --format csv
    python main.py status

批量跑真正的难点不在"单个账号能不能注册"，而在**失败之后怎么办**：

  * 指纹/IP 被标记（blocked）→ 同一个 seed 重试等于自杀，必须换 seed（连带换 IP）
  * 号码脏（phone_rejected）→ 换 IP 反而更可疑，只换号码，同会话继续
  * DOM 改版（selector_lost）→ 重试一万次也没用，直接停下，别烧号码

所以每次失败都带一个 code，worker 按 `RETRY_ACTION` 表决定"rotate seed / keep seed / 停"。
"""

from __future__ import annotations

import argparse
import os
import queue
import random
import sys
import threading
import time

# 管道输出时 rich 会用平台默认编码（Windows 中文环境是 cp936），
# 任何不在 GBK 里的字符都会 UnicodeEncodeError 打断整批注册。
# 在任何 Console 创建之前把流切到 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import yaml
from rich.console import Console
from rich.table import Table

from core import warmer
from core.browser import BrowserFactory
from core.captcha import CaptchaConfig
from core.fingerprint import FingerprintProfile
from core.humanize import BehaviorConfig, Humanizer
from core.proxy import ProxyPool, locale_for, pick_country
from core.registrar import FailCode, Identity, Registrar, generate_identity
from core.sms import NumberLedger, build_provider
from core.store import AccountRecord, AccountStore
from core.verify import STATUS_OK as VERIFY_OK
from core.verify import AccountVerifier

console = Console(force_terminal=True)

# 失败码 → (处置, 冷却秒)
#   rotate = 换 seed（连带换 profile 目录与出口 IP）
#   keep   = 保持会话，只换号码
#   None   = 不可恢复，停止整批
RETRY_ACTION: dict[str, tuple[Optional[str], int]] = {
    FailCode.BLOCKED:        ("rotate", 30),
    FailCode.CAPTCHA:        ("rotate", 20),
    FailCode.CROSSFLOW:      ("rotate", 25),
    FailCode.PHONE_REJECTED: ("keep", 8),
    FailCode.SMS_TIMEOUT:    ("keep", 8),
    FailCode.CODE_WRONG:     ("keep", 8),
    FailCode.IP_QUALITY:     ("rotate", 40),
    FailCode.NAV:            ("rotate", 12),
    FailCode.FLOW:           ("rotate", 6),
    FailCode.UNKNOWN:        ("rotate", 6),
    FailCode.USERNAME:       ("rotate", 5),
    FailCode.SELECTOR:       (None, 0),
    "ip_quota":              (None, 0),
    "velocity":              (None, 0),
}


ENV_PROXY = "GOOGLE_REG_BOT_PROXY"
ENV_SMS_KEY = "GOOGLE_REG_BOT_SMS_KEY"


def load_config(path: str = "config.yaml") -> dict:
    """
    配置加载。三件事：

    1. 首次运行没有 config.yaml 时，从 config.example.yaml 生成一份，
       避免用户一上来就撞 "config not found"。
    2. 凭据可以被环境变量覆盖（CI/容器里不用把密钥写进文件）。
    3. config.yaml 是 git-ignored 的，example 里只有占位符。
    """
    p = Path(path)
    example = p.with_name("config.example.yaml")

    if not p.exists() and example.exists():
        p.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        console.print(
            f"[yellow]已从 {example.name} 生成 {p.name}[/yellow] —— 填入真实代理与接码凭据后再运行"
        )

    if not p.exists():
        console.print(f"[red]config not found: {path}[/red]")
        sys.exit(1)

    with p.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    env_proxy = os.environ.get(ENV_PROXY)
    if env_proxy:
        cfg.setdefault("proxy", {})
        cfg["proxy"]["gateway"] = env_proxy
        cfg["proxy"]["enabled"] = True

    env_key = os.environ.get(ENV_SMS_KEY)
    if env_key:
        cfg.setdefault("sms", {})
        cfg["sms"]["api_key"] = env_key

    return cfg


@dataclass
class Outcome:
    ok: bool
    code: str = "ok"
    email: str = ""
    acc_id: int = 0
    steps: list[str] = field(default_factory=list)

    @property
    def rotate(self) -> bool:
        return RETRY_ACTION.get(self.code, (None, 0))[0] == "rotate"

    @property
    def retryable(self) -> bool:
        return RETRY_ACTION.get(self.code, (None, 0))[0] is not None


class VelocityGuard:
    """全局速率闸门；用数据库里的真实成功数做依据，不是内存计数器"""

    def __init__(self, cfg: dict, store: AccountStore):
        self.cfg = cfg
        self.store = store
        self._lock = threading.Lock()
        self.stopped = False

    def acquire(self) -> bool:
        with self._lock:
            if self.stopped:
                return False
            per_hour = int(self.cfg.get("max_global_per_hour", 20))
            per_day = int(self.cfg.get("max_global_per_day", 120))
            if self.store.count_created_since(1) >= per_hour:
                self.stopped = True
                return False
            if self.store.count_created_since(24) >= per_day:
                self.stopped = True
                return False
            return True

    def stop(self) -> None:
        with self._lock:
            self.stopped = True

    def sleep_between(self) -> None:
        lo, hi = self.cfg.get("jitter_s", [8, 40])
        time.sleep(random.uniform(float(lo), float(hi)))


class AccountWorker:
    def __init__(self, wid: int, cfg: dict, store: AccountStore,
                 proxies: ProxyPool, guard: VelocityGuard,
                 engine: str, headless: bool, counters=None):
        self.wid = wid
        self.cfg = cfg
        self.store = store
        self.proxies = proxies
        self.guard = guard
        self.engine = engine
        self.headless = headless
        self.factory = BrowserFactory(cfg, headless=headless)
        # build_provider 会把单平台也包进 router：号码段账本始终生效，
        # 脏段在提交前就被拦下，而不是等 Google 拒一次才知道。
        self.sms = build_provider(cfg["sms"], cfg["storage"]["db_path"])
        self.behavior = BehaviorConfig.from_cfg(cfg.get("behavior", {}))
        self.captcha_cfg = CaptchaConfig.from_cfg(cfg.get("captcha", {}))
        self.hist = cfg.get("history", {}) or {}

    # ------------------------------------------------------------------
    def _log(self, msg: str) -> None:
        console.print(f"  [dim]w{self.wid}[/dim] {msg}")

    @staticmethod
    def _hint(rec: AccountRecord) -> str:
        if rec.email and "@" in rec.email:
            return rec.email.split("@")[0]
        rnd = random.Random(rec.profile_seed)
        return f"{rec.first_name.lower()}.{rec.last_name.lower()}{rnd.randint(100, 999)}"

    def _signup_url(self) -> str:
        """target=google → 空串（Registrar 用真实地址）；target=mock → 本地仿真服务"""
        rt = self.cfg.get("runtime", {})
        if rt.get("target", "google") == "mock":
            base = rt.get("mock_url", "http://127.0.0.1:8765").rstrip("/")
            return f"{base}/signup"
        return ""

    def _new_record(self) -> AccountRecord:
        seed = f"acct-{int(time.time())}-{self.wid}-{random.getrandbits(32):08x}"
        country, locale = pick_country(self.cfg.get("proxy", {}), seed)
        ident = generate_identity(locale, seed)
        return AccountRecord(
            first_name=ident.first_name, last_name=ident.last_name,
            birthday=ident.birthday, gender=ident.gender, password=ident.password,
            country=country, locale=locale, profile_seed=seed,
            status="pending", engine=self.engine,
        )

    # ------------------------------------------------------------------
    def run_task(self, rec: Optional[AccountRecord]) -> Outcome:
        retries = int(self.cfg["runtime"].get("retry_per_account", 2))
        attempt = 0
        last = Outcome(False, FailCode.UNKNOWN)

        while attempt <= retries:
            attempt += 1
            if not self.guard.acquire():
                return Outcome(False, "velocity")

            out = self._attempt(rec, fresh=(attempt > 1 and rec is not None))
            if out.ok:
                return out

            last = out
            action, cooldown = RETRY_ACTION.get(out.code, (None, 0))
            if action is None:
                self._log(f"[red]stop: {out.code}[/red] — 不可恢复")
                return out

            if not out.rotate:
                # 号码类失败：保留同一会话/同一身份，只换号码
                self._log(f"[yellow]{out.code}[/yellow] → 换号码重试 ({attempt}/{retries + 1})")
            else:
                self._log(f"[yellow]{out.code}[/yellow] → 换指纹换 IP 重试 ({attempt}/{retries + 1})")
                if rec is not None:
                    rec.profile_seed = f"acct-{int(time.time())}-{self.wid}-{random.getrandbits(32):08x}"
                    rec.status = "pending"

            time.sleep(cooldown + random.uniform(0, 6))

        return last

    # ------------------------------------------------------------------
    def _attempt(self, rec: Optional[AccountRecord], fresh: bool = False) -> Outcome:
        is_new = rec is None
        if is_new:
            rec = self._new_record()

        seed = rec.profile_seed

        # 第一遍：只为拿到 profile_id（代理粘性会话由它派生）
        base_locale = rec.locale or "en-US"
        fp0 = FingerprintProfile.from_seed(seed, "windows", "UTC", base_locale)
        ep = self.proxies.build(fp0.profile_id)
        ep = self.proxies.resolve_geo(ep)

        country = ep.country or rec.country or "US"
        locale = locale_for(country)

        # IP 日配额：同一出口 IP 一天最多 N 个
        max_per_ip = int(self.cfg.get("proxy", {}).get("max_per_ip_per_day", 1))
        used = self.store.count_ip_since(ep.raw_ip, 24, exclude_id=rec.id)
        if used >= max_per_ip:
            self._log(f"[yellow]IP {ep.raw_ip} 今日已用 {used}，跳过[/yellow]")
            return Outcome(False, "ip_quota")

        # IP 质量闸门：机房段/被标记的出口在花掉一个号码之前就拦掉。
        # 放在这里而不是启动浏览器之后——此时还没有消耗号码，也没有留下 profile。
        if not ep.usable and self.cfg.get("proxy", {}).get("enabled"):
            self._log(
                f"[red]IP 不可用[/red] {ep.raw_ip or 'none'} "
                f"{ep.quality}: {ep.quality_note}"
            )
            if not self.cfg.get("proxy", {}).get("allow_bad_ip"):
                return Outcome(False, FailCode.IP_QUALITY)

        # 第二遍：时区/语言对齐真实出口 IP
        fp = FingerprintProfile.from_seed(seed, "windows", ep.timezone or "UTC", locale)
        fp.timezone = ep.timezone or fp.timezone

        # 落库
        if is_new:
            rec.country, rec.locale = country, locale
            rec.profile_id = fp.profile_id
            rec.proxy_session, rec.proxy_ip = ep.session_id, ep.raw_ip
            rec.engine = self.engine
            self.store.insert(rec)
        else:
            self.store.bump_attempts(rec.id)
            self.store.update(
                rec.id, status="registering", country=country, locale=locale,
                profile_id=fp.profile_id, proxy_session=ep.session_id,
                proxy_ip=ep.raw_ip, engine=self.engine,
            )

        acc_id = rec.id
        ident = Identity(rec.first_name, rec.last_name, rec.birthday,
                         rec.gender, rec.password, self._hint(rec))

        self._log(
            f"[cyan]>>#{acc_id}[/cyan] {ep.raw_ip or 'direct'} [{country}/{locale}]"
        )

        try:
            with self.factory.launch(fp, ep, engine=self.engine, fresh=fresh) as sess:
                # 真实时区由 camoufox 的 geoip 按出口 IP 设定。
                # 启动前那行日志里的 tz 只是预测值，这里回填真实值再报一次。
                try:
                    fp.timezone = sess.page.evaluate(
                        "Intl.DateTimeFormat().resolvedOptions().timeZone"
                    )
                    self._log(
                        f"  tz={fp.timezone} "
                        f"lang={sess.page.evaluate('navigator.language')}"
                    )
                except Exception:
                    pass

                # 历史层：新 profile 先养一下再注册
                if self.hist.get("warm", True):
                    pdir = self.factory.profile_dir(fp)
                    need = int(self.hist.get("min_warm_sessions", 2))
                    if warmer.needs_warm(pdir, need):
                        self._log("warming profile…")
                        warmer.warm(
                            sess.page, Humanizer(sess.page, self.behavior), pdir,
                            locale=locale,
                            minutes=float(self.hist.get("warm_minutes", 2.0)),
                            log=self._log,
                        )

                h = Humanizer(sess.page, self.behavior)
                reg = Registrar(
                    sess.page, h, self.sms, self.captcha_cfg, country,
                    max_steps=int(self.cfg["runtime"].get("max_steps", 30)),
                    signup_url=self._signup_url(),
                    crossflow_wait_s=int(self.cfg["runtime"].get("crossflow_wait_s", 0)),
                    log=self._log,
                )
                result = reg.run(ident, locale=locale)

            return self._persist(acc_id, rec, result, ep)

        except Exception as exc:
            self.store.mark(acc_id, "failed", f"{exc.__class__.__name__}: {str(exc)[:120]}")
            self._log(f"[red]exception[/red] {exc}")
            return Outcome(False, FailCode.UNKNOWN, acc_id=acc_id)

    # ------------------------------------------------------------------
    def _persist(self, acc_id: int, rec: AccountRecord, result, ep) -> Outcome:
        step = result.steps[-1] if result.steps else ""

        if result.ok:
            email = result.email
            if email and not self.store.set_email(acc_id, email):
                # 邮箱重复：说明这个名字的 Gmail 已经存在，等同于用户名冲突
                self.store.mark(acc_id, "failed", "duplicate_email", step)
                return Outcome(False, FailCode.USERNAME, acc_id=acc_id, steps=result.steps)

            self.store.update(
                acc_id, status="created", phone=result.phone, fail_reason="", last_step=step
            )
            self.proxies.consume(ep)
            console.print(f"[green][OK] created[/green] {email or '(no email)'}  "
                          f"phone={result.phone}  id={acc_id}")
            return Outcome(True, "ok", email=email, acc_id=acc_id, steps=result.steps)

        status = "blocked" if result.code in (FailCode.BLOCKED, FailCode.CAPTCHA) else "failed"
        self.store.mark(acc_id, status, result.reason, step)
        console.print(f"[red][X] {status}[/red] {result.reason}  id={acc_id}")
        return Outcome(False, result.code, acc_id=acc_id, steps=result.steps)


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------
def _spawn_workers(cfg, store, proxies, guard, engine, headless, n) -> list[AccountWorker]:
    return [
        AccountWorker(i, cfg, store, proxies, guard, engine, headless)
        for i in range(n)
    ]


def cmd_run(cfg: dict, args) -> None:
    store = AccountStore(cfg["storage"]["db_path"])
    proxies = ProxyPool(cfg.get("proxy", {}))
    guard = VelocityGuard(cfg.get("velocity", {}), store)

    # 启动前校验代理：占位符/缺端口不该变成深层 urlparse 异常
    if cfg.get("proxy", {}).get("enabled"):
        probe_ep = proxies.build("preflight")
        if not probe_ep.valid:
            console.print(
                "[red]proxy.gateway 不可用[/red] —— 需要形如 "
                "[cyan]http://user:pass@host:port[/cyan]，当前: "
                f"{str(cfg['proxy'].get('gateway'))[:50]}"
            )
            sys.exit(2)

    engine = args.engine or cfg["runtime"].get("engine", "camoufox")
    headless = args.headless if args.headless is not None else cfg["runtime"].get("headless", False)
    concurrency = args.concurrency or int(cfg["runtime"].get("concurrency", 2))
    cooldown = float(cfg["runtime"].get("account_cooldown_s", 30))

    # 任务队列：None = 新账号；AccountRecord = 续跑
    q: "queue.Queue[Optional[AccountRecord]]" = queue.Queue()
    if args.resume:
        recs = store.resumable(limit=args.count if args.count > 0 else 500)
        for r in recs:
            q.put(r)
        console.print(f"[bold]resume: {len(recs)} 个未完成账号[/bold]")
    else:
        for _ in range(args.count):
            q.put(None)

    total = q.qsize()
    if total == 0:
        console.print("[yellow]没有任务[/yellow]")
        return

    console.print(
        f"[bold]target={total} concurrency={concurrency} engine={engine} "
        f"headless={headless} warm={cfg.get('history', {}).get('warm', True)}[/bold]"
    )

    lock = threading.Lock()
    stat = {"ok": 0, "fail": 0, "abandoned": 0}
    stop = threading.Event()

    def bump(key: str) -> None:
        with lock:
            stat[key] += 1

    def worker(w: AccountWorker):
        while not stop.is_set():
            try:
                task = q.get_nowait()
            except queue.Empty:
                return
            try:
                out = w.run_task(task)
            except Exception as exc:
                console.print(f"[red]worker crash[/red] {exc}")
                bump("fail")
                continue

            if out.ok:
                bump("ok")
            elif out.code in ("velocity", "ip_quota"):
                console.print("[yellow]全局闸门关闭，停止派发[/yellow]")
                guard.stop()
                stop.set()
            elif not out.retryable:
                # selector_lost 之类：继续跑只会白烧号码
                console.print("[red]遇到不可恢复错误，停止整批[/red]")
                stop.set()
                bump("fail")
            else:
                bump("fail")

            try:
                q.task_done()
            except ValueError:
                pass

            if not stop.is_set():
                guard.sleep_between()
                time.sleep(cooldown)

    workers = _spawn_workers(cfg, store, proxies, guard, engine, headless, concurrency)
    threads = [threading.Thread(target=worker, args=(w,), daemon=True) for w in workers]
    t0 = time.time()
    for t in threads:
        t.start()
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        stop.set()
        guard.stop()
        console.print("[yellow]中断，已保存状态[/yellow]")

    elapsed = time.time() - t0
    _report(store, stat, elapsed)

    if stat["ok"]:
        path = store.export(cfg["storage"]["export_dir"],
                            cfg["storage"].get("export_format", "csv"))
        console.print(f"[green]exported → {path}[/green]")


def _report(store: AccountStore, stat: dict, elapsed: float) -> None:
    s = store.stats()
    t = Table(title=f"本批结果 ({elapsed / 60:.1f} min)", show_header=True)
    t.add_column("metric")
    t.add_column("value", justify="right")
    for k in ("ok", "fail"):
        t.add_row(k, str(stat.get(k, 0)))
    t.add_row("created (total)", str(s.get("created", 0)))
    t.add_row("blocked (total)", str(s.get("blocked", 0)))
    t.add_row("failed (total)", str(s.get("failed", 0)))
    rate = stat["ok"] / max(1, stat["ok"] + stat["fail"]) * 100
    t.add_row("success rate", f"{rate:.0f}%")
    console.print(t)


def cmd_resume(cfg: dict, args) -> None:
    args.resume = True
    args.count = args.count or 0
    cmd_run(cfg, args)


def cmd_export(cfg: dict, args) -> None:
    store = AccountStore(cfg["storage"]["db_path"])
    path = store.export(args.dir or cfg["storage"]["export_dir"], args.format,
                        only_created=not args.all)
    console.print(f"[green]exported → {path}[/green]")


def cmd_list(cfg: dict, args) -> None:
    store = AccountStore(cfg["storage"]["db_path"])
    rows = store.recent(limit=args.limit, status=args.status)
    t = Table(show_header=True, header_style="bold")
    for col in ("id", "email", "country", "status", "attempts", "last_step",
                "proxy_ip", "fail_reason"):
        t.add_column(col, overflow="fold")
    for r in rows:
        t.add_row(
            str(r["id"]), r["email"] or "-", r["country"] or "-", r["status"] or "-",
            str(r["attempts"]), r["last_step"] or "-", r["proxy_ip"] or "-",
            (r["fail_reason"] or "")[:40],
        )
    console.print(t)


def cmd_status(cfg: dict, args) -> None:
    store = AccountStore(cfg["storage"]["db_path"])
    s = store.stats()
    console.print(f"[bold]1h created:[/bold] {store.count_created_since(1)}")
    console.print(f"[bold]24h created:[/bold] {store.count_created_since(24)}")
    console.print(f"[bold]by status:[/bold] {s}")
    console.print(f"[bold]limits:[/bold] {cfg.get('velocity')}")


def cmd_verify(cfg: dict, args) -> None:
    """
    登录校验：注册成功 ≠ 账号活着。Google 对新号的处置是延迟的，
    24–72 小时后才可能要求补手机号或被限制登录。批量跑完必须回验。
    """
    store = AccountStore(cfg["storage"]["db_path"])
    proxies = ProxyPool(cfg.get("proxy", {}))
    recs = store.need_verify(limit=args.limit, recheck=args.recheck)
    if not recs:
        console.print("[yellow]没有待校验账号（先 run，或用 --recheck 重查 error）[/yellow]")
        return

    engine = args.engine or cfg["runtime"].get("engine", "camoufox")
    headless = args.headless if args.headless is not None else cfg["runtime"].get("headless", False)
    factory = BrowserFactory(cfg, headless=headless)
    behavior = BehaviorConfig.from_cfg(cfg.get("behavior", {}))

    console.print(f"[bold]verify {len(recs)} 个账号  engine={engine}[/bold]")
    counts: dict[str, int] = {}

    for rec in recs:
        if not rec.email:
            store.set_verify(rec.id, "error", "no email")
            counts["error"] = counts.get("error", 0) + 1
            continue

        # 复用注册时的 profile（同一个 seed = 同一份 cookie/指纹），
        # 换新身份去登录反而更像盗号。
        fp = FingerprintProfile.from_seed(
            rec.profile_seed or f"acct-{rec.id}", "windows", "UTC", rec.locale or "en-US"
        )
        ep = proxies.build(fp.profile_id)
        if cfg.get("proxy", {}).get("enabled") and ep.valid:
            ep = proxies.resolve_geo(ep)

        console.print(f"[cyan]#{rec.id}[/cyan] {rec.email}")
        try:
            with factory.launch(fp, ep, engine=engine) as sess:
                h = Humanizer(sess.page, behavior)
                res = AccountVerifier(
                    sess.page, h, lambda m: console.print(f"  {m}")
                ).run(rec.email, rec.password)

            store.set_verify(rec.id, res.status, res.detail)
            counts[res.status] = counts.get(res.status, 0) + 1
            color = "green" if res.status == VERIFY_OK else "red"
            console.print(f"  → [{color}]{res.status}[/{color}] {res.detail}")
        except Exception as exc:
            store.set_verify(rec.id, "error", f"{exc.__class__.__name__}: {str(exc)[:80]}")
            counts["error"] = counts.get("error", 0) + 1
            console.print(f"  → [red]error[/red] {exc}")

    t = Table(title="verify 结果", show_header=True)
    t.add_column("status")
    t.add_column("count", justify="right")
    for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
        t.add_row(k, str(v))
    console.print(t)


def cmd_stats(cfg: dict, args) -> None:
    store = AccountStore(cfg["storage"]["db_path"])

    t1 = Table(title="注册状态", show_header=True)
    t1.add_column("status")
    t1.add_column("count", justify="right")
    for k, v in sorted(store.stats().items(), key=lambda kv: -kv[1]):
        t1.add_row(k, str(v))
    console.print(t1)

    t2 = Table(title="存活校验", show_header=True)
    t2.add_column("verify_status")
    t2.add_column("count", justify="right")
    for k, v in sorted(store.verify_stats().items(), key=lambda kv: -kv[1]):
        t2.add_row(k, str(v))
    console.print(t2)

    ledger = NumberLedger(cfg["storage"]["db_path"])
    rows = ledger.top(10)
    ledger.close()
    if rows:
        t3 = Table(title="号段账本 top10（成功率低的段会被拉黑）", show_header=True)
        for c in ("prefix", "attempts", "ok", "rate", "streak_fail"):
            t3.add_column(c, justify="right" if c != "prefix" else "left")
        for r in rows:
            color = "green" if r["rate"] >= 0.5 else "red"
            t3.add_row(
                r["prefix"], str(r["attempts"]), str(r["ok"]),
                f"[{color}]{r['rate']:.0%}[/{color}]", str(r["streak_fail"]),
            )
        console.print(t3)


def cmd_android(cfg: dict, args) -> None:
    """
    Android 通道：走 GMS 账号管理器建号（设备信任替代手机号的理论路径）。

    实测在通用模拟器上会停在手机验证门（没有 Skip），所以设计成**半自动**：
    机器把姓名/生日/用户名/密码全填完，到验证门停下，把邮箱+密码交给你，
    你在可信真机上补完最后一步即可。
    """
    from core.android import ADB, STEP_PHONE_REQUIRED, GMSRegistrar, run_batch

    store = AccountStore(cfg["storage"]["db_path"])
    serials = [s.strip() for s in (args.serials or args.serial or "").split(",") if s.strip()]
    if not serials:
        try:
            serials = ADB(adb_path=args.adb or "adb").devices()
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]adb 不可用: {exc}[/red]")
            sys.exit(2)
    if not serials:
        console.print("[red]没有在线设备[/red]（adb devices 为空）")
        sys.exit(2)

    console.print(f"[bold]android 建号[/bold] devices={serials} count={args.count}")

    if args.count <= 1:
        adb = ADB(serial=serials[0], adb_path=args.adb or "adb")
        reg = GMSRegistrar(adb, console.print, dump_on_fail=args.screenshot,
                           fast=args.fast, pace=args.pace,
                           verify_wait_s=args.verify_wait)
        seed = f"android-{int(time.time())}"
        ident = generate_identity("en-US", seed)
        ok, detail = reg.preflight()
        console.print(f"preflight: {'PASS' if ok else 'FAIL'} — {detail}")
        if not ok:
            sys.exit(2)
        result = reg.run(
            args.first or ident.first_name, args.last or ident.last_name,
            args.password or ident.password, year=args.year, month=args.month,
            day=args.day, gender=args.gender, username_hint=args.username or "",
        )
        _record_android(store, result, args, seed)
    else:
        items = run_batch(serials, args.count, adb_path=args.adb or "adb",
                          log=console.print, first=args.first, last=args.last,
                          password=args.password, year=args.year, month=args.month,
                          day=args.day, gender=args.gender, fast=args.fast, pace=args.pace,
                          verify_wait_s=args.verify_wait)
        pending = []
        for it in items:
            if it.result is None:
                console.print(f"  [#{it.index}] [red]异常[/red] {it.error}")
                continue
            _record_android(store, it.result, args, f"android-{it.index}")
            if it.result.code == STEP_PHONE_REQUIRED:
                pending.append(it.result)
        console.print(f"\n[bold]批量完成[/bold] {len(items)} 个，待扫脸 {len(pending)} 个")
        for r in pending:
            console.print(f"  {r.email:38s} {r.password}")

    if args.screenshot:
        console.print(f"  截图: {args.screenshot}")


def _record_android(store, result, args, seed: str) -> None:
    from core.android import STEP_PHONE_REQUIRED

    if result.ok:
        status = "created"
    elif result.code == STEP_PHONE_REQUIRED:
        status = "phone_required"
    else:
        status = "failed"
    rec = AccountRecord(
        first_name=args.first or "Android", last_name=args.last or "User",
        birthday=f"{args.year}-05-12", gender=args.gender,
        password=result.password, country="ANDROID", locale="en-US",
        profile_seed=seed, profile_id=seed, email=result.email or "",
        status=status, fail_reason=result.reason if not result.ok else "",
        engine="android",
    )
    acc_id = store.insert(rec)
    if result.ok:
        mark = "[green]OK[/green]"
    elif result.code == STEP_PHONE_REQUIRED:
        mark = "[yellow]待扫脸[/yellow]"
    else:
        mark = f"[red]{result.code}[/red]"
    console.print(f"  #{acc_id} {mark} {result.email or '(无邮箱)'} {result.detail}")


def cmd_doctor(cfg: dict, args) -> None:
    ok = True
    rows: list[tuple[str, str, str]] = []

    def add(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        rows.append((name, "PASS" if good else "FAIL", detail))

    add("python", sys.version_info >= (3, 10), sys.version.split()[0])

    for mod in ("playwright", "yaml", "requests"):
        try:
            __import__(mod)
            add(f"dep:{mod}", True)
        except ImportError:
            add(f"dep:{mod}", False, "pip install -r requirements.txt")

    try:
        import camoufox  # noqa: F401
        add("dep:camoufox", True)
    except ImportError:
        add("dep:camoufox", False, "pip install 'camoufox[geoip]'")

    engine = cfg["runtime"].get("engine", "camoufox")
    if engine == "camoufox":
        try:
            from camoufox.sync_api import Camoufox  # noqa: F401
            add("engine:camoufox", True, "无需额外下载")
        except Exception:
            add("engine:camoufox", False, "python -m camoufox fetch")

    pcfg = cfg.get("proxy", {})
    if pcfg.get("enabled"):
        pl = ProxyPool(pcfg)
        ep = pl.audit("doctor-probe")
        add("proxy", bool(ep.raw_ip), f"{ep.raw_ip or 'none'} {ep.country} {ep.timezone}")
        # 质量单列一行：连得上 ≠ 能用。机房段同样连得上。
        if ep.raw_ip:
            note = ep.quality_note + (f" | {ep.isp}" if ep.isp else "")
            add(f"proxy:quality[{ep.quality}]", ep.usable, note[:90])
        else:
            add("proxy:quality", False, "出口 IP 未知，无法判定")
    else:
        add("proxy", True, "disabled（不推荐用于批量）")

    sms_cfg = cfg.get("sms", {})
    key = sms_cfg.get("api_key", "")
    add("sms:key", bool(key) and "YOUR_" not in key, "占位符未替换" if "YOUR_" in key else "")

    try:
        st = AccountStore(cfg["storage"]["db_path"])
        add("db", True, str(st.path))
        st.close()
    except Exception as exc:
        add("db", False, str(exc)[:60])

    t = Table(title="doctor", show_header=True)
    t.add_column("check")
    t.add_column("result")
    t.add_column("detail", overflow="fold")
    for r in rows:
        color = "green" if r[1] == "PASS" else "red"
        t.add_row(r[0], f"[{color}]{r[1]}[/{color}]", r[2])
    console.print(t)
    if not ok:
        sys.exit(1)


def cmd_materials(cfg: dict, args) -> None:
    """
    买之前预检：回答"这批物料现在值不值得花钱"。

    为什么单独一条命令：号码是唯一**取号即扣费、不可退**的支出，
    而 IP 质量、库存、价格都可以在花钱前问出来。doctor 验的是环境，
    这里验的是物料——两者都过才该按 run。
    """
    from core.sms import build_provider, country_id_for

    pcfg = cfg.get("proxy", {})
    scfg = cfg.get("sms", {})
    country = (args.country or (pcfg.get("country_pool") or ["US"])[0]).upper()
    service = args.service or scfg.get("service_code", "go")
    max_price = float(scfg.get("max_price", 2.0))
    blocking: list[str] = []

    # ---------------- 1. 出口 IP 质量 ----------------
    ip_rows: list[tuple[str, str, str, str, str]] = []
    if pcfg.get("enabled") and pcfg.get("gateway"):
        pl = ProxyPool(pcfg)
        for i in range(max(1, int(args.ip_samples))):
            ep = pl.audit(f"materials-{i}")
            ip_rows.append((ep.raw_ip or "none", ep.country or "-",
                            ep.quality or "unknown", ep.isp or ep.org or "-",
                            ep.quality_note or ""))
            if not ep.usable:
                blocking.append(f"IP {ep.raw_ip or '?'} = {ep.quality}")
    else:
        # 仿真链路本来就不走代理；真实目标没有代理则是硬阻塞
        if cfg.get("runtime", {}).get("target") == "mock":
            note = "仿真目标，不校验代理"
        else:
            note = "代理未启用或 gateway 为空"
            blocking.append(note)
        ip_rows.append(("-", "-", "skip", "-", note))

    t1 = Table(title=f"出口 IP 质量（抽样 {len(ip_rows) or 1}）", show_header=True)
    for c in ("ip", "country", "quality", "isp/org", "note"):
        t1.add_column(c, overflow="fold")
    if ip_rows:
        for r in ip_rows:
            color = "green" if r[2] == "ok" else "red"
            t1.add_row(r[0], r[1], f"[{color}]{r[2]}[/{color}]", r[3], r[4][:70])
    else:
        t1.add_row("-", "-", "[red]skip[/red]", "-", "代理未启用")
    console.print(t1)

    # ---------------- 2. 号源库存与价格 ----------------
    quote: dict = {"rows": [], "note": ""}
    key = str(scfg.get("api_key", ""))
    if scfg.get("provider") == "mock":
        quote = {"rows": [{"provider": "mock", "price": 0.0, "count": 9999}],
                 "note": "仿真 provider，价格无意义"}
    elif key and "YOUR_" not in key:
        try:
            prov = build_provider(scfg, cfg.get("storage", {}).get("db_path", ""))
            quote = prov.quote(country_id_for(country), service)
        except Exception as exc:
            quote = {"rows": [], "note": f"{exc.__class__.__name__}: {str(exc)[:110]}"}
    else:
        quote = {"rows": [], "note": "api_key 仍是占位符，无法查库存与价格"}

    t2 = Table(title=f"号源报价（{country}/{service}，单号上限 {max_price:.2f}）",
               show_header=True)
    for c in ("provider", "price", "stock", "verdict"):
        t2.add_column(c)
    if quote.get("rows"):
        for r in quote["rows"]:
            try:
                price = float(r.get("price", 0))
                cnt = int(r.get("count", 0))
            except (TypeError, ValueError):
                price, cnt = 0.0, 0
            good = price <= max_price and cnt > 0
            if not good:
                blocking.append(f"{r.get('provider')} 报价 {price:.2f} / 库存 {cnt}")
            t2.add_row(str(r.get("provider")), f"{price:.2f}", str(cnt),
                       "[green]可买[/green]" if good else "[red]超限或缺货[/red]")
    else:
        t2.add_row("-", "-", "-", "[yellow]查不到[/yellow]")
        blocking.append(f"号源价查不到：{quote.get('note') or 'unknown'}")
    console.print(t2)
    if quote.get("note"):
        console.print(f"  [dim]note: {quote['note']}[/dim]")

    # ---------------- 3. 结论 ----------------
    t3 = Table(title="materials", show_header=True)
    t3.add_column("blocking")
    if blocking:
        for b in blocking:
            t3.add_row(f"[red]{b}[/red]")
        console.print(t3)
        console.print("[red]结论：先修物料再跑 —— 现在开跑等于拿号码钱试错[/red]")
        sys.exit(1)

    console.print("[green]结论：物料可用，可以按 run 开跑[/green]")


def main() -> None:
    ap = argparse.ArgumentParser("google-reg-bot")
    ap.add_argument("-c", "--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="批量注册")
    p_run.add_argument("--count", type=int, default=1)
    p_run.add_argument("--concurrency", type=int, default=None)
    p_run.add_argument("--engine", choices=["camoufox", "playwright"], default=None)
    p_run.add_argument("--headless", action="store_true", default=None)
    p_run.add_argument("--no-headless", dest="headless", action="store_false")
    p_run.add_argument("--resume", action="store_true", help="续跑未完成账号")

    p_res = sub.add_parser("resume", help="续跑未完成账号")
    p_res.add_argument("--count", type=int, default=0, help="0 = 全部")
    p_res.add_argument("--concurrency", type=int, default=None)
    p_res.add_argument("--engine", choices=["camoufox", "playwright"], default=None)
    p_res.add_argument("--headless", action="store_true", default=None)
    p_res.add_argument("--no-headless", dest="headless", action="store_false")

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--format", choices=["csv", "json"], default="csv")
    p_exp.add_argument("--dir", default=None)
    p_exp.add_argument("--all", action="store_true", help="包含未成功的账号")

    p_ls = sub.add_parser("list")
    p_ls.add_argument("--status", default=None)
    p_ls.add_argument("--limit", type=int, default=30)

    p_ver = sub.add_parser("verify", help="登录校验已注册账号的存活状态")
    p_ver.add_argument("--limit", type=int, default=200)
    p_ver.add_argument("--recheck", action="store_true", help="连上次 error 的也重查")
    p_ver.add_argument("--engine", choices=["camoufox", "playwright"], default=None)
    p_ver.add_argument("--headless", action="store_true", default=None)
    p_ver.add_argument("--no-headless", dest="headless", action="store_false")

    p_and = sub.add_parser("android", help="Android/GMS 通道建号（设备信任路径）")
    p_and.add_argument("--serial", default="", help="如 emulator-5556")
    p_and.add_argument("--serials", default="", help="多设备并行，逗号分隔；省略则自动发现在线设备")
    p_and.add_argument("--count", type=int, default=1, help="批量个数（>1 时多设备并行跑队列）")
    p_and.add_argument("--fast", action="store_true",
                       help="快模式：等待压到 0.8 倍（0.6 会等不到生日页，0.8 是安全上限）")
    p_and.add_argument("--pace", type=float, default=0.0,
                       help="等待倍率，0 表示按 --fast 走：1.0 稳 / 0.8 快")
    p_and.add_argument("--verify-wait", type=int, default=0,
                       help="到手机验证门后等多少秒让人完成（扫脸/补短信）；0=不等")
    p_and.add_argument("--adb", default="", help="adb 可执行文件路径")
    p_and.add_argument("--first", default="")
    p_and.add_argument("--last", default="")
    p_and.add_argument("--password", default="")
    p_and.add_argument("--username", default="")
    p_and.add_argument("--year", default="1995")
    p_and.add_argument("--month", default="May")
    p_and.add_argument("--day", default="12")
    p_and.add_argument("--gender", default="m", choices=["m", "f", "n"])
    p_and.add_argument("--screenshot", default="", help="失败时截图路径")

    sub.add_parser("stats", help="注册 + 存活 + 号段统计")
    sub.add_parser("status")
    sub.add_parser("doctor")

    p_mat = sub.add_parser("materials", help="买之前预检：IP 质量 + 号源库存/价格")
    p_mat.add_argument("--ip-samples", type=int, default=3, help="抽样几条粘性会话")
    p_mat.add_argument("--country", default=None, help="默认取 country_pool 第一个")
    p_mat.add_argument("--service", default=None, help="服务码，默认 sms.service_code")

    args = ap.parse_args()
    cfg = load_config(args.config)

    handlers: dict[str, Callable] = {
        "run": cmd_run, "resume": cmd_resume, "export": cmd_export,
        "list": cmd_list, "status": cmd_status, "doctor": cmd_doctor,
        "verify": cmd_verify, "stats": cmd_stats, "android": cmd_android,
        "materials": cmd_materials,
    }
    handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
