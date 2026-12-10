"""
注册流程的页面信号（纯函数，无浏览器依赖）。

单独成文件是为了可单测：`core/registrar.py` 依赖 playwright，CI 不装内核。

核心认知：Google 在**被标记的会话**上不会给你手机号输入框，而是弹
"跨设备验证"（QR / g.co/verify/<token>）。这是死路 —— 必须换身份重开，
不能傻等短信。把它单独识别出来，能让失败码带上可执行语义。
"""

from __future__ import annotations

import re

# 跨设备验证的文案与链接
_CROSSFLOW_BODY = (
    "scan the qr code",
    "g.co/verify",
    "扫描二维码",
    "qr 码",
    "crossflow",
)
_CROSSFLOW_URL = ("crossflowverification", "crossflow")

_LINK_RE = re.compile(r"g\.co/verify/([A-Za-z0-9_\-]{4,})")

# 同一台设备完成验证（移动身份下出现）：不需要第二台手机扫码
_SAMEDEVICE_URL = ("crossflowverification/samedevice", "samedevice")
_SAMEDEVICE_BODY = (
    "use this phone to verify",
    "do a device check",
    "用此手机验证",
    "设备检查",
)


def is_samedevice_check(url: str, body: str) -> bool:
    """
    移动身份下 Google 不给 QR，而是要求"在这台设备上完成验证"。

    这是比 QR 好得多的位置：不需要第二台真手机，只需要点掉 Continue
    （或完成一次设备检查）。实测 URL 为
    `/lifecycle/steps/signup/crossflowverification/samedevice`。
    """
    u = (url or "").lower()
    b = (body or "").lower()
    if any(k in u for k in _SAMEDEVICE_URL):
        return True
    return any(k in b for k in _SAMEDEVICE_BODY)


def is_crossflow(url: str, body: str) -> bool:
    """
    判断当前页是不是"跨设备验证"死路。

    两种形态都认：URL 里有 crossflowverification，或正文里出现扫码文案。
    只认文案不够 —— 有些 locale 下正文被延迟渲染；只认 URL 也不够 ——
    部分 A/B 分支会把这个步骤挂在 /signup/ 通用路径下。
    """
    u = (url or "").lower()
    b = (body or "").lower()
    if any(k in u for k in _CROSSFLOW_URL):
        return True
    return any(k in b for k in _CROSSFLOW_BODY)


def extract_verify_link(body: str) -> str:
    """
    抽出 g.co/verify/<token>，给"人工协助"用：
    半自动管线里可以让操作者用手机点一次，账号就能继续建。
    抽不到返回空串。
    """
    m = _LINK_RE.search(body or "")
    return f"https://{m.group(0)}" if m else ""


def is_email_choice(body: str) -> bool:
    """
    用户名步骤的 B 变体：Google 先给你两个建议邮箱 + "Create your own Gmail address"，
    点了才渲染 input。A 变体则直接给输入框。

    两种变体在同一个 URL（/signup/username）下随机出现，只按 input 存在性判步
    会把 B 变体判成 unknown → selector_lost → 整批停摆。
    """
    b = (body or "").lower()
    return any(k in b for k in (
        "create your own gmail address",
        "创建您自己的 gmail",
        "建立自己的 gmail",
        "gmail アドレスを作成",
        "eigene gmail-adresse",
    ))


def is_phone_rejected_body(body: str) -> bool:
    """号码被判定为脏（与 registrar.PHONE_REUSE_PATTERNS 同源，供纯函数测试）"""
    b = (body or "").lower()
    return any(k in b for k in (
        "used too many times", "已使用太多次", "使用次数过多",
        "has been used", "已被使用", "cannot be used to verify", "无法用于验证",
    ))
