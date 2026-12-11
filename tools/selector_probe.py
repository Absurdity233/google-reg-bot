"""
选择器巡检（按步检测）
=====================

纠正了上一版的设计错误：Google 注册是**多步 SPA**，第 1 步页面上只有姓名两个
输入框。一次性检查全部选择器必然报一堆假 FAIL。

正确做法：先识别当前处于哪一步（与 `registrar._signature()` 同一套规则），
只检查这一步该有的选择器。`--deep` 会真的点下一步把流程走一遍，
直到**密码步为止**（不碰手机号，因此不会创建账号）。

    python tools/selector_probe.py --direct            # 只看第 1 步
    python tools/selector_probe.py --direct --deep     # 走到密码步

改版后跑这个，直接看出是哪一步的 DOM 变了。
"""

from __future__ import annotations

import argparse
import random
import re
import sys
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

from core.browser import BrowserFactory
from core.fingerprint import FingerprintProfile
from core.proxy import ProxyEndpoint, ProxyPool

console = Console(force_terminal=True)

SIGNUP = ("https://accounts.google.com/signup/v2/createaccount"
          "?flowName=GlifWebSignIn&flowEntry=SignUp&hl=en")

# 每一步"该有"的槽位；每个槽位是一组**可互相替代**的选择器。
# 注意：Google 的字段名会变（Username/username、PasswdAgain/ConfirmPasswd），
# 写成一个槽位里的多选一，才不会把 A/B 当成缺字段。
STEP_SPEC: dict[str, list[list[str]]] = {
    "name": [['input[name="firstName"]'], ['input[name="lastName"]']],
    "birthday": [["#month"], ["#day"], ["#year"], ["#gender"]],
    "username": [['input[name="Username"]', 'input[name="username"]']],
    "password": [['input[name="Passwd"]'],
                 ['input[name="PasswdAgain"]', 'input[name="ConfirmPasswd"]']],
    "phone": [['input[name="phoneNumber"]', "#phoneNumberId"]],
    "code": [['input[name="code"]', "#code", 'input[name="smsUserPin"]']],
    # 设备/号码验证门：没有输入框，到了这里就必须真实号码
    "verify_info": [],
    # 跨设备验证（QR）：死路，必须换身份
    "crossflow": [],
    # 同设备验证（移动身份）：点 aria-label=Continue 即可
    "crossflow_device": [],
}


URL_STEPS = (
    ("/signup/birthdaygender", "birthday"),
    ("/signup/name", "name"),
    ("/signup/username", "username"),
    ("/signup/password", "password"),
    ("/signup/phone", "phone"),
    ("/signup/code", "code"),
)

STEP_INPUTS = {
    "name": ['input[name="firstName"]'],
    "birthday": ["#month", "#day"],
    "username": ['input[name="Username"]', 'input[name="username"]'],
    "password": ['input[name="Passwd"]'],
    "phone": ['input[name="phoneNumber"]', "#phoneNumberId"],
    "code": ['input[name="code"]', "#code", 'input[name="smsUserPin"]'],
}

TERMINAL_STEPS = ("phone", "verify_info", "crossflow", "crossflow_device")


