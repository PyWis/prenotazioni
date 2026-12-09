import os
import sys
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Configurazione prima dell'import: nessun worker in background, nessun proxy
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="prenotazioni-test-")
os.environ["RUN_WORKER"] = "0"
for var in ("PUBLIC_URL", "TRUST_PROXY", "SECURE_COOKIES"):
    os.environ.pop(var, None)

import app as appmod  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

CSRF = "test-csrf-token"
ADMIN_PASSWORD = "password-di-prova"


class FakeGoogle:
    """Sostituisce google_service: registra le chiamate invece di contattare Google."""

    def __init__(self):
        self.events = {}
        self.calls = []
        self.emails = []
        self.busy = []
        self.fail = set()  # nomi di funzioni che devono fallire
        self._n = 0

    def _check(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError(f"{name} non disponibile")

    def load_credentials(self, token_json):
        return "creds", None

    def create_event(self, creds, calendar_id, tz_name, start, end, summary, description,
                     attendee_email=None, with_meet=True):
        self._check("create_event")
        self._n += 1
        eid = f"ev{self._n}"
        self.events[eid] = {"start": start, "end": end, "tz": tz_name, "summary": summary,
                            "attendee": attendee_email}
        return eid, f"https://meet.google.com/{eid}" if with_meet else ""

    def update_event(self, creds, calendar_id, tz_name, event_id, start, end):
        self._check("update_event")
        self.events[event_id].update(start=start, end=end)

    def delete_event(self, creds, calendar_id, event_id):
        self._check("delete_event")
        self.events.pop(event_id, None)

    def busy_times(self, creds, calendar_id, tz_name, start, end, tzinfo):
        self._check("busy_times")
        return list(self.busy)

    def send_email(self, creds, sender_name, sender_email, to, subject, text, html, reply_to=None):
        self._check("send_email")
        self.emails.append(SimpleNamespace(to=to, subject=subject, text=text, html=html,
                                           reply_to=reply_to))

    def make_flow(self, *a, **kw):
        raise NotImplementedError


class Clock:
    def __init__(self, dt):
        self.now = dt

    def set(self, *args):
        self.now = datetime(*args, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class Env(SimpleNamespace):
    def q(self, sql, *args):
        with appmod.app.app_context():
            return [dict(r) for r in appmod.db().execute(sql, args).fetchall()]

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def exec(self, sql, *args):
        with appmod.app.app_context():
            appmod.db().execute(sql, args)

    def settings(self, **kw):
        with appmod.app.app_context():
            for k, v in kw.items():
                appmod.set_setting(k, v)

    def ctx(self):
        return appmod.app.app_context()

    def process(self):
        with appmod.app.app_context():
            return appmod.process_outbox()

    def tick(self):
        with appmod.app.app_context():
            appmod.worker_tick()

    def client(self):
        c = appmod.app.test_client()
        with c.session_transaction() as s:
            s["_csrf"] = CSRF
        return c

    def post(self, client, url, data=None, **kw):
        data = dict(data or {})
        data.setdefault("_csrf", CSRF)
        return client.post(url, data=data, **kw)

    def book(self, client=None, slot="2026-03-03T09:00", slug="consulenza", **fields):
        client = client or self.client()
        data = {"slot": slot, "name": "Anna Bianchi", "email": "anna@example.com",
                "phone": "+39 333 1234567", "notes": "", "privacy": "1"}
        data.update(fields)
        data = {k: v for k, v in data.items() if v is not None}
        return self.post(client, f"/{slug}", data)

    def booking(self, **where):
        sql = "SELECT * FROM bookings"
        if where:
            sql += " WHERE " + " AND ".join(f"{k}=?" for k in where)
        return self.one(sql + " ORDER BY id DESC", *where.values())

    def jobs(self, booking_id=None):
        if booking_id is None:
            return self.q("SELECT * FROM outbox ORDER BY id")
        return self.q("SELECT * FROM outbox WHERE booking_id=? ORDER BY id", booking_id)

    def admin_client(self):
        self.settings(admin_password_hash=generate_password_hash(ADMIN_PASSWORD),
                      must_change_password="0")
        c = self.client()
        r = self.post(c, "/admin/login", {"password": ADMIN_PASSWORD})
        assert r.status_code == 302, r.data
        with c.session_transaction() as s:
            s["_csrf"] = CSRF
        return c


@pytest.fixture
def env(tmp_path, monkeypatch):
    appmod.init_app(str(tmp_path))
    appmod.app.config["TESTING"] = True
    fake = FakeGoogle()
    # Lunedì 2 marzo 2026, 08:00 UTC = 09:00 a Roma (ora solare)
    clock = Clock(datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(appmod, "gsvc", fake)
    monkeypatch.setattr(appmod, "utcnow", clock)
    monkeypatch.setattr(appmod, "LOGIN_DELAY", 0)
    monkeypatch.setattr(appmod, "OUTBOX_BACKOFF", 0)
    e = Env(app=appmod, fake=fake, clock=clock, tmp=tmp_path)
    e.settings(google_token='{"token": "x"}', google_email="studio@example.com",
               admin_email="admin@example.com", last_base_url="http://test.local")
    e.exec("INSERT INTO links(slug,title,duration,description,public,active,created_at) "
           "VALUES('consulenza','Consulenza',30,'',1,1,'2026-01-01T00:00')")
    e.exec("INSERT INTO links(slug,title,duration,description,public,active,created_at) "
           "VALUES('lunga','Call lunga',60,'',1,1,'2026-01-01T00:00')")
    return e
