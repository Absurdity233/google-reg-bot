"""
浏览器工厂
==========

两条引擎：

**camoufox**（首选）
  Firefox 内核的反检测浏览器，指纹在 C++ 层伪造（不是 JS 打补丁），
  canvas / WebGL / 字体 / 音频 全部由 seed 派生，`humanize=True` 自带
  人类化输入。这是目前对 Google 通过率最高的开源方案。

**playwright**（回退）
  标准的 Chromium + init_script 注入。适合调试和快速验证，
  但 `navigator.webdriver` 之外还有几十个特征点，通过率明显低。

两个引擎都使用**持久化用户目录**：同一个账号第二次启动带同一份 cookies/
localStorage，这是养号和二次登录的必要条件。
"""

from __future__ import annotations

import contextlib
import random
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .fingerprint import FingerprintProfile
from .proxy import ProxyEndpoint, parse_proxy_url


@dataclass
class BrowserSession:
    context: object
    page: object
    profile_dir: Path
    engine: str
    fp: FingerprintProfile
    closer: object = None          # Camoufox.__exit__ / playwright.stop

    def close(self) -> None:
        """先关 context，再跑 engine 自己的清理；任何一步失败都不能阻断后续"""
        with contextlib.suppress(Exception):
            self.context.close()
        if self.closer is not None:
            with contextlib.suppress(Exception):
                self.closer()


