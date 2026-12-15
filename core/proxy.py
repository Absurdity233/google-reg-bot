"""
代理层
=====

Google 注册的风控第一权重就是 **IP 信誉**，不是浏览器指纹。
机房 IP（AWS/GCP/DO/Vultr）基本是死路；住宅 IP 里还要看是不是被滥用过的
"脏池"。所以这里做三件事：

1. 每个账号绑定一个**粘性会话**（同一出口 IP 贯穿注册全程，中途换 IP 比脏 IP 更可疑）
2. 出口 IP 落地后反查 geo，把 timezone / locale 回写给指纹，保证 IP↔时区↔语言自洽
3. 出口 IP 日配额——同一 IP 一天最多一次注册，这是长期的池子健康度问题

只在网关侧做会话粘性，不给每个账号单独付固定 IP 的钱。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests


def parse_proxy_url(url: str) -> Optional[dict]:
    """
    把代理 URL 拆成 Playwright 要的 {server, username, password}。

    非法（占位符、缺端口、端口不是数字）返回 None —— 调用方据此**在启动前**
    报错，而不是让 ValueError 从 urlparse 深处炸出来。
    """
    if not url:
        return None
    try:
        p = urlparse(url)
        port = p.port
    except ValueError:
        return None
    if not p.hostname or not port:
        return None
    return {
        "server": f"{p.scheme or 'http'}://{p.hostname}:{port}",
        "username": p.username or "",
        "password": p.password or "",
    }


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def is_local_proxy(url: str) -> bool:
    """本机代理（Clash/V2Ray 之类）：没有鉴权，也不该注入粘性会话"""
    info = parse_proxy_url(url)
    if not info:
        return False
    host = urlparse(info["server"]).hostname or ""
    return host in LOCAL_HOSTS


# ======================================================================
# IP 质量闸门
# ======================================================================
# 为什么单独一层：resolve_geo 只回答"我在哪"，不回答"我值不值得用"。
# 机房段（AWS/GCP/DO/Hetzner…）的 countryCode 同样可以是 US，timezone 同样
# 正确，指纹对齐得天衣无缝，然后你为一个号码付钱、在 reCAPTCHA 上拿 0 分。
#
# 判据分两类，先看硬证据（ip-api 的 hosting/proxy 布尔），
# 再看名称启发式（ISP/ORG/AS 里的机房关键词）——后者是兜底，
# 因为部分代理供应商会把自己的段注册成 ISP 名字。

DATACENTER_HINTS = (
    "amazon", "aws", "google cloud", "google llc", "digitalocean", "hetzner",
    "ovh", "vultr", "linode", "akamai", "azure", "microsoft", "oracle",
    "alibaba", "aliyun", "tencent", "ucloud", "huawei cloud", "m247",
    "choopa", "leaseweb", "contabo", "scaleway", "cloudflare", "fastly",
    "quadranet", "psychz", "colocation", "datacenter", "data center",
    "server", "hosting", "vps", "colo",
)

RESIDENTIAL_HINTS = ("comcast", "at&t", "verizon", "cox", "charter", "spectrum",
                     "centurylink", "frontier", "bt ", "sky broadband",
                     "virgin media", "deutsche telekom", "orange", "vodafone")


def ip_quality_verdict(
    info: dict,
    allow_datacenter: bool = False,
    allow_flagged: bool = False,
) -> tuple[str, str]:
    """
    纯函数：把 ip-api 的一行结果判成 ok / datacenter / flagged / unknown。

    info 期望字段：isp, org, as, hosting, proxy, mobile（缺失视为 None）

    返回 (verdict, note)。不给网络、不给全局状态，所以可单测。
    """
    isp = str(info.get("isp") or "")
    org = str(info.get("org") or "")
    asn = str(info.get("as") or "")
    hosting = info.get("hosting")
    proxy_flag = info.get("proxy")
    mobile = info.get("mobile")

    blob = " ".join((isp, org, asn)).lower()

    if hosting is None and proxy_flag is None and not isp:
        return "unknown", "ip-api 未返回质量字段（换查询端点或加 fields）"

    # 1) 硬证据优先
    if proxy_flag is True and not allow_flagged:
        return "flagged", f"ip-api 标记 proxy=true ({isp or org or asn})"
    if hosting is True and not allow_datacenter:
        return "datacenter", f"ip-api 标记 hosting=true ({isp or org or asn})"

    # 2) 名称启发式：只在没有硬证据反驳时使用
    hit = next((h for h in DATACENTER_HINTS if h in blob), "")
    if hit and hosting is not True and not allow_datacenter:
        return "datacenter", f"ISP/ORG/AS 含机房关键词「{hit}」({isp or org or asn})"
    if hit and allow_datacenter:
        return "ok", f"机房段但已放行（{hit}）"

    if mobile is True:
        return "ok", f"移动出口 ({isp or org})"
    if any(r in blob for r in RESIDENTIAL_HINTS):
        return "ok", f"住宅 ISP ({isp or org})"
    if hosting is False and proxy_flag is False:
        return "ok", f"ip-api 判定非机房/非代理 ({isp or org or asn})"

    return "ok", f"未命中风险特征 ({isp or org or asn})"


@dataclass
class ProxyEndpoint:
    url: str
    session_id: str
    raw_ip: str = ""
    country: str = ""
    timezone: str = "UTC"
    city: str = ""
    # ---- 质量字段（ip-api 的 isp/org/as/hosting/proxy/mobile）----
    isp: str = ""
    org: str = ""
    asn: str = ""
    hosting: Optional[bool] = None
    proxy_flag: Optional[bool] = None
    mobile: Optional[bool] = None
    quality: str = ""       # ok | datacenter | flagged | unknown
    quality_note: str = ""

    @property
    def host(self) -> str:
        from urllib.parse import urlparse
        return urlparse(self.url).hostname or ""

    @property
    def valid(self) -> bool:
        return bool(self.url) and parse_proxy_url(self.url) is not None

    @property
    def usable(self) -> bool:
        """注册前唯一该看的判据：出口 IP 是否值得烧一个号"""
        return self.quality == "ok"


class ProxyPool:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.enabled = cfg.get("enabled", True)
        self.gateway = cfg.get("gateway", "")
        self.session_template = cfg.get("session_template", "sess_{profile_id}")
        self.health_url = cfg.get("health_check_url", "https://api.ipify.org?format=json")
        self.geo_url = cfg.get("geo_lookup_url", "http://ip-api.com/json/{ip}")
        self.ledger_path = Path("./data/proxy_ledger.json")
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ledger = self._load_ledger()

    # ------------------------------------------------------------------
    def _load_ledger(self) -> dict:
        if self.ledger_path.exists():
            try:
                return json.loads(self.ledger_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_ledger(self) -> None:
        self.ledger_path.write_text(
            json.dumps(self._ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _ip_quota_ok(self, ip: str, day: str, per_day: int) -> bool:
        with self._lock:
            rec = self._ledger.get(ip, {})
            return rec.get(day, 0) < per_day

    def _ip_quota_hit(self, ip: str, day: str) -> None:
        with self._lock:
            rec = self._ledger.setdefault(ip, {})
            rec[day] = rec.get(day, 0) + 1
            # 只保留最近 7 天的记录
            if len(rec) > 7:
                for k in sorted(rec.keys())[:-7]:
                    rec.pop(k, None)
            self._save_ledger()

    # ------------------------------------------------------------------
    def build(self, profile_id: str) -> ProxyEndpoint:
        """用 profile_id 拼出带粘性会话的代理 URL"""
        if not self.enabled or not self.gateway:
            return ProxyEndpoint(url="", session_id=profile_id)

        session = self.session_template.format(profile_id=profile_id)
        base = self.gateway.rstrip("/")

        # 本机代理（Clash 等）：不加鉴权、不加会话前缀。
        # 它是个转发器，会话粘性由上游节点决定，塞用户名只会让它鉴权失败。
        if is_local_proxy(base):
            return ProxyEndpoint(url=base, session_id=profile_id)

        # 支持 http://user:pass@host:port 与 http://host:port 两种网关形态
        if "@" in base:
            scheme, rest = base.split("://", 1)
            creds, hostpart = rest.split("@", 1)
            user, _, pwd = creds.partition(":")
            user = f"{user}-{session}"
            url = f"{scheme}://{user}:{pwd}@{hostpart}"
        else:
            scheme, hostpart = base.split("://", 1)
            url = f"{scheme}://{session}:{session}@{hostpart}"

        return ProxyEndpoint(url=url, session_id=session)

    def playwright_proxy(self, ep: ProxyEndpoint) -> Optional[dict]:
        if not ep.url:
            return None
        from urllib.parse import urlparse
        p = urlparse(ep.url.replace("http://", "http://", 1))
        return {
            "server": f"http://{p.hostname}:{p.port}",
            "username": p.username or "",
            "password": p.password or "",
        }

    # ------------------------------------------------------------------
    GEO_FIELDS = "status,countryCode,timezone,city,isp,org,as,hosting,proxy,mobile"

    def _geo_url(self, ip: str) -> str:
        """
        配置里的 geo_lookup_url 可能只带 countryCode,timezone,city。
        质量闸门要 isp/org/as/hosting/proxy/mobile，缺字段就补上，
        否则 ip-api 会用默认精简响应，hosting 永远是 None，闸门无法判定。
        """
        tpl = self.geo_url.format(ip=ip)
        if "fields=" in tpl:
            head, _, fields = tpl.partition("fields=")
            have = {f.strip() for f in fields.split(",") if f.strip()}
            need = [f for f in self.GEO_FIELDS.split(",") if f not in have]
            if not need:
                return tpl
            return f"{head}fields={fields},{','.join(need)}"
        return f"{tpl}?fields={self.GEO_FIELDS}"

    def resolve_geo(self, ep: ProxyEndpoint) -> ProxyEndpoint:
        """通过代理本身去问"我出去是什么 IP"，再反查归属地 + 质量"""
        if not ep.url:
            return ep
        proxies = {"http": ep.url, "https": ep.url}
        try:
            r = requests.get(self.health_url, proxies=proxies, timeout=20)
            ip = r.json().get("ip") if "json" in r.headers.get("content-type", "") else r.text.strip()
            if ip:
                ep.raw_ip = ip
                geo = requests.get(self._geo_url(ip), timeout=15).json()
                ep.country = geo.get("countryCode", "")
                ep.timezone = geo.get("timezone", "UTC") or "UTC"
                ep.city = geo.get("city", "")
                ep.isp = geo.get("isp", "") or ""
                ep.org = geo.get("org", "") or ""
                ep.asn = geo.get("as", "") or ""
                ep.hosting = geo.get("hosting")
                ep.proxy_flag = geo.get("proxy")
                ep.mobile = geo.get("mobile")
                ep.quality, ep.quality_note = ip_quality_verdict(
                    geo,
                    allow_datacenter=bool(self.cfg.get("allow_datacenter", False)),
                    allow_flagged=bool(self.cfg.get("allow_flagged_ip", False)),
                )
        except Exception as exc:  # 代理挂了就走直连，不阻塞主流程
            print(f"  [proxy] geo resolve failed: {exc}")
        if not ep.raw_ip and not ep.quality:
            # 没拿到出口 IP 就不能算 ok：闸门必须给出可解释的拒绝理由，
            # 否则日志里只剩一个空字符串，排查时看不出是代理挂了还是查不到 geo。
            ep.quality = "unknown"
            ep.quality_note = "出口 IP 未取到（代理不通或 health_check 不可达）"
        return ep

    def audit(self, session_id: str = "audit-probe") -> ProxyEndpoint:
        """不动账号账本，只回答"现在这条会话的出口 IP 值不值得用" """
        return self.resolve_geo(self.build(session_id))

    def check_quota(self, ep: ProxyEndpoint) -> bool:
        if not ep.raw_ip:
            return True
        per_day = self.cfg.get("max_per_ip_per_day", 1)
        day = time.strftime("%Y-%m-%d")
        return self._ip_quota_ok(ep.raw_ip, day, per_day)

    def consume(self, ep: ProxyEndpoint) -> None:
        if ep.raw_ip:
            self._ip_quota_hit(ep.raw_ip, time.strftime("%Y-%m-%d"))


LOCALE_MAP = {
    "US": "en-US", "GB": "en-GB", "CA": "en-CA", "AU": "en-AU", "NZ": "en-NZ",
    "IE": "en-IE", "SG": "en-SG", "HK": "zh-HK", "TW": "zh-TW",
    "DE": "de-DE", "AT": "de-AT", "CH": "de-CH",
    "FR": "fr-FR", "BE": "fr-BE", "JP": "ja-JP", "KR": "ko-KR",
    "NL": "nl-NL", "SE": "sv-SE", "NO": "nb-NO", "DK": "da-DK",
    "ES": "es-ES", "MX": "es-MX", "AR": "es-AR",
    "IT": "it-IT", "BR": "pt-BR", "PT": "pt-PT",
    "IN": "en-IN", "ID": "id-ID", "PH": "en-PH", "MY": "ms-MY",
    "TH": "th-TH", "VN": "vi-VN", "PL": "pl-PL", "CZ": "cs-CZ",
    "RU": "ru-RU", "UA": "uk-UA", "TR": "tr-TR", "IL": "he-IL",
    "AE": "ar-AE", "SA": "ar-SA", "ZA": "en-ZA",
}


def locale_for(country: str) -> str:
    return LOCALE_MAP.get(country.upper(), "en-US")


def pick_country(cfg: dict, seed: str) -> tuple[str, str]:
    """按种子稳定选一个国家，返回 (country_code, locale)"""
    import hashlib
    pool = cfg.get("country_pool") or ["US"]
    idx = int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(pool)
    country = pool[idx]
    return country, locale_for(country)