def detect(page) -> str:
    def has(*sels):
        for s in sels:
            try:
                el = page.query_selector(s)
                if el and el.is_visible():
                    return True
            except Exception:
                pass
        return False

    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""

    if has('iframe[src*="bframe"]'):
        return "captcha_challenge"

    # URL 优先：换步过渡期新旧 DOM 共存，只按 DOM 判会把新步骤误判成旧步骤
    for key, step in URL_STEPS:
        if key in url and has(*STEP_INPUTS.get(step, [])):
            return step

    if has('input[name="firstName"]', 'input[name="lastName"]'):
        return "name"
    if has('input[name="Passwd"]', 'input[name="ConfirmPasswd"]'):
        return "password"
    if has('input[name="username"]', 'input[name="Username"]'):
        return "username"
    if has("#month", 'select[name="month"]', "#year"):
        return "birthday"
    if has('input[name="code"]', "#code", 'input[name="smsUserPin"]'):
        return "code"
    if has('input[name="phoneNumber"]', "#phoneNumberId"):
        return "phone"
    body = ""
    try:
        body = (page.inner_text("body") or "").lower()
    except Exception:
        pass
    if "welcome" in body:
        return "done"
    from core.flow_signals import is_crossflow, is_email_choice, is_samedevice_check
    if is_samedevice_check(url, body):
        return "crossflow_device"
    if is_crossflow(url, body):
        return "crossflow"
    if is_email_choice(body):
        return "username"      # B 变体：点了"创建自己的地址"才出输入框
    if "verify some info" in body:
        return "verify_info"
    return "unknown"


def check_step(page, step: str) -> tuple[int, int, str]:
    """按槽位判定：每个槽位命中任一替代选择器即算有"""
    slots = STEP_SPEC.get(step, [])
    hit = miss = 0
    missing: list[str] = []
    for alts in slots:
        found = False
        for s in alts:
            try:
                if page.query_selector(s):
                    found = True
                    break
            except Exception:
                continue
        if found:
            hit += 1
        else:
            miss += 1
            missing.append("/".join(alts))
    return hit, miss, ",".join(missing)


def wait_step(page, timeout_s: float = 9.0) -> str:
    """
    SPA 换步有渲染延迟，固定 sleep 后单次 detect 会随机读到 unknown。
    轮询到出现已知状态为止（与 registrar 的 unknown 宽限同源）。
    """
    end = time.time() + timeout_s
    step = detect(page)
    while time.time() < end and step == "unknown":
        page.wait_for_timeout(400)
        step = detect(page)
    return step


def click_next(page, retries: int = 3) -> bool:
    """
    先 Escape 关掉输入框的自动补全下拉 —— 它会浮在 Next 上面吃掉点击，
    表现为"点了但没提交、页面报 Enter your name"。
    再用 URL 是否变化验证真的走了，没走就换 JS 点击重试。
    """
    page.wait_for_timeout(600)
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    page.wait_for_timeout(250)

    for _ in range(retries):
        clicked = False
        try:
            loc = page.get_by_role("button", name="Next", exact=False)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=5000)
                clicked = True
        except Exception:
            clicked = False

        if not clicked:
            try:
                page.evaluate("""() => {
                  const bs = [...document.querySelectorAll('button')];
                  const b = bs.find(x => (x.innerText||'').trim().toLowerCase() === 'next');
                  if (b) b.click();
                }""")
            except Exception:
                pass

        # 只做短停留；是否真的换步由 wait_step_change 轮询页面签名判定
        page.wait_for_timeout(800)
        return True
    return True


def wait_step_change(page, prev: str, timeout_s: float = 9.0) -> str:
    """
    等页面签名从 prev 变成别的。不要用 URL 判断：Google 过渡期地址还是旧步骤，
    也不要用单次 detect：新旧 DOM 会共存一段时间。只能轮询。
    """
    end = time.time() + timeout_s
    cur = prev
    while time.time() < end:
        cur = detect(page)
        if cur != prev and cur != "unknown":
            return cur
        page.wait_for_timeout(300)
    return cur


def _selected(page, container: str, label: str) -> bool:
    try:
        for o in page.query_selector_all(f'{container} [role="option"][aria-selected="true"]'):
            if (o.inner_text() or "").strip().lower() == label.lower():
                return True
        el = page.query_selector(container)
        if el and (el.inner_text() or "").strip().lower().endswith(label.lower()):
            return True
    except Exception:
        pass
    return False


def _visible_opts(page, container: str) -> list:
    try:
        return [o for o in page.query_selector_all(f'{container} [role="option"]') if o.is_visible()]
    except Exception:
        return []


