"""接码路由：号段账本、黑名单跳过、provider 兜底。"""

from __future__ import annotations

import pytest

from core.sms import Activation, BaseSmsProvider, NumberLedger, SmsError, SmsRouter

CLEAN = "+447700900123"     # 前缀 44770
DIRTY = "+19998887777"      # 前缀 19998


class _Fake(BaseSmsProvider):
    def __init__(self, name: str, numbers: list[str], broken: bool = False):
        super().__init__({})
        self.name = name
        self._numbers = list(numbers)
        self.broken = broken
        self.cancelled: list[str] = []
        self.finished: list[str] = []

    def request_number(self, country: int, service: str) -> Activation:
        if self.broken:
            raise SmsError(f"{self.name} down")
        if not self._numbers:
            raise SmsError(f"{self.name} exhausted")
        phone = self._numbers.pop(0)
        return Activation(activation_id=f"{self.name}-1", phone=phone, provider=self.name)

    def poll_code(self, act: Activation):
        return "123456"

    def finish(self, act: Activation) -> None:
        self.finished.append(act.phone)

    def cancel(self, act: Activation) -> None:
        self.cancelled.append(act.phone)


def _router(tmp_path, *providers: _Fake) -> SmsRouter:
    r = SmsRouter({"providers": ["mock"]}, str(tmp_path / "sms.db"))
    r._pool = {p.name: p for p in providers}
    r._order = [p.name for p in providers]
    r.max_tries = 3
    r.max_streak = 3
    return r


# --------------------------------------------------------------------------
# 账本
# --------------------------------------------------------------------------
def test_prefix_of_extracts_leading_digits():
    assert NumberLedger.prefix_of("+44 7700 900123") == "44770"
    assert NumberLedger.prefix_of("19998887777") == "19998"
    assert NumberLedger.prefix_of("") == "0"


def test_ledger_scores_and_blacklists(tmp_path):
    led = NumberLedger(str(tmp_path / "l.db"))
    assert led.score(CLEAN) == 0.5           # 无记录时中性分

    led.record(CLEAN, True)
    led.record(CLEAN, False)
    assert led.score(CLEAN) == pytest.approx(0.5)

    for _ in range(3):
        led.record(DIRTY, False)
    assert led.is_blacklisted(DIRTY, max_streak=3) is True

    led.record(DIRTY, True)                  # 成功一次清空连败
    assert led.is_blacklisted(DIRTY, max_streak=3) is False

    top = led.top(5)
    assert {r["prefix"] for r in top} == {"44770", "19998"}
    led.close()


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
def test_router_skips_blacklisted_prefix(tmp_path):
    led = NumberLedger(str(tmp_path / "sms.db"))
    for _ in range(3):
        led.record(DIRTY, False)
    led.close()

    dirty_prov = _Fake("dirty", [DIRTY])
    clean_prov = _Fake("clean", [CLEAN])
    r = _router(tmp_path, dirty_prov, clean_prov)

    act = r.request_number(187, "go")
    assert act.phone == CLEAN
    assert dirty_prov.cancelled == [DIRTY]   # 脏号在提交前就被退掉


def test_router_falls_through_broken_provider(tmp_path):
    broken = _Fake("broken", [], broken=True)
    good = _Fake("good", [CLEAN])
    r = _router(tmp_path, broken, good)

    assert r.request_number(187, "go").phone == CLEAN


def test_router_raises_when_all_fail(tmp_path):
    a = _Fake("a", [], broken=True)
    b = _Fake("b", [], broken=True)
    r = _router(tmp_path, a, b)
    with pytest.raises(SmsError):
        r.request_number(187, "go")


def test_router_records_outcome_on_finish_and_cancel(tmp_path):
    prov = _Fake("p", [CLEAN, CLEAN])
    r = _router(tmp_path, prov)

    act1 = r.request_number(187, "go")
    r.finish(act1)
    assert prov.finished == [CLEAN]
    assert r.ledger.score(CLEAN) == pytest.approx(1.0)

    act2 = r.request_number(187, "go")
    r.cancel(act2)
    assert prov.cancelled == [CLEAN]
    assert r.ledger.score(CLEAN) == pytest.approx(0.5)
