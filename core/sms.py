"""
短信接码层
==========

Google 注册的号码校验有几条硬规则，选号策略必须跟着变：

* 号码段被用过太多次 → 直接 "此电话号码已使用太多次"（不是所有号都能用）
* VoIP / 虚拟号段被识别 → 有时直接不给发码
* 同一号码短时间内多个账号 → 触发设备簇关联
* 国别不一致 → IP 在 US 但号码是 +7，风险分上升

所以 provider 抽象出三个能力：取号、轮询验证码、失败换号重试。
号码国别强制跟代理出口国对齐，对不上就换号，不降级。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import requests


class SmsError(Exception):
    pass


@dataclass
class Activation:
    activation_id: str
    phone: str
    provider: str
    cost: float = 0.0


class BaseSmsProvider:
    name = "base"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.api_key = cfg.get("api_key", "")
        self.timeout = cfg.get("timeout_s", 300)
        self.poll = cfg.get("poll_interval_s", 5)

    # ---------------- 子类实现 ----------------
    def request_number(self, country: int, service: str) -> Activation:
        raise NotImplementedError

    def poll_code(self, act: Activation) -> Optional[str]:
        raise NotImplementedError

    def finish(self, act: Activation) -> None:
        raise NotImplementedError

    def cancel(self, act: Activation) -> None:
        raise NotImplementedError

    # ---------------- 通用：带超时的取码 ----------------
    def wait_for_code(self, act: Activation) -> str:
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            code = self.poll_code(act)
            if code:
                return code
            time.sleep(self.poll)
        raise SmsError(f"验证码超时 {self.timeout}s (activation={act.activation_id})")


class SmsActivate(BaseSmsProvider):
    """sms-activate.org —— 老牌，号码池大，Google 服务码是 'go'"""

    name = "sms_activate"
    BASE = "https://api.sms-activate.org/stubs/handler_api.php"

    def _call(self, **params) -> str:
        params["api_key"] = self.api_key
        r = requests.get(self.BASE, params=params, timeout=25)
        return r.text.strip()

    def request_number(self, country: int, service: str) -> Activation:
        max_price = self.cfg.get("max_price", 2.0)
        resp = self._call(
            action="getNumber",
            service=service,
            country=country,
            maxPrice=max_price,
        )
        if not resp.startswith("ACCESS_NUMBER"):
            raise SmsError(f"取号失败: {resp}")
        _, aid, phone = resp.split(":")
        return Activation(activation_id=aid, phone="+" + phone.lstrip("+"), provider=self.name)

    def poll_code(self, act: Activation) -> Optional[str]:
        resp = self._call(action="getStatus", id=act.activation_id)
        if resp.startswith("STATUS_OK"):
            return resp.split(":")[-1]
        if resp in ("STATUS_CANCEL", "NO_ACTIVATION"):
            raise SmsError(f"订单失效: {resp}")
        return None

    def finish(self, act: Activation) -> None:
        self._call(action="setStatus", id=act.activation_id, status=6)

    def cancel(self, act: Activation) -> None:
        self._call(action="setStatus", id=act.activation_id, status=8)


class Smspool(BaseSmsProvider):
    """smspool.net —— 号码质量更好，价格略高，适合低速率高质量场景"""

    name = "smspool"
    BASE = "https://api.smspool.net"

    def request_number(self, country: int, service: str) -> Activation:
        r = requests.post(
            f"{self.BASE}/purchase/1",
            data={
                "key": self.api_key,
                "country": country,
                "service": service,
                "quantity": 1,
            },
            timeout=25,
        ).json()
        if "number" not in r:
            raise SmsError(f"取号失败: {r}")
        return Activation(
            activation_id=str(r.get("order_id") or r.get("number")),
            phone="+" + str(r["number"]).lstrip("+"),
            provider=self.name,
            cost=float(r.get("cost", 0)),
        )

    def poll_code(self, act: Activation) -> Optional[str]:
        r = requests.post(
            f"{self.BASE}/sms/check",
            data={"key": self.api_key, "orderid": act.activation_id},
            timeout=25,
        ).json()
        code = r.get("code")
        if code and str(code) not in ("0", "None", ""):
            return str(code)
        return None

    def finish(self, act: Activation) -> None:
        requests.post(f"{self.BASE}/sms/finish",
                      data={"key": self.api_key, "orderid": act.activation_id}, timeout=20)

    def cancel(self, act: Activation) -> None:
        requests.post(f"{self.BASE}/sms/cancel",
                      data={"key": self.api_key, "orderid": act.activation_id}, timeout=20)


class MockSms(BaseSmsProvider):
    """
    本地仿真 provider：不联网、不花钱，用来端到端验证流程本身。

    第一个号码**故意给脏号**（999 开头），用来触发 PHONE_REJECTED →
    换号重试路径。第二次起给正常号。这样一次 e2e 就把换号分支也覆盖了。
    """

    name = "mock"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self._n = 0

    def request_number(self, country: int, service: str) -> Activation:
        self._n += 1
        phone = "+15550009999" if self._n == 1 else f"+1555000{1000 + self._n}"
        return Activation(activation_id=f"mock-{self._n}", phone=phone, provider=self.name)

    def poll_code(self, act: Activation) -> Optional[str]:
        return self.cfg.get("mock_code", "123456")

    def finish(self, act: Activation) -> None:
        pass

    def cancel(self, act: Activation) -> None:
        pass


def make_provider(cfg: dict) -> BaseSmsProvider:
    name = cfg.get("provider", "sms_activate")
    if name == "sms_activate":
        return SmsActivate(cfg)
    if name == "smspool":
        return Smspool(cfg)
    if name == "mock":
        return MockSms(cfg)
    raise SmsError(f"未知 provider: {name}")


# 国别代码映射（sms-activate 用的数字 id）
COUNTRY_IDS = {
    "US": 187, "GB": 16, "CA": 36, "AU": 17, "DE": 43, "FR": 78,
    "JP": 182, "KR": 176, "SG": 196, "HK": 201, "TW": 206, "NL": 48,
    "SE": 46, "ES": 56, "IT": 86, "BR": 73, "IN": 22, "ID": 6,
    "PH": 0, "MY": 12, "RU": 0, "UA": 0,
}


def country_id_for(code: str) -> int:
    return COUNTRY_IDS.get(code, 0)
