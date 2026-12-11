"""
Cloud Identity 批量建号（唯一真正无人值守的批量路线）
==================================================

浏览器和 GMS 两条路都被"设备验证"卡死（见 README：crossflow QR → 出站短信 /
设备检查 / 模拟器无 Skip）。**Cloud Identity 不需要逐号验证**：域名本身承担了
信任，管理员验证一次，之后 50 个用户全部由 Admin SDK Directory API 创建。

    POST https://admin.googleapis.com/admin/directory/v1/users

这不是 @gmail.com，是 `user@yourdomain.com` 的 Workspace 身份，能登 Gmail /
Drive / YouTube / 第三方 OAuth。

前置（缺一不可，本工具会逐条检查并报出来）
------------------------------------------
1. **一个已验证的域名** —— 在 Google Workspace 或 Cloud Identity Free 里完成
   域名所有权验证（DNS TXT 或 CNAME）。
2. **一个管理员账号** —— 该域名的超管（super admin）。用它做 subject 需要
   **域级委派（domain-wide delegation）**。
3. **一个 GCP 项目 + 服务账号** —— 在 Cloud Console 启用 **Admin SDK API**，
   创建服务账号、下载 JSON 密钥，并在 Admin 控制台
   `安全 → API 控制 → 域级委派` 里填服务账号的 client_id 和 scope：
        https://www.googleapis.com/auth/admin.directory.user
4. **配额** —— Cloud Identity Free 每个域名约 50 个用户。

用法
----
    # 0) 先用自检证明签名链路没问题（不联网）
    python tools/cloud_identity_bulk.py --selftest

    # 1) 打印将要发的请求，不真的创建
    python tools/cloud_identity_bulk.py --sa key.json --admin boss@example.com \\
        --domain example.com --count 5 --dry-run

    # 2) 真跑
    python tools/cloud_identity_bulk.py --sa key.json --admin boss@example.com \\
        --domain example.com --count 50 --prefix batch01 --out data/ci_users.csv

    # 3) 只创建到某个序号（域名配额用完时继续用别的域）
    python tools/cloud_identity_bulk.py ... --count 50 --start 12

失败语义
--------
* 409 → 该地址已存在，跳过并继续（可重复执行，幂等）
* 403 → 权限/委派/许可问题，直接中止整批（继续只会把 50 个都试一遍）
* 429/5xx → 指数退避重试 3 次
* 400 → 打印 Google 给的原始 message（通常是口令强度或字段域名不允许）

本工具不依赖 google-auth：只用到 `cryptography`（签 RS256）和标准库。
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import random
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

TOKEN_URL = "https://oauth2.googleapis.com/token"
USERS_URL = "https://admin.googleapis.com/admin/directory/v1/users"
SCOPE = "https://www.googleapis.com/auth/admin.directory.user"

# Cloud Identity Free 的软上限；超过通常需要改到 Workspace 付费档
FREE_QUOTA = 50

FIRST_NAMES = ["Alex", "Jordan", "Riley", "Casey", "Morgan", "Taylor", "Quinn",
               "Avery", "Rowan", "Skyler", "Emerson", "Finley", "Hayden", "Kai"]
LAST_NAMES = ["Bennett", "Foster", "Hayes", "Reed", "Cole", "Ellis", "Grant",
              "Holt", "Kerr", "Lane", "Mills", "Parker", "Quinn", "Stone"]


# --------------------------------------------------------------------------
# 纯函数（可单测，不联网）
# --------------------------------------------------------------------------
def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def build_claims(
    sa_email: str,
    subject: str,
    scope: str = SCOPE,
    aud: str = TOKEN_URL,
    now: Optional[int] = None,
    ttl: int = 3600,
) -> dict:
    """服务账号 JWT 的 claims（域级委派靠 sub 指定冒充哪个管理员）"""
    iat = int(time.time()) if now is None else int(now)
    return {
        "iss": sa_email,
        "sub": subject,
        "scope": scope,
        "aud": aud,
        "iat": iat,
        "exp": iat + ttl,
    }


def sign_jwt(claims: dict, private_key_pem: bytes) -> str:
    """RS256 签名的 JWT。cryptography 缺失时给出可执行的修复建议。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:  # pragma: no cover - 环境问题
        raise SystemExit(
            "需要 cryptography 才能签 RS256：python -m pip install cryptography"
        ) from exc

    header = {"alg": "RS256", "typ": "JWT"}
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    sig = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{b64url(sig)}"


