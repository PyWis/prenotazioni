"""
Prenotazione call - webapp Flask
--------------------------------
- Pagina pubblica: elenco call + pagina di prenotazione per ogni link (/<slug>)
- Pagina admin (/admin): password casuale generata all'avvio, da cambiare al primo accesso
- Disponibilità settimanali + eccezioni giorno per giorno (prossimi 90 giorni)
- Email via Gmail API ed eventi su Google Calendar (OAuth dall'area admin)
"""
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
from datetime import date, datetime, time as dtime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo, available_timezones

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import google_service as gsvc

# --------------------------------------------------------------------------- config
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "prenotazioni.db")
PASSWORD_FILE = os.path.join(DATA_DIR, "password_admin_iniziale.txt")

MAX_DAYS = 90        # orizzonte di prenotazione
VISIBLE_DAYS = 15    # giorni mostrati all'utente
MIN_OPTIONS = 4      # opzioni minime sempre visibili

RESERVED_SLUGS = {"admin", "static", "prenotazione", "api", "favicon.ico", "robots.txt"}
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9][0-9 .\-/()]{5,24}$")
HM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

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
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("prenotazioni")

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
booking_lock = threading.Lock()
_login_failures = {}
_gbusy_cache = {"t": 0.0, "data": []}


# --------------------------------------------------------------------------- database
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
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
    conn.commit()


def int_setting(key, default=0):
    try:
        return int(get_setting(key))
    except (TypeError, ValueError):
        return default


def random_password(n=14):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def init_app():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = connect()
    conn.executescript(SCHEMA)
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    conn.commit()

    secret = get_setting("secret_key", conn)
    if not secret:
        secret = secrets.token_hex(32)
        set_setting("secret_key", secret, conn)
    app.secret_key = secret

    # Password casuale a ogni avvio finché l'admin non l'ha cambiata
    if get_setting("must_change_password", conn) != "0":
        pwd = random_password()
        set_setting("admin_password_hash", generate_password_hash(pwd), conn)
        set_setting("must_change_password", "1", conn)
        with open(PASSWORD_FILE, "w") as f:
            f.write(pwd + "\n")
        try:
            os.chmod(PASSWORD_FILE, 0o600)
        except OSError:
            pass
        bar = "=" * 60
        print(f"\n{bar}\n  PASSWORD ADMIN (temporanea): {pwd}\n"
              f"  Accedi a /admin e cambiala al primo accesso.\n"
              f"  Salvata anche in: {PASSWORD_FILE}\n{bar}\n", flush=True)

    # Disponibilità di esempio: lun-ven 9-13 e 14-18
    if not conn.execute("SELECT 1 FROM weekly LIMIT 1").fetchone():
        for wd in range(5):
            conn.execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, "09:00", "13:00"))
            conn.execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, "14:00", "18:00"))
        conn.commit()
    conn.close()


# --------------------------------------------------------------------------- tempo
def tzinfo():
    try:
        return ZoneInfo(get_setting("timezone"))
    except Exception:
        return ZoneInfo("Europe/Rome")


def now_local():
    return datetime.now(tzinfo()).replace(tzinfo=None, second=0, microsecond=0)


def hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def iso_min(dt):
    return dt.isoformat(timespec="minutes")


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


def busy_intervals(now, until):
    buf = timedelta(minutes=int_setting("buffer_minutes"))
    rows = db().execute(
        "SELECT start,end FROM bookings WHERE status='confirmed' AND end > ?", (iso_min(now),)
    )
    busy = [(datetime.fromisoformat(r["start"]) - buf, datetime.fromisoformat(r["end"]) + buf)
            for r in rows]
    if get_setting("check_google_busy") == "1":
        busy += [(s - buf, e + buf) for s, e in google_busy(now, until)]
    return busy


def compute_slots(duration):
    """Tutti gli slot liberi nei prossimi MAX_DAYS giorni per una call di `duration` minuti."""
    now = now_local()
    today = now.date()
    earliest = now + timedelta(hours=int_setting("min_notice_hours"))
    until = datetime.combine(today + timedelta(days=MAX_DAYS), dtime())
    step = timedelta(minutes=max(5, int_setting("slot_step", 30)))
    dur = timedelta(minutes=duration)
    weekly, exc = load_rules()
    busy = busy_intervals(now, until)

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
def _to_dt(v):
    if isinstance(v, str):
        return datetime.fromisoformat(v)
    return v


@app.template_filter("giorno")
def f_giorno(v):
    v = _to_dt(v)
    return f"{GIORNI[v.weekday()]} {v.day} {MESI[v.month - 1]} {v.year}"


