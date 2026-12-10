"""跨设备验证识别：QR 死路必须与"手机号输入页"区分开。"""

from __future__ import annotations

from core.flow_signals import (
    extract_verify_link,
    is_crossflow,
    is_email_choice,
    is_phone_rejected_body,
)

QR_BODY = ("Google needs to verify some info about your device or phone number "
           "before you can continue. Scan the QR code with your phone. Open your "
           "Camera app, scan the code, and tap the link. Or, type g.co/verify/gmFrvbG4 "
           "into your mobile device's browser.")

URL = "https://accounts.google.com/lifecycle/steps/signup/crossflowverification/initial"


def test_detects_crossflow_by_url():
    assert is_crossflow(URL, "") is True


def test_detects_crossflow_by_body():
    assert is_crossflow("https://accounts.google.com/signup", QR_BODY) is True


def test_detects_chinese_qr_copy():
    body = "扫描二维码，在手机上打开链接"
    assert is_crossflow("https://accounts.google.com/x", body) is True


def test_phone_entry_is_not_crossflow():
    """手机号输入页不能被误判成 QR 死路，否则永远换号也走不过去"""
    assert is_crossflow("https://accounts.google.com/signup/phone",
                        "Verify your phone number") is False


def test_extract_link():
    assert extract_verify_link(QR_BODY) == "https://g.co/verify/gmFrvbG4"


def test_extract_link_absent():
    assert extract_verify_link("no link here") == ""


def test_phone_rejected_body():
    assert is_phone_rejected_body("This phone number has been used too many times.") is True
    assert is_phone_rejected_body("此电话号码已被使用") is True
    assert is_phone_rejected_body("Enter a valid phone number") is False


def test_email_choice_variant_detected():
    """B 变体：建议邮箱列表，点"创建自己的地址"才出输入框"""
    body = ("Create an email address Create a Gmail address for signing in to your "
            "Google Account testu9635@gmail.com tu625036@gmail.com "
            "Create your own Gmail address Next")
    assert is_email_choice(body) is True


def test_plain_username_page_is_not_email_choice():
    assert is_email_choice("Choose your username Username @gmail.com Next") is False
