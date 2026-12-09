"""Annullamento e spostamento da parte del cliente."""
from datetime import datetime


def booked(env, **kw):
    assert env.book(**kw).status_code == 302
    env.process()
    env.fake.emails.clear()
    return env.booking()


def test_manage_page_shows_actions(env):
    b = booked(env)
    html = env.client().get(f"/prenotazione/{b['token']}").get_data(as_text=True)
    assert "Sposta la call" in html and "Annulla la call" in html
    assert "Martedì 3 marzo 2026, 09:00–09:30" in html


def test_unknown_token_404(env):
    assert env.client().get("/prenotazione/nope").status_code == 404


def test_client_cancel(env):
    b = booked(env)
    c = env.client()
    assert "Sì, annulla" in c.get(f"/prenotazione/{b['token']}/annulla").get_data(as_text=True)
    r = env.post(c, f"/prenotazione/{b['token']}/annulla", follow_redirects=True)
    assert "Prenotazione annullata" in r.get_data(as_text=True)
    b2 = env.booking()
    assert b2["status"] == "cancelled" and b2["cancelled_by"] == "client"
    env.process()
    assert "ev1" not in env.fake.events
    subjects = [(m.to, m.subject) for m in env.fake.emails]
    assert subjects[0][0] == "anna@example.com" and subjects[0][1].startswith("Annullata")
    assert subjects[1][0] == "admin@example.com"
    assert "come richiesto" in env.fake.emails[0].text
    # lo slot torna libero
    assert env.book(email="nuovo@example.com").status_code == 302


def test_cancel_twice_does_nothing(env):
    b = booked(env)
    c = env.client()
    env.post(c, f"/prenotazione/{b['token']}/annulla")
    n_jobs = len(env.jobs())
    r = env.post(c, f"/prenotazione/{b['token']}/annulla")
    assert r.status_code == 302
    assert len(env.jobs()) == n_jobs


def test_cancel_too_late(env):
    b = booked(env)
    env.settings(change_notice_hours=24)
    env.clock.set(2026, 3, 2, 12, 0)  # mancano 20 ore
    c = env.client()
    r = env.post(c, f"/prenotazione/{b['token']}/annulla", follow_redirects=True)
    assert "meno di 24 ore" in r.get_data(as_text=True)
    assert env.booking()["status"] == "confirmed"
    html = c.get(f"/prenotazione/{b['token']}").get_data(as_text=True)
    assert "Annulla la call" not in html


def test_client_changes_can_be_disabled(env):
    b = booked(env)
    env.settings(allow_client_changes="0")
    c = env.client()
    assert "Annulla la call" not in c.get(f"/prenotazione/{b['token']}").get_data(as_text=True)
    env.post(c, f"/prenotazione/{b['token']}/annulla")
    assert env.booking()["status"] == "confirmed"


def test_manage_link_not_in_emails_when_disabled(env):
    env.settings(allow_client_changes="0")
    env.book()
    env.process()
    assert "/prenotazione/" not in env.fake.emails[0].text


def test_client_reschedule(env):
    b = booked(env)
    c = env.client()
    html = c.get(f"/prenotazione/{b['token']}/sposta").get_data(as_text=True)
    assert "Conferma nuovo orario" in html and 'name="name"' not in html
    env.exec("UPDATE bookings SET reminder1_sent=1 WHERE id=?", b["id"])
    r = env.post(c, f"/prenotazione/{b['token']}/sposta", {"slot": "2026-03-04T15:00"})
    assert r.status_code == 302
    b2 = env.booking()
    assert (b2["start"], b2["end"]) == ("2026-03-04T14:00", "2026-03-04T14:30")
    assert b2["reschedules"] == 1 and b2["reminder1_sent"] == 0
    env.process()
    assert env.fake.events["ev1"]["start"] == datetime(2026, 3, 4, 15, 0)
    user, admin = env.fake.emails
    assert user.subject.startswith("Call spostata") and "Orario precedente: Martedì 3 marzo 2026, ore 09:00" in user.text
    assert admin.to == "admin@example.com"


def test_reschedule_can_overlap_own_old_slot(env):
    # Call di 60 minuti 09:00-10:00 → spostarla a 09:30-10:30 deve essere possibile,
    # anche se Google vede ancora il vecchio evento come occupato
    b = booked(env, slug="lunga")
    env.fake.busy = [(datetime(2026, 3, 3, 9, 0), datetime(2026, 3, 3, 10, 0))]
    env.app._gbusy_cache["t"] = 0
    with env.ctx():
        free = env.app.compute_slots(60, exclude_id=b["id"])
        assert datetime(2026, 3, 3, 9, 30) in free
        assert datetime(2026, 3, 3, 9, 30) not in env.app.compute_slots(60)
    r = env.post(env.client(), f"/prenotazione/{b['token']}/sposta", {"slot": "2026-03-03T09:30"})
    assert r.status_code == 302
    assert env.booking()["start"] == "2026-03-03T08:30"


def test_reschedule_rejects_taken_or_same_slot(env):
    other = booked(env, slot="2026-03-03T10:00", email="altro@example.com")
    b = booked(env)
    c = env.client()
    r = env.post(c, f"/prenotazione/{b['token']}/sposta", {"slot": "2026-03-03T10:00"})
    assert "non è più disponibile" in r.get_data(as_text=True)
    r = env.post(c, f"/prenotazione/{b['token']}/sposta", {"slot": "2026-03-03T09:00"})
    assert "È già questo" in r.get_data(as_text=True)
    assert env.booking(id=b["id"])["start"] == "2026-03-03T08:00"
    assert other["status"] == "confirmed"


def test_reschedule_limit(env):
    b = booked(env)
    c = env.client()
    for slot in ("10:00", "11:00", "12:00"):
        assert env.post(c, f"/prenotazione/{b['token']}/sposta", {"slot": f"2026-03-04T{slot}"}).status_code == 302
    r = c.get(f"/prenotazione/{b['token']}/sposta", follow_redirects=True)
    assert "numero massimo" in r.get_data(as_text=True)
    assert env.booking()["reschedules"] == 3