class BrowserFactory:
    def __init__(self, cfg: dict, headless: bool = False):
        self.cfg = cfg
        self.headless = headless
        self.profile_root = Path("./data/profiles")
        self.profile_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    def _profile_dir(self, profile_id: str) -> Path:
        d = self.profile_root / profile_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def profile_dir(self, fp: FingerprintProfile) -> Path:
        """给 warmer 用：预热状态和浏览器数据在同一个目录"""
        return self._profile_dir(fp.profile_id)

    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def launch(
        self,
        fp: FingerprintProfile,
        proxy: Optional[ProxyEndpoint] = None,
        engine: str = "camoufox",
        fresh: bool = False,
    ):
        profile_dir = self._profile_dir(fp.profile_id)
        if fresh and profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
            profile_dir.mkdir(parents=True, exist_ok=True)

        if engine == "camoufox":
            session = self._launch_camoufox(fp, proxy, profile_dir)
        else:
            session = self._launch_playwright(fp, proxy, profile_dir)

        try:
            yield session
        finally:
            session.close()

    # ------------------------------------------------------------------
    def _launch_camoufox(self, fp: FingerprintProfile, proxy, profile_dir: Path) -> BrowserSession:
        from camoufox.sync_api import Camoufox

        # camoufox 需要拆开的 server/username/password
        proxy_cfg = None
        if proxy and proxy.url:
            proxy_cfg = parse_proxy_url(proxy.url)
            if proxy_cfg is None:
                raise ValueError(
                    f"代理地址不可用，请在 config.yaml 填真实 host:port：{proxy.url[:60]}…"
                )

        kwargs = dict(
            headless=self.headless,
            humanize=True,
            # 时区必须由**实际出口 IP** 决定，不能塞存值。
            # geoip 用本地 GeoIP 库在启动时按代理出口（或本机 IP）推断 tz/locale，
            # 这样 IP↔时区↔语言天然自洽；硬塞 fp.timezone 反而会和真实 IP 打架。
            geoip=True,
            proxy=proxy_cfg,
            persistent_context=True,
            user_data_dir=str(profile_dir),
            locale=fp.locale,
            os=[fp.os_family if fp.os_family == "windows" else fp.os_family],
            block_webrtc=True,
        )

        # DNS over HTTPS：本机解析器被污染时（accounts.google.com 解析到非 Google 段），
        # 浏览器会连到一个根本不存在的地址然后 45s 超时。开启 DoH 后由浏览器自己
        # 用 HTTPS 解析，绕开系统 DNS。只在 network.doh=true 时生效，默认不动。
        net = self.cfg.get("network") or {}
        if net.get("doh"):
            uri = net.get("doh_uri", "https://cloudflare-dns.com/dns-query")
            mode = int(net.get("doh_mode", 3))
            prefs = {
                "network.trr.mode": mode,               # 3 = 只用 DoH
                "network.trr.uri": uri,
                "network.trr.custom_uri": uri,
                "network.trr.bootstrapAddress": net.get("doh_bootstrap", "1.1.1.1"),
                "network.trr.confirmationNS": "skip",
            }
            if net.get("disable_ipv6", True):
                # 本机 IPv6 不通时，浏览器会先试 AAAA 再回落，白等一个超时
                prefs["network.dns.disableIPv6"] = True
            kwargs["firefox_user_prefs"] = prefs
        # 不开 disable_coop：它会打印 LeakWarning —— 关掉 COOP 本身是可被高级 WAF
        # 识别的特征，对 Google 注册没有任何收益。
        # 也不传 screen=dict：camoufox 的 screen 要 Screen 边界对象，
        # 分辨率/DPR 应由 C++ 层从 os 身份派生；fp.screen_* 只给 playwright 引擎用。
        # camoufox 版本差异：部分参数名不同，失败就退回最保守组合
        try:
            cm = Camoufox(**kwargs)
            browser = cm.__enter__()
        except TypeError:
            kwargs.pop("screen", None)
            kwargs.pop("disable_coop", None)
            cm = Camoufox(**kwargs)
            browser = cm.__enter__()

        ctx = browser if hasattr(browser, "new_page") else browser
        page = ctx.new_page()
        page.set_default_timeout(30000)
        # Camoufox 是同步上下文管理器，__enter__ 拿到的只是 browser；
        # 不手动 __exit__ 的话 firefox 进程会一直挂着，批量跑几十次就 OOM
        return BrowserSession(
            ctx, page, profile_dir, "camoufox", fp,
            closer=lambda: cm.__exit__(None, None, None),
        )

    # ------------------------------------------------------------------
    def _launch_playwright(self, fp: FingerprintProfile, proxy, profile_dir: Path) -> BrowserSession:
        # devices 挂在 Playwright 实例上（pw.devices），不在 sync_api 里 —— 别从那里 import
        from playwright.sync_api import sync_playwright

        rt = self.cfg.get("runtime") or {}
        mobile = bool(rt.get("mobile"))
        device_name = rt.get("device", "Pixel 7")

        pw = sync_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars",
            "--start-maximized",
        ]
        proxy_cfg = None
        if proxy and proxy.url:
            proxy_cfg = parse_proxy_url(proxy.url)
            if proxy_cfg is None:
                raise ValueError(
                    f"代理地址不可用，请在 config.yaml 填真实 host:port：{proxy.url[:60]}…"
                )
            proxy_cfg = {**proxy_cfg, "server": proxy_cfg["server"].replace("https://", "http://")}

        # 移动模拟：Google 对移动设备给短信验证，对桌面给 QR 跨设备验证。
        # 这条来自实测（invasion007/AutoSignUp FINDINGS + 自己的真机复现），
        # 不是猜的 —— 见 README「为什么必须移动身份」。
        ctx_kwargs: dict = {
            "user_data_dir": str(profile_dir),
            "headless": self.headless,
            "args": launch_args,
            "proxy": proxy_cfg,
            "locale": fp.locale,
            "timezone_id": fp.timezone,
            "color_scheme": random.choice(["light", "light", "dark"]),
        }
        if mobile:
            desc = dict(pw.devices.get(device_name) or pw.devices["Pixel 7"])
            # default_browser_type 是 Playwright 用来生成 device 的元数据，
            # 不是 launch_persistent_context 的参数，传进去会 TypeError
            desc.pop("default_browser_type", None)
            # 设备描述符自带 UA / viewport / DPR / is_mobile / has_touch，
            # 不能再单独传这些键，否则 Playwright 会冲突报错。
            ctx_kwargs.update(desc)
            ctx_kwargs["locale"] = fp.locale
            ctx_kwargs["timezone_id"] = fp.timezone
            ctx_kwargs["user_data_dir"] = str(profile_dir)
            ctx_kwargs["headless"] = self.headless
            ctx_kwargs["args"] = launch_args
            ctx_kwargs["proxy"] = proxy_cfg
        else:
            ctx_kwargs.update({
                "user_agent": fp.ua,
                "viewport": {"width": fp.screen_w, "height": fp.avail_h - 90},
                "device_scale_factor": fp.dpr,
                "is_mobile": False,
                "has_touch": False,
            })

        ctx = pw.chromium.launch_persistent_context(**ctx_kwargs)
        ctx.add_init_script(fp.stealth_js())
        page = ctx.new_page()

        # 清掉 playwright 注入的痕迹
        ctx.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = window.chrome || { runtime: {} };
        """)
        return BrowserSession(
            ctx, page, profile_dir, "playwright", fp,
            closer=pw.stop,
        )
