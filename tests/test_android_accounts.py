"""device_accounts 解析：验证页消失不等于账号建成，必须有系统账号表的证据。"""

from __future__ import annotations

from core.android import account_matches, parse_google_accounts

DUMPSYS = """Accounts: 3
  Accounts:
    Account {name=alex.bennett@gmail.com, type=com.google}
    Account {name=morgan.reed@gmail.com, type=com.google}
    Account {name=+8613800000000, type=com.whatsapp}
    Account {name=work@corp.example, type=com.google.android.gm.exchange}
"""


def test_extracts_only_google_type():
    got = parse_google_accounts(DUMPSYS)
    assert got == ["alex.bennett@gmail.com", "morgan.reed@gmail.com"]


def test_ignores_exchange_and_other_providers():
    got = parse_google_accounts(DUMPSYS)
    assert "work@corp.example" not in got
    assert "+8613800000000" not in got


def test_sorted_and_deduplicated():
    text = (
        "Account {name=b@gmail.com, type=com.google}\n"
        "Account {name=a@gmail.com, type=com.google}\n"
        "Account {name=b@gmail.com, type=com.google}\n"
    )
    assert parse_google_accounts(text) == ["a@gmail.com", "b@gmail.com"]


def test_empty_and_garbage():
    assert parse_google_accounts("") == []
    assert parse_google_accounts("no accounts here") == []
    assert parse_google_accounts("Account {name=, type=com.google}") == []


def test_handles_real_dumpsys_headers():
    text = "User UserInfo{0:Owner:c13}:\n  Accounts: 1\n    Account {name=z@gmail.com, type=com.google}\n"
    assert parse_google_accounts(text) == ["z@gmail.com"]


# ---- account_matches：确认"这个账号真的建成了" --------------------------


def test_account_matches_by_local_part():
    accounts = ["alex.bennett@gmail.com", "other@gmail.com"]
    assert account_matches(accounts, "alex.bennett@gmail.com") == "alex.bennett@gmail.com"


def test_account_matches_is_case_insensitive():
    assert account_matches(["Alex.B@gmail.com"], "alex.b@gmail.com") == "Alex.B@gmail.com"


def test_account_matches_returns_none_when_absent():
    assert account_matches(["other@gmail.com"], "alex@gmail.com") is None


def test_account_matches_empty_inputs():
    assert account_matches([], "a@b.c") is None
    assert account_matches(["a@b.c"], "") is None


def test_account_matches_ignores_domain_difference():
    """同名不同域时也认（Google 可能把 @gmail.com 写成别的域）"""
    assert account_matches(["alex@googlemail.com"], "alex@gmail.com") == "alex@googlemail.com"