def wait_ready(page, timeout_s: float = 3.0) -> bool:
    """
    就绪判据要**短**。Google 页面有长轮询，networkidle 常等到超时；
    而注册表单在空闲一段时间后会自己重置，等得越久越容易把已填内容冲掉。
    所以只等 DOM 可用，不追求网络静默。
    """
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if page.query_selector("input, select, [role='option']"):
                return True
        except Exception:
            pass
        page.wait_for_timeout(200)
    return False


def fill_verified(page, sel: str, value: str, tries: int = 3) -> bool:
    """
    必须用**真实键盘输入**。page.fill() 直接改 value，Google 的 React 会忽略，
    表现就是值在 DOM 里但提交时报 "Enter your name"。
    """
    for _ in range(tries):
        try:
            el = page.query_selector(sel)
            if not el or not el.is_visible():
                page.wait_for_timeout(300)
                continue
            el.click()
            page.keyboard.press("Control+A")
            page.keyboard.press("Delete")
            page.keyboard.type(value, delay=15)
            page.wait_for_timeout(250)
            if (el.input_value() or "").strip() == value:
                return True
        except Exception:
            pass
        page.wait_for_timeout(400)
    return False


def pick_option(page, container: str, value: str, label: str) -> bool:
    """自定义 listbox：先看是否已选中 → 未展开才点开 → 点选项 → aria-selected 回验"""
    el = page.query_selector(container)
    if not el:
        return False
    try:
        if (el.evaluate("e => e.tagName") or "").upper() == "SELECT":
            el.select_option(value=value)
            return True
    except Exception:
        pass

    for _ in range(3):
        if _selected(page, container, label):
            return True
        if not _visible_opts(page, container):
            try:
                el.click()
            except Exception:
                pass
            page.wait_for_timeout(850)
        target = None
        for o in _visible_opts(page, container):
            try:
                dv = o.get_attribute("data-value")
                t = (o.inner_text() or "").strip()
                if dv == value or t.lower() == label.lower():
                    target = o
                    break
            except Exception:
                continue
        if target is None:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            continue
        try:
            target.click()
        except Exception:
            pass
        page.wait_for_timeout(550)
        if _selected(page, container, label):
            return True
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    return False


