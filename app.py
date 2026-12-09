"""
Prenotazione call - webapp Flask
--------------------------------
- Pagina pubblica: elenco call + pagina di prenotazione per ogni link (/<slug>)
- Il cliente può annullare o spostare la call dal link ricevuto via email
- Pagina admin (/admin): password casuale generata all'avvio, da cambiare al primo accesso
- Disponibilità settimanali + eccezioni giorno per giorno (prossimi 90 giorni)
- Email via Gmail API ed eventi su Google Calendar (OAuth dall'area admin),
  inviati in background da una coda con tentativi ripetuti
- Fino a due promemoria via email prima della call
- Orari salvati in UTC e mostrati nel fuso orario scelto dall'admin
"""
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from functools import wraps
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, available_timezones

from flask import (Flask, abort, flash, g, has_request_context, redirect,
                   render_template, request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import google_service as gsvc

# --------------------------------------------------------------------------- config
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = DB_PATH = PASSWORD_FILE = None  # impostati da init_app()

MAX_DAYS = 90        # orizzonte di prenotazione
VISIBLE_DAYS = 15    # giorni mostrati all'utente
MIN_OPTIONS = 4      # opzioni minime sempre visibili

MAX_FUTURE_PER_EMAIL = 3       # prenotazioni future per indirizzo email
MAX_BOOKINGS_PER_IP_HOUR = 5   # prenotazioni per IP in un'ora
MAX_LOGIN_FAILURES = 8         # tentativi di login errati...
LOGIN_WINDOW = 600             # ...in 10 minuti
LOGIN_DELAY = 0.7              # pausa dopo una password errata
MAX_RESCHEDULES = 3            # spostamenti consentiti al cliente
OUTBOX_MAX_ATTEMPTS = 5        # tentativi per ogni invio verso Google
OUTBOX_BACKOFF = 30            # secondi, raddoppia a ogni tentativo
WORKER_INTERVAL = 20           # secondi tra un giro e l'altro del worker
SCHEMA_VERSION = 2

RESERVED_SLUGS = {"admin", "static", "prenotazione", "privacy", "api", "favicon.ico", "robots.txt"}
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9][0-9 .\-/()]{5,24}$")
HM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
PHONE_MODES = ("required", "optional", "hidden")

GIORNI = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
GIORNI_BREVI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]
MESI_BREVI = ["gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"]

