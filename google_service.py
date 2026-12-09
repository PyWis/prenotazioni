"""Integrazione con Google: OAuth, Gmail (invio email) e Google Calendar."""
import base64
import json
import uuid
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.freebusy",
]


# --------------------------------------------------------------------------- OAuth
def make_flow(client_config, redirect_uri, state=None):
    return Flow.from_client_config(
        client_config, scopes=SCOPES, redirect_uri=redirect_uri, state=state
    )


def authorization_url(flow):
    url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true"
    )
    return url, state, getattr(flow, "code_verifier", None)


def finish_flow(flow, authorization_response, code_verifier=None):
    if code_verifier:
        flow.code_verifier = code_verifier
    flow.fetch_token(authorization_response=authorization_response)
    creds = flow.credentials
    return creds.to_json(), _email_from_id_token(getattr(creds, "id_token", None))


def _email_from_id_token(id_token):
    if not id_token:
        return ""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email", "")
    except Exception:
        return ""


def load_credentials(token_json):
    """Ritorna (credentials, nuovo_token_json_o_None se invariato)."""
    creds = Credentials.from_authorized_user_info(json.loads(token_json))
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        return creds, creds.to_json()
    return creds, None


def _svc(name, version, creds):
    return build(name, version, credentials=creds, cache_discovery=False)


# --------------------------------------------------------------------------- Calendar
def create_event(creds, calendar_id, tz_name, start, end, summary, description,
                 attendee_email=None, with_meet=True):
    """Crea l'evento. Ritorna (event_id, meet_link)."""
    service = _svc("calendar", "v3", creds)
    body = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start.isoformat(timespec="seconds"), "timeZone": tz_name},
        "end": {"dateTime": end.isoformat(timespec="seconds"), "timeZone": tz_name},
        "reminders": {"useDefault": True},
    }
    if attendee_email:
        body["attendees"] = [{"email": attendee_email}]

    if with_meet:
        body_meet = dict(body)
        body_meet["conferenceData"] = {
            "createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }
        try:
            ev = service.events().insert(
                calendarId=calendar_id, body=body_meet,
                conferenceDataVersion=1, sendUpdates="none",
            ).execute()
            return ev["id"], ev.get("hangoutLink", "")
        except HttpError:
            pass  # es. Meet non disponibile per l'account: riprova senza

    ev = service.events().insert(
        calendarId=calendar_id, body=body, sendUpdates="none"
    ).execute()
    return ev["id"], ""


def update_event(creds, calendar_id, tz_name, event_id, start, end):
    """Sposta un evento esistente al nuovo orario."""
    service = _svc("calendar", "v3", creds)
    body = {
        "start": {"dateTime": start.isoformat(timespec="seconds"), "timeZone": tz_name},
        "end": {"dateTime": end.isoformat(timespec="seconds"), "timeZone": tz_name},
    }
    service.events().patch(calendarId=calendar_id, eventId=event_id, body=body,
                           sendUpdates="none").execute()


def delete_event(creds, calendar_id, event_id):
    service = _svc("calendar", "v3", creds)
    try:
        service.events().delete(calendarId=calendar_id, eventId=event_id,
                                sendUpdates="none").execute()
    except HttpError as e:
        if getattr(e, "status_code", None) not in (404, 410) and e.resp.status not in (404, 410):
            raise


def busy_times(creds, calendar_id, tz_name, start, end, tzinfo):
    """Intervalli occupati sul calendario Google, come datetime locali naive."""
    service = _svc("calendar", "v3", creds)
    body = {
        "timeMin": start.replace(tzinfo=tzinfo).isoformat(),
        "timeMax": end.replace(tzinfo=tzinfo).isoformat(),
        "timeZone": tz_name,
        "items": [{"id": calendar_id}],
    }
    res = service.freebusy().query(body=body).execute()
    out = []
    for b in res.get("calendars", {}).get(calendar_id, {}).get("busy", []):
        s = datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(tzinfo)
        e = datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(tzinfo)
        out.append((s.replace(tzinfo=None), e.replace(tzinfo=None)))
    return out


# --------------------------------------------------------------------------- Gmail
def send_email(creds, sender_name, sender_email, to, subject, text, html, reply_to=None):
    msg = EmailMessage()
    msg["To"] = to
    if sender_email:
        msg["From"] = formataddr((sender_name, sender_email))
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    _svc("gmail", "v1", creds).users().messages().send(
        userId="me", body={"raw": raw}
    ).execute()