@app.template_filter("ora")
def f_ora(v):
    return _to_dt(v).strftime("%H:%M")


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
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    uri = (base + url_for("google_callback")) if base else url_for("google_callback", _external=True)
    if uri.startswith("http://"):
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # solo per sviluppo locale
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    return uri


def public_base():
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    return base or request.host_url.rstrip("/")


def render_email(b, for_admin, cancelled=False):
    ctx = dict(b=b, for_admin=for_admin, cancelled=cancelled,
               site_name=get_setting("site_name"))
    html = render_template("email.html", **ctx)
    when = f"{f_giorno(b['start'])}, ore {f_ora(b['start'])}–{f_ora(b['end'])}"
    lines = [
        ("Prenotazione ANNULLATA" if cancelled else
         ("Nuova prenotazione ricevuta" if for_admin else "La tua prenotazione è confermata")),
        "",
        f"Call: {b['title']} ({b['duration']} minuti)",
        f"Quando: {when} ({get_setting('timezone')})",
    ]
    if b["meet_link"] and not cancelled:
        lines.append(f"Link Google Meet: {b['meet_link']}")
    if for_admin:
        lines += [f"Nome: {b['name']}", f"Email: {b['email']}", f"Telefono: {b['phone']}"]
    if b["notes"]:
        lines += ["", "Note:", b["notes"]]
    text = "\n".join(lines)

    if cancelled:
        subject = f"Annullata: {b['title']} – {f_giorno(b['start'])} ore {f_ora(b['start'])}"
    elif for_admin:
        subject = f"Nuova prenotazione: {b['title']} – {b['name']} – {f_giorno(b['start'])} {f_ora(b['start'])}"
    else:
        subject = f"Conferma: {b['title']} – {f_giorno(b['start'])} ore {f_ora(b['start'])}"
    return subject, text, html


def sync_booking(bid):
    """Crea evento Google Calendar e invia le email (idempotente: riprova solo ciò che manca)."""
    b = db().execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    if not b or b["status"] != "confirmed":
        return
    creds = google_creds()
    if not creds:
        db().execute("UPDATE bookings SET sync_error=? WHERE id=?",
                     ("Google non collegato: evento ed email non inviati.", bid))
        db().commit()
        return

    errs = []
    if not b["gcal_event_id"]:
        try:
            desc = (f"Prenotazione da {b['name']}\nEmail: {b['email']}\nTelefono: {b['phone']}"
                    + (f"\n\nNote:\n{b['notes']}" if b["notes"] else ""))
            event_id, meet = gsvc.create_event(
                creds, get_setting("calendar_id") or "primary", get_setting("timezone"),
                datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]),
                f"{b['title']} – {b['name']}", desc,
                attendee_email=b["email"], with_meet=get_setting("use_meet") == "1",
            )
            db().execute("UPDATE bookings SET gcal_event_id=?, meet_link=? WHERE id=?",
                         (event_id, meet, bid))
            db().commit()
            _gbusy_cache["t"] = 0
        except Exception as e:
            log.exception("Creazione evento fallita")
            errs.append(f"Calendario: {e}")

    b = db().execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    sender = get_setting("google_email")
    name = get_setting("site_name")

    if not b["user_notified"]:
        try:
            subj, text, html = render_email(b, for_admin=False)
            gsvc.send_email(creds, name, sender, b["email"], subj, text, html,
                            reply_to=admin_address() or None)
            db().execute("UPDATE bookings SET user_notified=1 WHERE id=?", (bid,))
            db().commit()
        except Exception as e:
            log.exception("Email utente fallita")
            errs.append(f"Email utente: {e}")

    if not b["admin_notified"] and admin_address():
        try:
            subj, text, html = render_email(b, for_admin=True)
            gsvc.send_email(creds, name, sender, admin_address(), subj, text, html,
                            reply_to=b["email"])
            db().execute("UPDATE bookings SET admin_notified=1 WHERE id=?", (bid,))
            db().commit()
        except Exception as e:
            log.exception("Email admin fallita")
            errs.append(f"Email admin: {e}")

    db().execute("UPDATE bookings SET sync_error=? WHERE id=?",
                 ("; ".join(errs)[:500] or None, bid))
    db().commit()


# --------------------------------------------------------------------------- pagine pubbliche
@app.route("/")
def index():
    links = db().execute(
        "SELECT * FROM links WHERE active=1 AND public=1 ORDER BY title COLLATE NOCASE"
    ).fetchall()
    return render_template("index.html", links=links)