DEFAULT_SETTINGS = {
    "site_name": "Prenota una call",
    "timezone": "Europe/Rome",
    "admin_email": "",
    "min_notice_hours": "12",
    "buffer_minutes": "0",
    "slot_step": "30",
    "use_meet": "1",
    "check_google_busy": "1",
    "calendar_id": "primary",
    "google_client_config": "",
    "google_token": "",
    "google_email": "",
    # cliente
    "phone_mode": "optional",
    "allow_client_changes": "1",
    "change_notice_hours": "24",
    # promemoria (ore prima della call, 0 = disattivato)
    "reminder1_hours": "24",
    "reminder2_hours": "0",
    # informativa privacy
    "privacy_controller": "",
    "privacy_address": "",
    "privacy_email": "",
    "privacy_vat": "",
    "privacy_retention_months": "24",
    "privacy_extra": "",
    # interno
    "last_base_url": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS weekly (
    id INTEGER PRIMARY KEY, weekday INTEGER NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exceptions (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, start TEXT, end TEXT, note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_exc_day ON exceptions(day);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
    duration INTEGER NOT NULL, description TEXT DEFAULT '',
    public INTEGER DEFAULT 1, active INTEGER DEFAULT 1, created_at TEXT);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    link_id INTEGER REFERENCES links(id) ON DELETE SET NULL,
    title TEXT, duration INTEGER, start TEXT NOT NULL, end TEXT NOT NULL,
    name TEXT, email TEXT NOT NULL, phone TEXT NOT NULL, notes TEXT DEFAULT '',
    status TEXT DEFAULT 'confirmed', token TEXT UNIQUE,
    gcal_event_id TEXT, meet_link TEXT,
    user_notified INTEGER DEFAULT 0, admin_notified INTEGER DEFAULT 0,
    sync_error TEXT, created_at TEXT);
CREATE INDEX IF NOT EXISTS idx_book_start ON bookings(start);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    booking_id INTEGER REFERENCES bookings(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, payload TEXT DEFAULT '{}',
    status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
    next_try REAL DEFAULT 0, locked_at REAL, last_error TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, next_try);
CREATE INDEX IF NOT EXISTS idx_outbox_booking ON outbox(booking_id);
CREATE TABLE IF NOT EXISTS rate_events (key TEXT NOT NULL, t REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_rate ON rate_events(key, t);
"""

# Colonne aggiunte dopo la prima versione: create anche sui database esistenti
BOOKING_COLUMNS = {
    "reminder1_sent": "INTEGER DEFAULT 0",
    "reminder2_sent": "INTEGER DEFAULT 0",
    "reschedules": "INTEGER DEFAULT 0",
    "cancelled_by": "TEXT",
    "privacy_at": "TEXT",
    "ip_hash": "TEXT",
    "updated_at": "TEXT",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("prenotazioni")


def public_url():
    return os.environ.get("PUBLIC_URL", "").rstrip("/")


# Fidarsi degli header X-Forwarded-* solo se c'è davvero un reverse proxy davanti
TRUST_PROXY = int(os.environ.get("TRUST_PROXY", "0") or 0)
SECURE_COOKIES = os.environ.get(
    "SECURE_COOKIES", "1" if public_url().startswith("https://") else "0") == "1"

app = Flask(__name__)
if TRUST_PROXY > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY, x_proto=TRUST_PROXY,
                            x_host=TRUST_PROXY)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=SECURE_COOKIES,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
_gbusy_cache = {"t": 0.0, "data": []}


# --------------------------------------------------------------------------- database
def connect():
    # isolation_level=None: autocommit; le scritture multiple usano write_tx()
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


@contextmanager
def write_tx(conn=None):
    """Transazione con lock di scrittura immediato: serializza le prenotazioni
    anche tra più processi (gunicorn con più worker)."""
    conn = conn or db()
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def get_setting(key, conn=None):
    conn = conn or db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS.get(key, "")


def set_setting(key, value, conn=None):
    conn = conn or db()
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def int_setting(key, default=0):
    try:
        return int(get_setting(key))
    except (TypeError, ValueError):
        return default


def random_password(n=14):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _ensure_columns(conn):
    have = {r["name"] for r in conn.execute("PRAGMA table_info(bookings)")}
    for col, decl in BOOKING_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE bookings ADD COLUMN {col} {decl}")


def _migrate(conn, version):
    if version < 2:
        # v1 salvava gli orari come ora locale nel fuso dell'admin: ora sono in UTC
        try:
            tz = ZoneInfo(get_setting("timezone", conn) or "Europe/Rome")
        except Exception:
            tz = ZoneInfo("Europe/Rome")
        rows = conn.execute("SELECT id,start,end,created_at FROM bookings").fetchall()
        for r in rows:
            vals = [iso_min(local_to_utc(datetime.fromisoformat(r[k]), tz)) if r[k] else r[k]
                    for k in ("start", "end", "created_at")]
            conn.execute("UPDATE bookings SET start=?, end=?, created_at=? WHERE id=?",
                         (*vals, r["id"]))
        if rows:
            log.info("Migrazione: %d prenotazioni convertite in UTC", len(rows))
    set_setting("schema_version", SCHEMA_VERSION, conn)


def _init_password(conn):
    """Password temporanea finché l'admin non la cambia. Se il file esiste già
    viene riusata: così più processi avviati insieme condividono la stessa."""
    if get_setting("must_change_password", conn) == "0":
        return
    pwd = None
    if os.path.exists(PASSWORD_FILE):
        with open(PASSWORD_FILE) as f:
            pwd = f.read().strip() or None
        current = get_setting("admin_password_hash", conn)
        if pwd and not (current and check_password_hash(current, pwd)):
            pwd = None
    if not pwd:
        pwd = random_password()
        set_setting("admin_password_hash", generate_password_hash(pwd), conn)
        with open(PASSWORD_FILE, "w") as f:
            f.write(pwd + "\n")
        try:
            os.chmod(PASSWORD_FILE, 0o600)
        except OSError:
            pass
    set_setting("must_change_password", "1", conn)
    bar = "=" * 60
    print(f"\n{bar}\n  PASSWORD ADMIN (temporanea): {pwd}\n"
          f"  Accedi a /admin e cambiala al primo accesso.\n"
          f"  Salvata anche in: {PASSWORD_FILE}\n{bar}\n", flush=True)


def init_app(data_dir=None):
    global DATA_DIR, DB_PATH, PASSWORD_FILE
    DATA_DIR = data_dir or os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
    DB_PATH = os.path.join(DATA_DIR, "prenotazioni.db")
    PASSWORD_FILE = os.path.join(DATA_DIR, "password_admin_iniziale.txt")
    os.makedirs(DATA_DIR, exist_ok=True)

    conn = connect()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    with write_tx(conn):
        row = conn.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
        if row:
            version = int(row["value"])
        else:  # database nuovo oppure creato dalla prima versione
            existing = conn.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
            version = 1 if existing else SCHEMA_VERSION
        _ensure_columns(conn)
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        if version < SCHEMA_VERSION:
            _migrate(conn, version)
        else:
            set_setting("schema_version", SCHEMA_VERSION, conn)

        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('secret_key',?)",
                     (secrets.token_hex(32),))
        app.secret_key = get_setting("secret_key", conn)
        _init_password(conn)

        # Disponibilità di esempio: lun-ven 9-13 e 14-18
        if not conn.execute("SELECT 1 FROM weekly LIMIT 1").fetchone():
            for wd in range(5):
                conn.execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, "09:00", "13:00"))
                conn.execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, "14:00", "18:00"))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_book_email ON bookings(email)")
    conn.close()
    _gbusy_cache.update(t=0.0, data=[])


# --------------------------------------------------------------------------- tempo
# Le prenotazioni sono salvate in UTC ("YYYY-MM-DDTHH:MM"); disponibilità e
# visualizzazione usano l'ora locale del fuso orario scelto dall'admin.
UTC = timezone.utc


def utcnow():
    return datetime.now(UTC)


def tzinfo():
    try:
        return ZoneInfo(get_setting("timezone"))
    except Exception:
        return ZoneInfo("Europe/Rome")


def now_utc():
    return utcnow().replace(tzinfo=None, second=0, microsecond=0)


def now_local():
    return utcnow().astimezone(tzinfo()).replace(tzinfo=None, second=0, microsecond=0)


def local_to_utc(dt, tz=None):
    return dt.replace(tzinfo=tz or tzinfo()).astimezone(UTC).replace(tzinfo=None)


def utc_to_local(dt, tz=None):
    return dt.replace(tzinfo=UTC).astimezone(tz or tzinfo()).replace(tzinfo=None)


def hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def iso_min(dt):
    return dt.isoformat(timespec="minutes")


def parse_dt(s):
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


# --------------------------------------------------------------------------- disponibilità
def load_rules():
    weekly = {i: [] for i in range(7)}
    for r in db().execute("SELECT weekday,start,end FROM weekly ORDER BY start"):
        weekly[r["weekday"]].append((r["start"], r["end"]))
    exc = {}
    for r in db().execute("SELECT day,start,end FROM exceptions ORDER BY start"):
        exc.setdefault(r["day"], []).append((r["start"], r["end"]))
    return weekly, exc


def intervals_for(d, weekly, exc):
    """Fasce disponibili di un giorno: (lista intervalli, tipo: weekly|custom|closed)."""
    key = d.isoformat()
    if key in exc:
        rows = exc[key]
        if any(s is None for s, _ in rows):
            return [], "closed"
        src, kind = rows, "custom"
    else:
        src, kind = weekly[d.weekday()], "weekly"
    ivs = [(datetime.combine(d, hm(s)), datetime.combine(d, hm(e))) for s, e in src]
    return sorted(ivs), kind


def google_busy(start, end):
    if time.time() - _gbusy_cache["t"] < 60:
        return _gbusy_cache["data"]
    data = []
    creds = google_creds()
    if creds:
        try:
            data = gsvc.busy_times(creds, get_setting("calendar_id") or "primary",
                                   get_setting("timezone"), start, end, tzinfo())
        except Exception as e:
            log.warning("Lettura occupato Google fallita: %s", e)
    _gbusy_cache.update(t=time.time(), data=data)
    return data


def _subtract(iv, hole):
    """Toglie `hole` dall'intervallo `iv` (restituisce 0, 1 o 2 pezzi)."""
    s, e = iv
    if not hole or hole[1] <= s or hole[0] >= e:
        return [iv]
    out = []
    if s < hole[0]:
        out.append((s, hole[0]))
    if e > hole[1]:
        out.append((hole[1], e))
    return out


def busy_intervals(now, until, exclude_id=None):
    """Intervalli occupati in ora locale. `exclude_id` ignora una prenotazione
    (serve quando il cliente la sposta: il suo vecchio orario non conta)."""
    tz = tzinfo()
    buf = timedelta(minutes=int_setting("buffer_minutes"))
    rows = db().execute(
        "SELECT id,start,end FROM bookings WHERE status='confirmed' AND end > ?",
        (iso_min(now_utc()),))
    busy, own = [], None
    for r in rows:
        s = utc_to_local(datetime.fromisoformat(r["start"]), tz)
        e = utc_to_local(datetime.fromisoformat(r["end"]), tz)
        if r["id"] == exclude_id:
            own = (s, e)
            continue
        busy.append((s - buf, e + buf))
    if get_setting("check_google_busy") == "1":
        for iv in google_busy(now, until):
            # l'evento Google della prenotazione che si sta spostando non conta
            busy += [(s - buf, e + buf) for s, e in _subtract(iv, own)]
    return busy


def compute_slots(duration, exclude_id=None):
    """Tutti gli slot liberi (ora locale) nei prossimi MAX_DAYS giorni per una call di `duration` minuti."""
    now = now_local()
    today = now.date()
    earliest = now + timedelta(hours=int_setting("min_notice_hours"))
    until = datetime.combine(today + timedelta(days=MAX_DAYS), dtime())
    step = timedelta(minutes=max(5, int_setting("slot_step", 30)))
    dur = timedelta(minutes=duration)
    weekly, exc = load_rules()
    busy = busy_intervals(now, until, exclude_id)

    slots = set()
    for i in range(MAX_DAYS):
        d = today + timedelta(days=i)
        for s, e in intervals_for(d, weekly, exc)[0]:
            t = s
            while t + dur <= e:
                if t >= earliest and not any(t < be and t + dur > bs for bs, be in busy):
                    slots.add(t)
                t += step
    return sorted(slots)


def visible_slots(slots):
    """Mostra 15 giorni; se ci sono meno di 4 opzioni, estende fino ad averne almeno 4."""
    today = now_local().date()
    horizon = today + timedelta(days=VISIBLE_DAYS)
    vis = [s for s in slots if s.date() < horizon]
    if len(vis) < MIN_OPTIONS and len(slots) > len(vis):
        last_day = slots[min(MIN_OPTIONS, len(slots)) - 1].date()
        vis = [s for s in slots if s.date() <= last_day]
    return vis


def group_by_day(slots):
    days = []
    for s in slots:
        key = s.date().isoformat()
        if not days or days[-1]["date"] != key:
            days.append({
                "date": key,
                "dow": GIORNI_BREVI[s.weekday()],
                "day": s.day,
                "month": MESI_BREVI[s.month - 1],
                "full": f"{GIORNI[s.weekday()]} {s.day} {MESI[s.month - 1]}",
                "times": [],
            })
        days[-1]["times"].append({"v": iso_min(s), "t": s.strftime("%H:%M")})
    return days


# --------------------------------------------------------------------------- template helpers
def _local(v):
    """Valore salvato (UTC) → datetime locale."""
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return utc_to_local(v)


def fmt_giorno(dt):
    return f"{GIORNI[dt.weekday()]} {dt.day} {MESI[dt.month - 1]} {dt.year}"


@app.template_filter("giorno")
def f_giorno(v):
    return fmt_giorno(_local(v))


@app.template_filter("ora")
def f_ora(v):
    return _local(v).strftime("%H:%M")


@app.template_filter("data")
def f_data(v):
    """Data senza orario ('YYYY-MM-DD'), senza conversione di fuso."""
    return fmt_giorno(date.fromisoformat(str(v)[:10]))


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(24)
    return session["_csrf"]


@app.context_processor
def _inject():
    return {
        "site_name": get_setting("site_name"),
        "csrf_token": csrf_token,
        "GIORNI": GIORNI,
        "GIORNI_BREVI": GIORNI_BREVI,
        "MESI_BREVI": MESI_BREVI,
    }


@app.before_request
def _csrf_protect():
    if request.method == "POST" and request.endpoint != "static":
        tok = request.form.get("_csrf", "")
        if not tok or not secrets.compare_digest(tok, session.get("_csrf", "")):
            abort(400, "Sessione scaduta: ricarica la pagina e riprova.")


# --------------------------------------------------------------------------- limiti di frequenza
def client_ip():
    return request.remote_addr or "?"


def hkey(prefix, value):
    """Chiave anonima (hash) per non salvare IP o email in chiaro."""
    digest = hashlib.sha256(f"{app.secret_key}|{value}".encode()).hexdigest()[:32]
    return f"{prefix}:{digest}"


def rate_count(key, window):
    return db().execute("SELECT COUNT(*) FROM rate_events WHERE key=? AND t>?",
                        (key, time.time() - window)).fetchone()[0]


def rate_hit(key):
    db().execute("INSERT INTO rate_events(key,t) VALUES(?,?)", (key, time.time()))


def rate_clear(key):
    db().execute("DELETE FROM rate_events WHERE key=?", (key,))


# --------------------------------------------------------------------------- google
def google_creds():
    tok = get_setting("google_token")
    if not tok:
        return None
    try:
        creds, new_json = gsvc.load_credentials(tok)
        if new_json:
            set_setting("google_token", new_json)
        return creds
    except Exception as e:
        log.warning("Credenziali Google non valide: %s", e)
        return None


def admin_address():
    return get_setting("admin_email") or get_setting("google_email")


def google_redirect_uri():
    base = public_url()
    uri = (base + url_for("google_callback")) if base else url_for("google_callback", _external=True)
    if uri.startswith("http://") and urlparse(uri).hostname in ("localhost", "127.0.0.1", "::1"):
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # solo per sviluppo locale
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    return uri


def public_base():
    base = public_url()
    if base:
        return base
    if has_request_context():
        return request.host_url.rstrip("/")
    return get_setting("last_base_url")


# --------------------------------------------------------------------------- coda invii (outbox)
# Ogni chiamata a Google è un lavoro separato, eseguito in background dal worker
# e ritentato con attese crescenti. Così la pagina del cliente risponde subito
# e un errore temporaneo di Google non fa perdere email o eventi.
EMAIL_KINDS = {
    # kind: (destinatario, titolo, prefisso oggetto)
    "mail_user_confirm": ("user", "La tua prenotazione è confermata", "Conferma"),
    "mail_admin_new": ("admin", "Nuova prenotazione", "Nuova prenotazione"),
    "mail_user_reschedule": ("user", "La tua call è stata spostata", "Call spostata"),
    "mail_admin_reschedule": ("admin", "Prenotazione spostata dal cliente", "Spostata"),
    "mail_user_cancel": ("user", "Prenotazione annullata", "Annullata"),
    "mail_admin_cancel": ("admin", "Prenotazione annullata dal cliente", "Annullata"),
    "mail_reminder": ("user", "Promemoria della tua call", "Promemoria"),
}
EVENT_KINDS = ("event_create", "event_update", "event_delete")
_wake = threading.Event()


def enqueue(booking_id, kind, payload=None):
    assert kind in EMAIL_KINDS or kind in EVENT_KINDS
    payload = dict(payload or {})
    payload.setdefault("base", public_base())
    db().execute(
        "INSERT INTO outbox(booking_id,kind,payload,status,attempts,next_try,created_at) "
        "VALUES(?,?,?,'pending',0,0,?)",
        (booking_id, kind, json.dumps(payload), time.time()))


def wake_worker():
    _wake.set()


def manage_url(b, base):
    return f"{base}/prenotazione/{b['token']}" if base else ""


def render_email(b, kind, payload):
    audience, heading, prefix = EMAIL_KINDS[kind]
    for_admin = audience == "admin"
    cancelled = kind in ("mail_user_cancel", "mail_admin_cancel")
    base = payload.get("base") or public_base()
    old_start = payload.get("old_start")
    name = b["name"]

    if kind == "mail_user_confirm":
        intro = f"Ciao {name}, ecco i dettagli della tua call."
    elif kind == "mail_admin_new":
        intro = "Hai ricevuto una nuova prenotazione."
    elif kind == "mail_user_reschedule":
        intro = f"Ciao {name}, la tua call è stata spostata. Ecco il nuovo orario."
    elif kind == "mail_admin_reschedule":
        intro = f"{name} ha spostato la call a un nuovo orario."
    elif kind == "mail_user_cancel":
        intro = (f"Ciao {name}, come richiesto abbiamo annullato la tua call."
                 if payload.get("by") == "client" else
                 f"Ciao {name}, la call seguente è stata annullata. Se vuoi, puoi prenotare un nuovo orario.")
    elif kind == "mail_admin_cancel":
        intro = f"{name} ha annullato la call."
    else:
        intro = f"Ciao {name}, ti ricordiamo la tua call."

    can_manage = (not for_admin and not cancelled and b["status"] == "confirmed"
                  and get_setting("allow_client_changes") == "1")
    ctx = dict(
        b=b, heading=heading, intro=intro, for_admin=for_admin, cancelled=cancelled,
        old_start=old_start, tz_name=get_setting("timezone"),
        site_name=get_setting("site_name"),
        manage_url=manage_url(b, base) if can_manage else "",
        rebook_url=(base + "/") if (cancelled and not for_admin and base) else "",
    )
    html = render_template("email.html", **ctx)

    when = f"{f_giorno(b['start'])}, ore {f_ora(b['start'])}–{f_ora(b['end'])}"
    lines = [heading, "", intro, "",
             f"Call: {b['title']} ({b['duration']} minuti)",
             f"Quando: {when} ({ctx['tz_name']})"]
    if old_start:
        lines.append(f"Orario precedente: {f_giorno(old_start)}, ore {f_ora(old_start)}")
    if b["meet_link"] and not cancelled:
        lines.append(f"Link Google Meet: {b['meet_link']}")
    if for_admin:
        lines += [f"Nome: {b['name']}", f"Email: {b['email']}"]
        if b["phone"]:
            lines.append(f"Telefono: {b['phone']}")
    if b["notes"]:
        lines += ["", "Note:", b["notes"]]
    if ctx["manage_url"]:
        lines += ["", f"Devi annullare o spostare la call? {ctx['manage_url']}"]
    if ctx["rebook_url"]:
        lines += ["", f"Prenota un nuovo orario: {ctx['rebook_url']}"]
    text = "\n".join(lines)

    subject = f"{prefix}: {b['title']} – {f_giorno(b['start'])} ore {f_ora(b['start'])}"
    if for_admin:
        subject = f"{prefix}: {b['title']} – {b['name']} – {f_giorno(b['start'])} {f_ora(b['start'])}"
    to = admin_address() if for_admin else b["email"]
    reply_to = b["email"] if for_admin else (admin_address() or None)
    return {"to": to, "subject": subject, "text": text, "html": html, "reply_to": reply_to}


def run_job(job):
    """Esegue un lavoro della coda. Solleva un'eccezione se va ritentato."""
    bid = job["booking_id"]
    b = db().execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    if not b:
        return
    kind = job["kind"]
    payload = json.loads(job["payload"] or "{}")
    creds = google_creds()
    if not creds:
        raise RuntimeError("Google non collegato")
    cal = get_setting("calendar_id") or "primary"
    tz_name = get_setting("timezone")
    start_l = _local(b["start"])
    end_l = _local(b["end"])

    if kind == "event_create" or (kind == "event_update" and not b["gcal_event_id"]):
        if b["status"] != "confirmed" or b["gcal_event_id"]:
            return
        desc = (f"Prenotazione da {b['name']}\nEmail: {b['email']}"
                + (f"\nTelefono: {b['phone']}" if b["phone"] else "")
                + (f"\n\nNote:\n{b['notes']}" if b["notes"] else ""))
        event_id, meet = gsvc.create_event(
            creds, cal, tz_name, start_l, end_l, f"{b['title']} – {b['name']}", desc,
            attendee_email=b["email"], with_meet=get_setting("use_meet") == "1")
        db().execute("UPDATE bookings SET gcal_event_id=?, meet_link=? WHERE id=?",
                     (event_id, meet, bid))
        _gbusy_cache["t"] = 0
    elif kind == "event_update":
        if b["status"] != "confirmed":
            return
        gsvc.update_event(creds, cal, tz_name, b["gcal_event_id"], start_l, end_l)
        _gbusy_cache["t"] = 0
    elif kind == "event_delete":
        if b["gcal_event_id"]:
            gsvc.delete_event(creds, cal, b["gcal_event_id"])
            db().execute("UPDATE bookings SET gcal_event_id=NULL WHERE id=?", (bid,))
            _gbusy_cache["t"] = 0
    elif kind in EMAIL_KINDS:
        if kind not in ("mail_user_cancel", "mail_admin_cancel") and b["status"] != "confirmed":
            return  # annullata nel frattempo
        if kind == "mail_reminder" and datetime.fromisoformat(b["start"]) <= now_utc():
            return  # troppo tardi
        msg = render_email(b, kind, payload)
        if not msg["to"]:
            return
        gsvc.send_email(creds, get_setting("site_name"), get_setting("google_email"),
                        msg["to"], msg["subject"], msg["text"], msg["html"],
                        reply_to=msg["reply_to"])
        if kind == "mail_user_confirm":
            db().execute("UPDATE bookings SET user_notified=1 WHERE id=?", (bid,))
        elif kind == "mail_admin_new":
            db().execute("UPDATE bookings SET admin_notified=1 WHERE id=?", (bid,))
    else:
        raise ValueError(f"Lavoro sconosciuto: {kind}")


def process_outbox(booking_id=None):
    """Esegue i lavori in coda arrivati a scadenza. Sicuro anche con più processi."""
    now = time.time()
    db().execute("UPDATE outbox SET status='pending' WHERE status='running' AND locked_at < ?",
                 (now - 600,))
    sql = "SELECT * FROM outbox WHERE status='pending' AND next_try <= ?"
    args = [now]
    if booking_id is not None:
        sql += " AND booking_id=?"
        args.append(booking_id)
    jobs = db().execute(sql + " ORDER BY id LIMIT 200", args).fetchall()
    done = 0
    for job in jobs:
        bid = job["booking_id"]
        # Gli eventi vanno prima delle email (che contengono il link Meet):
        # finché un evento precedente è in attesa, questo lavoro aspetta
        earlier = db().execute(
            "SELECT 1 FROM outbox WHERE booking_id=? AND id<? AND status IN ('pending','running') "
            "AND kind LIKE 'event_%' LIMIT 1", (bid, job["id"])).fetchone()
        if earlier:
            continue
        claimed = db().execute(
            "UPDATE outbox SET status='running', locked_at=? WHERE id=? AND status='pending'",
            (time.time(), job["id"])).rowcount
        if not claimed:
            continue
        try:
            run_job(job)
        except Exception as e:
            attempts = job["attempts"] + 1
            final = attempts >= OUTBOX_MAX_ATTEMPTS
            log.warning("Invio %s (prenotazione %s) fallito, tentativo %d: %s",
                        job["kind"], bid, attempts, e)
            db().execute(
                "UPDATE outbox SET status=?, attempts=?, next_try=?, last_error=?, locked_at=NULL "
                "WHERE id=?",
                ("failed" if final else "pending", attempts,
                 time.time() + OUTBOX_BACKOFF * 2 ** (attempts - 1), str(e)[:300], job["id"]))
        else:
            db().execute("UPDATE outbox SET status='done', last_error=NULL, locked_at=NULL "
                         "WHERE id=?", (job["id"],))
            done += 1
    return done


def schedule_reminders():
    """Mette in coda i promemoria arrivati a scadenza (fino a due per prenotazione)."""
    now = now_utc()
    for n in (1, 2):
        hours = int_setting(f"reminder{n}_hours")
        if hours <= 0:
            continue
        window = timedelta(hours=hours)
        with write_tx():
            rows = db().execute(
                f"SELECT * FROM bookings WHERE status='confirmed' AND reminder{n}_sent=0 "
                "AND start > ? AND start <= ?",
                (iso_min(now), iso_min(now + window))).fetchall()
            for b in rows:
                db().execute(f"UPDATE bookings SET reminder{n}_sent=1 WHERE id=?", (b["id"],))
                # Prenotata (o spostata) quando il promemoria era già scaduto: la
                # conferma è appena arrivata, il promemoria non serve.
                changed = parse_dt(b["updated_at"] or b["created_at"])
                if changed and changed > datetime.fromisoformat(b["start"]) - window:
                    continue
                enqueue(b["id"], "mail_reminder", {"n": n, "hours": hours})


def purge_old_data():
    """Cancella i dati più vecchi del periodo di conservazione indicato nell'informativa."""
    months = int_setting("privacy_retention_months", 24)
    with write_tx():
        if months > 0:
            cutoff = iso_min(now_utc() - timedelta(days=30 * months))
            n = db().execute("DELETE FROM bookings WHERE end < ?", (cutoff,)).rowcount
            if n:
                log.info("Conservazione dati: cancellate %d prenotazioni vecchie", n)
        db().execute("DELETE FROM outbox WHERE status='done' AND created_at < ?",
                     (time.time() - 30 * 86400,))
        db().execute("DELETE FROM rate_events WHERE t < ?", (time.time() - 86400,))


def worker_tick():
    process_outbox()
    schedule_reminders()
    process_outbox()


def _worker_loop():
    last_purge = 0.0
    while True:
        try:
            with app.app_context():
                worker_tick()
                if time.time() - last_purge > 3600:
                    purge_old_data()
                    last_purge = time.time()
        except Exception:
            log.exception("Errore nel worker")
        _wake.wait(WORKER_INTERVAL)
        _wake.clear()


_worker_thread = None


def start_worker():
    global _worker_thread
    if _worker_thread is None:
        _worker_thread = threading.Thread(target=_worker_loop, name="outbox", daemon=True)
        _worker_thread.start()


# --------------------------------------------------------------------------- pagine pubbliche
@app.route("/")
def index():
    links = db().execute(
        "SELECT * FROM links WHERE active=1 AND public=1 ORDER BY title COLLATE NOCASE"
    ).fetchall()
    return render_template("index.html", links=links)


@app.route("/privacy")
def privacy():
    s = {k: get_setting(k) for k in DEFAULT_SETTINGS}
    return render_template("privacy.html", s=s, google=bool(get_setting("google_token")))


def validate_contact(form, phone_mode):
    errors = {}
    if not form["name"] or len(form["name"]) > 100 or CTRL_RE.search(form["name"]):
        errors["name"] = "Inserisci il tuo nome."
    if not EMAIL_RE.match(form["email"]) or len(form["email"]) > 200:
        errors["email"] = "Inserisci un indirizzo email valido."
    if phone_mode == "hidden":
        form["phone"] = ""
    elif not form["phone"]:
        if phone_mode == "required":
            errors["phone"] = "Inserisci un numero di telefono."
    elif not PHONE_RE.match(form["phone"]):
        errors["phone"] = "Inserisci un numero di telefono valido."
    if len(form["notes"]) > 2000:
        errors["notes"] = "Le note possono avere al massimo 2000 caratteri."
    if not form["privacy"]:
        errors["privacy"] = "Per prenotare devi dichiarare di aver letto l'informativa privacy."
    return errors


def _render_picker(link, days, mode, errors, form, booking=None):
    return render_template("book.html", link=link, days=days, mode=mode, errors=errors,
                           form=form, booking=booking, tz_name=get_setting("timezone"),
                           phone_mode=get_setting("phone_mode"))


@app.route("/<slug>", methods=["GET", "POST"])
def book(slug):
    link = db().execute("SELECT * FROM links WHERE slug=? AND active=1",
                        (slug.lower(),)).fetchone()
    if not link:
        abort(404)

    errors, form = {}, {}
    if request.method == "POST":
        if request.form.get("website"):  # campo trappola, invisibile alle persone
            abort(400, "Richiesta non valida.")
        form = {k: (request.form.get(k) or "").strip()
                for k in ("slot", "name", "email", "phone", "notes", "privacy")}
        if not form["slot"]:
            errors["slot"] = "Scegli un giorno e un orario."
        errors.update(validate_contact(form, get_setting("phone_mode")))

        ip_key = hkey("book", client_ip())
        if not errors:
            if rate_count(ip_key, 3600) >= MAX_BOOKINGS_PER_IP_HOUR:
                errors["form"] = "Hai fatto troppe prenotazioni in poco tempo: riprova più tardi."
            else:
                n = db().execute(
                    "SELECT COUNT(*) FROM bookings WHERE status='confirmed' AND end > ? "
                    "AND lower(email)=lower(?)", (iso_min(now_utc()), form["email"])).fetchone()[0]
                if n >= MAX_FUTURE_PER_EMAIL:
                    errors["email"] = (f"Con questa email hai già {n} call in programma. "
                                       "Annullane una o usa il link nell'email di conferma per spostarla.")

        if not errors:
            start = parse_dt(form["slot"])
            compute_slots(link["duration"])  # aggiorna la cache Google fuori dalla transazione
            token = None
            with write_tx():
                if start is None or start not in visible_slots(compute_slots(link["duration"])):
                    errors["slot"] = "L'orario scelto non è più disponibile: scegline un altro."
                else:
                    end = start + timedelta(minutes=link["duration"])
                    token = secrets.token_urlsafe(16)
                    now = iso_min(now_utc())
                    cur = db().execute(
                        "INSERT INTO bookings(link_id,title,duration,start,end,name,email,phone,"
                        "notes,token,created_at,updated_at,privacy_at,ip_hash) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (link["id"], link["title"], link["duration"],
                         iso_min(local_to_utc(start)), iso_min(local_to_utc(end)),
                         form["name"], form["email"], form["phone"], form["notes"], token,
                         now, now, now, ip_key))
                    bid = cur.lastrowid
                    for kind in ("event_create", "mail_user_confirm", "mail_admin_new"):
                        enqueue(bid, kind)
                    rate_hit(ip_key)
                    if not public_url() and get_setting("last_base_url") != public_base():
                        set_setting("last_base_url", public_base())
            if token:
                wake_worker()
                return redirect(url_for("booking_done", token=token))

    days = group_by_day(visible_slots(compute_slots(link["duration"])))
    return _render_picker(link, days, "book", errors, form)


# --------------------------------------------------------------------------- gestione cliente
def booking_by_token(token):
    b = db().execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone()
    if not b:
        abort(404)
    return b


def change_block_reason(b):
    """None se il cliente può annullare/spostare, altrimenti il motivo."""
    if b["status"] != "confirmed":
        return "Questa prenotazione è già stata annullata."
    if get_setting("allow_client_changes") != "1":
        return "Per modifiche contatta direttamente l'organizzatore."
    start = datetime.fromisoformat(b["start"])
    if start <= now_utc():
        return "La call è già iniziata o passata."
    hours = int_setting("change_notice_hours")
    if start - now_utc() < timedelta(hours=hours):
        return (f"Non è più possibile annullare o spostare online: mancano meno di {hours} ore. "
                "Contatta direttamente l'organizzatore.")
    return None


@app.route("/prenotazione/<token>")
def booking_done(token):
    b = booking_by_token(token)
    block = change_block_reason(b)
    return render_template("booking_done.html", b=b, tz_name=get_setting("timezone"),
                           can_change=block is None, block_reason=block,
                           can_reschedule=block is None and (b["reschedules"] or 0) < MAX_RESCHEDULES,
                           past=datetime.fromisoformat(b["end"]) < now_utc())


@app.route("/prenotazione/<token>/annulla", methods=["GET", "POST"])
def client_cancel(token):
    b = booking_by_token(token)
    block = change_block_reason(b)
    if block:
        flash(block, "error")
        return redirect(url_for("booking_done", token=token))
    if request.method == "POST":
        with write_tx():
            n = db().execute(
                "UPDATE bookings SET status='cancelled', cancelled_by='client', updated_at=? "
                "WHERE id=? AND status='confirmed'", (iso_min(now_utc()), b["id"])).rowcount
            if n:
                enqueue(b["id"], "event_delete")
                enqueue(b["id"], "mail_user_cancel", {"by": "client"})
                enqueue(b["id"], "mail_admin_cancel")
        wake_worker()
        flash("La prenotazione è stata annullata.", "ok")
        return redirect(url_for("booking_done", token=token))
    return render_template("booking_cancel.html", b=b, tz_name=get_setting("timezone"))


@app.route("/prenotazione/<token>/sposta", methods=["GET", "POST"])
def client_reschedule(token):
    b = booking_by_token(token)
    block = change_block_reason(b)
    if not block and (b["reschedules"] or 0) >= MAX_RESCHEDULES:
        block = "Hai già spostato questa call il numero massimo di volte. Contatta l'organizzatore."
    if block:
        flash(block, "error")
        return redirect(url_for("booking_done", token=token))

    link = {"title": b["title"], "duration": b["duration"], "description": ""}
    errors, form = {}, {}
    if request.method == "POST":
        form = {"slot": (request.form.get("slot") or "").strip()}
        start = parse_dt(form["slot"])
        compute_slots(b["duration"], exclude_id=b["id"])
        with write_tx():
            cur = db().execute("SELECT * FROM bookings WHERE id=?", (b["id"],)).fetchone()
            slots = visible_slots(compute_slots(b["duration"], exclude_id=b["id"]))
            if cur["status"] != "confirmed":
                errors["slot"] = "Questa prenotazione è già stata annullata."
            elif start is None or start not in slots:
                errors["slot"] = "L'orario scelto non è più disponibile: scegline un altro."
            elif iso_min(local_to_utc(start)) == cur["start"]:
                errors["slot"] = "È già questo l'orario della tua call: scegline un altro."
            else:
                end = start + timedelta(minutes=b["duration"])
                db().execute(
                    "UPDATE bookings SET start=?, end=?, updated_at=?, reminder1_sent=0, "
                    "reminder2_sent=0, reschedules=COALESCE(reschedules,0)+1 WHERE id=?",
                    (iso_min(local_to_utc(start)), iso_min(local_to_utc(end)),
                     iso_min(now_utc()), b["id"]))
                enqueue(b["id"], "event_update")
                enqueue(b["id"], "mail_user_reschedule", {"old_start": cur["start"]})
                enqueue(b["id"], "mail_admin_reschedule", {"old_start": cur["start"]})
        if not errors:
            wake_worker()
            flash("Fatto! La call è stata spostata al nuovo orario.", "ok")
            return redirect(url_for("booking_done", token=token))

    days = group_by_day(visible_slots(compute_slots(b["duration"], exclude_id=b["id"])))
    return _render_picker(link, days, "reschedule", errors, form, booking=b)


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404, msg="Pagina non trovata."), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", code=400, msg=getattr(e, "description", "Richiesta non valida.")), 400


