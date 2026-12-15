"""
物料预检：IP 质量判定 + 号源报价接口。

这三条断言背后各是一个真实踩过的坑：
  1. ip-api 只查 countryCode/timezone 时 hosting 永远是 None —— 机房 IP 会静默通过；
  2. "连得上" 不等于 "能用"，所以 quality 与 raw_ip 分开两行；
  3. 新增的失败码若不在 RETRY_ACTION 表里，整批会空转，所以这里把它钉住。
"""

from __future__ import annotations

import pytest

from core.proxy import ProxyEndpoint, ProxyPool, ip_quality_verdict


# ---------------------------------------------------------------- 判定本身
def test_datacenter_by_hard_flag():
    verdict, note = ip_quality_verdict({"isp": "Amazon.com", "hosting": True})
    assert verdict == "datacenter"
    assert "hosting" in note


def test_datacenter_by_name_heuristic():
    # 有供应商把自己的机房段注册成像样的 ISP 名，hosting 字段反而缺失
    verdict, note = ip_quality_verdict({"isp": "Hetzner Online GmbH", "hosting": None})
    assert verdict == "datacenter"
    assert "Hetzner" in note or "hetzner" in note


def test_flagged_proxy_wins_over_residential_name():
    verdict, _ = ip_quality_verdict({"isp": "Comcast Cable", "proxy": True})
    assert verdict == "flagged"


def test_residential_isp_is_ok():
    verdict, note = ip_quality_verdict({"isp": "Comcast Cable Communications", "hosting": False})
    assert verdict == "ok"
    assert "住宅" in note or "Comcast" in note


def test_mobile_is_ok():
    verdict, note = ip_quality_verdict({"isp": "T-Mobile USA", "mobile": True})
    assert verdict == "ok"
    assert "移动" in note


def test_unknown_when_no_quality_fields():
    verdict, note = ip_quality_verdict({"isp": "", "hosting": None, "proxy": None})
    assert verdict == "unknown"
    assert "未返回质量字段" in note


@pytest.mark.parametrize("info", [
    {"isp": "DigitalOcean", "hosting": True},
    {"isp": "Vultr Holdings", "hosting": None},
])
def test_allow_datacenter_override(info):
    verdict, note = ip_quality_verdict(info, allow_datacenter=True)
    assert verdict == "ok"
    assert "放行" in note


def test_usable_property_follows_quality():
    assert ProxyEndpoint(url="http://1.2.3.4:8080", session_id="s").usable is False
    ok = ProxyEndpoint(url="http://1.2.3.4:8080", session_id="s", quality="ok")
    assert ok.usable is True


# ---------------------------------------------------------------- 查询串补字段
def test_geo_url_completes_missing_fields(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)              # 账本写 ./data，别污染仓库
    pool = ProxyPool({
        "enabled": True,
        "gateway": "http://u:p@1.2.3.4:8080",
        "geo_lookup_url": "http://ip-api.com/json/{ip}?fields=countryCode,timezone",
    })
    url = pool._geo_url("9.9.9.9")
    assert "hosting" in url and "proxy" in url and "isp" in url
    assert "countryCode" in url                # 原有字段不能被覆盖掉


def test_geo_url_adds_fields_when_absent(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    pool = ProxyPool({
        "enabled": True,
        "gateway": "http://u:p@1.2.3.4:8080",
        "geo_lookup_url": "http://ip-api.com/json/{ip}",
    })
    url = pool._geo_url("9.9.9.9")
    assert "?fields=" in url and "hosting" in url


# ---------------------------------------------------------------- 号源报价
def test_mock_provider_quote_offline():
    from core.sms import MockSms

    q = MockSms({"provider": "mock"}).quote(187, "go")
    assert q["provider"] == "mock"
    assert q["rows"] and q["rows"][0]["count"] > 0


def test_router_quote_aggregates_chain(tmp_path):
    from core.sms import SmsRouter

    r = SmsRouter({"provider": "router", "providers": ["mock"]}, str(tmp_path / "n.db"))
    q = r.quote(187, "go")
    assert q["provider"] == "router"
    assert any(row["provider"] == "mock" for row in q["rows"])


def test_unimplemented_provider_says_so_instead_of_spending():
    from core.sms import Smspool

    q = Smspool({"provider": "smspool", "api_key": "k"}).quote(187, "go")
    assert q["rows"] == []
    assert "未实现" in q["note"]


# ---------------------------------------------------------------- 失败码契约
def test_ip_quality_has_retry_action():
    """新增失败码必须进 RETRY_ACTION，否则整批空转（README §9 的硬规则）"""
    import main
    from core.registrar import FailCode

    action, cooldown = main.RETRY_ACTION[FailCode.IP_QUALITY]
    assert action == "rotate"
    assert cooldown > 0
