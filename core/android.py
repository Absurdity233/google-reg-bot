"""
Android 通道：GMS 账号管理器建号（实测流程）
============================================

为什么另开这条路：浏览器注册在 2026 年被 `crossflowverification` 堵死，
且要 outbound SMS（见 README）。Android 的 GMS 账号管理器理论上用
**设备信任**替代手机号，所以值得一试。

实测结论（AVD + `google_apis_playstore` 镜像，逐屏抓下来的）：

    1  Settings → Passwords & accounts → Add account          ✅ 原生 Activity
    2  Add account → Google                                   ✅
    3  "Sign in with ease"（SIM 找账号）→ SKIP                 ✅ 必须处理，否则卡住
    4  Sign in 页 → Create account                            ✅
    5  For my personal use                                    ✅
    6  Enter your name（2 个输入框）→ NEXT                     ✅
    7  Basic information（month/spinner + day + year + gender/spinner）→ NEXT  ✅
    8  How you'll sign in / username                          ✅ 冲突时点 Google 给的可用建议
    9  Create an email address（建议邮箱单选）→ NEXT            ✅
   10  Create a strong password → NEXT                        ✅
   11  Verify your phone number → **Verify / Use another device，没有 Skip**
       └ Use another device → 又回到 QR 码（和网页版同一个死结）

所以：**模拟器上 GMS 不给 Skip**。`Use another device` 只是把 QR 版 crossflow
重新摆一遍。真正能跳过手机号的是"通过 Play Integrity 的可信硬件"——
`kingdudely/Roblox-Account-Generator` 的实测也是这句：
"device trust; **Skip** appears on trusted hardware"。

工程结论：这条通道的价值是**把 1–10 步全自动做完**，到验证门停下并把
邮箱/密码交给人工；在一台可信真机上，同一个脚本可以走完整条流程。

几个必须知道的实现事实（都是踩出来的）：
  * GMS 的界面是 **WebView**，devtools 端口没开，但 uiautomator 的无障碍树
    **能读到 WebView 渲染出的文本/按钮** —— 所以按文本驱动是可行的。
  * WebView 里的 EditText **没有 label**，只能按出现顺序取。
  * **键盘会盖住 NEXT**：每次点 NEXT 之前必须 `keyevent 4` 收起键盘，
    否则点击落在键盘上，页面纹丝不动（这是本文件里最容易复发的坑）。
  * 月份/性别是 `Spinner`，展开后是一串 `View`，按文本点。
  * 用户名冲突时 Google 会给出 "Available: xxx yyy"，**点建议比自己重试成功率高**。
  * 每步都要轮询 dump：WebView 渲染有 2–7 s 延迟，死等一次必失败。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

# --------------------------------------------------------------------------
# 状态码
# --------------------------------------------------------------------------
STEP_OK = "ok"
STEP_PHONE_REQUIRED = "phone_required"     # GMS 要手机号，且没有 Skip
STEP_QR = "needs_qr"                       # 退回 QR 跨设备验证
STEP_SELECTOR = "selector_lost"            # UI 改版
STEP_NAV = "nav_timeout"
STEP_ERROR = "error"

VALID_STATUS = {STEP_OK, STEP_PHONE_REQUIRED, STEP_QR, STEP_SELECTOR, STEP_NAV, STEP_ERROR}


# --------------------------------------------------------------------------
# 纯函数：控件树解析与匹配（CI 里没有设备也能测）
# --------------------------------------------------------------------------
@dataclass
class Node:
    text: str = ""
    desc: str = ""
    res: str = ""
    cls: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    clickable: bool = False
    enabled: bool = True
    children: list["Node"] = field(default_factory=list)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def label(self) -> str:
        return (self.text or self.desc or "").strip()


_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _to_node(el: ET.Element) -> Node:
    m = _BOUNDS_RE.match(el.get("bounds", "") or "")
    bounds = tuple(int(v) for v in m.groups()) if m else (0, 0, 0, 0)
    node = Node(
        text=el.get("text", "") or "",
        desc=el.get("content-desc", "") or "",
        res=el.get("resource-id", "") or "",
        cls=el.get("class", "") or "",
        bounds=bounds,  # type: ignore[arg-type]
        clickable=el.get("clickable") == "true",
        enabled=el.get("enabled") != "false",
    )
    node.children = [_to_node(c) for c in el if c.tag == "node"]
    return node


def parse_nodes(xml: str) -> list[Node]:
    if not xml or "<hierarchy" not in xml:
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    return [_to_node(n) for n in root if n.tag == "node"]


def walk(nodes: Iterable[Node]) -> Iterable[Node]:
    for n in nodes:
        yield n
        yield from walk(n.children)


def find_node(
    nodes: Iterable[Node],
    text: Optional[str] = None,
    contains: Optional[str] = None,
    res: Optional[str] = None,
    exact: bool = True,
) -> Optional[Node]:
    flat = list(walk(nodes))
    if text is not None:
        for n in flat:
            if n.enabled and n.text.strip() == text:
                return n
        for n in flat:
            if n.enabled and n.desc.strip() == text:
                return n
    if contains:
        low = contains.lower()
        for n in flat:
            if n.enabled and low in n.label.lower():
                return n
    if res is not None:
        for n in flat:
            if n.enabled and res in n.res:
                return n
    if text is not None and not exact:
        low = text.lower()
        for n in flat:
            if n.enabled and low in n.label.lower():
                return n
    return None


def find_clickable_ancestor(target: Node, roots: list[Node]) -> Node:
    """可点区域常常是父容器（比如 Add account 是 TextView，父 LinearLayout 才是按钮）"""

    def dfs(node: Node, path: list[Node]) -> Optional[Node]:
        if node is target:
            for anc in reversed(path):
                if anc.clickable:
                    return anc
            return target
        for c in node.children:
            r = dfs(c, path + [node])
            if r is not None:
                return r
        return None

    for root in roots:
        r = dfs(root, [])
        if r is not None:
            return r
    return target


def find_all_text(nodes: Iterable[Node], pattern: str) -> list[Node]:
    """按正则找所有节点（例如抓 "Available:" 后面给的候选用户名）"""
    rx = re.compile(pattern, re.I)
    return [n for n in walk(nodes) if n.enabled and rx.search(n.label)]


def edits_in_order(nodes: Iterable[Node]) -> list[Node]:
    """WebView 里的输入框没有 label，只能按出现顺序用"""
    return [n for n in walk(nodes) if n.cls.endswith("EditText") and n.enabled]


def radios(nodes: Iterable[Node]) -> list[Node]:
    return [n for n in walk(nodes) if n.cls.endswith("RadioButton") and n.enabled]


def spinners(nodes: Iterable[Node]) -> list[Node]:
    return [n for n in walk(nodes) if n.cls.endswith("Spinner") and n.enabled]


def account_matches(accounts: Iterable[str], email: str) -> Optional[str]:
    """
    在账号表里找与 email 对应的那一个（不区分大小写，按 @ 前的部分比）。

    为什么按 local part 比：Google 可能在确认阶段改写地址（建议邮箱），
    但前缀是我们提交过的那个，用它匹配更稳。
    """
    local = (email or "").split("@")[0].lower()
    if not local:
        return None
    for a in accounts:
        if a.split("@")[0].lower() == local:
            return a
    return None


def parse_google_accounts(dumpsys_text: str) -> list[str]:
    """
    从 `dumpsys account` 的输出里抠出 Google 账号。

    行形如：`Account {name=xxx@gmail.com, type=com.google}`
    只认 type=com.google，别的类型（比如 com.whatsapp）不算。
    """
    return sorted(set(re.findall(r"name=([^,\s]+), type=com\.google(?![\w.])", dumpsys_text or "")))


# --------------------------------------------------------------------------
# ADB
# --------------------------------------------------------------------------
class ADBError(RuntimeError):
    pass


class ADB:
    def __init__(self, serial: str = "", adb_path: str = "adb", timeout: int = 60):
        self.adb_path = adb_path or shutil.which("adb") or "adb"
        self.serial = serial
        self.timeout = timeout

    def _run(self, args: list[str], timeout: Optional[int] = None) -> str:
        cmd = [self.adb_path]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += args
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=timeout or self.timeout,
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise ADBError(f"adb 超时: {' '.join(args)}") from exc
        except FileNotFoundError as exc:
            raise ADBError(f"找不到 adb: {self.adb_path}") from exc
        if proc.returncode != 0 and "error" in (proc.stderr or "").lower():
            raise ADBError((proc.stderr or proc.stdout).strip()[:300])
        return proc.stdout or ""

    def shell(self, cmd: str, timeout: Optional[int] = None) -> str:
        return self._run(["shell", cmd], timeout=timeout)

    def devices(self) -> list[str]:
        out = self._run(["devices"])
        return [ln.split("\t")[0] for ln in out.splitlines()[1:] if "\tdevice" in ln]

    # ------------------------------------------------------------------
    def ui(self, retries: int = 2) -> list[Node]:
        for _ in range(retries):
            self.shell("uiautomator dump --compressed /sdcard/ui.xml >/dev/null 2>&1")
            nodes = parse_nodes(self.shell("cat /sdcard/ui.xml"))
            if nodes:
                return nodes
            time.sleep(0.6)
        return []

    def tap(self, x: int, y: int) -> None:
        self.shell(f"input tap {int(x)} {int(y)}")

    def tap_node(self, node: Node, roots: Optional[list[Node]] = None) -> None:
        target = find_clickable_ancestor(node, roots) if roots else node
        self.tap(*target.center)

    def text(self, value: str) -> None:
        self.shell('input text "%s"' % value.replace(" ", "%s"))

    def key(self, keycode: int | str) -> None:
        self.shell(f"input keyevent {keycode}")

    def hide_keyboard(self) -> None:
        """
        收起键盘用 **ESCAPE(111)**，绝不能用 BACK(4)。

        GMS 的创建页是 WebView，BACK 会走 history.back() —— 直接把已填的
        姓名/生日/头像全部清空退回上一屏，而 uiautomator 看起来只是"键般收了"。
        实测：BACK 之后 Month/Day/Year 全变回 placeholder；ESC 之后原样保留。
        """
        self.key(111)
        time.sleep(0.35)

    def clear_field(self) -> None:
        self.shell("input keyevent " + " ".join(["67"] * 40))

    def screenshot(self, local_path: str) -> bool:
        try:
            with open(local_path, "wb") as f:
                proc = subprocess.run(
                    [self.adb_path] + (["-s", self.serial] if self.serial else [])
                    + ["exec-out", "screencap", "-p"],
                    stdout=f, timeout=30,
                )
            return proc.returncode == 0
        except Exception:
            return False

    def start(self, action: str) -> None:
        self.shell(f"am start -a {action}")


# --------------------------------------------------------------------------
# GMS 注册机
# --------------------------------------------------------------------------
TXT_ADD_ACCOUNT = ("Add account", "添加账号", "アカウントを追加")
TXT_GOOGLE = ("Google",)
TXT_SKIP = ("SKIP", "Skip", "跳过", "スキップ", "Not now", "以后再说")
TXT_CREATE = ("Create account", "创建账号", "アカウントを作成")
TXT_PERSONAL = ("For my personal use", "供我个人使用", "自分の個人用")
TXT_NEXT = ("NEXT", "Next", "下一步", "次へ")
TXT_AGREE = ("I agree", "同意", "同意する")
TXT_PHONE_GATE = ("Verify your phone", "验证您的手机号", "電話番号を確認")
TXT_ANOTHER_DEVICE = ("Use another device", "使用其他设备")
TXT_QR = ("Scan the QR code", "扫描二维码", "QR コードをスキャン")
TXT_TAKEN = ("That username is taken", "已被占用", "すでに使用されています")

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
GENDERS = {"m": ("Male", "男性"), "f": ("Female", "女性"),
           "n": ("Rather not say", "不愿透露")}


@dataclass
class AndroidResult:
    ok: bool
    code: str = STEP_ERROR
    email: str = ""
    password: str = ""
    detail: str = ""
    steps: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return f"{self.code}:{self.detail}" if self.detail else self.code


class GMSRegistrar:
    """驱动 GMS 账号管理器建号。到手机验证门停下，把邮箱/密码交回调用方。"""

    def __init__(self, adb: ADB, log: Callable[[str], None] = print,
                 dump_on_fail: str = "", fast: bool = False, pace: float = 0.0,
                 verify_wait_s: int = 0):
        self.adb = adb
        self.log = log
        self.dump_on_fail = dump_on_fail
        self.steps: list[str] = []
        # 等待倍率。实测（同一台 AVD，同一账号规模）：
        #   1.00 → 约 116 s/账号，稳定
        #   0.80 → 约  95 s/账号，仍稳定
        #   0.60 → 约  67 s，但生日页会等不到（WebView 提交输入要 ~1 s）
        # 结论：0.8 是安全上限；再快就是拿成功率换速度，不值。
        if pace > 0:
            self.pace = pace
        elif fast:
            self.pace = 0.8
        else:
            self.pace = 1.0
        self._cache: Optional[list[Node]] = None
        # 到了手机验证门之后等多久让人完成验证（扫脸/补短信）。
        # 0 = 不等，立刻判 phone_required（无人值守批量用这个）。
        self.verify_wait_s = verify_wait_s

    def _sleep(self, seconds: float) -> None:
        time.sleep(seconds * self.pace)

    # -- dump 缓存 ------------------------------------------------------
    # 每次 uiautomator dump 约 2 s，是唯一的成本大头。同一屏的多次查询
    # 共用一份；只有点击/输入之后才失效。
    def _ui(self, refresh: bool = False) -> list[Node]:
        if refresh or self._cache is None:
            self._cache = self.adb.ui()
        return self._cache

    def _invalidate(self) -> None:
        self._cache = None

    def _tap(self, node: Node, roots: Optional[list[Node]] = None) -> None:
        self.adb.tap_node(node, roots if roots is not None else self._ui())
        self._invalidate()

    def _tap_xy(self, x: int, y: int) -> None:
        self.adb.tap(x, y)
        self._invalidate()

    # ------------------------------------------------------------------
    # 基础动作
    # ------------------------------------------------------------------
    def _labels(self, nodes: list[Node]) -> list[str]:
        return [n.label for n in walk(nodes) if n.label]

    def _find(self, nodes: list[Node], words: Iterable[str]) -> Optional[Node]:
        for w in words:
            n = find_node(nodes, text=w)
            if n:
                return n
        for w in words:
            n = find_node(nodes, contains=w)
            if n:
                return n
        return None

    def _tap_words(self, words: Iterable[str], what: str, timeout: float = 20.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            nodes = self._ui()
            n = self._find(nodes, words)
            if n is not None:
                self._tap(n, nodes)
                self.log(f"  tap {what}: {n.label[:36]!r}")
                self._sleep(1.2)
                return True
            self._sleep(1.2)
        self.log(f"  [X] 找不到 {what} {list(words)[:2]}")
        return False

    def _wait_words(self, words: Iterable[str], what: str, timeout: float = 30.0) -> Optional[list[Node]]:
        end = time.time() + timeout
        while time.time() < end:
            nodes = self._ui(refresh=True)
            if self._find(nodes, words) is not None:
                return nodes
            self._sleep(1.5)
        self.log(f"  [X] 等不到 {what}")
        return None

    def _tap_next(self) -> bool:
        """收键盘 → 点 NEXT。顺序不能反，反了就点在键盘上。"""
        self.adb.hide_keyboard()
        return self._tap_words(TXT_NEXT, "NEXT")

    def _fill_edit(self, index: int, value: str) -> bool:
        nodes = self._ui()
        eds = edits_in_order(nodes)
        if index >= len(eds):
            self.log(f"  [X] 第 {index} 个输入框不存在（共 {len(eds)}）")
            return False
        adb = self.adb
        adb.tap(*eds[index].center)
        self._sleep(0.7)
        # 只有已有内容才清空：对空框狂发 DEL 在 WebView 里会向上冒泡
        if (eds[index].text or "").strip():
            adb.clear_field()
            self._sleep(0.3)
        adb.text(value)
        self._invalidate()
        self._sleep(0.9)
        # 回读：值没进去就再输一次（WebView 偶发吞键）
        nodes = self._ui()
        eds2 = edits_in_order(nodes)
        if index < len(eds2) and eds2[index].text.strip() != value.strip():
            self._tap_xy(*eds2[index].center)
            self._sleep(0.5)
            adb.text(value)
            self._invalidate()
            self._sleep(0.8)
        self.log(f"  fill[{index}] = {value[:14]}")
        return True

    def _pick_spinner(self, index: int, option_words: Iterable[str], what: str) -> bool:
        nodes = self._ui()
        sp = spinners(nodes)
        if index >= len(sp):
            self.log(f"  [X] 第 {index} 个 Spinner 不存在")
            return False
        self._tap_xy(*sp[index].center)
        self._sleep(1.8)
        nodes = self._ui()
        n = self._find(nodes, option_words)
        if n is None:
            self.log(f"  [X] Spinner 里找不到 {what}")
            return False
        self._tap(n, nodes)
        self.log(f"  pick {what}: {n.label[:20]!r}")
        self._sleep(1.5)
        return True

    # ------------------------------------------------------------------
    # preflight
    # ------------------------------------------------------------------
    def preflight(self) -> tuple[bool, str]:
        try:
            if not self.adb.devices():
                return False, "没有在线设备"
        except ADBError as exc:
            return False, f"adb 不可用: {exc}"

        pkgs = self.adb.shell("pm list packages")
        need = {"com.google.android.gms": "GMS", "com.google.android.gsf": "GSF",
                "com.android.vending": "Play Store"}
        missing = [v for k, v in need.items() if k not in pkgs]
        if missing:
            return False, f"缺少 {','.join(missing)} —— 需要 google_apis_playstore 镜像"

        fp = self.adb.shell("getprop ro.build.fingerprint").strip()
        model = self.adb.shell("getprop ro.product.model").strip()
        # 通用模拟器型号拿不到 Skip，提前说明，省得跑到第 10 步才发现
        hint = ""
        if model.startswith("sdk_gphone") or "emulator" in model.lower():
            hint = "（注意：通用模拟器型号通常不给 Skip，会在手机验证门停下）"
        return True, f"{model} | {fp[:56]} {hint}"

    # ------------------------------------------------------------------
    # 流程
    # ------------------------------------------------------------------
    def run(
        self,
        first: str,
        last: str,
        password: str,
        year: str = "1995",
        month: str = "May",
        day: str = "12",
        gender: str = "m",
        username_hint: str = "",
    ) -> AndroidResult:
        ok, detail = self.preflight()
        if not ok:
            return AndroidResult(False, STEP_ERROR, detail=detail)

        self.log("  → 打开账号设置")
        self.adb.start("android.settings.SYNC_SETTINGS")
        self._sleep(2.5)

        if not self._tap_words(TXT_ADD_ACCOUNT, "Add account"):
            return self._fail(STEP_SELECTOR, "没有 Add account")
        if not self._tap_words(TXT_GOOGLE, "Google"):
            return self._fail(STEP_SELECTOR, "账号类型里没有 Google")

        # "Sign in with ease"（用 SIM 找已有账号）必须先跳过，否则卡在这一屏
        if self._wait_words(("Sign in with ease",), "SIM 提示", timeout=20):
            self._tap_words(TXT_SKIP, "SKIP")

        if not self._wait_words(TXT_CREATE, "Create account 入口", timeout=30):
            return self._fail(STEP_SELECTOR, "进不到登录页")
        self._tap_words(TXT_CREATE, "Create account")
        self._tap_words(TXT_PERSONAL, "For my personal use")

        # 姓名
        if not self._wait_words(("Enter your name", "Create a Google Account"), "姓名页", timeout=30):
            return self._fail(STEP_SELECTOR, "姓名页没出现")
        self._fill_edit(0, first)
        self._fill_edit(1, last)
        self._tap_next()

        # 生日 / 性别
        if not self._wait_words(("Enter your birthday", "Basic information"), "生日页", timeout=30):
            return self._fail(STEP_SELECTOR, "生日页没出现")
        self._pick_spinner(0, (month,), f"month={month}")
        self._fill_edit(0, day)
        self._fill_edit(1, year)
        self._pick_spinner(1, GENDERS.get(gender, GENDERS["m"]), f"gender={gender}")
        self._tap_next()

        # 用户名（含"被占用→点 Google 建议"）
        email = self._step_username(username_hint or f"{first.lower()}{last.lower()}")
        if email is None:
            return self._fail(STEP_SELECTOR, "用户名步失败")

        # 邮箱选择页（A/B 分支，出现就选第一个建议）
        if self._wait_words(("Create an email address",), "邮箱选择页", timeout=12):
            nodes = self._ui()
            rbs = radios(nodes)
            if rbs:
                self._tap_xy(*rbs[0].center)
                self._sleep(1.2)
                labels = [n.label for n in walk(nodes) if n.label and "@gmail.com" in n.label]
                if labels:
                    email = labels[0]
                self.log(f"  选邮箱: {email}")
            self._tap_next()

        # 密码
        if not self._wait_words(("Create a strong password", "password"), "密码页", timeout=30):
            return self._fail(STEP_SELECTOR, "密码页没出现")
        self._fill_edit(0, password)
        self._tap_next()

        # 验证门
        return self._step_verify(email, password)

    # ------------------------------------------------------------------
    def _step_username(self, hint: str) -> Optional[str]:
        """
        返回最终确认的邮箱；失败返回 None。

        结构：**先提交，再根据结果决定下一步**。
        不能"在顶部先看有没有占用提示" —— 上一轮失败留下的错误文案还在屏幕上，
        会导致每轮都在顶部判定为占用，永远轮不到提交新名字（踩过，表现为
        "被占用但没有建议"连打四遍）。
        """
        if not self._wait_words(("How you’ll sign in", "How you'll sign in", "username"),
                                "用户名页", timeout=30):
            return None

        name = hint
        for attempt in range(5):
            if attempt == 0:
                self._fill_edit(0, name)
            self._tap_next()
            self._sleep(2.6)

            nodes = self._ui()
            taken = self._find(nodes, TXT_TAKEN) is not None
            still_here = self._find(nodes, ("How you’ll sign in", "How you'll sign in")) is not None

            if not taken and not still_here:
                self.steps.append("username")
                self.log(f"  username = {name}")
                return f"{name}@gmail.com"

            # 提交失败：优先点 Google 给的可用建议（保证可用，比自己猜强）
            cand = self._wait_suggestion(2.5)
            if cand is not None:
                self.log(f"  [i] 被占用 → 点建议 {cand.label}")
                self._tap(cand, nodes)
                self._sleep(1.5)
                name = cand.label
            else:
                name = f"{hint}{int(time.time()) % 10000}"
                self.log(f"  [i] 被占用且无建议 → 换名 {name}")
                self._fill_edit(0, name)

        return None

    def _wait_suggestion(self, timeout: float) -> Optional[Node]:
        """
        等 "Available: xxx" 渲染出来。

        占用提示会比建议先出现（先渲染错误行，再异步拉候选），
        立刻取会取不到 —— 实测第一轮拿到 None、第二轮才有。
        """
        end = time.time() + timeout
        while time.time() < end:
            nodes = self._ui(refresh=True)
            cand = self._available_username(nodes)
            if cand is not None:
                return cand
            self._sleep(0.8)
        return None

    def _available_username(self, nodes: list[Node]) -> Optional[Node]:
        """
        抓 "Available:" 后面 Google 给的候选用户名。

        实测这些候选是 **Button**（不是 View）：
            TextView  "Available:"
            Button    "nc2386519"
            Button    "cartermoah570"
        按 Button/TextView/View 一起收，优先 clickable。
        """
        flat = list(walk(nodes))
        for i, n in enumerate(flat):
            if not n.label.lower().startswith("available"):
                continue
            for nxt in flat[i + 1: i + 6]:
                looks_user = nxt.label and "@" not in nxt.label and " " not in nxt.label
                if looks_user and nxt.cls.endswith(("Button", "TextView", "View")):
                    return nxt
        # 兜底：任何 clickable 且像用户名的按钮
        for n in flat:
            if n.clickable and n.label and "@" not in n.label and " " not in n.label \
                    and n.cls.endswith("Button") and n.label.lower() not in ("next", "skip"):
                return n
        return None

    def device_accounts(self) -> list[str]:
        """设备上已登录的 Google 账号（建成的唯一硬证据）"""
        return parse_google_accounts(self.adb.shell("dumpsys account 2>/dev/null"))

    def _confirm_created(self, email: str) -> tuple[bool, str]:
        """
        确认账号真的建成了。

        两个信号，任一成立即可：
          1. 系统账号表里出现该地址（最硬，但 Android 15 起 `dumpsys account`
             对 shell 收紧，可能读不到）
          2. 当前界面里出现该地址（GMS 建成后会显示账号邮箱）
        只认"地址出现"这种特异性证据，不用 "Welcome" 之类别名免得误判。
        """
        hit = account_matches(self.device_accounts(), email)
        if hit:
            return True, f"账号表里已有 {hit}"

        nodes = self._ui(refresh=True)
        local = (email or "").split("@")[0].lower()
        if local:
            text = " ".join(n.label for n in walk(nodes)).lower()
            if local in text:
                return True, f"界面上出现了 {local}"

        return False, "既没读到账号表，界面上也没有该地址"

    def _step_verify(self, email: str, password: str) -> AndroidResult:
        oknodes = self._wait_words(TXT_PHONE_GATE + TXT_QR, "验证门", timeout=40)
        if oknodes is None:
            # 没出现验证门 = 可能直接建成了
            return AndroidResult(True, STEP_OK, email=email, password=password,
                                 detail="未出现验证门", steps=self.steps)

        if self._find(oknodes, TXT_QR) is not None:
            return AndroidResult(False, STEP_QR, email=email, password=password,
                                 detail="退回 QR 跨设备验证", steps=self.steps)

        # 手机验证页：先看有没有 Skip（可信硬件才有）
        if self._tap_words(TXT_SKIP, "Skip", timeout=2.5):
            self.log("  [OK] 有 Skip，已跳过手机验证")
            return AndroidResult(True, STEP_OK, email=email, password=password,
                                 detail="skip 成功", steps=self.steps)

        # 没有人可点 Skip。两条出路：
        #   verify_wait_s > 0 → 页面保持不动，等操作者在设备上完成验证
        #                       （真机是"扫脸"，有 SIM 时是补发短信）
        #   verify_wait_s = 0 → 立刻判 phone_required，交给上层换号/换设备
        if self.verify_wait_s > 0:
            self.log(f"  [..] 停在这里等你完成设备验证（最多 {self.verify_wait_s}s）")
            self.log("       真机就对镜头扫脸；有 SIM 就按提示补发短信。不要关掉这个页面。")
            end_t = time.time() + self.verify_wait_s
            passed = False
            while time.time() < end_t:
                self._sleep(5)
                nodes = self._ui(refresh=True)
                if self._find(nodes, TXT_PHONE_GATE + TXT_QR) is None:
                    passed = True
                    break
            if not passed:
                return AndroidResult(False, STEP_PHONE_REQUIRED, email=email,
                                     password=password,
                                     detail=f"等待 {self.verify_wait_s}s 未完成验证",
                                     steps=self.steps)

            # 验证页消失 ≠ 账号建成，必须拿到"地址存在"的证据
            self._sleep(3)
            confirmed, why = self._confirm_created(email)
            if confirmed:
                self.log(f"  [OK] {why}")
                return AndroidResult(True, STEP_OK, email=email, password=password,
                                     detail=f"人工验证完成（{why}）", steps=self.steps)
            self.log(f"  [?] {why}")
            return AndroidResult(False, STEP_PHONE_REQUIRED, email=email, password=password,
                                 detail="验证页消失但账号未确认", steps=self.steps)

        # 无人值守：点 Use another device 看是否给我们别的路
        if self._tap_words(TXT_ANOTHER_DEVICE, "Use another device", timeout=5):
            self._sleep(3)
            nodes = self._ui()
            if self._find(nodes, TXT_QR) is not None:
                return AndroidResult(False, STEP_QR, email=email, password=password,
                                     detail="another-device → QR", steps=self.steps)

        return AndroidResult(
            False, STEP_PHONE_REQUIRED, email=email, password=password,
            detail="GMS 要求手机验证，且无 Skip（模拟器型号不被信任）",
            steps=self.steps,
        )

    # ------------------------------------------------------------------
    def _fail(self, code: str, detail: str) -> AndroidResult:
        if self.dump_on_fail:
            try:
                self.adb.screenshot(self.dump_on_fail)
                self.log(f"  截图已存 {self.dump_on_fail}")
            except Exception:
                pass
        return AndroidResult(False, code, detail=detail, steps=self.steps)


# 兼容旧名字
AndroidRegistrar = GMSRegistrar


def username_from(email: str) -> str:
    return email.split("@")[0] if email else ""


# --------------------------------------------------------------------------
# 批量：多设备并行
# --------------------------------------------------------------------------
@dataclass
class BatchItem:
    serial: str
    index: int
    result: Optional[AndroidResult] = None
    error: str = ""


def run_batch(
    serials: list[str],
    count: int,
    adb_path: str = "adb",
    log: Callable[[str], None] = print,
    first: str = "",
    last: str = "",
    password: str = "",
    year: str = "1995",
    month: str = "May",
    day: str = "12",
    gender: str = "m",
    fast: bool = False,
    pace: float = 0.0,
    verify_wait_s: int = 0,
) -> list[BatchItem]:
    """
    在多个设备上并行建号，每个设备跑自己的账号队列。

    每台设备独立身份（profile 目录、姓名、密码都不同），互不干扰；
    单台设备失败不会带走整批 —— 失败的那条记录原因，设备接着跑下一个。

    这是"有吞吐量的批量"的正确形态：机器把每台设备推到验证门，
    操作者只需要按顺序在设备上扫脸（或补短信），其余全自动。
    """
    import queue
    import random
    import threading

    from .registrar import NAME_BANKS

    work: queue.Queue[int] = queue.Queue()
    for i in range(count):
        work.put(i)

    out: list[BatchItem] = []
    lock = threading.Lock()
    # NAME_BANKS["en"] 是 (firsts, lasts) 二元组，不是字典
    firsts, lasts = NAME_BANKS.get("en", (["Alex", "Jordan"], ["Bennett", "Foster"]))

    def worker(serial: str) -> None:
        adb = ADB(serial=serial, adb_path=adb_path)
        while True:
            try:
                idx = work.get_nowait()
            except queue.Empty:
                return

            fn = first or random.choice(firsts)
            ln = last or random.choice(lasts)
            pw = password or (
                f"{random.choice(['Cobalt', 'Amber', 'Slate', 'Ivory', 'Onyx'])}"
                f"{random.choice(['River', 'Falcon', 'Harbor', 'Summit'])}"
                f"{random.randint(1000, 9999)}!"
            )
            reg = GMSRegistrar(adb, log=lambda m, s=serial, i=idx: log(f"[{s}#{i}] {m}"),
                               fast=fast, pace=pace, verify_wait_s=verify_wait_s)
            item = BatchItem(serial=serial, index=idx)
            try:
                # 每台设备上的每个账号都从干净状态开始
                adb.shell("am force-stop com.google.android.gms")
                adb.shell("am force-stop com.android.settings")
                adb.shell("input keyevent 3")
                time.sleep(1.5)
                item.result = reg.run(fn, ln, pw, year=year, month=month,
                                      day=day, gender=gender)
            except Exception as exc:  # noqa: BLE001
                item.error = str(exc)[:160]
            with lock:
                out.append(item)
            work.task_done()

    threads = [threading.Thread(target=worker, args=(s,), daemon=True) for s in serials]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    out.sort(key=lambda x: x.index)
    return out