# --------------------------------------------------------------------------- auth admin
def _pwd_version():
    return get_setting("admin_password_hash")[-16:]


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("admin") or session.get("pv") != _pwd_version():
            session.pop("admin", None)
            return redirect(url_for("admin_login", next=request.path))
        if get_setting("must_change_password") != "0" and request.endpoint != "admin_password":
            return redirect(url_for("admin_password"))
        return f(*a, **kw)
    return wrapper


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        key = hkey("login", client_ip())
        if rate_count(key, LOGIN_WINDOW) >= MAX_LOGIN_FAILURES:
            flash("Troppi tentativi. Riprova tra qualche minuto.", "error")
        elif check_password_hash(get_setting("admin_password_hash"), request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["admin"] = True
            session["pv"] = _pwd_version()
            rate_clear(key)
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin_dashboard"))
        else:
            rate_hit(key)
            time.sleep(LOGIN_DELAY)
            flash("Password errata.", "error")
    first = get_setting("must_change_password") != "0"
    return render_template("admin_login.html", first=first)


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.route("/admin/password", methods=["GET", "POST"])
@admin_required
def admin_password():
    forced = get_setting("must_change_password") != "0"
    if request.method == "POST":
        cur = request.form.get("current", "")
        new = request.form.get("new", "")
        conf = request.form.get("confirm", "")
        if not check_password_hash(get_setting("admin_password_hash"), cur):
            flash("La password attuale non è corretta.", "error")
        elif len(new) < 8:
            flash("La nuova password deve avere almeno 8 caratteri.", "error")
        elif new != conf:
            flash("Le due password non coincidono.", "error")
        elif new == cur:
            flash("La nuova password deve essere diversa da quella attuale.", "error")
        else:
            with write_tx():
                set_setting("admin_password_hash", generate_password_hash(new))
                set_setting("must_change_password", "0")
            session["pv"] = _pwd_version()
            try:
                os.remove(PASSWORD_FILE)
            except FileNotFoundError:
                pass
            flash("Password aggiornata.", "ok")
            return redirect(url_for("admin_dashboard"))
    return render_template("admin_password.html", forced=forced)


# --------------------------------------------------------------------------- admin: prenotazioni
def _with_sync_state(rows):
    """Aggiunge a ogni prenotazione lo stato degli invii verso Google."""
    out = [dict(r) for r in rows]
    if not out:
        return out
    ids = [r["id"] for r in out]
    marks = ",".join("?" * len(ids))
    jobs = db().execute(
        f"SELECT booking_id, status, last_error FROM outbox WHERE booking_id IN ({marks})", ids
    ).fetchall()
    by_id = {}
    for j in jobs:
        by_id.setdefault(j["booking_id"], []).append(j)
    for r in out:
        js = by_id.get(r["id"], [])
        r["sending"] = any(j["status"] in ("pending", "running") for j in js)
        errs = [j["last_error"] for j in js if j["status"] == "failed" and j["last_error"]]
        if not js and r.get("sync_error"):  # prenotazioni della versione precedente
            errs.append(r["sync_error"])
        r["errors"] = list(dict.fromkeys(errs))
    return out


@app.route("/admin")
@admin_required
def admin_dashboard():
    view = request.args.get("view", "upcoming")
    now = iso_min(now_utc())
    if view == "past":
        rows = db().execute("SELECT * FROM bookings WHERE status='confirmed' AND end < ? "
                            "ORDER BY start DESC LIMIT 300", (now,))
    elif view == "cancelled":
        rows = db().execute("SELECT * FROM bookings WHERE status='cancelled' "
                            "ORDER BY start DESC LIMIT 300")
    else:
        view = "upcoming"
        rows = db().execute("SELECT * FROM bookings WHERE status='confirmed' AND end >= ? "
                            "ORDER BY start", (now,))
    return render_template("admin_dashboard.html", bookings=_with_sync_state(rows.fetchall()),
                           view=view, google_ok=bool(get_setting("google_token")),
                           admin_mail=admin_address(),
                           privacy_ok=bool(get_setting("privacy_controller")),
                           tz_name=get_setting("timezone"))


@app.post("/admin/bookings/<int:bid>/cancel")
@admin_required
def admin_cancel(bid):
    with write_tx():
        n = db().execute(
            "UPDATE bookings SET status='cancelled', cancelled_by='admin', updated_at=? "
            "WHERE id=? AND status='confirmed'", (iso_min(now_utc()), bid)).rowcount
        if not n:
            abort(404)
        enqueue(bid, "event_delete")
        if request.form.get("notify"):
            enqueue(bid, "mail_user_cancel", {"by": "admin"})
    wake_worker()
    flash("Prenotazione annullata.", "ok")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/bookings/<int:bid>/sync")
@admin_required
def admin_resync(bid):
    b = db().execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    if not b:
        abort(404)
    with write_tx():
        db().execute("UPDATE outbox SET status='pending', attempts=0, next_try=0 "
                     "WHERE booking_id=? AND status='failed'", (bid,))
        # prenotazioni della versione precedente: rimette in coda ciò che manca
        kinds = {r["kind"] for r in db().execute("SELECT kind FROM outbox WHERE booking_id=?", (bid,))}
        if b["status"] == "confirmed":
            if not b["gcal_event_id"] and "event_create" not in kinds:
                enqueue(bid, "event_create")
            if not b["user_notified"] and "mail_user_confirm" not in kinds:
                enqueue(bid, "mail_user_confirm")
            if not b["admin_notified"] and "mail_admin_new" not in kinds:
                enqueue(bid, "mail_admin_new")
        db().execute("UPDATE bookings SET sync_error=NULL WHERE id=?", (bid,))
    process_outbox(booking_id=bid)
    left = db().execute("SELECT last_error FROM outbox WHERE booking_id=? AND status != 'done' "
                        "AND last_error IS NOT NULL", (bid,)).fetchall()
    if left:
        flash(f"Ancora errori: {'; '.join(dict.fromkeys(r['last_error'] for r in left))}", "error")
    else:
        flash("Sincronizzazione completata.", "ok")
    return redirect(url_for("admin_dashboard"))


# --------------------------------------------------------------------------- admin: disponibilità
def calendar_overview():
    today = now_local().date()
    last = today + timedelta(days=MAX_DAYS - 1)
    weekly, exc = load_rules()
    counts = {}
    tz = tzinfo()
    since = iso_min(local_to_utc(datetime.combine(today, dtime()), tz))
    for r in db().execute("SELECT start FROM bookings WHERE status='confirmed' AND start >= ?", (since,)):
        d = utc_to_local(datetime.fromisoformat(r["start"]), tz).date()
        counts[d] = counts.get(d, 0) + 1
    d = today - timedelta(days=today.weekday())
    weeks = []
    while d <= last:
        week = []
        for _ in range(7):
            in_range = today <= d <= last
            ivs, kind = intervals_for(d, weekly, exc) if in_range else ([], None)
            week.append({
                "iso": d.isoformat(), "day": d.day, "month": MESI_BREVI[d.month - 1],
                "show_month": d.day == 1 or (in_range and d == today),
                "in_range": in_range, "kind": kind, "today": d == today,
                "hours": [f"{s:%H:%M}–{e:%H:%M}" for s, e in ivs],
                "bookings": counts.get(d, 0),
            })
            d += timedelta(days=1)
        weeks.append(week)
    return weeks


@app.route("/admin/disponibilita")
@admin_required
def admin_availability():
    weekly = {i: [] for i in range(7)}
    for r in db().execute("SELECT * FROM weekly ORDER BY start"):
        weekly[r["weekday"]].append(r)
    today = now_local().date().isoformat()
    exc_rows = db().execute("SELECT * FROM exceptions WHERE day >= ? ORDER BY day, start", (today,)).fetchall()
    exceptions = []
    for r in exc_rows:
        if not exceptions or exceptions[-1]["day"] != r["day"]:
            exceptions.append({"day": r["day"], "rows": []})
        exceptions[-1]["rows"].append(r)
    return render_template("admin_availability.html", weekly=weekly, exceptions=exceptions,
                           weeks=calendar_overview(), today=today,
                           tz_name=get_setting("timezone"))


def _valid_range(start, end):
    return HM_RE.match(start or "") and HM_RE.match(end or "") and start < end


@app.post("/admin/weekly/add")
@admin_required
def weekly_add():
    days = [int(x) for x in request.form.getlist("weekday") if x.isdigit() and 0 <= int(x) <= 6]
    start, end = request.form.get("start", ""), request.form.get("end", "")
    if not days:
        flash("Seleziona almeno un giorno della settimana.", "error")
    elif not _valid_range(start, end):
        flash("Orario non valido: l'inizio deve precedere la fine.", "error")
    else:
        with write_tx():
            for wd in days:
                db().execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, start, end))
        flash("Fascia oraria aggiunta.", "ok")
    return redirect(url_for("admin_availability"))


