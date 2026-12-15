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

import sqlite3
import threading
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

    # ---------------- 预检：库存与价格（不花钱）----------------
    def quote(self, country: int, service: str) -> dict:
        """
        返回 {"provider", "service", "country", "rows": [{price,count}], "note"}。
        默认不支持——宁可在预检里显式说"这个平台查不到"，
        也不要拿 request_number 去试（那是真花钱）。
        """
        return {
            "provider": self.name, "service": service, "country": country,
            "rows": [], "note": "该 provider 未实现库存/价格查询",
        }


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

    def quote(self, country: int, service: str) -> dict:
        """getPrices 返回 {country: {service: {cost, count, ...}}}"""
        import json as _json

        out = {
            "provider": self.name, "service": service, "country": country,
            "rows": [], "note": "",
        }
        try:
            resp = self._call(action="getPrices", service=service, country=country)
            data = _json.loads(resp)
        except Exception as exc:
            out["note"] = f"价格查询失败: {exc.__class__.__name__}"
            return out

        node = data.get(str(country)) or data.get(country)
        if not isinstance(node, dict):
            out["note"] = "该国家无返回（未必缺货，可能服务码不对）"
            return out
        by_service = node.get(service, node)
        if not isinstance(by_service, dict):
            out["note"] = "服务码无返回"
            return out
        try:
            out["rows"].append({
                "price": float(by_service.get("cost", 0)),
                "count": int(by_service.get("count", 0)),
            })
        except (TypeError, ValueError):
            out["note"] = f"字段形态异常: {list(by_service)[:4]}"
        return out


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

    def quote(self, country: int, service: str) -> dict:
        # 仿真 provider 给一行固定报价，让离线预检也能跑通整张表
        return {
            "provider": self.name, "service": service, "country": country,
            "rows": [{"price": 0.0, "count": 9999}],
            "note": "仿真数据",
        }


class FiveSim(BaseSmsProvider):
    """
    5sim.net —— 号码质量通常好于 sms-activate，价格略高。
    认证用 Bearer token，不需要 country id 而用国家名（usa/russia/england…）。
    """

    name = "5sim"
    BASE = "https://5sim.net/v1"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def _country(self) -> str:
        return self.cfg.get("five_sim_country", "usa")

    def _product(self) -> str:
        return self.cfg.get("five_sim_product", "google")

    def request_number(self, country: int, service: str) -> Activation:
        r = requests.get(
            f"{self.BASE}/user/buy/activation/{self._country()}/any/{self._product()}",
            headers=self._headers(),
            timeout=30,
        )
        if r.status_code != 200:
            raise SmsError(f"5sim 取号失败 {r.status_code}: {r.text[:120]}")
        data = r.json()
        phone = str(data.get("phone", ""))
        if not phone:
            raise SmsError(f"5sim 返回无号码: {data}")
        return Activation(
            activation_id=str(data.get("id")), phone="+" + phone.lstrip("+"), provider=self.name
        )

    def poll_code(self, act: Activation) -> Optional[str]:
        r = requests.get(
            f"{self.BASE}/user/check/{act.activation_id}", headers=self._headers(), timeout=25
        )
        if r.status_code != 200:
            return None
        sms = (r.json() or {}).get("sms") or []
        if sms:
            return str(sms[-1].get("code") or "").strip() or None
        return None

    def finish(self, act: Activation) -> None:
        requests.get(
            f"{self.BASE}/user/finish/{act.activation_id}", headers=self._headers(), timeout=20
        )

    def cancel(self, act: Activation) -> None:
        requests.get(
            f"{self.BASE}/user/cancel/{act.activation_id}", headers=self._headers(), timeout=20
        )

    def quote(self, country: int, service: str) -> dict:
        """
        guest/prices 的形状是 {country: {product: {cost, count, rate}}}。
        注意这里用的是 5sim 自己的国家名（usa/england…），和国家代码不是一套。
        """
        out = {
            "provider": self.name, "service": service, "country": country,
            "rows": [], "note": "",
        }
        cname = self._country()
        product = self._product()
        try:
            r = requests.get(
                f"{self.BASE}/guest/prices",
                params={"country": cname, "product": product},
                timeout=25,
            )
            if r.status_code != 200:
                out["note"] = f"HTTP {r.status_code}"
                return out
            data = r.json() or {}
        except Exception as exc:
            out["note"] = f"价格查询失败: {exc.__class__.__name__}"
            return out

        node = (data.get(cname) or {}).get(product) or {}
        if not node:
            out["note"] = f"{cname}/{product} 无返回（可能缺货或产品名不对）"
            return out
        try:
            out["rows"].append({
                "price": float(node.get("cost", 0)),
                "count": int(node.get("count", 0)),
            })
        except (TypeError, ValueError):
            out["note"] = f"字段形态异常: {list(node)[:4]}"
        return out


