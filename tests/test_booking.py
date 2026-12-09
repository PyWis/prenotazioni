"""Prenotazione dal sito pubblico, protezioni anti-abuso e invii a Google."""


def test_booking_page_renders(env):
    r = env.client().get("/consulenza")
    assert r.status_code == 200
    assert "Consulenza" in r.get_data(as_text=True)
    assert 'name="website"' in r.get_data(as_text=True)  # campo trappola


def test_unknown_or_inactive_link_is_404(env):
    assert env.client().get("/non-esiste").status_code == 404
    env.exec("UPDATE links SET active=0 WHERE slug='consulenza'")
    assert env.client().get("/consulenza").status_code == 404


def test_successful_booking_is_stored_in_utc_and_queued(env):
    r = env.book()
    assert r.status_code == 302
    b = env.booking()
    assert r.headers["Location"].endswith(f"/prenotazione/{b['token']}")
    # 09:00 a Roma in inverno = 08:00 UTC
    assert (b["start"], b["end"]) == ("2026-03-03T08:00", "2026-03-03T08:30")
    assert b["privacy_at"] and b["ip_hash"].startswith("book:")
    assert [j["kind"] for j in env.jobs(b["id"])] == ["event_create", "mail_user_confirm", "mail_admin_new"]
    # Nulla è stato inviato durante la richiesta: lo fa il worker
    assert env.fake.calls == [c for c in env.fake.calls if c == "busy_times"]


def test_worker_creates_event_and_sends_emails(env):
    env.book()
    env.process()
    b = env.booking()
    assert b["gcal_event_id"] == "ev1" and b["meet_link"].endswith("ev1")
    assert b["user_notified"] == 1 and b["admin_notified"] == 1
    ev = env.fake.events["ev1"]
    assert ev["start"].hour == 9 and ev["tz"] == "Europe/Rome"  # ora locale all'API
    user, admin = env.fake.emails
    assert user.to == "anna@example.com" and user.subject.startswith("Conferma: Consulenza")
    assert f"http://localhost/prenotazione/{b['token']}" in user.text
    assert "meet.google.com/ev1" in user.html
    assert admin.to == "admin@example.com" and admin.reply_to == "anna@example.com"
    assert "+39 333 1234567" in admin.text
    assert all(j["status"] == "done" for j in env.jobs())


def test_emails_wait_for_calendar_event(env):
    env.book()
    env.fake.fail.add("create_event")
    env.process()
    assert env.fake.emails == []  # le email aspettano l'evento (per il link Meet)
    env.fake.fail.clear()
    env.process()
    assert len(env.fake.emails) == 2
    assert "meet.google.com" in env.fake.emails[0].text


def test_job_fails_after_max_attempts_and_admin_can_retry(env):
    env.book()
    env.fake.fail.add("send_email")
    for _ in range(env.app.OUTBOX_MAX_ATTEMPTS + 1):
        env.process()
    failed = [j for j in env.jobs() if j["status"] == "failed"]
    assert {j["kind"] for j in failed} == {"mail_user_confirm", "mail_admin_new"}
    assert "send_email non disponibile" in failed[0]["last_error"]

    admin = env.admin_client()
    html = admin.get("/admin").get_data(as_text=True)
    assert "Errore invio" in html

    env.fake.fail.clear()
    b = env.booking()
    r = env.post(admin, f"/admin/bookings/{b['id']}/sync", follow_redirects=True)
    assert "Sincronizzazione completata" in r.get_data(as_text=True)
    assert all(j["status"] == "done" for j in env.jobs())


def test_slot_cannot_be_booked_twice(env):
    assert env.book().status_code == 302
    r = env.book(email="altro@example.com")
    assert r.status_code == 200
    assert "non è più disponibile" in r.get_data(as_text=True)
    assert len(env.q("SELECT id FROM bookings")) == 1


def test_slot_outside_availability_rejected(env):
    for slot in ("2026-03-02T10:00",  # troppo presto (preavviso)
                 "2026-03-07T10:00",  # sabato
                 "2026-03-03T09:10",  # fuori griglia
                 "non-una-data"):
        r = env.book(slot=slot)
        assert r.status_code == 200, slot
    assert env.q("SELECT id FROM bookings") == []


