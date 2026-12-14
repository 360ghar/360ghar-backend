"""The daily alert window gives every active alert a turn within one cycle."""

from datetime import date, timedelta

from app.services.data_hub.alerts import MAX_ALERTS_PER_RUN, MAX_LOOKBACK_DAYS, alert_window


def test_small_alert_set_reads_every_alert_each_day():
    pivot, lookback = alert_window(MAX_ALERTS_PER_RUN, date(2026, 12, 14))
    assert pivot == 1
    assert lookback == 2


def test_every_id_block_gets_a_turn_within_one_cycle():
    max_alert_id = 2_400
    cycle_days = 10
    start = date(2026, 12, 14)
    pivots = {alert_window(max_alert_id, start + timedelta(days=d))[0] for d in range(cycle_days)}
    assert pivots == {block * MAX_ALERTS_PER_RUN + 1 for block in range(cycle_days)}


def test_lookback_covers_the_cycle_and_is_capped():
    _, lookback = alert_window(2_400, date(2026, 12, 14))
    assert lookback == 11
    _, capped = alert_window(MAX_ALERTS_PER_RUN * 100, date(2026, 12, 14))
    assert capped == MAX_LOOKBACK_DAYS
