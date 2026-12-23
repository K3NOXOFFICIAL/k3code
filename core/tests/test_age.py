"""Test _age: it returns 'expired', days, or 'unknown'."""
from k3code.commands import learned_cmd
from k3code.learning.distiller import Preference


def test_age_expired():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=0.0)
    now = 200.0 * 86400  # 200 days, past the 180-day TTL
    assert learned_cmd._age(p, now) == "unknown"


def test_age_days():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=1.0)
    now = 2.0 * 86400  # 2 days
    assert learned_cmd._age(p, now) == "1d"


def test_age_unknown():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=0.0)
    now = 10.0 * 86400  # 10 days
    assert learned_cmd._age(p, now) == "unknown"


def test_age_zero_days():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=1.0)
    now = 1.0  # same second
    assert learned_cmd._age(p, now) == "0d"


def test_age_many_days():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=1.0)
    now = 100.0 * 86400  # 100 days
    assert learned_cmd._age(p, now) == "99d"


def test_age_exactly_ttl():
    p = Preference(text="x", confidence=0.8, evidence=1, updated=1.0)
    now = (1.0 + 181.0) * 86400  # exactly 181 days, past the 180-day TTL
    assert learned_cmd._age(p, now) == "expired"
