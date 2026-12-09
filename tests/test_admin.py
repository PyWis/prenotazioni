"""Area admin: accesso, password, impostazioni, privacy, annullamento."""
import os

import app as appmod
from conftest import ADMIN_PASSWORD, CSRF


def test_admin_requires_login(env):
    r = env.client().get("/admin")
    assert r.status_code == 302 and "/admin/login" in r.headers["Location"]


def test_initial_password_flow(env):
    pwd_file = os.path.join(env.tmp, "password_admin_iniziale.txt")
    pwd = open(pwd_file).read().strip()
    c = env.client()
    r = env.post(c, "/admin/login", {"password": pwd})
    assert r.status_code == 302
    r = c.get("/admin")
    assert r.headers["Location"].endswith("/admin/password")  # cambio obbligato
    with c.session_transaction() as s:
        s["_csrf"] = CSRF
    r = env.post(c, "/admin/password", {"current": pwd, "new": "nuova-password", "confirm": "nuova-password"})
    assert r.status_code == 302
    assert not os.path.exists(pwd_file)
    assert c.get("/admin").status_code == 200


def test_initial_password_shared_between_processes(env):
    pwd_file = os.path.join(env.tmp, "password_admin_iniziale.txt")
    first = open(pwd_file).read()
    appmod.init_app(str(env.tmp))  # un secondo worker che parte insieme
    assert open(pwd_file).read() == first
    c = env.client()
    assert env.post(c, "/admin/login", {"password": first.strip()}).status_code == 302


def test_login_rate_limit_not_bypassed_by_forwarded_header(env):
    env.admin_client()  # imposta la password nota
    c = env.client()
    for i in range(env.app.MAX_LOGIN_FAILURES):
        env.post(c, "/admin/login", {"password": "sbagliata"}, headers={"X-Forwarded-For": f"5.5.5.{i}"})
    r = env.post(c, "/admin/login", {"password": ADMIN_PASSWORD}, headers={"X-Forwarded-For": "7.7.7.7"},
                 follow_redirects=True)
    assert "Troppi tentativi" in r.get_data(as_text=True)
    # da un altro IP reale si entra
    r = env.post(env.client(), "/admin/login", {"password": ADMIN_PASSWORD},
                 environ_base={"REMOTE_ADDR": "10.1.1.1"})
    assert r.status_code == 302


def test_password_change_invalidates_other_sessions(env):
    a = env.admin_client()
    b = env.client()
    assert env.post(b, "/admin/login", {"password": ADMIN_PASSWORD}).status_code == 302
    env.post(a, "/admin/password", {"current": ADMIN_PASSWORD, "new": "altra-password-1",
                                    "confirm": "altra-password-1"})
    assert a.get("/admin").status_code == 200
    assert b.get("/admin").status_code == 302


def test_login_next_only_inside_admin(env):
    env.admin_client()
    c = env.client()
    r = env.post(c, "/admin/login?next=https://evil.example", {"password": ADMIN_PASSWORD})
    assert r.headers["Location"].endswith("/admin")


def test_settings_save(env):
    c = env.admin_client()
    data = {"site_name": "Studio", "admin_email": "a@b.it", "timezone": "Europe/London",
            "min_notice_hours": "2", "buffer_minutes": "10", "slot_step": "15",
            "change_notice_hours": "6", "reminder1_hours": "48", "reminder2_hours": "2",
            "privacy_retention_months": "12", "phone_mode": "hidden",
            "allow_client_changes": "1", "privacy_controller": "Mario Rossi",
            "privacy_email": "privacy@studio.it", "privacy_address": "Via Roma 1",
            "privacy_vat": "IT123", "privacy_extra": "", "calendar_id": ""}
    r = env.post(c, "/admin/impostazioni", data, follow_redirects=True)
    assert "Impostazioni salvate" in r.get_data(as_text=True)
    with env.ctx():
        g = env.app.get_setting
        assert g("timezone") == "Europe/London" and g("reminder2_hours") == "2"
        assert g("phone_mode") == "hidden" and g("calendar_id") == "primary"
        assert g("privacy_controller") == "Mario Rossi" and g("use_meet") == "0"


def test_settings_validation(env):
    c = env.admin_client()
    r = env.post(c, "/admin/impostazioni", {
        "timezone": "Marte/Base", "reminder1_hours": "999", "min_notice_hours": "1",
        "buffer_minutes": "0", "slot_step": "30", "change_notice_hours": "1",
        "reminder2_hours": "0", "privacy_retention_months": "1", "phone_mode": "boh",
        "privacy_email": "no"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "Fuso orario non valido" in html
    assert "Primo promemoria" in html
    assert "Opzione telefono non valida" in html
    assert "Email per la privacy non valida" in html
    with env.ctx():
        assert env.app.get_setting("timezone") == "Europe/Rome"


def test_settings_page_renders(env):
    html = env.admin_client().get("/admin/impostazioni").get_data(as_text=True)
    assert '<option value="Europe/Rome" selected>' in html
    assert "Informativa privacy" in html and "Promemoria" in html


def test_admin_pages_render(env):
    c = env.admin_client()
    env.book()
    for url in ("/admin", "/admin?view=past", "/admin?view=cancelled", "/admin/disponibilita",
                "/admin/link", "/admin/password"):
        assert c.get(url).status_code == 200, url
    assert "Anna Bianchi" in c.get("/admin").get_data(as_text=True)


def test_admin_cancel_with_notification(env):
    env.book()
    env.process()
    env.fake.emails.clear()
    b = env.booking()
    c = env.admin_client()
    env.post(c, f"/admin/bookings/{b['id']}/cancel", {"notify": "1"})
    assert env.booking()["cancelled_by"] == "admin"
    env.process()
    assert "ev1" not in env.fake.events
    assert [m.to for m in env.fake.emails] == ["anna@example.com"]
    assert "Se vuoi, puoi prenotare" in env.fake.emails[0].text
    assert "Annullata da te" in c.get("/admin?view=cancelled").get_data(as_text=True)


def test_admin_cancel_without_notification(env):
    env.book()
    b = env.booking()
    env.post(env.admin_client(), f"/admin/bookings/{b['id']}/cancel", {})
    env.process()
    assert env.fake.emails == []  # nemmeno la conferma: la prenotazione è già annullata


def test_privacy_page(env):
    html = env.client().get("/privacy").get_data(as_text=True)
    assert "in fase di completamento" in html
    env.settings(privacy_controller="Mario Rossi", privacy_email="privacy@studio.it",
                 privacy_retention_months=18, phone_mode="hidden")
    html = env.client().get("/privacy").get_data(as_text=True)
    assert "Mario Rossi" in html and "privacy@studio.it" in html and "18 mesi" in html
    assert "numero di telefono" not in html
    assert "Google" in html


def test_privacy_slug_reserved(env):
    c = env.admin_client()
    env.post(c, "/admin/link/add", {"title": "Privacy", "slug": "privacy", "duration": "30"})
    assert env.q("SELECT * FROM links WHERE slug='privacy'") == []


def test_dashboard_warns_about_incomplete_privacy(env):
    c = env.admin_client()
    assert "informativa privacy è incompleta" in c.get("/admin").get_data(as_text=True)
    env.settings(privacy_controller="Mario Rossi")
    assert "informativa privacy è incompleta" not in c.get("/admin").get_data(as_text=True)


def test_secure_cookie_setting():
    assert appmod.app.config["SESSION_COOKIE_SECURE"] is False  # senza PUBLIC_URL https