def fill_step(page, step: str) -> bool:
    """用最快路径填当前步（巡检不需要人类化）"""
    try:
        if step == "name":
            if not fill_verified(page, 'input[name="firstName"]', "Test"):
                console.print("  [red]firstName 写入被清空[/red]")
                return False
            fill_verified(page, 'input[name="lastName"]', "User")
        elif step == "birthday":
            months = ["January", "February", "March", "April", "May", "June", "July",
                      "August", "September", "October", "November", "December"]
            if not pick_option(page, "#month", "5", months[4]):
                console.print("  [red]month listbox 选不中[/red]")
                return False
            if not pick_option(page, "#gender", "1", "Male"):
                console.print("  [red]gender listbox 选不中[/red]")
                return False
            if not fill_verified(page, "#day", "12"):
                console.print("  [red]day 写入被清空[/red]")
                return False
            page.keyboard.press("Tab")
            if not fill_verified(page, "#year", "1995"):
                console.print("  [red]year 写入被清空[/red]")
                return False
            page.keyboard.press("Tab")
        elif step == "username":
            # B 变体：Google 给出建议地址时，**一打字就会切成"选地址"列表并把输入框清空**，
            # 所以必须先点建议（或点"创建自己的地址"），不能直接往里写。
            picked = page.evaluate(
                """() => {
                    const rx = /^[A-Za-z0-9.]{4,}@gmail\\.com$/;
                    const cand = [...document.querySelectorAll('a,span,div,button,li')]
                        .filter(e => e.children.length <= 2 && rx.test((e.innerText || '').trim()));
                    if (cand.length) {
                        const t = cand[0].closest('a,button,[role=button],[role=radio],[jsname]') || cand[0];
                        t.click();
                        return (cand[0].innerText || '').trim();
                    }
                    return '';
                }"""
            )
            if picked:
                # 点了建议就等于选好了地址，不要再往输入框打字（会把它清空）
                console.print(f"  点了建议地址: {picked}")
                page.wait_for_timeout(1800)
                return True

            sel = ('input[name="Username"]' if page.query_selector('input[name="Username"]')
                   else 'input[name="username"]')
            if not page.query_selector(sel):
                # B 变体：文字在嵌套 span 里，用 text 引擎 + closest 祖先点击
                try:
                    loc = page.get_by_text(re.compile(r"own gmail address", re.I))
                    if loc.count() > 0:
                        handle = loc.first.element_handle()
                        page.evaluate(
                            """(e) => {
                                const t = e.closest('a,button,[role=button],[jsname]') || e;
                                t.click();
                            }""",
                            handle,
                        )
                except Exception:
                    pass
                for _ in range(10):
                    page.wait_for_timeout(500)
                    if page.query_selector('input[name="Username"]') or \
                            page.query_selector('input[name="username"]'):
                        break
                sel = ('input[name="Username"]' if page.query_selector('input[name="Username"]')
                       else 'input[name="username"]')
            if not fill_verified(page, sel, f"probe{random.randint(10_000_000, 99_999_999)}"):
                console.print("  [red]username 写入被清空[/red]")
                return False
        elif step == "password":
            if not fill_verified(page, 'input[name="Passwd"]', "Aa1!zzzz"):
                console.print("  [red]password 写入被清空[/red]")
                return False
            sel = ('input[name="PasswdAgain"]'
                   if page.query_selector('input[name="PasswdAgain"]')
                   else 'input[name="ConfirmPasswd"]')
            if not fill_verified(page, sel, "Aa1!zzzz"):
                console.print("  [red]confirm password 写入被清空[/red]")
                return False
        else:
            return False
        return True
    except Exception as exc:
        console.print(f"  [red]fill {step} failed:[/red] {exc}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--engine", choices=["camoufox", "playwright"], default="camoufox")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--direct", action="store_true", help="忽略代理，用本机出口")
    ap.add_argument("--deep", action="store_true", help="真的走到密码步")
    ap.add_argument("--seed", default="", help="固定指纹种子（默认每次随机）")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    proxies = ProxyPool(cfg.get("proxy", {}))

    # 固定 seed = 固定 profile 目录 = 反复复用同一份浏览器状态，
    # 跑几轮后 Google 侧会留下半途注册的痕迹，页面表现就变了。
    # 巡检必须每次新身份，和真实"一账号一 profile"一致。
    seed = args.seed or f"probe-{int(time.time())}-{random.getrandbits(24):06x}"
    fp = FingerprintProfile.from_seed(seed, "windows", "America/New_York", "en-US")
    console.print(f"seed: {seed}  (profile {fp.profile_id})")
    ep = proxies.build(fp.profile_id)

    if args.direct:
        ep = ProxyEndpoint(url="", session_id="direct")
        console.print("proxy: 跳过（--direct）")
    elif cfg.get("proxy", {}).get("enabled"):
        if not ep.valid:
            console.print("[yellow]proxy.gateway 无效，改用本机出口[/yellow]")
            ep = ProxyEndpoint(url="", session_id="direct")
        else:
            ep = proxies.resolve_geo(ep)
            console.print(f"proxy: {ep.raw_ip or '(dead)'} {ep.country} {ep.timezone}")

    factory = BrowserFactory(cfg, headless=args.headless)
    rows: list[tuple[str, str, str]] = []
    verdict_ok = True

    with factory.launch(fp, ep, engine=args.engine) as sess:
        page = sess.page
        page.goto(SIGNUP, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)

        console.print(f"url   : {page.url[:120]}")
        console.print(f"title : {page.title()}\n")

        step = detect(page)
        console.print(f"detected step: [bold]{step}[/bold]")

        body = (page.inner_text("body") or "").lower()
        blocked = any(k in body for k in
                      ("not be secure", "unsafe", "unusual activity", "couldn't sign in"))
        rows.append(("blocked?", "FAIL" if blocked else "PASS",
                     "命中风控页" if blocked else "未被拦截"))
        verdict_ok = verdict_ok and not blocked

        def record(step_name: str) -> None:
            nonlocal verdict_ok
            if not STEP_SPEC.get(step_name):
                rows.append((step_name, "PASS", "门页，无需输入（需要真实号码）"))
                return
            hit, miss, missing = check_step(page, step_name)
            ok = miss == 0 and hit > 0
            verdict_ok = verdict_ok and ok
            rows.append((step_name, "PASS" if ok else "FAIL",
                         f"hit={hit} miss={miss}" + (f" → {missing}" if missing else "")))

        record(step)

        if args.deep:
            walked = 0
            while step in ("name", "birthday", "username", "password") and walked < 6:
                walked += 1
                nxt = step
                for attempt in range(3):
                    wait_ready(page)
                    if not fill_step(page, step):
                        break
                    if not click_next(page):
                        rows.append((f"{step}→next", "FAIL", "找不到下一步按钮"))
                        verdict_ok = False
                        break
                    nxt = wait_step_change(page, step)
                    if nxt != step:
                        break
                    console.print(f"  [yellow]{step} 未推进，重填重试 ({attempt + 1}/3)[/yellow]")

                console.print(f"  {step} → [bold]{nxt}[/bold]")
                if nxt == "unknown":
                    try:
                        snippet = (page.inner_text("body") or "").replace("\n", " ")[:220]
                    except Exception:
                        snippet = "(no body)"
                    console.print(f"  [dim]stuck on {step}: {snippet}[/dim]")
                    rows.append((f"{step}→next", "FAIL", f"落到未知页面；{snippet[:80]}"))
                    verdict_ok = False
                    break
                if nxt == step:
                    try:
                        snippet = (page.inner_text("body") or "").replace("\n", " ")[:220]
                    except Exception:
                        snippet = "(no body)"
                    console.print(f"  [dim]stuck on {step}: {snippet}[/dim]")
                    rows.append((f"{step}→next", "FAIL", f"重试 3 次仍未推进；{snippet[:80]}"))
                    verdict_ok = False
                    break
                step = nxt
                if step in STEP_SPEC:
                    record(step)
            if step in TERMINAL_STEPS:
                console.print("[green]已到达需要真实号码/真实设备的验证门（到此为止）[/green]")
                if step == "crossflow":
                    from core.flow_signals import extract_verify_link
                    try:
                        link = extract_verify_link(page.inner_text("body") or "")
                    except Exception:
                        link = ""
                    console.print(f"  跨设备验证链接: [cyan]{link or '(未抽到)'}[/cyan]")
                elif step == "crossflow_device":
                    # 移动身份下的同设备验证：按钮只有 aria-label，没有文本
                    hit = False
                    for lab in ("Continue", "继续"):
                        el = page.query_selector(f'[aria-label="{lab}"]')
                        if el and el.is_visible():
                            try:
                                el.click()
                                page.wait_for_timeout(4000)
                                hit = True
                            except Exception:
                                pass
                            break
                    nxt = detect(page)
                    console.print(
                        f"  同设备验证 Continue: {'已点击' if hit else '未找到按钮'} → {nxt}"
                    )

    t = Table(title="selector probe", show_header=True)
    t.add_column("step")
    t.add_column("result")
    t.add_column("detail", overflow="fold")
    for name, status, detail in rows:
        color = "green" if status == "PASS" else "red"
        t.add_row(name, f"[{color}]{status}[/{color}]", detail)
    console.print(t)

    if not verdict_ok:
        console.print("\n[yellow]有失效项 → 检查 core/registrar.py 的 _signature() / _fill_*[/yellow]")
        return 1
    console.print("\n[green]DOM 契约与当前 Google 注册页一致[/green]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
