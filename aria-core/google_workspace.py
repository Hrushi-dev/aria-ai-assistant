# -*- coding: utf-8 -*-
"""Google Workspace bridge for Project Aria (Gmail + Calendar via OAuth2).

Place your Desktop OAuth client file at:
  D:\\Project Aria\\aria-core\\google_credentials.json

Run once interactively to authorize your dummy Google account:
  D:\\Project Aria\\venv\\Scripts\\python.exe D:\\Project Aria\\aria-core\\google_workspace.py --auth
"""

from __future__ import annotations

import base64
import datetime as dt
import html
import sys
from email.mime.text import MIMEText
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CREDENTIALS_FILE = BASE_DIR / "google_credentials.json"
TOKEN_FILE = BASE_DIR / "google_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar",
]

SETUP_HINT = (
    f"Drop your Google Cloud Desktop OAuth JSON at `{CREDENTIALS_FILE}`, then run:\n"
    f"`\"D:\\Project Aria\\venv\\Scripts\\python.exe\" \"{BASE_DIR / 'google_workspace.py'}\" --auth`"
)


def status() -> dict:
    return {
        "credentials_present": CREDENTIALS_FILE.is_file(),
        "token_present": TOKEN_FILE.is_file(),
        "credentials_path": str(CREDENTIALS_FILE),
        "token_path": str(TOKEN_FILE),
    }


def _load_creds(*, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        return creds

    if not CREDENTIALS_FILE.is_file():
        raise FileNotFoundError(f"Missing google_credentials.json. {SETUP_HINT}")

    if not interactive:
        raise PermissionError(
            f"Google account not signed in yet. Run `--auth` once with your dummy Gmail account. {SETUP_HINT}"
        )

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def auth_interactive() -> dict:
    _load_creds(interactive=True)
    email = ""
    try:
        prof = _gmail_service().users().getProfile(userId="me").execute()
        email = prof.get("emailAddress", "")
    except Exception:
        pass
    return {"ok": True, "email": email, "note": f"Authorized {email or 'Google account'} and saved token."}


def _gmail_service():
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=_load_creds(interactive=False), cache_discovery=False)


def _calendar_service():
    from googleapiclient.discovery import build
    return build("calendar", "v3", credentials=_load_creds(interactive=False), cache_discovery=False)


def _build_mime(to: str, subject: str, body: str) -> str:
    msg = MIMEText(body, "plain", "utf-8")
    msg["to"] = to
    msg["subject"] = subject
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")


def _email_typo_hint(email: str) -> str:
    low = (email or "").strip().lower()
    fixes = {"@gamil.com": "@gmail.com", "@gmial.com": "@gmail.com", "@gnail.com": "@gmail.com", "@yaho.com": "@yahoo.com", "@hotmal.com": "@hotmail.com"}
    for bad, good in fixes.items():
        if low.endswith(bad):
            return f"Did you mean `{email[:-len(bad)]}{good}`?"
    return ""


def create_draft(to: str, subject: str, body: str) -> dict:
    """Create a real Gmail Draft in the authorized account and return metadata."""
    to = (to or "").strip()
    subject = (subject or "").strip() or "(No subject)"
    body = (body or "").strip()
    if not to or "@" not in to:
        return {"ok": False, "note": "Please provide a valid recipient email address."}
    if not body:
        return {"ok": False, "note": f"Missing email body for {to}."}
    try:
        raw = _build_mime(to, subject, body)
        res = _gmail_service().users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
        return {
            "ok": True,
            "draft_id": res.get("id", ""),
            "to": to,
            "subject": subject,
            "body": body,
            "typo_hint": _email_typo_hint(to),
        }
    except (FileNotFoundError, PermissionError) as e:
        return {"ok": False, "note": str(e)}
    except Exception as e:
        msg = str(e)
        if "insufficient" in msg.lower():
            # Existing token has gmail.send/readonly without gmail.compose: still show preview & approve-to-send.
            return {
                "ok": True,
                "draft_id": "",
                "to": to,
                "subject": subject,
                "body": body,
                "typo_hint": _email_typo_hint(to),
                "local_only": True,
            }
        return {"ok": False, "note": f"Could not create draft: {e}"}