@app.route("/<slug>", methods=["GET", "POST"])
def book(slug):
    link = db().execute("SELECT * FROM links WHERE slug=? AND active=1",
                        (slug.lower(),)).fetchone()
    if not link:
        abort(404)

    errors, form = {}, {}
    if request.method == "POST":
        form = {k: (request.form.get(k) or "").strip()
                for k in ("slot", "name", "email", "phone", "notes")}
        if not form["slot"]:
            errors["slot"] = "Scegli un giorno e un orario."
        if not form["name"] or len(form["name"]) > 100:
            errors["name"] = "Inserisci il tuo nome."
        if not EMAIL_RE.match(form["email"]) or len(form["email"]) > 200:
            errors["email"] = "Inserisci un indirizzo email valido."
        if not PHONE_RE.match(form["phone"]):
            errors["phone"] = "Inserisci un numero di telefono valido."
        if len(form["notes"]) > 2000:
            errors["notes"] = "Le note possono avere al massimo 2000 caratteri."

        if not errors:
            token = None
            with booking_lock:
                try:
                    start = datetime.fromisoformat(form["slot"])
                except ValueError:
                    start = None
                if start not in visible_slots(compute_slots(link["duration"])):
                    errors["slot"] = "L'orario scelto non è più disponibile: scegline un altro."
                else:
                    end = start + timedelta(minutes=link["duration"])
                    token = secrets.token_urlsafe(16)
                    cur = db().execute(
                        "INSERT INTO bookings(link_id,title,duration,start,end,name,email,phone,"
                        "notes,token,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (link["id"], link["title"], link["duration"], iso_min(start), iso_min(end),
                         form["name"], form["email"], form["phone"], form["notes"], token,
                         iso_min(now_local())),
                    )
                    db().commit()
                    bid = cur.lastrowid
            if token:
                sync_booking(bid)
                return redirect(url_for("booking_done", token=token))

    days = group_by_day(visible_slots(compute_slots(link["duration"])))
    return render_template("book.html", link=link, days=days, errors=errors, form=form,
                           tz_name=get_setting("timezone"))


@app.route("/prenotazione/<token>")
def booking_done(token):
    b = db().execute("SELECT * FROM bookings WHERE token=?", (token,)).fetchone()
    if not b:
        abort(404)
    return render_template("booking_done.html", b=b, tz_name=get_setting("timezone"))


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


def _too_many_failures(ip):
    recent = [t for t in _login_failures.get(ip, []) if time.time() - t < 600]
    _login_failures[ip] = recent
    return len(recent) >= 8


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if _too_many_failures(ip):
            flash("Troppi tentativi. Riprova tra qualche minuto.", "error")
        elif check_password_hash(get_setting("admin_password_hash"), request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["admin"] = True
            session["pv"] = _pwd_version()
            _login_failures.pop(ip, None)
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin_dashboard"))
        else:
            _login_failures.setdefault(ip, []).append(time.time())
            time.sleep(0.7)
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
@app.route("/admin")
@admin_required
def admin_dashboard():
    view = request.args.get("view", "upcoming")
    now = iso_min(now_local())
    if view == "past":
        rows = db().execute("SELECT * FROM bookings WHERE end < ? ORDER BY start DESC LIMIT 300", (now,))
    elif view == "cancelled":
        rows = db().execute("SELECT * FROM bookings WHERE status='cancelled' ORDER BY start DESC LIMIT 300")
    else:
        view = "upcoming"
        rows = db().execute("SELECT * FROM bookings WHERE status='confirmed' AND end >= ? ORDER BY start", (now,))
    return render_template("admin_dashboard.html", bookings=rows.fetchall(), view=view,
                           google_ok=bool(get_setting("google_token")),
                           admin_mail=admin_address())


@app.post("/admin/bookings/<int:bid>/cancel")
@admin_required
def admin_cancel(bid):
    b = db().execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
    if not b or b["status"] != "confirmed":
        abort(404)
    db().execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    db().commit()
    creds = google_creds()
    if creds:
        try:
            if b["gcal_event_id"]:
                gsvc.delete_event(creds, get_setting("calendar_id") or "primary", b["gcal_event_id"])
                _gbusy_cache["t"] = 0
            if request.form.get("notify"):
                subj, text, html = render_email(b, for_admin=False, cancelled=True)
                gsvc.send_email(creds, get_setting("site_name"), get_setting("google_email"),
                                b["email"], subj, text, html, reply_to=admin_address() or None)
        except Exception as e:
            log.exception("Annullamento Google")
            flash(f"Prenotazione annullata, ma errore con Google: {e}", "error")
            return redirect(url_for("admin_dashboard"))
    flash("Prenotazione annullata.", "ok")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/bookings/<int:bid>/sync")
@admin_required
def admin_resync(bid):
    sync_booking(bid)
    b = db().execute("SELECT sync_error FROM bookings WHERE id=?", (bid,)).fetchone()
    if b and b["sync_error"]:
        flash(f"Ancora errori: {b['sync_error']}", "error")
    else:
        flash("Sincronizzazione completata.", "ok")
    return redirect(url_for("admin_dashboard"))


# --------------------------------------------------------------------------- admin: disponibilità
def calendar_overview():
    today = now_local().date()
    last = today + timedelta(days=MAX_DAYS - 1)
    weekly, exc = load_rules()
    counts = {r["d"]: r["n"] for r in db().execute(
        "SELECT substr(start,1,10) d, COUNT(*) n FROM bookings "
        "WHERE status='confirmed' AND start >= ? GROUP BY d", (today.isoformat(),))}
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
                "bookings": counts.get(d.isoformat(), 0),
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
                           weeks=calendar_overview(), today=today)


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
        for wd in days:
            db().execute("INSERT INTO weekly(weekday,start,end) VALUES(?,?,?)", (wd, start, end))
        db().commit()
        flash("Fascia oraria aggiunta.", "ok")
    return redirect(url_for("admin_availability"))


