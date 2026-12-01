import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from snapshot import MAX_AGE, Snapshot, fresh

BUILT = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def kept(built: datetime = BUILT) -> Snapshot:
    return Snapshot(items=[], evidence=[], ids={}, scripts={}, built=built)


def test_a_new_snapshot_is_fresh() -> None:
    assert fresh(kept(), BUILT)
    assert fresh(kept(), BUILT + MAX_AGE)


def test_a_snapshot_older_than_ten_minutes_is_rebuilt() -> None:
    assert not fresh(kept(), BUILT + MAX_AGE + timedelta(seconds=1))


def test_a_snapshot_from_another_utc_month_is_rebuilt() -> None:
    built = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    assert not fresh(kept(built), datetime(2026, 12, 1, 0, 1, tzinfo=UTC))


def test_the_same_month_in_another_year_is_rebuilt() -> None:
    built = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    assert not fresh(kept(built), datetime(2027, 11, 30, 23, 59, tzinfo=UTC))
