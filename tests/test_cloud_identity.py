"""Cloud Identity 批量建号：纯函数部分（不联网、不依赖凭证）。"""

from __future__ import annotations

import base64
import json

from tools.cloud_identity_bulk import (
    FREE_QUOTA,
    build_claims,
    build_user_payload,
    local_part,
    password_for,
    plan_users,
    sign_jwt,
)


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_claims_shape():
    c = build_claims("bot@proj.iam.gserviceaccount.com", "boss@example.com", now=1700000000)
    assert c["iss"] == "bot@proj.iam.gserviceaccount.com"
    assert c["sub"] == "boss@example.com"           # 域级委派靠 sub
    assert c["scope"].endswith("/admin.directory.user")
    assert c["aud"] == "https://oauth2.googleapis.com/token"
    assert c["exp"] - c["iat"] == 3600


def test_jwt_is_valid_rs256():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwt = sign_jwt(build_claims("a@b.c", "admin@example.com", now=1700000000), pem)

    head, body, sig = jwt.split(".")
    header = json.loads(_b64d(head))
    assert header == {"alg": "RS256", "typ": "JWT"}

    # 真验签，不是只看格式
    key.public_key().verify(
        _b64d(sig), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    assert json.loads(_b64d(body))["sub"] == "admin@example.com"


def test_tampered_jwt_fails_verification():
    import pytest
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    head, _, sig = sign_jwt(build_claims("a@b.c", "x@y.z"), pem).split(".")
    evil = json.dumps({"iss": "a@b.c", "sub": "root@y.z"}).encode()
    forged = f"{head}.{base64.urlsafe_b64encode(evil).rstrip(b'=').decode()}"
    with pytest.raises(Exception):
        key.public_key().verify(
            _b64d(sig), forged.encode(), padding.PKCS1v15(), hashes.SHA256()
        )


def test_user_payload_shape():
    p = build_user_payload("batch001abcd", "example.com", "Alex", "Bennett", "CobaltAmber01!")
    assert p["primaryEmail"] == "batch001abcd@example.com"
    assert p["name"] == {"givenName": "Alex", "familyName": "Bennett"}
    assert p["password"] == "CobaltAmber01!"
    # 不强制改密，否则首次登录会卡在改密流程
    assert p["changePasswordAtNextLogin"] is False


def test_plan_is_deterministic_with_seed():
    a = plan_users(5, "example.com", "batch01", seed=42)
    b = plan_users(5, "example.com", "batch01", seed=42)
    assert [u.email for u in a] == [u.email for u in b]
    assert [u.password for u in a] == [u.password for u in b]


def test_plan_emails_unique():
    users = plan_users(50, "example.com", "batch01", seed=1)
    assert len({u.email for u in users}) == 50


def test_plan_start_offsets_indices():
    users = plan_users(3, "example.com", "x", start=12, seed=3)
    assert [u.index for u in users] == [12, 13, 14]
    assert all("12" in u.email or "13" in u.email or "14" in u.email for u in users)


def test_local_part_sanitises_prefix():
    lp = local_part("Batch-01!!", 7)
    assert lp.startswith("batch01")          # 非字母数字被剔除
    assert lp[7:10] == "007"                 # 序号补三位
    assert len(lp) == 7 + 3 + 4              # 前缀 + 3 位序号 + 4 位尾巴


def test_password_strength():
    for i in range(20):
        pw = password_for(i)
        assert len(pw) >= 12
        assert any(c.isupper() for c in pw)
        assert any(c.islower() for c in pw)
        assert any(c.isdigit() for c in pw)
        assert any(c in "!@#$%^&*" for c in pw)


def test_quota_constant():
    assert FREE_QUOTA == 50


def test_password_differs_per_index():
    assert password_for(1) != password_for(2)
