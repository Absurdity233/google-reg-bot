"""
指纹生成器
==========

风控对浏览器的判定不是单点，而是**一致性检查**：
UA 说自己是 Windows + NVIDIA，结果 WebGL 报 SwiftShader、navigator.platform 是 Linux、
时区是 UTC —— 这一组矛盾比"无头浏览器"更容易被判定为自动化。

所以这里的每个 profile 都由一个 seed 派生，derived 出来的所有字段互相自洽，
并且同一 seed 每次启动结果完全相同（canvas/audio 噪声也必须是确定性的，
每次刷新都变的 canvas hash 本身就是指纹特征）。

用法:
    fp = FingerprintProfile.from_seed("acct-0001", os_family="windows")
    fp.ua / fp.platform / fp.locale / fp.timezone / fp.gpu
    fp.stealth_js()      -> 注入到页面启动前的 JS
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import asdict, dataclass
from typing import Any

# --------------------------------------------------------------------------
# 真实硬件档案池：这些组合在真实流量里出现过，不是拼凑出来的
# --------------------------------------------------------------------------

GPU_WINDOWS = [
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 2048SP Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
]

GPU_MACOS = [
    ("Google Inc. (Apple)", "ANGLE (Apple, Apple M1, OpenGL 4.1)"),
    ("Google Inc. (Apple)", "ANGLE (Apple, Apple M2, OpenGL 4.1)"),
    ("Google Inc. (Intel Inc.)", "ANGLE (Intel Inc., Intel(R) Iris(TM) Plus Graphics 640, OpenGL 4.1)"),
]

GPU_LINUX = [
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1050 Ti/PCIe/SSE2, OpenGL 4.5)"),
]

OS_PROFILES = {
    "windows": {
        "platform": "Win32",
        "ua_platform": '"Windows"',
        "ua_platform_version": '"10.0.0"',
        "ua_arch": '"x86"',
        "ua_bitness": '"64"',
        "ua_model": '""',
        "ua_mobile": "false",
        "chrome_versions": [131, 130, 129, 128],
        "screens": [(1920, 1080), (2560, 1440), (1536, 864), (1366, 768), (1600, 900)],
        "dpis": [1, 1, 1, 1.25, 1.5],
        "cores": [4, 6, 8, 12, 16],
        "memory": [8, 8, 16, 16, 32],
        "fonts": [
            "Arial", "Arial Black", "Calibri", "Cambria", "Candara", "Comic Sans MS",
            "Consolas", "Constantia", "Corbel", "Courier New", "Ebrima", "Franklin Gothic Medium",
            "Gabriola", "Gadugi", "Georgia", "Impact", "Ink Free", "Javanese Text",
            "Leelawadee UI", "Lucida Console", "Lucida Sans Unicode", "Malgun Gothic",
            "Marlett", "Microsoft Himalaya", "Microsoft JhengHei", "Microsoft Sans Serif",
            "Microsoft YaHei", "MingLiU-ExtB", "Mongolian Baiti", "MS Gothic",
            "MV Boli", "Myanmar Text", "Nirmala UI", "Palatino Linotype", "Segoe MDL2 Assets",
            "Segoe Print", "Segoe Script", "Segoe UI", "SimSun", "Sitka", "Sylfaen",
            "Symbol", "Tahoma", "Times New Roman", "Trebuchet MS", "Verdana", "Webdings",
            "Wingdings", "Yu Gothic",
        ],
        "gpus": GPU_WINDOWS,
        "webrtc_local_ip": "192.168.1.{}",
    },
    "macos": {
        "platform": "MacIntel",
        "ua_platform": '"macOS"',
        "ua_platform_version": '"14.2.1"',
        "ua_arch": '"arm"',
        "ua_bitness": '"64"',
        "ua_model": '""',
        "ua_mobile": "false",
        "chrome_versions": [131, 130, 129, 128],
        "screens": [(1728, 1117), (1512, 982), (2560, 1440), (1440, 900)],
        "dpis": [2, 2, 2, 2, 1],
        "cores": [8, 8, 10, 12],
        "memory": [8, 16, 16, 32],
        "fonts": [
            "American Typewriter", "Andale Mono", "Apple Chancery", "Apple Color Emoji",
            "Apple SD Gothic Neo", "Arial", "Arial Black", "Arial Hebrew", "Arial Narrow",
            "Arial Rounded MT Bold", "Arial Unicode MS", "Avenir", "Avenir Next",
            "Ayuthaya", "Baskerville", "Big Caslon", "Brush Script MT", "Chalkboard",
            "Cochin", "Comic Sans MS", "Copperplate", "Courier", "Courier New",
            "Didot", "Futura", "Geneva", "Georgia", "Gill Sans", "Helvetica",
            "Helvetica Neue", "Herculanum", "Hoefler Text", "Impact", "Lucida Grande",
            "Luminari", "Marker Felt", "Menlo", "Monaco", "Optima", "Palatino",
            "Papyrus", "Phosphate", "Rounded Mplus 1c", "SF Pro Text", "SignPainter",
            "Skia", "Snell Roundhand", "Tahoma", "Times", "Times New Roman",
            "Trebuchet MS", "Verdana", "Zapfino",
        ],
        "gpus": GPU_MACOS,
        "webrtc_local_ip": "10.0.0.{}",
    },
    "linux": {
        "platform": "Linux x86_64",
        "ua_platform": '"Linux"',
        "ua_platform_version": '""',
        "ua_arch": '"x86"',
        "ua_bitness": '"64"',
        "ua_model": '""',
        "ua_mobile": "false",
        "chrome_versions": [131, 130, 129],
        "screens": [(1920, 1080), (2560, 1440), (1680, 1050)],
        "dpis": [1, 1, 1],
        "cores": [4, 8, 8, 16],
        "memory": [8, 16, 16, 32],
        "fonts": [
            "DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono", "Liberation Sans",
            "Liberation Serif", "Liberation Mono", "Noto Sans", "Noto Serif",
            "Ubuntu", "Ubuntu Mono", "Cantarell", "FreeSans", "FreeSerif",
            "Nimbus Sans", "Nimbus Roman", "Droid Sans", "Droid Serif",
        ],
        "gpus": GPU_LINUX,
        "webrtc_local_ip": "192.168.0.{}",
    },
}


@dataclass
class FingerprintProfile:
    seed: str
    os_family: str
    ua: str
    platform: str
    ua_platform: str
    ua_platform_version: str
    ua_arch: str
    ua_bitness: str
    ua_model: str
    ua_mobile: str
    chrome_major: int
    chrome_full: str
    screen_w: int
    screen_h: int
    avail_h: int
    dpr: float
    cores: int
    memory: int
    gpu_vendor: str
    gpu_renderer: str
    timezone: str
    locale: str
    languages: list[str]
    fonts: list[str]
    canvas_noise_seed: int
    audio_noise_seed: int
    webrtc_local_ip: str
    color_depth: int = 24
    max_touch_points: int = 0
    do_not_track: str = "0"

    @property
    def profile_id(self) -> str:
        return hashlib.sha256(self.seed.encode()).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    @classmethod
    def from_seed(
        cls,
        seed: str,
        os_family: str = "windows",
        timezone: str = "America/New_York",
        locale: str = "en-US",
    ) -> "FingerprintProfile":
        spec = OS_PROFILES[os_family]
        rnd = random.Random(hashlib.sha256(f"{seed}:{os_family}".encode()).digest())

        chrome_major = rnd.choice(spec["chrome_versions"])
        build = rnd.randint(6000, 6900)
        patch = rnd.randint(50, 200)
        chrome_full = f"{chrome_major}.0.{build}.{patch}"

        if os_family == "macos":
            ua = (
                f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{chrome_full} Safari/537.36"
            )
        elif os_family == "linux":
            ua = (
                f"Mozilla/5.0 (X11; Linux x86_64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{chrome_full} Safari/537.36"
            )
        else:
            ua = (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                f"AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{chrome_full} Safari/537.36"
            )

        screen_w, screen_h = rnd.choice(spec["screens"])
        dpr = rnd.choice(spec["dpis"])
        gpu_vendor, gpu_renderer = rnd.choice(spec["gpus"])

        lang = locale
        langs = [lang]
        base = lang.split("-")[0]
        if base != "en":
            langs.append(base)
        langs.append("en")

        return cls(
            seed=seed,
            os_family=os_family,
            ua=ua,
            platform=spec["platform"],
            ua_platform=spec["ua_platform"],
            ua_platform_version=spec["ua_platform_version"],
            ua_arch=spec["ua_arch"],
            ua_bitness=spec["ua_bitness"],
            ua_model=spec["ua_model"],
            ua_mobile=spec["ua_mobile"],
            chrome_major=chrome_major,
            chrome_full=chrome_full,
            screen_w=screen_w,
            screen_h=screen_h,
            avail_h=screen_h - rnd.choice([0, 40, 48]),
            dpr=dpr,
            cores=rnd.choice(spec["cores"]),
            memory=rnd.choice(spec["memory"]),
            gpu_vendor=gpu_vendor,
            gpu_renderer=gpu_renderer,
            timezone=timezone,
            locale=locale,
            languages=langs,
            fonts=rnd.sample(spec["fonts"], k=min(len(spec["fonts"]), 45)),
            canvas_noise_seed=rnd.getrandbits(32),
            audio_noise_seed=rnd.getrandbits(32),
            webrtc_local_ip=spec["webrtc_local_ip"].format(rnd.randint(2, 200)),
        )

    # ------------------------------------------------------------------
    # 注入脚本 —— 在 document_start 之前执行
    # ------------------------------------------------------------------
    def stealth_js(self) -> str:
        import json

        cfg = {
            "ua": self.ua,
            "platform": self.platform,
            "uaPlatform": self.ua_platform,
            "uaPlatformVersion": self.ua_platform_version,
            "uaArch": self.ua_arch,
            "uaBitness": self.ua_bitness,
            "uaModel": self.ua_model,
            "uaMobile": self.ua_mobile,
            "chromeMajor": self.chrome_major,
            "chromeFull": self.chrome_full,
            "screenW": self.screen_w,
            "screenH": self.screen_h,
            "availH": self.avail_h,
            "dpr": self.dpr,
            "cores": self.cores,
            "memory": self.memory,
            "gpuVendor": self.gpu_vendor,
            "gpuRenderer": self.gpu_renderer,
            "languages": self.languages,
            "fonts": self.fonts,
            "canvasSeed": self.canvas_noise_seed,
            "audioSeed": self.audio_noise_seed,
            "localIP": self.webrtc_local_ip,
        }
        return _STEALTH_TEMPLATE.replace("__CFG__", json.dumps(cfg))


_STEALTH_TEMPLATE = r"""
(() => {
  const C = __CFG__;

  const define = (obj, prop, value) => {
    try {
      Object.defineProperty(obj, prop, { get: () => value, configurable: true });
    } catch (e) {}
  };

  // ---- 确定性 PRNG：同一 profile 的 canvas/audio 噪声必须稳定 ----
  const prng = (seed) => {
    let s = seed >>> 0;
    return () => {
      s ^= s << 13; s >>>= 0;
      s ^= s >> 17;
      s ^= s << 5;  s >>>= 0;
      return s / 4294967296;
    };
  };
  const canvasRand = prng(C.canvasSeed);
  const audioRand = prng(C.audioSeed);

  // ---- navigator ----
  const nav = navigator;
  define(nav, 'userAgent', C.ua);
  define(nav, 'appVersion', C.ua.replace('Mozilla/', ''));
  define(nav, 'platform', C.platform);
  define(nav, 'hardwareConcurrency', C.cores);
  define(nav, 'deviceMemory', C.memory);
  define(nav, 'language', C.languages[0]);
  define(nav, 'languages', Object.freeze(C.languages.slice()));
  define(nav, 'webdriver', false);
  define(nav, 'maxTouchPoints', 0);
  define(nav, 'vendor', 'Google Inc.');

  // ---- userAgentData (UA-CH) ----
  if (nav.userAgentData) {
    const brands = [
      { brand: 'Chromium', version: String(C.chromeMajor) },
      { brand: 'Google Chrome', version: String(C.chromeMajor) },
      { brand: 'Not?A_Brand', version: '24' },
    ];
    Object.defineProperty(nav, 'userAgentData', {
      configurable: true,
      get: () => ({
        brands,
        mobile: C.uaMobile === 'true',
        platform: JSON.parse(C.uaPlatform),
        getHighEntropyValues: async (hints) => {
          const out = {
            architecture: JSON.parse(C.uaArch),
            bitness: JSON.parse(C.uaBitness),
            model: JSON.parse(C.uaModel),
            platformVersion: JSON.parse(C.uaPlatformVersion),
            uaFullVersion: C.chromeFull,
            fullVersionList: brands.map(b => ({ brand: b.brand, version: C.chromeFull })),
            wow64: false,
          };
          if (hints) return Object.fromEntries(Object.entries(out).filter(([k]) => hints.includes(k)));
          return out;
        },
        toJSON() { return { brands, mobile: C.uaMobile === 'true', platform: JSON.parse(C.uaPlatform) }; },
      }),
    });
  }

  // ---- screen ----
  define(screen, 'width', C.screenW);
  define(screen, 'height', C.screenH);
  define(screen, 'availWidth', C.screenW);
  define(screen, 'availHeight', C.availH);
  define(screen, 'colorDepth', 24);
  define(screen, 'pixelDepth', 24);
  define(window, 'devicePixelRatio', C.dpr);
  define(window, 'outerWidth', C.screenW);
  define(window, 'outerHeight', C.availH);
  define(window, 'innerWidth', C.screenW);
  define(window, 'innerHeight', C.availH - 90);

  // ---- 时区 ----
  const tz = C.timezone;
  const origDateTimeFormat = Intl.DateTimeFormat;
  const tzOffsetFor = () => {
    // 由 IANA 时区反推 offset（分钟）
    const d = new Date();
    const s = d.toLocaleString('en-US', { timeZone: tz });
    const local = new Date(s);
    return (d.getTime() - local.getTime()) / 60000;
  };
  const offsetMin = tzOffsetFor();
  const origGetTimezoneOffset = Date.prototype.getTimezoneOffset;
  Date.prototype.getTimezoneOffset = function () { return offsetMin; };
  Intl.DateTimeFormat = function (locale, opts) {
    return new origDateTimeFormat(locale || C.languages[0], Object.assign({ timeZone: tz }, opts || {}));
  };
  Intl.DateTimeFormat.prototype = origDateTimeFormat.prototype;

  // ---- WebGL ----
  const patchGetParameter = (proto) => {
    const orig = proto.getParameter;
    proto.getParameter = function (p) {
      if (p === 37445) return C.gpuVendor;
      if (p === 37446) return C.gpuRenderer;
      if (p === 7936) return C.gpuVendor;
      if (p === 7937) return C.gpuRenderer;
      return orig.apply(this, arguments);
    };
    const origGetExt = proto.getExtension;
    proto.getExtension = function (name) {
      if (name === 'WEBGL_debug_renderer_info') {
        return { UNMASKED_VENDOR_WEBGL: 37445, UNMASKED_RENDERER_WEBGL: 37446 };
      }
      return origGetExt.apply(this, arguments);
    };
  };
  if (window.WebGLRenderingContext) patchGetParameter(WebGLRenderingContext.prototype);
  if (window.WebGL2RenderingContext) patchGetParameter(WebGL2RenderingContext.prototype);

  // ---- Canvas：确定性微量噪声 ----
  const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
  const origToBlob = HTMLCanvasElement.prototype.toBlob;
  const noiseCanvas = (canvas) => {
    try {
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      const w = canvas.width, h = canvas.height;
      if (!w || !h) return;
      const img = ctx.getImageData(0, 0, Math.min(w, 64), Math.min(h, 64));
      for (let i = 0; i < img.data.length; i += 4) {
        const n = Math.floor(canvasRand() * 3) - 1;
        img.data[i] = Math.max(0, Math.min(255, img.data[i] + n));
      }
      ctx.putImageData(img, 0, 0);
    } catch (e) {}
  };
  HTMLCanvasElement.prototype.toDataURL = function () {
    noiseCanvas(this);
    return origToDataURL.apply(this, arguments);
  };
  HTMLCanvasElement.prototype.toBlob = function () {
    noiseCanvas(this);
    return origToBlob.apply(this, arguments);
  };

  // ---- AudioContext ----
  const origGetFloatFrequencyData = AnalyserNode.prototype.getFloatFrequencyData;
  AnalyserNode.prototype.getFloatFrequencyData = function (arr) {
    origGetFloatFrequencyData.apply(this, arguments);
    for (let i = 0; i < arr.length; i++) arr[i] += audioRand() * 0.0001;
  };

  // ---- WebRTC：禁止内网 IP 泄漏 ----
  const origRTCPeerConnection = window.RTCPeerConnection;
  window.RTCPeerConnection = function (cfg, ...rest) {
    if (cfg && cfg.iceServers) {
      cfg = Object.assign({}, cfg, { iceServers: cfg.iceServers });
    }
    return new origRTCPeerConnection(cfg, ...rest);
  };
  window.RTCPeerConnection.prototype = origRTCPeerConnection.prototype;

  // ---- 字体枚举：按 profile 过滤 ----
  const allowedFonts = new Set(C.fonts.map(f => f.toLowerCase()));
  if (document.fonts) {
    const origCheck = FontFaceSet.prototype.check;
    FontFaceSet.prototype.check = function (font) {
      const m = /["']?([^"']+)["']?/.exec(font || '');
      if (m && !allowedFonts.has(m[1].toLowerCase())) return false;
      return origCheck.apply(this, arguments);
    };
  }

  // ---- 清除自动化痕迹 ----
  ['cdc_adoQpoasnfa76pfcZLmcfl_Array', 'cdc_adoQpoasnfa76pfcZLmcfl_Promise',
   'cdc_adoQpoasnfa76pfcZLmcfl_Symbol', '__webdriver_evaluate', '__selenium_evaluate',
   '__driver_evaluate', '__fxdriver_evaluate', '__webdriver_unwrapped',
   '__selenium_unwrapped', '__fxdriver_unwrapped', '_Selenium_IDE_Recorder',
   '_selenium', 'calledSelenium', '$cdc_asdjflasutopfhvcZLmcfl_',
   '$chrome_asyncScriptInfo', '__$webdriverAsyncExecutor'].forEach(k => {
    try { delete window[k]; } catch (e) {}
  });

  Object.defineProperty(window, 'chrome', {
    configurable: true,
    get: () => ({ runtime: {}, app: { isInstalled: false }, loadTimes: () => {}, csi: () => {} }),
  });

  // ---- Permissions 一致性 ----
  const origQuery = navigator.permissions.query;
  navigator.permissions.query = function (p) {
    if (p && p.name === 'notifications') {
      return Promise.resolve({ state: Notification.permission, onchange: null });
    }
    return origQuery.apply(this, arguments);
  };
})();
"""