@app.post("/admin/weekly/<int:wid>/delete")
@admin_required
def weekly_delete(wid):
    db().execute("DELETE FROM weekly WHERE id=?", (wid,))
    return redirect(url_for("admin_availability"))


@app.post("/admin/exceptions/add")
@admin_required
def exception_add():
    f = request.form
    try:
        d1 = date.fromisoformat(f.get("day", ""))
        d2 = date.fromisoformat(f["day_to"]) if f.get("day_to") else d1
    except ValueError:
        flash("Data non valida.", "error")
        return redirect(url_for("admin_availability"))
    if d2 < d1 or (d2 - d1).days > 366:
        flash("Intervallo di date non valido.", "error")
        return redirect(url_for("admin_availability"))
    kind = f.get("kind", "closed")
    note = (f.get("note") or "").strip()[:200]
    start, end = f.get("start", ""), f.get("end", "")
    if kind == "custom" and not _valid_range(start, end):
        flash("Orario non valido: l'inizio deve precedere la fine.", "error")
        return redirect(url_for("admin_availability"))

    with write_tx():
        d = d1
        while d <= d2:
            key = d.isoformat()
            if kind == "closed":
                db().execute("DELETE FROM exceptions WHERE day=?", (key,))
                db().execute("INSERT INTO exceptions(day,start,end,note) VALUES(?,?,?,?)", (key, None, None, note))
            else:
                db().execute("DELETE FROM exceptions WHERE day=? AND start IS NULL", (key,))
                db().execute("INSERT INTO exceptions(day,start,end,note) VALUES(?,?,?,?)", (key, start, end, note))
            d += timedelta(days=1)
    flash("Eccezione salvata.", "ok")
    return redirect(url_for("admin_availability"))


