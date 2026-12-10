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


@dataclass
class ProxyEndpoint:
    url: str
    session_id: str
    raw_ip: str = ""
    country: str = ""
    timezone: str = "UTC"
    city: str = ""

    @property
    def host(self) -> str:
        from urllib.parse import urlparse
        return urlparse(self.url).hostname or ""

    @property
    def valid(self) -> bool:
        return bool(self.url) and parse_proxy_url(self.url) is not None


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
    def resolve_geo(self, ep: ProxyEndpoint) -> ProxyEndpoint:
        """通过代理本身去问"我出去是什么 IP"，再反查归属地"""
        if not ep.url:
            return ep
        proxies = {"http": ep.url, "https": ep.url}
        try:
            r = requests.get(self.health_url, proxies=proxies, timeout=20)
            ip = r.json().get("ip") if "json" in r.headers.get("content-type", "") else r.text.strip()
            if ip:
                ep.raw_ip = ip
                geo = requests.get(self.geo_url.format(ip=ip), timeout=15).json()
                ep.country = geo.get("countryCode", "")
                ep.timezone = geo.get("timezone", "UTC") or "UTC"
                ep.city = geo.get("city", "")
        except Exception as exc:  # 代理挂了就走直连，不阻塞主流程
            print(f"  [proxy] geo resolve failed: {exc}")
        return ep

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