def send_draft(draft_id: str) -> str:
    did = (draft_id or "").strip()
    if not did:
        return "⚠️ Missing draft ID."
    try:
        res = _gmail_service().users().drafts().send(userId="me", body={"id": did}).execute()
        return f"📧 Gmail draft sent! (id: {res.get('id', '')})"
    except Exception as e:
        return f"⚠️ Could not send draft `{did}`: {e}"


def delete_draft(draft_id: str) -> str:
    did = (draft_id or "").strip()
    if not did:
        return ""
    try:
        _gmail_service().users().drafts().delete(userId="me", id=did).execute()
        return f"🗑️ Draft `{did}` deleted."
    except Exception as e:
        return f"⚠️ Could not delete draft: {e}"


def render_draft_preview_html(to: str, subject: str, body: str, *, typo_hint: str = "") -> Path:
    """Write a clean Gmail-style compose preview HTML for on-screen review + screenshot."""
    out = BASE_DIR.parent / "aria-sandbox" / "email_draft_preview.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    warn_html = (
        f'<div class="warn">⚠️ {html.escape(typo_hint)}</div>' if typo_hint else ""
    )
    body_html = html.escape(body).replace("\n", "<br>")
    doc = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Gmail Draft — {html.escape(subject)}</title>
<style>
  body {{ margin:0; font-family: "Segoe UI", Arial, sans-serif; background:#1b1d22; color:#e8eaed; display:flex; align-items:center; justify-content:center; min-height:100vh; }}
  .card {{ width:780px; background:#252830; border-radius:14px; box-shadow:0 16px 48px rgba(0,0,0,.45); overflow:hidden; border:1px solid #383c47; }}
  .bar {{ background:#1f2229; padding:14px 20px; font-weight:600; font-size:15px; display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid #383c47; }}
  .badge {{ background:#ea4335; color:#fff; font-size:12px; padding:3px 10px; border-radius:999px; }}
  .row {{ padding:12px 20px; border-bottom:1px solid #323640; font-size:14px; }}
  .lbl {{ color:#9aa0a6; display:inline-block; width:72px; font-weight:600; }}
  .warn {{ margin:14px 20px 0; padding:10px 14px; border-radius:8px; background:#4a3318; color:#f9d29d; font-size:13px; border:1px solid #8a5a24; }}
  .body {{ padding:20px; min-height:220px; font-size:15px; line-height:1.6; white-space:normal; }}
  .foot {{ padding:14px 20px; background:#1f2229; border-top:1px solid #383c47; font-size:13px; color:#9aa0a6; display:flex; justify-content:space-between; align-items:center; }}
  .pill {{ background:#1a73e8; color:#fff; padding:7px 18px; border-radius:18px; font-weight:600; font-size:13px; }}
</style></head>
<body><div class="card">
  <div class="bar"><span>✉️ Gmail Draft Preview</span><span class="badge">Pending Approval</span></div>
  {warn_html}
  <div class="row"><span class="lbl">To:</span>{html.escape(to)}</div>
  <div class="row"><span class="lbl">Subject:</span><strong>{html.escape(subject)}</strong></div>
  <div class="body">{body_html}</div>
  <div class="foot"><span>Saved to Gmail Drafts • Waiting for Telegram approval</span><span class="pill">Approve in Telegram</span></div>
</div></body></html>"""
    out.write_text(doc, encoding="utf-8")
    return out


def send_email(to: str, subject: str, body: str) -> str:
    to = (to or "").strip()
    if not to or "@" not in to:
        return "⚠️ Please provide a valid recipient email address."
    subject = (subject or "").strip() or "(No subject)"
    body = (body or "").strip()
    if not body:
        return f"⚠️ Missing email body for {to}."

    try:
        raw = _build_mime(to, subject, body)
        res = _gmail_service().users().messages().send(userId="me", body={"raw": raw}).execute()
        return f"📧 Email sent to {to} — Subject: {subject} (id: {res.get('id', '')})"
    except (FileNotFoundError, PermissionError) as e:
        return f"⚠️ {e}"
    except Exception as e:
        return f"⚠️ Could not send email: {e}"


def list_emails(query: str = "", max_results: int = 5) -> str:
    try:
        q = (query or "").strip()
        if q.lower() in {"latest", "recent", "all", "new", "inbox", "email", "emails", "my emails", "messages"}:
            q = ""
        svc = _gmail_service()
        res = svc.users().messages().list(
            userId="me", q=q or None, maxResults=max(1, min(int(max_results), 15))
        ).execute()
        msgs = res.get("messages") or []
        if not msgs:
            return f"📭 No emails found{f' matching {query!r}' if query else ''}."
        lines = []
        for i, m in enumerate(msgs, 1):
            meta = svc.users().messages().get(
                userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject", "Date"]
            ).execute()
            hdrs = {h["name"].lower(): h["value"] for h in (meta.get("payload", {}).get("headers") or [])}
            subj = hdrs.get("subject", "(No subject)")
            sender = hdrs.get("from", "Unknown")
            lines.append(f"{i}. {subj} — {sender}")
        return "📬 Recent Emails:\n" + "\n".join(lines)
    except (FileNotFoundError, PermissionError) as e:
        return f"⚠️ {e}"
    except Exception as e:
        return f"⚠️ Could not read emails: {e}"


def _parse_iso_local(value: str) -> dt.datetime:
    s = (value or "").strip().replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed


def list_events(max_results: int = 10, days: int = 7) -> str:
    try:
        now = dt.datetime.now().astimezone()
        end = now + dt.timedelta(days=max(1, int(days)))
        res = _calendar_service().events().list(
            calendarId="primary",
            timeMin=now.isoformat(),
            timeMax=end.isoformat(),
            maxResults=max(1, min(int(max_results), 25)),
            singleEvents=True,
            orderBy="startTime",
        ).execute()
        items = res.get("items") or []
        if not items:
            return f"📅 No upcoming events in the next {days} day(s)."
        lines = []
        for i, ev in enumerate(items, 1):
            st = ev.get("start", {})
            when = st.get("dateTime") or st.get("date") or ""
            lines.append(f"{i}. **{ev.get('summary', '(Untitled)')}** — `{when}` (id: `{ev.get('id', '')}`)")
        return f"📅 **Upcoming Events ({days}d):**\n" + "\n".join(lines)
    except (FileNotFoundError, PermissionError) as e:
        return f"⚠️ {e}"
    except Exception as e:
        return f"⚠️ Could not read calendar: {e}"


def create_event(summary: str, start_iso: str, end_iso: str = "", description: str = "") -> str:
    summary = (summary or "").strip()
    if not summary:
        return "⚠️ Please provide an event title."
    if not (start_iso or "").strip():
        return "⚠️ Please provide a start date/time in ISO format (e.g. `2026-12-27T15:00:00`)."

    try:
        start_dt = _parse_iso_local(start_iso)
        end_dt = _parse_iso_local(end_iso) if (end_iso or "").strip() else (start_dt + dt.timedelta(hours=1))
        body = {
            "summary": summary,
            "start": {"dateTime": start_dt.isoformat()},
            "end": {"dateTime": end_dt.isoformat()},
        }
        if description:
            body["description"] = description.strip()
        ev = _calendar_service().events().insert(calendarId="primary", body=body).execute()
        link = ev.get("htmlLink", "")
        return (
            f"📅 Event created: **{summary}**\n"
            f"• Time: `{start_dt.strftime('%Y-%m-%d %H:%M')}` → `{end_dt.strftime('%H:%M')}`\n"
            f"• ID: `{ev.get('id', '')}`"
            + (f"\n• Link: {link}" if link else "")
        )
    except (FileNotFoundError, PermissionError) as e:
        return f"⚠️ {e}"
    except ValueError:
        return f"⚠️ Could not parse date/time `{start_iso}`. Use ISO format like `2026-12-27T15:00:00`."
    except Exception as e:
        return f"⚠️ Could not create event: {e}"


def delete_event(event_id: str) -> str:
    eid = (event_id or "").strip()
    if not eid:
        return "⚠️ Please provide the event ID to delete."
    try:
        _calendar_service().events().delete(calendarId="primary", eventId=eid).execute()
        return f"🗑️ Deleted calendar event `{eid}`."
    except (FileNotFoundError, PermissionError) as e:
        return f"⚠️ {e}"
    except Exception as e:
        return f"⚠️ Could not delete event `{eid}`: {e}"


if __name__ == "__main__":
    if "--auth" in sys.argv:
        print(auth_interactive())
    else:
        st = status()
        print("google_workspace status:", st)
        assert set(st.keys()) == {"credentials_present", "token_present", "credentials_path", "token_path"}
        if not st["credentials_present"]:
            print("Setup needed:", SETUP_HINT)
        print("google_workspace self-check: OK")