@app.post("/admin/exceptions/<int:eid>/delete")
@admin_required
def exception_delete(eid):
    db().execute("DELETE FROM exceptions WHERE id=?", (eid,))
    return redirect(url_for("admin_availability"))


@app.post("/admin/exceptions/reset")
@admin_required
def exception_reset():
    db().execute("DELETE FROM exceptions WHERE day=?", (request.form.get("day", ""),))
    flash("Ripristinato l'orario settimanale per quel giorno.", "ok")
    return redirect(url_for("admin_availability"))


# --------------------------------------------------------------------------- admin: link
def slugify(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:50].strip("-")


def _validate_link(f, link_id=None):
    title = (f.get("title") or "").strip()[:120]
    slug = slugify(f.get("slug") or "") or slugify(title)
    try:
        duration = int(f.get("duration", ""))
    except ValueError:
        duration = 0
    errs = []
    if not title:
        errs.append("Il titolo è obbligatorio.")
    if not SLUG_RE.match(slug or "") or slug in RESERVED_SLUGS:
        errs.append("Link non valido o riservato (usa lettere minuscole, numeri e trattini).")
    elif db().execute("SELECT 1 FROM links WHERE slug=? AND id IS NOT ?", (slug, link_id)).fetchone():
        errs.append(f"Il link /{slug} esiste già.")
    if not 5 <= duration <= 480:
        errs.append("La durata deve essere tra 5 e 480 minuti.")
    data = dict(title=title, slug=slug, duration=duration,
                description=(f.get("description") or "").strip()[:1000],
                public=1 if f.get("public") else 0)
    return data, errs