class SmsMan(BaseSmsProvider):
    """sms-man.com —— 号码池偏欧洲，价格低，适合作为第三顺位补充"""

    name = "sms_man"
    BASE = "https://api.sms-man.com/control"

    def _country_id(self) -> str:
        return str(self.cfg.get("sms_man_country_id", "0"))

    def _app_id(self) -> str:
        return str(self.cfg.get("sms_man_app_id", "12"))   # 12 = Google

    def request_number(self, country: int, service: str) -> Activation:
        r = requests.post(
            f"{self.BASE}/get-number",
            data={
                "token": self.api_key,
                "country_id": self._country_id(),
                "application_id": self._app_id(),
            },
            timeout=30,
        ).json()
        if "number" not in r:
            raise SmsError(f"sms-man 取号失败: {r}")
        return Activation(
            activation_id=str(r.get("request_id")),
            phone="+" + str(r["number"]).lstrip("+"),
            provider=self.name,
        )

    def poll_code(self, act: Activation) -> Optional[str]:
        r = requests.get(
            f"{self.BASE}/get-sms",
            params={"token": self.api_key, "request_id": act.activation_id},
            timeout=25,
        ).json()
        code = r.get("sms_code") or r.get("code")
        return str(code).strip() if code and str(code) not in ("0", "None", "") else None

    def finish(self, act: Activation) -> None:
        requests.get(
            f"{self.BASE}/set-status",
            params={"token": self.api_key, "request_id": act.activation_id, "status": "ready"},
            timeout=20,
        )

    def cancel(self, act: Activation) -> None:
        requests.get(
            f"{self.BASE}/set-status",
            params={"token": self.api_key, "request_id": act.activation_id, "status": "cancel"},
            timeout=20,
        )


# --------------------------------------------------------------------------
# 号码段质量账本
# --------------------------------------------------------------------------
class NumberLedger:
    """
    按号段记成功率。

    接码平台里真正决定成败的不是"能不能拿到号"，而是**这个号段还能不能过**。
    同一批虚拟运营商号码被刷了几万次之后，Google 直接回 "used too many times"，
    和你的指纹、代理一点关系都没有。

    所以每次号码用完都记一笔：命中次数、成功次数、连续失败次数。
    连续失败到阈值的段进黑名单，取号时直接 cancel 换号，不浪费一次提交。
    """

    def __init__(self, db_path: str = ""):
        self.path = db_path or ":memory:"
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS sms_prefixes (
                prefix    TEXT PRIMARY KEY,
                attempts  INTEGER DEFAULT 0,
                ok        INTEGER DEFAULT 0,
                streak_fail INTEGER DEFAULT 0,
                last_used TEXT
            )
        """)
        self._conn.commit()

    @staticmethod
    def prefix_of(phone: str) -> str:
        digits = "".join(ch for ch in phone if ch.isdigit())
        return digits[:5] or "0"

    def is_blacklisted(self, phone: str, max_streak: int = 3) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT streak_fail FROM sms_prefixes WHERE prefix=?", (self.prefix_of(phone),)
            ).fetchone()
        return bool(row) and int(row[0]) >= max_streak

    def score(self, phone: str) -> float:
        """返回成功率；无记录按 0.5 处理，避免新品段永远排不上"""
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts, ok FROM sms_prefixes WHERE prefix=?", (self.prefix_of(phone),)
            ).fetchone()
        if not row or not row[0]:
            return 0.5
        return float(row[1]) / float(row[0])

    def record(self, phone: str, success: bool) -> None:
        p = self.prefix_of(phone)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._conn.execute(
                "INSERT INTO sms_prefixes(prefix, attempts, ok, streak_fail, last_used) "
                "VALUES (?,?,?,?,?) ON CONFLICT(prefix) DO UPDATE SET "
                "attempts=attempts+1, ok=ok+?, "
                "streak_fail=CASE WHEN ? THEN 0 ELSE streak_fail+1 END, last_used=?",
                (p, 1, 1 if success else 0, 0 if success else 1, now,
                 1 if success else 0, 1 if success else 0, now),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def top(self, limit: int = 10) -> list[dict]:
        """按尝试次数排序，用来判断哪家平台的号段在被消耗"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT prefix, attempts, ok, streak_fail, last_used FROM sms_prefixes "
                "ORDER BY attempts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "prefix": r[0], "attempts": int(r[1]), "ok": int(r[2]),
                "rate": (float(r[2]) / r[1]) if r[1] else 0.0,
                "streak_fail": int(r[3]), "last_used": r[4],
            }
            for r in rows
        ]


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
class SmsRouter(BaseSmsProvider):
    """
    多平台轮询 + 号段黑名单。

    取号顺序不是"随机挑一个"：
      1. 按 config 里的 providers 顺序问价/取号
      2. 拿到号先查账本，命中黑名单直接 cancel，换下一个
      3. 一次注册内最多试 max_providers 次，避免在死号池上无限重试

    声音最大的收益来自第 2 步：脏段在提交前就被丢掉，不会浪费一次 Google 校验。
    """

    name = "router"

    def __init__(self, cfg: dict, db_path: str = ""):
        super().__init__(cfg)
        self.ledger = NumberLedger(db_path)
        self._pool: dict[str, BaseSmsProvider] = {}
        self._order: list[str] = []

        wanted = cfg.get("providers") or [cfg.get("provider", "sms_activate")]
        for name in wanted:
            sub = dict(cfg)
            sub["provider"] = name
            try:
                self._pool[name] = make_provider(sub)
                self._order.append(name)
            except SmsError:
                continue
        if not self._order:
            raise SmsError("没有可用的接码 provider")

        self.max_tries = int(cfg.get("max_provider_tries", 3))
        self.max_streak = int(cfg.get("blacklist_streak", 3))

    # ------------------------------------------------------------------
    def request_number(self, country: int, service: str) -> Activation:
        last_exc: Optional[Exception] = None
        tries = 0
        for name in self._order:
            if tries >= self.max_tries:
                break
            prov = self._pool[name]
            for _attempt in range(2):
                tries += 1
                try:
                    act = prov.request_number(country, service)
                except SmsError as exc:
                    last_exc = exc
                    break

                if self.ledger.is_blacklisted(act.phone, self.max_streak):
                    try:
                        prov.cancel(act)
                    except Exception:
                        pass
                    last_exc = SmsError(f"{name} 返回黑名单号段 {act.phone}")
                    continue
                return act
        raise SmsError(f"所有 provider 都取号失败: {last_exc}")

    def _owner(self, act: Activation) -> BaseSmsProvider:
        return self._pool.get(act.provider, next(iter(self._pool.values())))

    def poll_code(self, act: Activation) -> Optional[str]:
        return self._owner(act).poll_code(act)

    def finish(self, act: Activation) -> None:
        self._owner(act).finish(act)
        self.ledger.record(act.phone, True)

    def cancel(self, act: Activation) -> None:
        self._owner(act).cancel(act)
        self.ledger.record(act.phone, False)

    def record_outcome(self, act: Activation, ok: bool) -> None:
        """注册结果回写：码错了也算这个号段的一次失败"""
        self.ledger.record(act.phone, ok)

    def quote(self, country: int, service: str) -> dict:
        """把链上每家的报价摊平，便于预检一次看完"""
        rows: list[dict] = []
        notes: list[str] = []
        for name, prov in self._pool.items():
            q = prov.quote(country, service)
            for r in q.get("rows", []):
                rows.append({"provider": name, **r})
            if q.get("note"):
                notes.append(f"{name}: {q['note']}")
        return {
            "provider": "router", "service": service, "country": country,
            "rows": rows, "note": "; ".join(notes),
        }