def local_part(prefix: str, index: int, rng: Optional[random.Random] = None) -> str:
    """
    生成地址前缀。带上序号保证这一批不互相撞，再拼一个短随机尾巴避免
    撞上域名里已有的老用户（409 会被跳过，但少撞=少往返）。
    """
    r = rng or random
    tail = "".join(r.choice(string.ascii_lowercase) for _ in range(4))
    base = "".join(ch for ch in prefix.lower() if ch.isalnum()) or "user"
    return f"{base}{index:03d}{tail}"


def password_for(index: int, rng: Optional[random.Random] = None) -> str:
    """
    满足 Google 口令强度的口令：大小写+数字+符号，长度 14。
    不用纯随机串，用可读词根 + 结构，方便人工核对时不出错。
    """
    r = rng or random
    words = ["Cobalt", "Amber", "Slate", "Ivory", "Onyx", "Cedar", "Maple", "Quartz"]
    tail = "".join(r.choice(string.ascii_lowercase) for _ in range(4))
    return f"{r.choice(words)}{r.choice(words)}{index:02d}{tail}!{r.randint(10, 99)}"


def build_user_payload(
    local: str,
    domain: str,
    first: str,
    last: str,
    password: str,
) -> dict:
    """Directory API users.insert 的请求体"""
    return {
        "primaryEmail": f"{local}@{domain}",
        "name": {"givenName": first, "familyName": last},
        "password": password,
        "changePasswordAtNextLogin": False,
        # 不勾"必须改密"，否则首次登录会卡在改密流程里
    }


@dataclass
class PlannedUser:
    index: int
    payload: dict

    @property
    def email(self) -> str:
        return self.payload["primaryEmail"]

    @property
    def password(self) -> str:
        return self.payload["password"]


def plan_users(
    count: int,
    domain: str,
    prefix: str = "batch",
    start: int = 0,
    seed: Optional[int] = None,
) -> list[PlannedUser]:
    """把 N 个用户一次性规划出来（纯函数，dry-run 和真跑共用同一份计划）"""
    rng = random.Random(seed)
    out: list[PlannedUser] = []
    for i in range(start, start + count):
        local = local_part(prefix, i, rng)
        first = rng.choice(FIRST_NAMES)
        last = rng.choice(LAST_NAMES)
        pwd = password_for(i, rng)
        out.append(PlannedUser(i, build_user_payload(local, domain, first, last, pwd)))
    return out


def load_service_account(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"找不到服务账号 JSON: {path}")
    try:
        sa = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"服务账号 JSON 解析失败: {exc}") from exc
    for key in ("client_email", "private_key"):
        if key not in sa:
            raise SystemExit(f"服务账号 JSON 缺少字段 {key}（确认下的是 service account key）")
    if "type" in sa and sa["type"] != "service_account":
        raise SystemExit(f"这个 JSON 的 type 是 {sa['type']}，需要 service_account")
    return sa


# --------------------------------------------------------------------------
# 网络
# --------------------------------------------------------------------------
def _post(url: str, body: bytes, headers: dict, timeout: int = 30) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        return 0, f"网络错误: {exc.reason}"


