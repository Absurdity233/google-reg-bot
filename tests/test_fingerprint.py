"""指纹层：seed 确定性、字段自洽、注入脚本完整。"""

from __future__ import annotations

import json
import re

import pytest

from core.fingerprint import FingerprintProfile


def test_same_seed_same_profile_id():
    a = FingerprintProfile.from_seed("acct-1", "windows", "Asia/Tokyo", "ja-JP")
    b = FingerprintProfile.from_seed("acct-1", "windows", "America/New_York", "en-US")
    # profile_id 只由 seed 决定，改时区/语言不能破掉代理粘性会话
    assert a.profile_id == b.profile_id
    assert a.to_dict()["ua"] == b.to_dict()["ua"]


def test_different_seed_different_fingerprint():
    a = FingerprintProfile.from_seed("acct-1")
    b = FingerprintProfile.from_seed("acct-2")
    assert a.profile_id != b.profile_id
    assert a.canvas_noise_seed != b.canvas_noise_seed


@pytest.mark.parametrize("os_family,expect", [
    ("windows", "Windows NT"),
    ("macos", "Macintosh"),
    ("linux", "X11; Linux"),
])
def test_ua_matches_os_family(os_family, expect):
    fp = FingerprintProfile.from_seed(f"seed-{os_family}", os_family)
    assert expect in fp.ua


def test_platform_is_consistent_with_os():
    assert FingerprintProfile.from_seed("w", "windows").platform == "Win32"
    assert FingerprintProfile.from_seed("m", "macos").platform == "MacIntel"
    assert "Linux" in FingerprintProfile.from_seed("l", "linux").platform


def test_gpu_and_screen_are_plausible():
    fp = FingerprintProfile.from_seed("gpu-check", "windows")
    assert "ANGLE" in fp.gpu_renderer
    assert 1000 <= fp.screen_w <= 4000
    assert 700 <= fp.screen_h <= 3000
    assert fp.cores >= 4
    assert fp.memory >= 8


def test_stealth_js_renders_valid_config():
    fp = FingerprintProfile.from_seed("js-check", "windows", "Europe/Berlin", "de-DE")
    js = fp.stealth_js()
    assert "__CFG__" not in js, "占位符没有被替换"
    assert "window.WebGLRenderingContext" in js

    raw = re.search(r"const C = (\{.*?\});", js, re.S)
    assert raw, "注入脚本里找不到配置对象"
    cfg = json.loads(raw.group(1))
    assert cfg["ua"] == fp.ua
    assert cfg["screenW"] == fp.screen_w
    assert cfg["languages"] == fp.languages