@app.route("/admin/link")
@admin_required
def admin_links():
    links = db().execute(
        "SELECT l.*, (SELECT COUNT(*) FROM bookings b WHERE b.link_id=l.id AND b.status='confirmed' "
        "AND b.end >= ?) AS upcoming FROM links l ORDER BY l.created_at DESC",
        (iso_min(now_utc()),)).fetchall()
    return render_template("admin_links.html", links=links, base=public_base())


@app.post("/admin/link/add")
@admin_required
def link_add():
    data, errs = _validate_link(request.form)
    if errs:
        for e in errs:
            flash(e, "error")
    else:
        db().execute("INSERT INTO links(slug,title,duration,description,public,active,created_at) "
                     "VALUES(?,?,?,?,?,1,?)",
                     (data["slug"], data["title"], data["duration"], data["description"],
                      data["public"], iso_min(now_utc())))
        flash(f"Link /{data['slug']} creato.", "ok")
    return redirect(url_for("admin_links"))


@app.post("/admin/link/<int:lid>/edit")
@admin_required
def link_edit(lid):
    data, errs = _validate_link(request.form, lid)
    if errs:
        for e in errs:
            flash(e, "error")
    else:
        db().execute("UPDATE links SET slug=?,title=?,duration=?,description=?,public=?,active=? WHERE id=?",
                     (data["slug"], data["title"], data["duration"], data["description"],
                      data["public"], 1 if request.form.get("active") else 0, lid))
        flash("Link aggiornato.", "ok")
    return redirect(url_for("admin_links"))


