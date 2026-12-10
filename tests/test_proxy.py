"""代理层：URL 校验（占位符不能变成深层异常）、locale 映射、会话拼装。"""

from __future__ import annotations

import pytest

from core.proxy import ProxyEndpoint, ProxyPool, locale_for, parse_proxy_url, pick_country


def test_parse_valid_proxy():
    got = parse_proxy_url("http://user:p%40ss@1.2.3.4:8080")
    assert got is not None
    assert got["server"] == "http://1.2.3.4:8080"
    assert got["username"] == "user"


@pytest.mark.parametrize("bad", [
    "",
    "http://USER:PASS@gateway.provider.com:PORT",   # 占位符
    "http://host:notaport",
    "http://:8080",
    "not-a-url",
])
def test_parse_rejects_placeholders(bad):
    assert parse_proxy_url(bad) is None


def test_endpoint_valid_flag():
    assert ProxyEndpoint(url="", session_id="s").valid is False
    assert ProxyEndpoint(url="http://1.2.3.4:8080", session_id="s").valid is True
    assert ProxyEndpoint(
        url="http://u:p@gateway.provider.com:PORT", session_id="s"
    ).valid is False


@pytest.mark.parametrize("country,expect", [
    ("US", "en-US"), ("JP", "ja-JP"), ("BR", "pt-BR"), ("DE", "de-DE"), ("ZZ", "en-US"),
])
def test_locale_for(country, expect):
    assert locale_for(country) == expect
    assert locale_for(country.lower()) == expect


def test_pick_country_is_stable_and_bounded():
    cfg = {"country_pool": ["US", "DE", "JP"]}
    first = pick_country(cfg, "seed-x")
    assert pick_country(cfg, "seed-x") == first          # 同种子稳定
    assert first[0] in cfg["country_pool"]
    assert first[1].endswith(first[0]) or first[0] == "US"


def test_build_injects_sticky_session(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)          # 账本写在 ./data，别污染仓库
    pool = ProxyPool({
        "enabled": True,
        "gateway": "http://user:pass@1.2.3.4:8080",
        "session_template": "sess_{profile_id}",
    })
    ep = pool.build("abc123")
    assert ep.session_id == "sess_abc123"
    assert "sess_abc123" in ep.url       # 用户名带上会话 id = 粘性出口
    assert ep.valid