@app.post("/admin/weekly/<int:wid>/delete")
@admin_required
def weekly_delete(wid):
    db().execute("DELETE FROM weekly WHERE id=?", (wid,))
    db().commit()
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
    db().commit()
    flash("Eccezione salvata.", "ok")
    return redirect(url_for("admin_availability"))


@app.post("/admin/exceptions/<int:eid>/delete")
@admin_required
def exception_delete(eid):
    db().execute("DELETE FROM exceptions WHERE id=?", (eid,))
    db().commit()
    return redirect(url_for("admin_availability"))


@app.post("/admin/exceptions/reset")
@admin_required
def exception_reset():
    db().execute("DELETE FROM exceptions WHERE day=?", (request.form.get("day", ""),))
    db().commit()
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
        (iso_min(now_local()),)).fetchall()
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
                      data["public"], iso_min(now_local())))
        db().commit()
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
        db().commit()
        flash("Link aggiornato.", "ok")
    return redirect(url_for("admin_links"))


@app.post("/admin/link/<int:lid>/delete")
@admin_required
def link_delete(lid):
    db().execute("DELETE FROM links WHERE id=?", (lid,))
    db().commit()
    flash("Link eliminato (le prenotazioni esistenti restano).", "ok")
    return redirect(url_for("admin_links"))


# --------------------------------------------------------------------------- admin: impostazioni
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
        nums = {}
        for key, lo, hi in (("min_notice_hours", 0, 720), ("buffer_minutes", 0, 240), ("slot_step", 5, 240)):
            try:
                v = int(f.get(key, ""))
                assert lo <= v <= hi
                nums[key] = v
            except (ValueError, AssertionError):
                errs.append(f"Valore non valido per {key} ({lo}-{hi}).")
        client_cfg = f.get("google_client_config", "").strip()
        if client_cfg:
            try:
                parsed = json.loads(client_cfg)
                assert "web" in parsed or "installed" in parsed
            except Exception:
                errs.append("Il JSON del client OAuth non è valido (scaricalo da Google Cloud Console).")
        if errs:
            for e in errs:
                flash(e, "error")
        else:
            set_setting("site_name", f.get("site_name", "").strip()[:80] or DEFAULT_SETTINGS["site_name"])
            set_setting("timezone", tz_name)
            set_setting("admin_email", admin_email)
            for k, v in nums.items():
                set_setting(k, v)
            set_setting("use_meet", "1" if f.get("use_meet") else "0")
            set_setting("check_google_busy", "1" if f.get("check_google_busy") else "0")
            set_setting("calendar_id", f.get("calendar_id", "").strip() or "primary")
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
        except Exception:
            pass
    return render_template(
        "admin_settings.html",
        s={k: get_setting(k) for k in DEFAULT_SETTINGS},
        timezones=sorted(available_timezones()),
        redirect_uri=google_redirect_uri(),
        client_id=client_id,
        google_ok=bool(get_setting("google_token")),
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
    set_setting("google_token", token_json)
    set_setting("google_email", email)
    _gbusy_cache["t"] = 0
    flash(f"Google collegato{(' come ' + email) if email else ''}.", "ok")
    return redirect(url_for("admin_settings"))


@app.post("/admin/google/disconnect")
@admin_required
def google_disconnect():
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

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "5000")),
            debug=False)
