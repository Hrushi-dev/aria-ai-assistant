// Google Workspace (Gmail & Google Calendar) service for Aria AI Assistant.
// Uses client-obtained OAuth Bearer tokens (never server-side OAuth redirect flows).

export const WORKSPACE_SCOPES = [
  'https://www.googleapis.com/auth/gmail.send',
  'https://www.googleapis.com/auth/calendar.events',
] as const;

export interface WorkspaceSessionInfo {
  connected: boolean;
  email: string | null;
  displayName: string | null;
  connectedAt: string | null;
}

export interface GmailPayload {
  to: string;
  subject: string;
  body: string;
}

export interface CalendarEventPayload {
  summary: string;
  description?: string;
  startIso: string;
  endIso: string;
  timeZone?: string;
}

export interface CalendarEventItem {
  id: string;
  summary: string;
  start: string;
  end: string;
  htmlLink?: string;
  description?: string;
}

// Transient in-memory session cache (never persisted to disk or localStorage).
// Enables Telegram commands to use the signed-in user's active Google session until sign-out or expiry.
let activeToken: string | null = null;
let activeEmail: string | null = null;
let activeDisplayName: string | null = null;
let connectedAt: string | null = null;

export function setActiveWorkspaceSession(token: string | null, email?: string | null, displayName?: string | null) {
  if (!token) {
    activeToken = null;
    activeEmail = null;
    activeDisplayName = null;
    connectedAt = null;
    return;
  }
  activeToken = token.trim();
  activeEmail = email ? String(email).trim() : activeEmail;
  activeDisplayName = displayName ? String(displayName).trim() : activeDisplayName;
  connectedAt = new Date().toISOString();
}

export function clearActiveWorkspaceSession() {
  activeToken = null;
  activeEmail = null;
  activeDisplayName = null;
  connectedAt = null;
}

export function getActiveWorkspaceToken(headerToken?: string | null): string | null {
  const cleaned = (headerToken || '').replace(/^Bearer\s+/i, '').trim();
  if (cleaned) return cleaned;
  return activeToken;
}

export function getWorkspaceStatus(): WorkspaceSessionInfo {
  return {
    connected: Boolean(activeToken),
    email: activeEmail,
    displayName: activeDisplayName,
    connectedAt,
  };
}

function encodeBase64Url(input: string): string {
  return Buffer.from(input, 'utf8')
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');
}

function sanitizeHeaderValue(val: string): string {
  return String(val || '').replace(/[\r\n]+/g, ' ').trim();
}

export async function sendGmailMessage(
  accessToken: string,
  payload: GmailPayload
): Promise<{ ok: boolean; id?: string; message: string; status: number }> {
  const to = sanitizeHeaderValue(payload.to);
  const subject = sanitizeHeaderValue(payload.subject || 'Message from Aria');
  const body = String(payload.body || '').trim();

  if (!to || !to.includes('@')) {
    return { ok: false, message: 'Please provide a valid recipient email address.', status: 400 };
  }

  const mimeLines = [
    `To: ${to}`,
    `Subject: ${subject}`,
    'MIME-Version: 1.0',
    'Content-Type: text/plain; charset="UTF-8"',
    '',
    body || '(No body)',
  ];
  const raw = encodeBase64Url(mimeLines.join('\r\n'));

  const res = await fetch('https://gmail.googleapis.com/gmail/v1/users/me/messages/send', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${accessToken}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ raw }),
    signal: AbortSignal.timeout(20_000),
  });

  if (res.status === 401) {
    clearActiveWorkspaceSession();
    return { ok: false, message: 'Google session expired. Please sign in with Google again.', status: 401 };
  }

  const data = (await res.json().catch(() => ({}))) as { id?: string; error?: { message?: string } };
  if (!res.ok) {
    return {
      ok: false,
      message: data.error?.message || `Gmail API error (HTTP ${res.status})`,
      status: res.status,
    };
  }

  return {
    ok: true,
    id: data.id,
    message: `📧 Gmail sent to ${to} (Subject: "${subject}")`,
    status: 200,
  };
}

