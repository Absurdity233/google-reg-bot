"""GSM 模块发送工具：纯函数（不碰硬件）。"""

from __future__ import annotations

import pytest

from tools.sim_gateway import (
    build_at_sequence,
    needs_ucs2,
    normalize_number,
    parse_result,
)


def test_normalize_number_strips_formatting():
    assert normalize_number("+1 (555) 123-4567") == "+15551234567"
    assert normalize_number("15551234567") == "15551234567"


def test_normalize_number_keeps_single_plus():
    assert normalize_number("++1555") == "+1555"
    assert normalize_number("1+555") == "+1555"


def test_ucs2_required_for_non_ascii():
    assert needs_ucs2("G-123456") is False
    assert needs_ucs2("验证码 G-123456") is True


def test_at_sequence_shape():
    seq = build_at_sequence("+15551234567", "G-123456")
    assert seq[0] == "AT"
    assert seq[1] == 'AT+CSCS="GSM"'
    assert seq[2] == "AT+CMGF=1"          # 先设文本模式再发
    assert seq[3] == 'AT+CMGS="+15551234567"'
    assert seq[4] == "G-123456\x1a"       # 正文 + Ctrl-Z 结束


def test_at_sequence_uses_ucs2_for_chinese():
    seq = build_at_sequence("+1555", "验证码")
    assert seq[1] == 'AT+CSCS="UCS2"'


def test_at_sequence_rejects_empty_number():
    with pytest.raises(ValueError):
        build_at_sequence("", "x")


def test_parse_success():
    ok, msg = parse_result("\r\n> \r\n+CMGS: 42\r\n\r\nOK\r\n")
    assert ok is True
    assert "42" in msg


def test_parse_cms_error():
    ok, msg = parse_result("\r\n+CMS ERROR: 500\r\n")
    assert ok is False
    assert "500" in msg


def test_parse_plain_error():
    ok, msg = parse_result("\r\nERROR\r\n")
    assert ok is False
    assert "ERROR" in msg


def test_parse_no_receipt():
    ok, _ = parse_result("")
    assert ok is False