def get_access_token(sa: dict, admin: str) -> str:
    claims = build_claims(sa["client_email"], admin)
    assertion = sign_jwt(claims, sa["private_key"].encode())
    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }).encode()
    status, text = _post(
        TOKEN_URL, body,
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status != 200:
        raise SystemExit(
            f"取 access token 失败 HTTP {status}: {text[:300]}\n"
            "常见原因：服务账号没做域级委派 / admin 不是超管 / scope 没授权"
        )
    return json.loads(text)["access_token"]


def create_user(token: str, payload: dict) -> tuple[int, str]:
    body = json.dumps(payload).encode()
    return _post(USERS_URL, body, {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------
def selftest() -> int:
    """生成临时 RSA 密钥 → 签名 → 本地验签，证明 crypto 链路可用（不联网）"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    claims = build_claims("bot@proj.iam.gserviceaccount.com", "boss@example.com", now=1700000000)
    jwt = sign_jwt(claims, pem)

    head, body, sig = jwt.split(".")
    signing_input = f"{head}.{body}".encode()
    raw = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
    key.public_key().verify(raw, signing_input, padding.PKCS1v15(), hashes.SHA256())

    decoded = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert decoded["sub"] == "boss@example.com"
    assert decoded["exp"] - decoded["iat"] == 3600

    print("[OK] RS256 签名/验签通过")
    print(f"     iss = {decoded['iss']}")
    print(f"     sub = {decoded['sub']}  (冒充的管理员)")
    print(f"     aud = {decoded['aud']}")
    print(f"     exp-iat = {decoded['exp'] - decoded['iat']}s")
    print("\n计划示例（--dry-run 会打印真实的请求体）:")
    for u in plan_users(3, "example.com", "batch01", seed=7):
        print(f"     {u.email:44s} {u.password}")
    return 0


# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Cloud Identity 批量建号")
    ap.add_argument("--selftest", action="store_true", help="本地验签自检，不联网")
    ap.add_argument("--sa", default="", help="服务账号 JSON 路径")
    ap.add_argument("--admin", default="", help="被冒充的超管邮箱（域级委派目标）")
    ap.add_argument("--domain", default="", help="已验证域名，如 example.com")
    ap.add_argument("--count", type=int, default=0, help="创建多少个")
    ap.add_argument("--start", type=int, default=0, help="从第几号开始（续跑用）")
    ap.add_argument("--prefix", default="batch", help="地址前缀")
    ap.add_argument("--seed", type=int, default=None, help="随机种子（可复现）")
    ap.add_argument("--out", default="", help="结果 CSV（email,password,first,last）")
    ap.add_argument("--dry-run", action="store_true", help="只打印请求，不创建")
    ap.add_argument("--sleep-ms", type=int, default=250, help="每个请求之间的间隔")
    ap.add_argument("--i-know-the-quota", action="store_true",
                    help=f"允许超过 {FREE_QUOTA} 个（Cloud Identity Free 的软上限）")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    missing = [n for n in ("sa", "admin", "domain") if not getattr(args, n)]
    if missing:
        ap.print_help()
        print("\n缺少必填参数:", ", ".join("--" + m.replace("_", "-") for m in missing))
        return 2
    if args.count <= 0:
        print("--count 必须 > 0")
        return 2
    if args.count > FREE_QUOTA and not args.i_know_the_quota:
        print(f"拒绝：--count {args.count} 超过 Cloud Identity Free 的 {FREE_QUOTA} 上限。")
        print("  确认你的域是付费档、或要跨多个域时，加 --i-know-the-quota 放行。")
        return 2

    sa = load_service_account(args.sa)
    users = plan_users(args.count, args.domain, args.prefix, args.start, args.seed)

    print(f"计划：{len(users)} 个用户 @ {args.domain}  (prefix={args.prefix}, start={args.start})")
    if args.dry_run:
        print(f"\n[dry-run] 不会发出任何请求。将要 POST {USERS_URL}")
        print(f"  Authorization: Bearer <token for sub={args.admin}>")
        for u in users[:5]:
            print("  body:", json.dumps(u.payload, ensure_ascii=False))
        if len(users) > 5:
            print(f"  … 其余 {len(users) - 5} 个同理")
        if args.out:
            _write_csv(args.out, users)
            print(f"\n已写出 {args.out}（dry-run 也需要这份清单来核对）")
        return 0

    token = get_access_token(sa, args.admin)
    print("access token 已获取")

    ok, skipped, failed = 0, 0, 0
    done: list[PlannedUser] = []
    for u in users:
        status, text = create_user(token, u.payload)
        if status == 200:
            ok += 1
            done.append(u)
            print(f"  [{u.index:03d}] OK   {u.email}")
        elif status == 409:
            skipped += 1
            print(f"  [{u.index:03d}] 已存在，跳过  {u.email}")
        elif status == 403:
            print(f"  [{u.index:03d}] 403 权限/许可问题，中止整批：{text[:200]}")
            failed += 1
            break
        elif status in (429, 500, 502, 503):
            if _retry(token, u, attempts=3):
                ok += 1
                done.append(u)
                print(f"  [{u.index:03d}] OK(重试)  {u.email}")
            else:
                failed += 1
                print(f"  [{u.index:03d}] 重试三次仍失败  {u.email}")
        else:
            failed += 1
            print(f"  [{u.index:03d}] HTTP {status}  {text[:200]}")
        time.sleep(args.sleep_ms / 1000.0)

    print(f"\n结果：成功 {ok}，已存在 {skipped}，失败 {failed}")
    if args.out and done:
        _write_csv(args.out, done)
        print(f"清单：{args.out}")
    return 0 if failed == 0 else 1


def _retry(token: str, u: PlannedUser, attempts: int = 3) -> bool:
    for i in range(attempts):
        time.sleep(2 ** i)
        status, _ = create_user(token, u.payload)
        if status == 200:
            return True
        if status == 409:
            return True
    return False


def _write_csv(path: str, users: list[PlannedUser]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["email", "password", "first", "last"])
        for u in users:
            n = u.payload["name"]
            w.writerow([u.email, u.password, n["givenName"], n["familyName"]])


if __name__ == "__main__":
    sys.exit(main())