def make_provider(cfg: dict) -> BaseSmsProvider:
    name = cfg.get("provider", "sms_activate")
    if name == "sms_activate":
        return SmsActivate(cfg)
    if name == "smspool":
        return Smspool(cfg)
    if name == "5sim":
        return FiveSim(cfg)
    if name == "sms_man":
        return SmsMan(cfg)
    if name == "mock":
        return MockSms(cfg)
    if name == "router":
        return SmsRouter(cfg, cfg.get("_db_path", ""))
    raise SmsError(f"未知 provider: {name}")


def build_provider(cfg: dict, db_path: str = "") -> BaseSmsProvider:
    """
    对外入口：默认把任何 provider 包进 router。

    即使只配了一家平台也包一层 —— 这样号码段账本始终生效，
    脏段会在提交前被拦下来，而不是每次都要 Google 拒一次才知道。
    """
    sub = dict(cfg)
    sub["_db_path"] = db_path
    if sub.get("provider") == "mock":
        return MockSms(sub)          # 仿真链路不需要账本，保持行为确定
    if sub.get("provider") == "router" or sub.get("providers"):
        sub["provider"] = "router"
        return SmsRouter(sub, db_path)
    sub.setdefault("providers", [sub.get("provider", "sms_activate")])
    sub["provider"] = "router"
    return SmsRouter(sub, db_path)


# 国别代码映射（sms-activate 用的数字 id）
COUNTRY_IDS = {
    "US": 187, "GB": 16, "CA": 36, "AU": 17, "DE": 43, "FR": 78,
    "JP": 182, "KR": 176, "SG": 196, "HK": 201, "TW": 206, "NL": 48,
    "SE": 46, "ES": 56, "IT": 86, "BR": 73, "IN": 22, "ID": 6,
    "PH": 0, "MY": 12, "RU": 0, "UA": 0,
}


def country_id_for(code: str) -> int:
    return COUNTRY_IDS.get(code, 0)
