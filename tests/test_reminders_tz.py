"""Promemoria, fuso orario, migrazione del database e conservazione dei dati."""
import sqlite3

import app as appmod


def reminders(env):
    return [m for m in env.fake.emails if m.subject.startswith("Promemoria")]


def test_two_reminders(env):
    env.settings(reminder1_hours=24, reminder2_hours=1)
    env.book(slot="2026-03-04T09:00")  # mercoledì 09:00 locale = 08:00 UTC
    env.tick()
    assert reminders(env) == []

    env.clock.set(2026, 3, 3, 8, 30)  # 23,5 ore prima
    env.tick()
    env.tick()
    assert len(reminders(env)) == 1
    assert "ti ricordiamo" in reminders(env)[0].text

    env.clock.set(2026, 3, 4, 7, 10)  # 50 minuti prima
    env.tick()
    assert len(reminders(env)) == 2
    b = env.booking()
    assert b["reminder1_sent"] == 1 and b["reminder2_sent"] == 1


def test_reminder_skipped_if_booked_inside_window(env):
    env.settings(reminder1_hours=48, reminder2_hours=0)
    env.book(slot="2026-03-03T09:00")  # tra 24 ore: il promemoria di 48 ore è già scaduto
    env.tick()
    assert reminders(env) == []
    assert env.booking()["reminder1_sent"] == 1


def test_reminders_disabled(env):
    env.settings(reminder1_hours=0, reminder2_hours=0)
    env.book(slot="2026-03-04T09:00")
    env.clock.set(2026, 3, 4, 7, 30)
    env.tick()
    assert reminders(env) == []


def test_no_reminder_for_cancelled_booking(env):
    env.settings(reminder1_hours=24)
    env.book(slot="2026-03-04T09:00")
    env.exec("UPDATE bookings SET status='cancelled'")
    env.clock.set(2026, 3, 3, 9, 0)
    env.tick()
    assert reminders(env) == []


def test_timezone_change_keeps_absolute_time(env):
    env.book()
    b = env.booking()
    env.settings(timezone="America/New_York")
    assert env.booking()["start"] == b["start"]  # salvato in UTC, invariato
    html = env.client().get(f"/prenotazione/{b['token']}").get_data(as_text=True)
    assert "03:00–03:30" in html and "America/New_York" in html


def test_availability_follows_admin_timezone(env):
    env.settings(timezone="America/New_York")
    with env.ctx():
        # Adesso sono le 03:00 a New York; si prenota in ora di New York
        assert env.app.now_local().hour == 3
    assert env.book(slot="2026-03-03T09:00").status_code == 302
    assert env.booking()["start"] == "2026-03-03T14:00"


def test_daylight_saving_time(env):
    env.clock.set(2026, 6, 1, 8, 0)  # estate: Roma = UTC+2
    assert env.book(slot="2026-06-02T09:00").status_code == 302
    assert env.booking()["start"] == "2026-06-02T07:00"


def test_migration_from_first_version(tmp_path):
    """Un database della prima versione (orari locali) viene convertito in UTC."""
    path = tmp_path / "prenotazioni.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE bookings (
        id INTEGER PRIMARY KEY, link_id INTEGER, title TEXT, duration INTEGER,
        start TEXT NOT NULL, end TEXT NOT NULL, name TEXT, email TEXT NOT NULL,
        phone TEXT NOT NULL, notes TEXT DEFAULT '', status TEXT DEFAULT 'confirmed',
        token TEXT UNIQUE, gcal_event_id TEXT, meet_link TEXT,
        user_notified INTEGER DEFAULT 0, admin_notified INTEGER DEFAULT 0,
        sync_error TEXT, created_at TEXT);
    INSERT INTO settings VALUES ('timezone','Europe/Rome'), ('must_change_password','0'),
                                ('admin_password_hash','x'), ('secret_key','abc');
    INSERT INTO bookings(title,duration,start,end,name,email,phone,token,created_at)
        VALUES ('Call',30,'2026-07-01T09:00','2026-07-01T09:30','A','a@b.it','1','t','2026-06-01T10:00');
    """)
    conn.commit()
    conn.close()

    appmod.init_app(str(tmp_path))
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    b = conn.execute("SELECT * FROM bookings").fetchone()
    assert (b["start"], b["end"], b["created_at"]) == ("2026-07-01T07:00", "2026-07-01T07:30", "2026-06-01T08:00")
    assert b["reminder1_sent"] == 0 and b["reschedules"] == 0
    ver = conn.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0]
    assert ver == "2"
    assert conn.execute("SELECT value FROM settings WHERE key='secret_key'").fetchone()[0] == "abc"
    conn.close()

    # Un secondo avvio non converte di nuovo
    appmod.init_app(str(tmp_path))
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT start FROM bookings").fetchone()[0] == "2026-07-01T07:00"
    conn.close()


def test_purge_old_bookings(env):
    env.settings(privacy_retention_months=12)
    env.exec("INSERT INTO bookings(title,duration,start,end,name,email,phone,status,token) "
             "VALUES('x',30,'2024-01-10T09:00','2024-01-10T09:30','a','a@b.it','','confirmed','old')")
    env.exec("INSERT INTO bookings(title,duration,start,end,name,email,phone,status,token) "
             "VALUES('x',30,'2025-12-10T09:00','2025-12-10T09:30','a','a@b.it','','confirmed','recent')")
    env.exec("INSERT INTO outbox(booking_id,kind,status) SELECT id,'mail_user_confirm','done' FROM bookings WHERE token='old'")
    with env.ctx():
        env.app.purge_old_data()
    assert [r["token"] for r in env.q("SELECT token FROM bookings")] == ["recent"]
    assert env.q("SELECT * FROM outbox") == []


def test_purge_disabled_with_zero(env):
    env.settings(privacy_retention_months=0)
    env.exec("INSERT INTO bookings(title,duration,start,end,name,email,phone,status,token) "
             "VALUES('x',30,'2020-01-10T09:00','2020-01-10T09:30','a','a@b.it','','confirmed','old')")
    with env.ctx():
        env.app.purge_old_data()
    assert len(env.q("SELECT id FROM bookings")) == 1