@app.post("/admin/link/<int:lid>/delete")
@admin_required
def link_delete(lid):
    db().execute("DELETE FROM links WHERE id=?", (lid,))
    flash("Link eliminato (le prenotazioni esistenti restano).", "ok")
    return redirect(url_for("admin_links"))


# --------------------------------------------------------------------------- admin: impostazioni
NUMERIC_SETTINGS = (
    # chiave, minimo, massimo, nome leggibile
    ("min_notice_hours", 0, 720, "Preavviso minimo"),
    ("buffer_minutes", 0, 240, "Pausa tra le call"),
    ("slot_step", 5, 240, "Intervallo tra gli orari"),
    ("change_notice_hours", 0, 720, "Preavviso per annullare o spostare"),
    ("reminder1_hours", 0, 336, "Primo promemoria"),
    ("reminder2_hours", 0, 336, "Secondo promemoria"),
    ("privacy_retention_months", 0, 120, "Conservazione dei dati"),
)
PRIVACY_TEXT_FIELDS = (
    ("privacy_controller", 200), ("privacy_address", 300), ("privacy_vat", 60),
    ("privacy_extra", 3000),
)


@app.route("/admin/impostazioni", methods=["GET", "POST"])
@admin_required
def admin_settings():
    if request.method == "POST":
        f = request.form
        errs = []
        tz_name = f.get("timezone", "").strip()
        if tz_name not in available_timezones():
            errs.append("Fuso orario non valido.")
        admin_email = f.get("admin_email", "").strip()
        if admin_email and not EMAIL_RE.match(admin_email):
            errs.append("Email admin non valida.")
        privacy_email = f.get("privacy_email", "").strip()
        if privacy_email and not EMAIL_RE.match(privacy_email):
            errs.append("Email per la privacy non valida.")
        phone_mode = f.get("phone_mode", "optional")
        if phone_mode not in PHONE_MODES:
            errs.append("Opzione telefono non valida.")
        nums = {}
        for key, lo, hi, label in NUMERIC_SETTINGS:
            try:
                v = int(f.get(key, ""))
                if not lo <= v <= hi:
                    raise ValueError
                nums[key] = v
            except ValueError:
                errs.append(f"Valore non valido per «{label}» (da {lo} a {hi}).")
        client_cfg = f.get("google_client_config", "").strip()
        if client_cfg:
            try:
                parsed = json.loads(client_cfg)
                if "web" not in parsed and "installed" not in parsed:
                    raise ValueError
            except ValueError:
                errs.append("Il JSON del client OAuth non è valido (scaricalo da Google Cloud Console).")
        if errs:
            for e in errs:
                flash(e, "error")
        else:
            with write_tx():
                set_setting("site_name", f.get("site_name", "").strip()[:80] or DEFAULT_SETTINGS["site_name"])
                set_setting("timezone", tz_name)
                set_setting("admin_email", admin_email)
                for k, v in nums.items():
                    set_setting(k, v)
                set_setting("use_meet", "1" if f.get("use_meet") else "0")
                set_setting("check_google_busy", "1" if f.get("check_google_busy") else "0")
                set_setting("allow_client_changes", "1" if f.get("allow_client_changes") else "0")
                set_setting("phone_mode", phone_mode)
                set_setting("calendar_id", f.get("calendar_id", "").strip() or "primary")
                set_setting("privacy_email", privacy_email)
                for key, maxlen in PRIVACY_TEXT_FIELDS:
                    set_setting(key, (f.get(key) or "").strip()[:maxlen])
                if client_cfg:
                    set_setting("google_client_config", client_cfg)
            _gbusy_cache["t"] = 0
            flash("Impostazioni salvate.", "ok")
        return redirect(url_for("admin_settings"))

    cfg = get_setting("google_client_config")
    client_id = ""
    if cfg:
        try:
            c = json.loads(cfg)
            client_id = (c.get("web") or c.get("installed") or {}).get("client_id", "")
        except ValueError:
            pass
    return render_template(
        "admin_settings.html",
        s={k: get_setting(k) for k in DEFAULT_SETTINGS},
        timezones=sorted(available_timezones()),
        redirect_uri=google_redirect_uri(),
        client_id=client_id,
        google_ok=bool(get_setting("google_token")),
        now_local=now_local(),
    )