export function parseNaturalEventWindow(timeHint?: string | null): { startIso: string; endIso: string; label: string } {
  const now = new Date();
  const hint = (timeHint || '').trim().toLowerCase();
  let start = new Date(now.getTime() + 60 * 60 * 1000); // default: 1 hour from now
  start.setSeconds(0, 0);

  // "in X minutes / hours"
  const inMatch = hint.match(/\bin\s+(\d+)\s*(min|minute|minutes|hr|hour|hours)\b/);
  if (inMatch) {
    const qty = Number(inMatch[1]);
    const unit = inMatch[2];
    const ms = unit.startsWith('h') ? qty * 60 * 60 * 1000 : qty * 60 * 1000;
    start = new Date(now.getTime() + ms);
    start.setSeconds(0, 0);
  } else if (hint) {
    const base = new Date(now);
    if (hint.includes('tomorrow')) {
      base.setDate(base.getDate() + 1);
    }
    const timeMatch = hint.match(/(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b/);
    if (timeMatch) {
      let hours = Number(timeMatch[1]);
      const mins = Number(timeMatch[2] || '0');
      const meridiem = timeMatch[3];
      if (meridiem === 'pm' && hours < 12) hours += 12;
      if (meridiem === 'am' && hours === 12) hours = 0;
      if (hours >= 0 && hours <= 23 && mins >= 0 && mins <= 59) {
        base.setHours(hours, mins, 0, 0);
        if (!hint.includes('tomorrow') && base.getTime() < now.getTime() - 60_000) {
          base.setDate(base.getDate() + 1);
        }
        start = base;
      }
    } else {
      const parsed = Date.parse(hint);
      if (!Number.isNaN(parsed)) {
        start = new Date(parsed);
      }
    }
  }

  const end = new Date(start.getTime() + 30 * 60 * 1000);
  return {
    startIso: start.toISOString(),
    endIso: end.toISOString(),
    label: start.toLocaleString('en-US', {
      weekday: 'short',
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
    }),
  };
}

export async function createCalendarEvent(
  accessToken: string,
  payload: CalendarEventPayload
): Promise<{ ok: boolean; event?: CalendarEventItem; message: string; status: number }> {
  const summary = String(payload.summary || '').trim();
  if (!summary) {
    return { ok: false, message: 'Event title is required.', status: 400 };
  }

  const body = {
    summary,
    description: payload.description || 'Added by Aria AI Assistant',
    start: {
      dateTime: payload.startIso,
      ...(payload.timeZone ? { timeZone: payload.timeZone } : {}),
    },
    end: {
      dateTime: payload.endIso,
      ...(payload.timeZone ? { timeZone: payload.timeZone } : {}),
    },
    reminders: {
      useDefault: false,
      overrides: [{ method: 'popup', minutes: 10 }],
    },
  };

  const res = await fetch('https://www.googleapis.com/calendar/v3/calendars/primary/events', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${accessToken}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(20_000),
  });

  if (res.status === 401) {
    clearActiveWorkspaceSession();
    return { ok: false, message: 'Google session expired. Please sign in with Google again.', status: 401 };
  }

  const data = (await res.json().catch(() => ({}))) as {
    id?: string;
    summary?: string;
    htmlLink?: string;
    start?: { dateTime?: string; date?: string };
    end?: { dateTime?: string; date?: string };
    error?: { message?: string };
  };

  if (!res.ok) {
    return {
      ok: false,
      message: data.error?.message || `Google Calendar API error (HTTP ${res.status})`,
      status: res.status,
    };
  }

  const startStr = data.start?.dateTime || data.start?.date || payload.startIso;
  const endStr = data.end?.dateTime || data.end?.date || payload.endIso;
  return {
    ok: true,
    event: {
      id: data.id || '',
      summary: data.summary || summary,
      start: startStr,
      end: endStr,
      htmlLink: data.htmlLink,
    },
    message: `📅 Added to Google Calendar: "${data.summary || summary}" (${new Date(startStr).toLocaleString()})`,
    status: 200,
  };
}

export async function listUpcomingCalendarEvents(
  accessToken: string,
  maxResults = 10
): Promise<{ ok: boolean; events: CalendarEventItem[]; message: string; status: number }> {
  const timeMin = encodeURIComponent(new Date().toISOString());
  const url = `https://www.googleapis.com/calendar/v3/calendars/primary/events?timeMin=${timeMin}&singleEvents=true&orderBy=startTime&maxResults=${maxResults}`;

  const res = await fetch(url, {
    headers: { Authorization: `Bearer ${accessToken}` },
    signal: AbortSignal.timeout(15_000),
  });

  if (res.status === 401) {
    clearActiveWorkspaceSession();
    return { ok: false, events: [], message: 'Google session expired. Please sign in with Google again.', status: 401 };
  }

  const data = (await res.json().catch(() => ({}))) as {
    items?: Array<{
      id?: string;
      summary?: string;
      description?: string;
      htmlLink?: string;
      start?: { dateTime?: string; date?: string };
      end?: { dateTime?: string; date?: string };
    }>;
    error?: { message?: string };
  };

  if (!res.ok) {
    return {
      ok: false,
      events: [],
      message: data.error?.message || `Calendar API error (HTTP ${res.status})`,
      status: res.status,
    };
  }

  const events: CalendarEventItem[] = (data.items || []).map((item) => ({
    id: item.id || '',
    summary: item.summary || '(Untitled Event)',
    start: item.start?.dateTime || item.start?.date || '',
    end: item.end?.dateTime || item.end?.date || '',
    htmlLink: item.htmlLink,
    description: item.description,
  }));

  return {
    ok: true,
    events,
    message: events.length
      ? '📅 Upcoming Google Calendar Events:\n' +
        events
          .map((e) => `• ${e.summary} — ${e.start ? new Date(e.start).toLocaleString() : 'All day'}`)
          .join('\n')
      : '📅 No upcoming events on your Google Calendar.',
    status: 200,
  };
}

export async function deleteCalendarEvent(
  accessToken: string,
  eventId: string
): Promise<{ ok: boolean; message: string; status: number }> {
  const res = await fetch(
    `https://www.googleapis.com/calendar/v3/calendars/primary/events/${encodeURIComponent(eventId)}`,
    {
      method: 'DELETE',
      headers: { Authorization: `Bearer ${accessToken}` },
      signal: AbortSignal.timeout(15_000),
    }
  );

  if (res.status === 401) {
    clearActiveWorkspaceSession();
    return { ok: false, message: 'Google session expired. Please sign in with Google again.', status: 401 };
  }
  if (!res.ok && res.status !== 204) {
    return { ok: false, message: `Failed to delete calendar event (HTTP ${res.status})`, status: res.status };
  }
  return { ok: true, message: '🗑️ Calendar event deleted.', status: 200 };
}
