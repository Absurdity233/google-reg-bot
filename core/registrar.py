"""
注册流程（完整版）
==================

核心变化：

1. **失败分类** —— 每种失败有自己的 code，main 层据此决定"换指纹重开"还是
   "只换号码重试"。上一版全部返回 `failed`，重试策略无从下手。

2. **验证码分支真正接通** —— reCAPTCHA 的 anchor iframe 在解完之后仍然留在 DOM 里，
   所以"iframe 存在"不等于"需要解"。这里用 `aria-checked` + bframe 存在性判断，
   并且把 captcha 判定放在页面签名的最前面（否则会对着被遮罩的表单打字）。

3. **手机号被拒自动换号** —— `used too many times` 这类拒绝说明号码脏，
   换号不换 IP（同账号中途换 IP 更可疑）。号码池里 20% 是废号，不处理会整批失败。

4. **邮箱可靠性** —— 注册成功后页面不一定直接显示 `xxx@gmail.com`。
   但 Gmail 地址就是用户名的那个值，所以从 `input[name="username"]` 读回实际值
   做兜底，比正则抓正文可靠得多。

5. **步数预算** —— 防止分支异常时无限循环。
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

try:
    from playwright.sync_api import Page
    from playwright.sync_api import TimeoutError as PWTimeout
except ImportError:  # 没有 playwright（CI）时也要能导入本模块
    Page = object  # type: ignore[assignment,misc]

    class PWTimeout(Exception):  # type: ignore[no-redef]
        """占位：没有 playwright 就不会有页面，也就不会抛它。"""

from .captcha import CaptchaConfig, CaptchaSolver
from .flow_signals import (
    extract_verify_link,
    is_crossflow,
    is_email_choice,
    is_samedevice_check,
)
from .humanize import Humanizer
from .sms import BaseSmsProvider, SmsError, country_id_for

SIGNUP_URL = (
    "https://accounts.google.com/signup/v2/createaccount"
    "?flowName=GlifWebSignIn&flowEntry=SignUp&hl={hl}"
)

NEXT_WORDS = [
    "Next", "下一步", "次へ", "Weiter", "Suivant", "Siguiente", "Avanti",
    "Volgende", "Nästa", "Næste", "Seuraava", "ถัดไป", "다음", "继续", "繼續",
    "Continue", "Continuar", "Pokračovat", "Dalej", "Далее",
]

AGREE_WORDS = [
    "I agree", "同意", "同意する", "Zustimmen", "J'accepte", "Acepto",
    "Accetto", "Akkoord", "Godkänn", "Accepter", "Принимаю", "Aceito",
    "Souhlasím", "Zgadzam", "同意并继续",
]

SKIP_WORDS = [
    "Skip", "跳过", "スキップ", "Überspringen", "Passer", "Omitir",
    "Salta", "Overslaan", "Hoppa över", "Pular", "Pomiń", "Пропустить",
    "Not now", "稍后",
]

BLOCK_PATTERNS = [
    r"browser or app may not be secure",
    r"此浏览器或应用可能不安全",
    r"このブラウザまたはアプリは安全でない",
    r"couldn't sign you in",
    r"无法让您登录",
    r"try using a different browser",
    r"已阻止您登录",
    r"we detected unusual activity",
    r"检测到异常活动",
    r"your computer or network may be sending automated queries",
]

PHONE_REUSE_PATTERNS = [
    r"used too many times",
    r"已使用太多次",
    r"使用次数过多",
    r"this phone number has been used",
    r"此电话号码已被使用",
    r"cannot be used to verify",
    r"无法用于验证",
    r"too many accounts",
]

USERNAME_TAKEN_PATTERNS = [
    r"already taken", r"已被占用", r"すでに使用されています",
    r"bereits vergeben", r"déjà utilisé", r"ya está en uso",
]

CODE_FAIL_PATTERNS = [
    r"didn.t work", r"code is incorrect", r"代码不正确", r"验证码有误",
    r"wrong code", r"incorrect code",
]

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]{3,}@gmail\.com")


# --------------------------------------------------------------------------
# 失败分类
# --------------------------------------------------------------------------
class FailCode:
    BLOCKED = "blocked"              # 指纹/IP 被标记 → 换 seed + 换 IP
    CAPTCHA = "captcha_failed"       # 验证码解不掉 → 换 IP 重开
    CROSSFLOW = "crossflow_verify"   # QR 跨设备验证死路 → 换 seed + 换 IP
    PHONE_REJECTED = "phone_rejected"  # 号码脏 → 只换号
    IP_QUALITY = "ip_quality"        # 出口 IP 是机房/被标记 → 换 IP 再谈
    SMS_TIMEOUT = "sms_timeout"      # 收不到码 → 只换号
    USERNAME = "username_taken"      # 用户名冲突耗尽 → 换 seed
    CODE_WRONG = "code_wrong"        # 码错了 → 只换号
    SELECTOR = "selector_lost"       # DOM 改版 → 需要维护代码
    NAV = "nav_timeout"
    FLOW = "flow_error"
    UNKNOWN = "unknown"


class RegError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass
class Identity:
    first_name: str
    last_name: str
    birthday: str
    gender: str
    password: str
    username_hint: str


@dataclass
class RegistrationResult:
    ok: bool
    email: str = ""
    phone: str = ""
    code: str = ""
    detail: str = ""
    steps: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return f"{self.code}:{self.detail}" if self.detail else self.code


# --------------------------------------------------------------------------
# 身份生成
# --------------------------------------------------------------------------
NAME_BANKS = {
    "en": (["James", "Emma", "Liam", "Olivia", "Noah", "Ava", "Ethan", "Sophia",
            "Mason", "Isabella", "Lucas", "Mia", "Logan", "Charlotte", "Elijah",
            "Amelia", "Oliver", "Harper", "Henry", "Evelyn"],
           ["Smith", "Johnson", "Brown", "Taylor", "Wilson", "Davis", "Clark",
            "Lewis", "Walker", "Hall", "Allen", "Young", "King", "Wright",
            "Scott", "Green", "Baker", "Adams", "Nelson", "Carter"]),
    "ja": (["Haruto", "Yuto", "Sota", "Yui", "Aoi", "Riku", "Hina", "Kaito",
            "Ren", "Sakura", "Koharu", "Minato"],
           ["Sato", "Suzuki", "Takahashi", "Tanaka", "Watanabe", "Ito",
            "Yamamoto", "Nakamura", "Kobayashi", "Kato", "Yoshida"]),
    "de": (["Lukas", "Felix", "Maximilian", "Anna", "Lea", "Jonas", "Marie",
            "Paul", "Leon", "Emilia", "Hannah"],
           ["Muller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer",
            "Wagner", "Becker", "Hoffmann", "Schulz"]),
    "fr": (["Lucas", "Hugo", "Louis", "Emma", "Lea", "Nathan", "Chloe",
            "Jules", "Manon", "Theo"],
           ["Martin", "Bernard", "Dubois", "Thomas", "Robert", "Petit",
            "Richard", "Durand", "Moreau", "Simon"]),
    "es": (["Mateo", "Daniel", "Pablo", "Lucia", "Sofia", "Alvaro",
            "Adrian", "Carmen", "Javier", "Elena"],
           ["Garcia", "Rodriguez", "Martinez", "Lopez", "Sanchez", "Perez",
            "Gonzalez", "Romero", "Torres", "Ruiz"]),
    "pt": (["Miguel", "Arthur", "Heitor", "Alice", "Laura", "Davi",
            "Gabriel", "Beatriz", "Rafael", "Camila"],
           ["Silva", "Santos", "Oliveira", "Souza", "Lima", "Costa",
            "Pereira", "Almeida", "Ferreira", "Rodrigues"]),
    "ko": (["Minjun", "Jiho", "Seojun", "Seoyeon", "Jiwoo", "Hayoon",
            "Doyun", "Sua", "Eunwoo"],
           ["Kim", "Lee", "Park", "Choi", "Jung", "Kang",
            "Cho", "Yoon", "Jang", "Lim"]),
    "zh": (["Wei", "Jun", "Hao", "Xinyi", "Yutong", "Zixuan",
            "Yiran", "Jiahao", "Ruoxi"],
           ["Wang", "Li", "Zhang", "Liu", "Chen", "Yang",
            "Huang", "Zhao", "Wu", "Zhou"]),
    "id": (["Budi", "Adi", "Rizki", "Siti", "Dewi", "Putri",
            "Agus", "Ayu", "Fajar"],
           ["Santoso", "Wijaya", "Pratama", "Saputra", "Hidayat",
            "Kurniawan", "Setiawan", "Nugroho"]),
}

WORD_BANK = [
    "River", "Maple", "Cobalt", "Ember", "Quartz", "Lunar", "Falcon", "Cedar",
    "Onyx", "Ivory", "Harbor", "Raven", "Solstice", "Willow", "Amber",
    "Basalt", "Coral", "Delta", "Flint", "Grove",
]


def generate_identity(locale: str, seed: str) -> Identity:
    rnd = random.Random(seed)
    base = locale.split("-")[0]
    firsts, lasts = NAME_BANKS.get(base, NAME_BANKS["en"])

    first = rnd.choice(firsts)
    last = rnd.choice(lasts)
    birthday = f"{rnd.randint(1988, 2004):04d}-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"
    gender = rnd.choice(["m", "f", "m", "f", "n"])

    pw = f"{rnd.choice(WORD_BANK)}{rnd.choice(WORD_BANK)}{rnd.randint(100, 9999)}!"
    hint = f"{first.lower()}.{last.lower()}{rnd.randint(100, 999)}"
    return Identity(first, last, birthday, gender, pw, hint)


# --------------------------------------------------------------------------
# 注册器
# --------------------------------------------------------------------------
class Registrar:
    def __init__(
        self,
        page: Page,
        humanizer: Humanizer,
        sms: BaseSmsProvider,
        captcha_cfg: CaptchaConfig,
        country_code: str,
        max_steps: int = 30,
        signup_url: str = "",
        crossflow_wait_s: int = 0,
        log: Callable[[str], None] = print,
    ):
        self.page = page
        self.h = humanizer
        self.sms = sms
        self.country = country_code
        self.max_steps = max_steps
        self.signup_url = signup_url
        self.crossflow_wait_s = crossflow_wait_s
        self.log = log
        self.captcha = CaptchaSolver(page, captcha_cfg, humanizer)

        self.steps: list[str] = []
        self.username_used: str = ""
        self.phone: str = ""
        self.phone_attempts = 0
        self.username_attempts = 0

    # ==================================================================
    def run(self, ident: Identity, locale: str = "en-US") -> RegistrationResult:
        hl = locale.split("-")[0] or "en"
        url = self.signup_url or SIGNUP_URL.format(hl=hl)
        self.log(f"  → open {url}")

        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except PWTimeout:
            return RegistrationResult(False, code=FailCode.NAV, detail="goto 45s")
        except Exception as exc:
            return RegistrationResult(False, code=FailCode.NAV, detail=str(exc)[:120])

        # 首屏也要等水合完成，否则第一组输入会被框架清空
        self._wait_network(6000)
        self.h.warmup(random.uniform(3.5, 7.0))
        self._dismiss_consent()

        activation = None
        unknown_streak = 0
        last_tag = ""
        repeat = 0
        try:
            for i in range(self.max_steps):
                time.sleep(random.uniform(0.5, 1.4))
                self._check_block()

                tag = self._signature()
                self.steps.append(tag)
                if tag != (self.steps[-2] if len(self.steps) > 1 else None):
                    self.log(f"  [{i:02d}] state={tag}")

                # 同一步连续卡住说明填了也没被接受（水合覆盖/校验拦截），
                # 空转到步数上限只会浪费号码，早点带着明确 code 退出。
                if tag == last_tag:
                    repeat += 1
                else:
                    last_tag, repeat = tag, 1
                if repeat > 4 and tag in ("name", "birthday", "username",
                                          "password", "phone", "code"):
                    raise RegError(FailCode.FLOW, f"stuck on {tag}")

                if tag == "done":
                    return self._success()

                if tag == "crossflow_device":
                    # 移动身份下的同设备验证：按钮文字为空，只有 aria-label。
                    # 实测 <a aria-label="Continue" jsname="hSRGPd">，纯文本匹配永远打不中。
                    self.log("  ⟳ 同设备验证，尝试 Continue")
                    if self._click_aria(["Continue", "继续", "Weiter", "Continuer"]):
                        time.sleep(random.uniform(2.0, 3.5))
                        if self._signature() not in ("crossflow_device", "crossflow"):
                            self.log("  [OK] 同设备验证通过")
                            continue
                    raise RegError(FailCode.CROSSFLOW, "samedevice check not passed")

                if tag == "crossflow":
                    # 跨设备验证（QR / g.co/verify）：Google 要求一台真实设备点一次。
                    # 配了 crossflow_wait_s 就进入"人工协助"：打印链接、轮询等待，
                    # 操作者在手机上点完，同一会话会自动继续走到手机号步骤。
                    link = extract_verify_link(self._text())
                    if not link:
                        raise RegError(FailCode.CROSSFLOW, "qr gate without link")

                    self.log(f"  [!] 跨设备验证: {link}")
                    if self.crossflow_wait_s <= 0:
                        raise RegError(FailCode.CROSSFLOW, link)

                    self.log(f"  [!] 请在手机打开上面链接（最多等 {self.crossflow_wait_s}s）")
                    deadline = time.time() + self.crossflow_wait_s
                    passed = False
                    while time.time() < deadline:
                        time.sleep(3)
                        if self._signature() != "crossflow":
                            passed = True
                            break
                    if not passed:
                        raise RegError(FailCode.CROSSFLOW, f"{link} timeout")
                    self.log("  [OK] 设备验证已通过，继续")
                    continue

                if tag == "phone_rejected":
                    raise RegError(FailCode.PHONE_REJECTED, "detected on page")

                if tag == "unknown":
                    # 跳转中/客户端渲染中会短暂读不到任何已知元素。
                    # 这里不能立刻判 selector_lost —— 那会让整批停摆。
                    unknown_streak += 1
                    if unknown_streak <= 8:
                        try:
                            self.page.wait_for_load_state("domcontentloaded", timeout=8000)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        continue
                    raise RegError(FailCode.SELECTOR, self._page_snippet())

                unknown_streak = 0

                if tag == "captcha":
                    self.log("  ~ captcha")
                    if not self.captcha.solve():
                        raise RegError(FailCode.CAPTCHA, "solve() returned False")
                    time.sleep(1.5)
                    continue

                if tag == "name":
                    self._fill_name(ident)
                elif tag == "birthday":
                    self._fill_birthday(ident)
                elif tag == "username":
                    self._fill_username(ident)
                elif tag == "password":
                    self._fill_password(ident)
                elif tag == "verify_method":
                    self._choose_phone_method()
                elif tag == "phone":
                    if activation is None:
                        activation = self._request_number()
                    self._enter_phone(activation.phone)
                elif tag == "code":
                    if activation is None:
                        raise RegError(FailCode.FLOW, "code page without activation")
                    self._enter_code(self.sms.wait_for_code(activation))
                elif tag == "agree":
                    self._click_word(AGREE_WORDS)
                elif tag == "skip":
                    self._click_word(SKIP_WORDS)
                else:
                    self._click_word(NEXT_WORDS)

            raise RegError(FailCode.FLOW, f"step budget {self.max_steps} exhausted")

        except RegError as exc:
            # 号码被拒 / 码错 → 换号再来一轮，不换 IP
            if exc.code in (FailCode.PHONE_REJECTED, FailCode.SMS_TIMEOUT, FailCode.CODE_WRONG):
                if activation is not None:
                    self._safe_cancel(activation)
                    activation = None
                retry = self._retry_with_new_number(ident, locale, exc)
                if retry is not None:
                    return retry
            return RegistrationResult(
                False, email=self._guess_email(), phone=self.phone,
                code=exc.code, detail=exc.detail, steps=self.steps,
            )
        except SmsError as exc:
            return RegistrationResult(
                False, email=self._guess_email(), phone=self.phone,
                code=FailCode.SMS_TIMEOUT, detail=str(exc)[:120], steps=self.steps,
            )
        except Exception as exc:
            return RegistrationResult(
                False, email=self._guess_email(), phone=self.phone,
                code=FailCode.UNKNOWN, detail=f"{exc.__class__.__name__}: {str(exc)[:100]}",
                steps=self.steps,
            )
        finally:
            if activation is not None:
                self._safe_finish(activation)

    # ------------------------------------------------------------------
    def _retry_with_new_number(
        self, ident: Identity, locale: str, cause: RegError
    ) -> Optional[RegistrationResult]:
        """号码类失败：保留同一浏览器会话，向 Google 重新提交一个新号码"""
        if self.phone_attempts >= 2:
            return None
        self.phone_attempts += 1
        self.log(f"  ~ number rejected ({cause.code}), retry {self.phone_attempts}/2")

        # 回到电话号码输入这一步
        for _ in range(2):
            self._click_word(["Back", "返回", "Zurück", "Retour", "Volver"])
            time.sleep(1.5)
            if self._signature() in ("phone", "verify_method"):
                break

        if self._signature() not in ("phone", "verify_method", "phone_rejected"):
            return None

        act = None
        try:
            act = self._request_number()
            self._enter_phone(act.phone)
            time.sleep(1.0)
            if self._signature() != "code":
                return None
            code = self.sms.wait_for_code(act)
            self.steps.append("code")
            self._enter_code(code)
            time.sleep(1.5)
            if self._signature() == "done":
                return self._success()
        except (RegError, SmsError) as exc:
            self.log(f"  ~ retry failed: {exc}")
        finally:
            # 号码必须结单，否则平台侧会一直计费/占号
            if act is not None:
                self._safe_finish(act)
        return None

    # ==================================================================
    # 页面签名
    # ==================================================================
    def _exists(self, *selectors: str) -> bool:
        for sel in selectors:
            try:
                el = self.page.query_selector(sel)
                if el and el.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _text(self) -> str:
        try:
            return (self.page.inner_text("body") or "").lower()
        except Exception:
            return ""

    def _page_snippet(self, n: int = 160) -> str:
        t = " ".join(self._text().split())
        return t[:n]

    def _captcha_pending(self) -> bool:
        """
        只认"真的有挑战在屏幕上"。

        不能拿 anchor iframe 的存在性判断：Google 注册页常驻一个 reCAPTCHA
        anchor（Enterprise 徽标），绝大多数会话根本不需要交互，v3 token 在
        提交时自动生成。按 aria-checked 判会把它当成待解验证码，导致每页空转、
        甚至主动点出挑战。

        真正的信号是 bframe（挑战帧）出现 —— 那时才需要音频/求解器介入。
        没点击的 v2 勾选框会在提交时报错并拉出 bframe，下一轮自然接住。
        """
        try:
            return bool(self.page.query_selector('iframe[src*="bframe"]'))
        except Exception:
            return False

    # URL 路径里直接带步骤名，比 DOM 可靠得多
    URL_STEPS = (
        ("/signup/birthdaygender", "birthday"),
        ("/signup/name", "name"),
        ("/signup/username", "username"),
        ("/signup/password", "password"),
        ("/signup/phone", "phone"),
        ("/signup/code", "code"),
    )

    # 每个步骤必须存在的输入，用来确认该步骤真的渲染出来了
    STEP_INPUTS = {
        "name": ['input[name="firstName"]'],
        "birthday": ["#month", "#day"],
        "username": ['input[name="Username"]', 'input[name="username"]'],
        "password": ['input[name="Passwd"]'],
        "phone": ['input[name="phoneNumber"]', "#phoneNumberId"],
        "code": ['input[name="code"]', "#code", 'input[name="smsUserPin"]'],
    }

    def _step_from_url(self, url: str) -> str:
        u = url.lower()
        for key, step in self.URL_STEPS:
            if key in u:
                return step
        return ""

    def _signature(self) -> str:
        url = self.page.url.lower()
        if "myaccount.google.com" in url:
            return "done"

        # 验证码优先级最高：遮罩存在时不能去碰表单
        if self._captcha_pending():
            return "captcha"

        # URL 优先：换步过渡期新旧两套 DOM 会同时存在，
        # 只按 DOM 判断会把"已到生日步"误判成"还在姓名步"。
        url_step = self._step_from_url(url)
        if url_step and self._exists(*self.STEP_INPUTS.get(url_step, [])):
            return url_step

        if self._exists('input[name="firstName"]', 'input[name="lastName"]'):
            return "name"
        if self._exists('input[name="Passwd"]', 'input[name="PasswdAgain"]',
                        'input[name="ConfirmPasswd"]'):
            return "password"
        if self._exists('input[name="username"]', 'input[name="Username"]'):
            return "username"
        if self._exists("#month", 'select[name="month"]', "#year"):
            return "birthday"
        if self._exists('input[name="code"]', "#code", 'input[name="smsUserPin"]'):
            return "code"
        if self._exists('input[name="phoneNumber"]', "#phoneNumberId"):
            return "phone"

        body = self._text()
        if any(re.search(p, body) for p in PHONE_REUSE_PATTERNS):
            return "phone_rejected"
        # 同一设备验证（移动身份）：比 QR 好办，点 Continue 即可
        if is_samedevice_check(self.page.url, body):
            return "crossflow_device"
        # 跨设备验证（QR / g.co/verify）：这是死路，不是手机号输入页。
        # 必须在"要不要填手机号"之前判定，否则会去点一个不存在的号码框。
        if is_crossflow(self.page.url, body):
            return "crossflow"
        # Google 的设备/号码验证门：到这里就必须给真实号码了
        if "verify some info" in body or "verify it" in body and "phone" in body:
            return "verify_method"
        if "welcome" in body and ("manage your google account" in body or "google account" in body):
            return "done"
        if "verify your phone" in body or "电话号码" in body or "電話番号" in body:
            return "verify_method"
        if "terms of service" in body or "服务条款" in body or "利用規約" in body:
            return "agree"
        if "add recovery" in body or "recovery email" in body or "恢复选项" in body:
            return "skip"
        # 用户名步骤的 B 变体（建议邮箱列表）：需要先点"创建自己的地址"
        if is_email_choice(body):
            return "username"
        return "unknown"

    def _check_block(self) -> None:
        body = self._text()
        for pat in BLOCK_PATTERNS:
            if re.search(pat, body):
                raise RegError(FailCode.BLOCKED, pat)

    # ==================================================================
    # 动作
    # ==================================================================
    def _fill(self, selectors: list[str], value: str) -> bool:
        """
        填字段并**回读校验**。

        Google 是 SPA，水合完成前写进 input 的值会被框架覆盖清空，
        表现就是"填了、点了 Next、页面报 Enter your name 不动"。
        所以每次填完都读回 input_value() 比对，不一致就清空重填。
        """
        for sel in selectors:
            el = self.page.query_selector(sel)
            if not el or not el.is_visible():
                continue

            for _attempt in range(3):
                try:
                    el.click()
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.press("Delete")
                except Exception:
                    pass

                try:
                    self.h.type_text(value)          # 已聚焦，不再重复点击
                except Exception:
                    try:
                        el.fill(value)
                    except Exception:
                        pass

                try:
                    got = (el.input_value() or "").strip()
                except Exception:
                    got = value.strip()              # 读不到就认为成功，交给后续校验

                if got == value.strip():
                    return True
                time.sleep(random.uniform(0.4, 0.8))

            return True
        return False

    def _option_selected(self, container: str, label: str) -> bool:
        """回验：选中后容器内会出现 aria-selected=true 的 option，文本即标签"""
        try:
            for o in self.page.query_selector_all(
                f'{container} [role="option"][aria-selected="true"]'
            ):
                if (o.inner_text() or "").strip().lower() == label.lower():
                    return True
            # 退化信号：容器文本收敛成 "Month May" / "Gender Male"
            el = self.page.query_selector(container)
            if el:
                txt = (el.inner_text() or "").strip()
                if txt.lower().endswith(label.lower()):
                    return True
        except Exception:
            pass
        return False

    def _visible_options(self, container: str) -> list:
        try:
            return [o for o in self.page.query_selector_all(f'{container} [role="option"]')
                    if o.is_visible()]
        except Exception:
            return []

    def _pick_option(self, container: str, value: str, label: str) -> bool:
        """
        月份/性别在真机上**不是 <select>**，是常驻 DOM 的自定义 listbox：
            #month  -> [role=option][data-value="1..12"]，未展开时可见数为 0
            #gender -> Female=2 / Male=1 / Rather not say=3

        两个坑：
          1. 两组的 data-value 有重叠（Male=1 与 January=1），必须按容器作用域取；
          2. 已展开时再点容器会**关闭**它，所以点之前先看可见选项数。

        点完必须用 aria-selected 回验，不通过就重试 —— 只"点了"不等于"选中了"，
        选不中会导致 Next 静默不前进（表现为卡在同一步）。
        """
        el = self.page.query_selector(container)
        if not el:
            return False

        # 旧版：真 <select>（Google 会 A/B），直接选，无需展开/回验
        try:
            if (el.evaluate("e => e.tagName") or "").upper() == "SELECT":
                for kw in ({"value": value}, {"label": label}):
                    try:
                        el.select_option(**kw)
                        return True
                    except Exception:
                        continue
                return False
        except Exception:
            pass

        for _attempt in range(3):
            if self._option_selected(container, label):
                return True

            if not self._visible_options(container):
                try:
                    (self.h.click_element(el) if self.h else el.click())
                except Exception:
                    pass
                time.sleep(random.uniform(0.7, 1.0))

            target = None
            for opt in self._visible_options(container):
                try:
                    dv = opt.get_attribute("data-value")
                    text = (opt.inner_text() or "").strip()
                    if dv == value or text.lower() == label.lower():
                        target = opt
                        break
                except Exception:
                    continue

            if target is None:
                try:
                    self.page.keyboard.press("Escape")
                except Exception:
                    pass
                time.sleep(0.3)
                continue

            try:
                (self.h.click_element(target) if self.h else target.click())
            except Exception:
                pass
            time.sleep(random.uniform(0.45, 0.75))

            if self._option_selected(container, label):
                return True

            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            time.sleep(0.3)

        return False

    def _click_word(self, words: list[str]) -> bool:
        for w in words:
            try:
                loc = self.page.get_by_role("button", name=w, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    el = loc.first.element_handle()
                    if el is not None:
                        self.h.click_element(el)
                        time.sleep(random.uniform(0.8, 1.8))
                        return True
            except Exception:
                continue
        js = """
        (words) => {
          const wanted = words.map(w => w.toLowerCase());
          // 第一轮：语义上的按钮
          let nodes = [...document.querySelectorAll(
            'button, div[role=button], span[role=button], a[role=button], input[type=submit]'
          )];
          for (const n of nodes) {
            const t = (n.innerText || n.value || '').trim().toLowerCase();
            if (t && wanted.includes(t)) { n.click(); return t; }
          }
          // 第二轮：Google 常把"链接式操作"渲染成普通 span/div/a，
          // 用叶子节点 + 精确文本兜底，避免点到容器上
          nodes = [...document.querySelectorAll('a, span, div, li')];
          for (const n of nodes) {
            if (n.children.length > 2) continue;
            const t = (n.innerText || '').trim().toLowerCase();
            if (t && wanted.includes(t)) { n.click(); return t; }
          }
          return null;
        }
        """
        try:
            if self.page.evaluate(js, words):
                time.sleep(random.uniform(0.8, 1.8))
                return True
        except Exception:
            pass
        return False

    def _click_action_text(self, pattern: str) -> bool:
        """
        点"文字型操作"（如 Create your own Gmail address）。

        这类元素通常不是 <button>：文字散在嵌套 span 里，
        querySelectorAll 按 innerText 精确匹配会全部落空。
        Playwright 的 text 引擎会返回**最小的**匹配元素，
        再用 closest('a,button,[role=button]') 上溯到真正可点的祖先。
        """
        try:
            loc = self.page.get_by_text(re.compile(pattern, re.I))
            if loc.count() == 0:
                return False
            handle = loc.first.element_handle()
            if handle is None:
                return False
            self.page.evaluate(
                """(e) => {
                    const t = e.closest('a,button,[role=button],[jsname]') || e;
                    t.click();
                }""",
                handle,
            )
            time.sleep(random.uniform(0.6, 1.2))
            return True
        except Exception:
            return False

    def _click_aria(self, labels: list[str]) -> bool:
        """
        按 aria-label 点。Google 的"继续"经常是 <a aria-label="Continue"> 且**没有文本**，
        所有按 innerText 匹配的办法（get_by_role、JS 文本匹配）都会落空。
        """
        for lab in labels:
            for sel in (f'[aria-label="{lab}"]', f'[aria-label*="{lab}" i]'):
                try:
                    els = self.page.query_selector_all(sel)
                except Exception:
                    continue
                for el in els:
                    try:
                        if not el.is_visible():
                            continue
                        if self.h:
                            self.h.click_element(el)
                        else:
                            el.click()
                        time.sleep(random.uniform(0.8, 1.6))
                        return True
                    except Exception:
                        continue
        return False

    def _next(self) -> None:
        self.h.pre_submit()
        # 关键：DOM 里有值 ≠ 框架模型里有值。Google 对 input 事件有防抖，
        # 立刻点 Next 会用旧状态校验，报 "Enter your name" 而页面明明填好了。
        # 所以提交前固定留一段消化时间（与 behavior 配置无关的下限）。
        time.sleep(0.7)
        # 输入框的自动补全下拉会浮在按钮上吃掉点击，先关掉
        try:
            self.page.keyboard.press("Escape")
        except Exception:
            pass
        time.sleep(0.2)
        if not self._click_word(NEXT_WORDS):
            try:
                btns = self.page.query_selector_all("button")
                if btns:
                    self.h.click_element(btns[-1])
            except Exception:
                pass
        # SPA 换步：必须等网络静默，否则下一步还在旧 DOM 上操作，
        # 表现就是"填了但没生效 / 卡在同一步"。
        self._wait_network()
        time.sleep(random.uniform(0.4, 0.9))

    def _wait_network(self, timeout_ms: int = 4000) -> None:
        """
        只等很短的时间。Google 页面有长轮询，networkidle 经常等满超时；
        而注册表单空闲一段时间会自己重置，等得越久越容易把已填内容冲掉。
        真正的"到没到下一步"由主循环的页面签名判定，不靠这里。
        """
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except Exception:
            pass

    # ==================================================================
    # 各步
    # ==================================================================
    def _dismiss_consent(self) -> None:
        for w in ("Accept all", "全部接受", "Alle akzeptieren", "Tout accepter",
                  "Aceptar todo", "Accetta tutto", "I agree", "同意"):
            try:
                loc = self.page.get_by_role("button", name=w, exact=False)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=3000)
                    time.sleep(1.2)
                    return
            except Exception:
                continue

    def _fill_name(self, ident: Identity) -> None:
        self.h.scroll_around(1)
        if not self._fill(['input[name="firstName"]'], ident.first_name):
            raise RegError(FailCode.SELECTOR, "firstName not found")
        time.sleep(random.uniform(0.3, 0.9))
        self._fill(['input[name="lastName"]'], ident.last_name)
        self._next()

    def _fill_birthday(self, ident: Identity) -> None:
        y, m, d = ident.birthday.split("-")
        mi = int(m)
        month_names = ["January", "February", "March", "April", "May", "June", "July",
                       "August", "September", "October", "November", "December"]

        if not self._pick_option("#month", str(mi), month_names[mi - 1]):
            raise RegError(FailCode.SELECTOR, "month listbox 无法选中")

        # 真机映射：Male=1, Female=2, Rather not say=3
        g_value = {"m": "1", "f": "2", "n": "3"}[ident.gender]
        g_label = {"m": "Male", "f": "Female", "n": "Rather not say"}[ident.gender]
        if not self._pick_option("#gender", g_value, g_label):
            raise RegError(FailCode.SELECTOR, "gender listbox 无法选中")

        if not self._fill(["#day", 'input[name="day"]'], str(int(d))):
            raise RegError(FailCode.SELECTOR, "day input 不存在")
        self.page.keyboard.press("Tab")
        time.sleep(random.uniform(0.2, 0.5))

        if not self._fill(["#year", 'input[name="year"]'], y):
            raise RegError(FailCode.SELECTOR, "year input 不存在")
        self.page.keyboard.press("Tab")
        time.sleep(random.uniform(0.3, 0.7))

        self._next()

    def _fill_username(self, ident: Identity) -> None:
        hint = ident.username_hint
        if self.username_attempts:
            hint = f"{hint}{random.randint(10, 9999)}"

        # B 变体：先点"创建自己的 Gmail 地址"才能拿到输入框
        sel_used = None
        for _attempt in range(3):
            for sel in ('input[name="Username"]', 'input[name="username"]'):
                if self.page.query_selector(sel):
                    sel_used = sel
                    break
            if sel_used:
                break
            # 先试文字型操作（Google 把这类链接渲染成嵌套 span）
            if not self._click_action_text(r"own gmail address|创建您自己的 ?gmail|gmail アドレスを作成"):
                if not self._click_word([
                    "Create your own Gmail address", "创建您自己的 Gmail 地址",
                    "建立自己的 Gmail 地址", "Gmail アドレスを作成",
                    "Eigene Gmail-Adresse erstellen",
                ]):
                    break
            # 点了之后输入框可能要等一会才渲染，轮询而不是死等一次
            for _ in range(10):
                time.sleep(0.5)
                if self.page.query_selector('input[name="Username"]') or \
                        self.page.query_selector('input[name="username"]'):
                    break

        if not sel_used:
            raise RegError(FailCode.SELECTOR, "username input not found")

        if not self._fill([sel_used], hint):
            raise RegError(FailCode.SELECTOR, "username input not fillable")
        time.sleep(random.uniform(1.0, 2.2))

        # 读回实际值 —— 注册成功后 Gmail 地址就是这个
        el = self.page.query_selector(sel_used)
        if el:
            try:
                self.username_used = (el.input_value() or hint).strip()
            except Exception:
                self.username_used = hint

        body = self._text()
        if any(re.search(p, body) for p in USERNAME_TAKEN_PATTERNS):
            self.username_attempts += 1
            if self.username_attempts >= 3:
                raise RegError(FailCode.USERNAME, f"after {self.username_attempts} tries")
            self.log(f"  ~ username taken, retry {self.username_attempts}/3")
            time.sleep(1.0)
            return

        self._next()

    def _fill_password(self, ident: Identity) -> None:
        # 真机确认框是 PasswdAgain（不是 ConfirmPasswd），两个都兼容
        if not self._fill(['input[name="Passwd"]'], ident.password):
            raise RegError(FailCode.SELECTOR, "password input 不存在")
        time.sleep(random.uniform(0.4, 1.0))
        if not self._fill(['input[name="PasswdAgain"]', 'input[name="ConfirmPasswd"]'],
                          ident.password):
            raise RegError(FailCode.SELECTOR, "confirm password input 不存在")
        self._next()

    def _choose_phone_method(self) -> None:
        for label in ["Phone number", "电话号码", "電話番号", "Telefonnummer",
                      "Numéro de téléphone", "Número de teléfono", "Numero di telefono"]:
            try:
                loc = self.page.get_by_label(label, exact=False)
                if loc.count() > 0:
                    loc.first.click(timeout=3000)
                    time.sleep(0.6)
                    break
            except Exception:
                continue
        self._next()

    def _request_number(self):
        cid = country_id_for(self.country)
        self.log(f"  → SMS number country={self.country}/{cid}")
        act = self.sms.request_number(cid, self.sms.cfg.get("service_code", "go"))
        self.phone = act.phone
        return act

    def _enter_phone(self, phone: str) -> None:
        digits = phone.lstrip("+")
        for sel in ("#countryList", 'select[name="countryList"]'):
            el = self.page.query_selector(sel)
            if el:
                try:
                    el.select_option(value=self.country)
                except Exception:
                    pass
                break

        if not self._fill(['input[name="phoneNumber"]', "#phoneNumberId"], digits):
            raise RegError(FailCode.SELECTOR, "phone input not found")
        self._next()

        time.sleep(random.uniform(1.0, 2.0))
        body = self._text()
        if any(re.search(p, body) for p in PHONE_REUSE_PATTERNS):
            raise RegError(FailCode.PHONE_REJECTED, "number exhausted")

    def _enter_code(self, code: str) -> None:
        if not code:
            raise RegError(FailCode.SMS_TIMEOUT, "empty code")
        self.log(f"  → code {code[:2]}****")
        if not self._fill(['input[name="code"]', "#code", 'input[name="smsUserPin"]'], code):
            raise RegError(FailCode.SELECTOR, "code input not found")
        self._next()

        time.sleep(random.uniform(1.2, 2.4))
        body = self._text()
        if any(re.search(p, body) for p in CODE_FAIL_PATTERNS):
            raise RegError(FailCode.CODE_WRONG, "google rejected the code")

    # ==================================================================
    # 收尾
    # ==================================================================
    def _success(self) -> RegistrationResult:
        time.sleep(random.uniform(1.5, 3.0))
        # 换号重试这条路径不会经过主循环的 tag 记录，补上收尾状态，
        # 否则库里的 last_step 会停在 "phone"，看起来像没走完。
        if not self.steps or self.steps[-1] != "done":
            self.steps.append("done")
        email = self._guess_email()
        self.log(f"  [OK] success email={email or '(unknown)'}")
        return RegistrationResult(True, email=email, phone=self.phone,
                                  code="ok", steps=self.steps)

    def _guess_email(self) -> str:
        # 1) 页面上直接出现 gmail 地址（最可信）
        try:
            m = EMAIL_RE.search(self.page.inner_text("body"))
            if m:
                return m.group(0)
        except Exception:
            pass

        # 2) data-email / mail 链接
        for sel in ("[data-email]", 'a[href*="mail.google.com"]'):
            try:
                el = self.page.query_selector(sel)
                if el:
                    v = (el.get_attribute("data-email") or el.inner_text() or "").strip()
                    if v and "@" in v:
                        return v
            except Exception:
                continue

        # 3) 用户名即 Gmail 地址 —— 最稳的兜底
        if self.username_used:
            u = self.username_used.split("@")[0]
            return f"{u}@gmail.com"
        return ""

    def _safe_finish(self, act) -> None:
        try:
            self.sms.finish(act)
        except Exception:
            pass

    def _safe_cancel(self, act) -> None:
        try:
            self.sms.cancel(act)
        except Exception:
            pass
