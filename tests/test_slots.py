"""Calcolo degli orari disponibili."""
from datetime import datetime


def slots(env, duration=30, exclude_id=None):
    with env.ctx():
        return env.app.compute_slots(duration, exclude_id)


def visible(env, duration=30):
    with env.ctx():
        return env.app.visible_slots(env.app.compute_slots(duration))


def test_first_slot_respects_min_notice(env):
    # Adesso: lunedì 09:00 locale, preavviso 12 ore → si parte da martedì
    s = slots(env)
    assert s[0] == datetime(2026, 3, 3, 9, 0)
    tuesday = [x for x in s if x.date() == datetime(2026, 3, 3).date()]
    assert len(tuesday) == 16  # 9-13 e 14-18, una call ogni 30 minuti
    assert datetime(2026, 3, 3, 13, 0) not in tuesday  # pausa pranzo


def test_weekend_closed_by_default(env):
    s = slots(env)
    assert not [x for x in s if x.weekday() >= 5]


def test_closed_exception_removes_day(env):
    env.exec("INSERT INTO exceptions(day,start,end) VALUES('2026-03-03',NULL,NULL)")
    assert not [x for x in slots(env) if x.date().isoformat() == "2026-03-03"]


def test_custom_exception_replaces_weekly_hours(env):
    env.exec("INSERT INTO exceptions(day,start,end) VALUES('2026-03-07','10:00','11:00')")  # sabato
    sat = [x for x in slots(env) if x.date().isoformat() == "2026-03-07"]
    assert sat == [datetime(2026, 3, 7, 10, 0), datetime(2026, 3, 7, 10, 30)]


def test_bookings_and_buffer_block_slots(env):
    env.settings(buffer_minutes=15)
    # 10:00-10:30 locale = 09:00-09:30 UTC
    env.exec("INSERT INTO bookings(title,duration,start,end,name,email,phone,status,token) "
             "VALUES('x',30,'2026-03-03T09:00','2026-03-03T09:30','a','a@b.it','','confirmed','t1')")
    s = slots(env)
    for blocked in (datetime(2026, 3, 3, 9, 30), datetime(2026, 3, 3, 10, 0), datetime(2026, 3, 3, 10, 30)):
        assert blocked not in s
    assert datetime(2026, 3, 3, 11, 0) in s
    assert datetime(2026, 3, 3, 9, 0) in s


def test_cancelled_bookings_do_not_block(env):
    env.exec("INSERT INTO bookings(title,duration,start,end,name,email,phone,status,token) "
             "VALUES('x',30,'2026-03-03T09:00','2026-03-03T09:30','a','a@b.it','','cancelled','t1')")
    assert datetime(2026, 3, 3, 10, 0) in slots(env)


def test_google_busy_blocks_slots(env):
    env.fake.busy = [(datetime(2026, 3, 3, 9, 0), datetime(2026, 3, 3, 10, 0))]
    s = slots(env)
    assert datetime(2026, 3, 3, 9, 30) not in s
    assert datetime(2026, 3, 3, 10, 0) in s


def test_google_busy_ignored_when_disabled(env):
    env.settings(check_google_busy="0")
    env.fake.busy = [(datetime(2026, 3, 3, 9, 0), datetime(2026, 3, 3, 10, 0))]
    assert datetime(2026, 3, 3, 9, 0) in slots(env)


def test_visible_window_is_15_days(env):
    v = visible(env)
    assert max(v).date() < datetime(2026, 3, 17).date()


def test_visible_window_extends_to_four_options(env):
    env.exec("DELETE FROM weekly")
    env.exec("INSERT INTO exceptions(day,start,end) VALUES('2026-04-01','09:00','11:00')")
    v = visible(env)
    assert len(v) == 4
    assert v[0] == datetime(2026, 4, 1, 9, 0)


def test_subtract_interval(env):
    sub = env.app._subtract
    a = (datetime(2026, 1, 1, 9), datetime(2026, 1, 1, 12))
    assert sub(a, None) == [a]
    assert sub(a, (datetime(2026, 1, 1, 10), datetime(2026, 1, 1, 11))) == [
        (datetime(2026, 1, 1, 9), datetime(2026, 1, 1, 10)),
        (datetime(2026, 1, 1, 11), datetime(2026, 1, 1, 12))]
    assert sub(a, (datetime(2026, 1, 1, 8), datetime(2026, 1, 1, 13))) == []
