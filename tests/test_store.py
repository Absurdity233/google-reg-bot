"""存储层：id 主键、email 可空且唯一、续跑、IP 配额、导出。"""

from __future__ import annotations

import csv

import pytest

from core.store import AccountRecord, AccountStore


def make(**kw) -> AccountRecord:
    base = dict(
        first_name="Wei", last_name="Zhang", birthday="1995-04-12", gender="m",
        password="MapleRiver4821!", country="US", locale="en-US",
        profile_seed="seed-a", profile_id="pid-a", proxy_ip="1.2.3.4",
    )
    base.update(kw)
    return AccountRecord(**base)


@pytest.fixture()
def store(tmp_path):
    s = AccountStore(str(tmp_path / "t.db"))
    yield s
    s.close()


def test_insert_without_email_then_mark_by_id(store):
    rec = make()
    store.insert(rec)
    assert rec.id > 0
    store.mark(rec.id, "failed", "selector_lost", "unknown")

    got = store.get(rec.id)
    assert got.status == "failed"
    assert got.fail_reason == "selector_lost"
    assert got.last_step == "unknown"


def test_email_is_unique_but_nullable(store):
    a, b = make(profile_seed="s1"), make(profile_seed="s2")
    store.insert(a)
    store.insert(b)

    assert store.set_email(a.id, "same@gmail.com") is True
    assert store.set_email(b.id, "same@gmail.com") is False
    assert store.get(b.id).email == ""


def test_resumable_picks_unfinished_and_skips_exhausted(store):
    a, b, c = make(profile_seed="s1"), make(profile_seed="s2"), make(profile_seed="s3")
    store.insert(a)
    store.insert(b)
    store.insert(c)
    store.mark(a.id, "failed", "flow_error")
    store.mark(b.id, "created")
    store.mark(c.id, "failed", "blocked")
    for _ in range(3):          # attempts 到 3 后不再续跑
        store.bump_attempts(c.id)

    ids = {r.id for r in store.resumable()}
    assert a.id in ids
    assert b.id not in ids
    assert c.id not in ids


def test_ip_quota_excludes_self(store):
    a = make(profile_seed="s1", proxy_ip="9.9.9.9")
    b = make(profile_seed="s2", proxy_ip="9.9.9.9")
    store.insert(a)
    store.insert(b)

    assert store.count_ip_since("9.9.9.9", 24) == 2
    assert store.count_ip_since("9.9.9.9", 24, exclude_id=a.id) == 1


def test_stats_and_export(store, tmp_path):
    a = make(profile_seed="s1")
    store.insert(a)
    store.set_email(a.id, "a.b@gmail.com")
    store.mark(a.id, "created")

    assert store.stats() == {"created": 1}

    path = store.export(str(tmp_path / "out"), "csv")
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    assert rows[0][0] == "email"
    assert rows[1][0] == "a.b@gmail.com"


def test_invalid_status_rejected(store):
    rec = make()
    store.insert(rec)
    with pytest.raises(ValueError):
        store.mark(rec.id, "nonsense")