def test_validation_errors(env):
    r = env.book(name="", email="sbagliata", notes="x" * 2001)
    html = r.get_data(as_text=True)
    assert "Inserisci il tuo nome" in html
    assert "indirizzo email valido" in html
    assert "2000 caratteri" in html


def test_name_with_newline_rejected(env):
    r = env.book(name="Anna\nBcc: x@y.it")
    assert "Inserisci il tuo nome" in r.get_data(as_text=True)


def test_privacy_checkbox_required(env):
    r = env.book(privacy=None)
    assert r.status_code == 200
    assert "informativa privacy" in r.get_data(as_text=True)
    assert env.q("SELECT id FROM bookings") == []


def test_honeypot_blocks_bots(env):
    r = env.book(website="http://spam.example")
    assert r.status_code == 400
    assert env.q("SELECT id FROM bookings") == []


def test_csrf_required(env):
    c = env.client()
    r = c.post("/consulenza", data={"slot": "2026-03-03T09:00", "name": "A",
                                    "email": "a@b.it", "privacy": "1"})
    assert r.status_code == 400


def test_phone_required(env):
    env.settings(phone_mode="required")
    r = env.book(phone="")
    assert "Inserisci un numero di telefono" in r.get_data(as_text=True)


def test_phone_optional(env):
    env.settings(phone_mode="optional")
    assert env.book(phone="").status_code == 302
    assert env.booking()["phone"] == ""
    r = env.book(phone="abc", slot="2026-03-03T10:00", email="b@example.com")
    assert "telefono valido" in r.get_data(as_text=True)


def test_phone_hidden(env):
    env.settings(phone_mode="hidden")
    html = env.client().get("/consulenza").get_data(as_text=True)
    assert 'name="phone"' not in html
    assert env.book(phone="+39 333 0000000").status_code == 302
    assert env.booking()["phone"] == ""


def test_limit_future_bookings_per_email(env):
    for i, slot in enumerate(("09:00", "10:00", "11:00")):
        assert env.book(slot=f"2026-03-03T{slot}", email="ANNA@example.com" if i else "anna@example.com").status_code == 302
    r = env.book(slot="2026-03-03T12:00")
    assert "hai già 3 call in programma" in r.get_data(as_text=True)


def test_limit_bookings_per_ip(env):
    for i in range(env.app.MAX_BOOKINGS_PER_IP_HOUR):
        assert env.book(slot=f"2026-03-03T{9 + i:02d}:00".replace("T13", "T14"),
                        email=f"p{i}@example.com").status_code == 302
    r = env.book(slot="2026-03-04T09:00", email="altro@example.com")
    assert "troppe prenotazioni" in r.get_data(as_text=True)
    # Da un altro IP si può prenotare
    r = env.post(env.client(), "/consulenza", {
        "slot": "2026-03-04T09:00", "name": "B", "email": "altro@example.com", "privacy": "1"},
        environ_base={"REMOTE_ADDR": "10.0.0.9"})
    assert r.status_code == 302


def test_forwarded_for_header_ignored_without_trusted_proxy(env):
    for i in range(env.app.MAX_BOOKINGS_PER_IP_HOUR):
        env.post(env.client(), "/consulenza", {
            "slot": f"2026-03-04T{9 + i:02d}:00".replace("T13", "T14"), "name": "B",
            "email": f"x{i}@example.com", "privacy": "1"},
            headers={"X-Forwarded-For": f"1.2.3.{i}"})
    r = env.post(env.client(), "/consulenza", {
        "slot": "2026-03-05T09:00", "name": "B", "email": "y@example.com", "privacy": "1"},
        headers={"X-Forwarded-For": "9.9.9.9"})
    assert "troppe prenotazioni" in r.get_data(as_text=True)


def test_without_google_jobs_fail_and_resume_after_connect(env):
    env.settings(google_token="")
    env.book()
    for _ in range(3 * env.app.OUTBOX_MAX_ATTEMPTS):  # prima l'evento, poi le email
        env.process()
    assert {j["status"] for j in env.jobs()} == {"failed"}
    assert "Google non collegato" in env.jobs()[0]["last_error"]
    # Ricollegando Google gli invii falliti ripartono
    env.settings(google_token='{"token": "x"}')
    env.exec("UPDATE outbox SET status='pending', attempts=0, next_try=0 WHERE status='failed'")
    env.process()
    assert {j["status"] for j in env.jobs()} == {"done"}