@app.route("/admin/google/connect")
@admin_required
def google_connect():
    cfg = get_setting("google_client_config")
    if not cfg:
        flash("Prima incolla il JSON del client OAuth di Google.", "error")
        return redirect(url_for("admin_settings"))
    flow = gsvc.make_flow(json.loads(cfg), google_redirect_uri())
    url, state, verifier = gsvc.authorization_url(flow)
    session["g_state"] = state
    session["g_verifier"] = verifier
    return redirect(url)


@app.route("/admin/google/callback")
@admin_required
def google_callback():
    if request.args.get("error"):
        flash(f"Autorizzazione Google annullata: {request.args['error']}", "error")
        return redirect(url_for("admin_settings"))
    state = session.pop("g_state", None)
    verifier = session.pop("g_verifier", None)
    if not state or request.args.get("state") != state:
        flash("Stato OAuth non valido, riprova.", "error")
        return redirect(url_for("admin_settings"))
    try:
        flow = gsvc.make_flow(json.loads(get_setting("google_client_config")),
                              google_redirect_uri(), state=state)
        auth_resp = google_redirect_uri() + "?" + request.query_string.decode()
        token_json, email = gsvc.finish_flow(flow, auth_resp, verifier)
    except Exception as e:
        log.exception("OAuth callback")
        flash(f"Collegamento a Google fallito: {e}", "error")
        return redirect(url_for("admin_settings"))
    if not json.loads(token_json).get("refresh_token"):
        flash("Google non ha restituito un refresh token: rimuovi l'accesso dell'app dal tuo "
              "account Google e ricollega.", "error")
    with write_tx():
        set_setting("google_token", token_json)
        set_setting("google_email", email)
        # Gli invii falliti mentre Google non era collegato ripartono
        db().execute("UPDATE outbox SET status='pending', attempts=0, next_try=0 WHERE status='failed'")
    _gbusy_cache["t"] = 0
    wake_worker()
    flash(f"Google collegato{(' come ' + email) if email else ''}.", "ok")
    return redirect(url_for("admin_settings"))


@app.post("/admin/google/disconnect")
@admin_required
def google_disconnect():
    with write_tx():
        set_setting("google_token", "")
        set_setting("google_email", "")
    _gbusy_cache.update(t=0, data=[])
    flash("Google scollegato.", "ok")
    return redirect(url_for("admin_settings"))


@app.post("/admin/google/test")
@admin_required
def google_test():
    creds = google_creds()
    to = admin_address()
    if not creds or not to:
        flash("Collega Google e imposta l'email admin prima del test.", "error")
        return redirect(url_for("admin_settings"))
    try:
        gsvc.send_email(creds, get_setting("site_name"), get_setting("google_email"), to,
                        "Email di prova", "Funziona! L'invio tramite Gmail è configurato.",
                        "<p>Funziona! L'invio tramite Gmail è configurato.</p>")
        flash(f"Email di prova inviata a {to}.", "ok")
    except Exception as e:
        flash(f"Invio fallito: {e}", "error")
    return redirect(url_for("admin_settings"))


# --------------------------------------------------------------------------- avvio
init_app()
if os.environ.get("RUN_WORKER", "1") == "1":
    start_worker()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "5000")),
            debug=False)
