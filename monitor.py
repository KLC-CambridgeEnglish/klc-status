#!/usr/bin/env python3
"""KLC outside-in status monitor.

Runs about every 5 minutes on GitHub Actions, i.e. OUTSIDE the KLC production server, so it can
report when that server is unreachable. It:
  1. checks that each KLC service answers with what that service normally returns
     (a Traefik "404 page not found", a 502/503, a certificate error or a timeout all count as DOWN);
  2. checks how many days are left on each HTTPS certificate;
  3. writes site/status.json (read by https://status.klc.lk) when anything changes and at least
     once an hour, so readers can tell the data is fresh;
  4. opens a GitHub issue when something goes down (GitHub emails the repository owner),
     comments on it every hour while it stays down, and closes it after two healthy runs in a row.

A second opinion before "nothing answers" (2026-11-25). One run looks from ONE place on the internet. Twice
(24 and 25 Nov 2026) that place could not open a connection to the KLC server for a few minutes while the
server was answering everybody else (its own access log shows visitors served in those very minutes), and the
owner was emailed "all KLC systems not answering" about a server that was fine. So when a run gets no answer
at all from any KLC address, it records nothing and asks the workflow for a second opinion: the same check
again from another machine at another address (SECOND_OPINION=true). Only what that second place sees is
recorded and emailed. An answer of any kind, even an error page, proves the road to the server works, so
those failures are recorded at once, as before.

The status page must never depend on GitHub's issue API: every API call is best-effort.
Only Python's standard library is used. Nothing secret is stored here; GITHUB_TOKEN is the
short-lived token GitHub gives each run.
"""
import datetime as dt
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site", "status.json")
USER_AGENT = "KLC-Status-Monitor/1.0 (+https://status.klc.lk)"
TIMEOUT = 20            # seconds per request
RETRIES = 2             # extra attempts for a failed check, so one blip is not an outage
RETRY_WAIT = 20         # seconds between attempts
CERT_WARN_DAYS = 14     # certificates renew ~30 days before expiry; under 14 means renewal is failing
REMIND_MINUTES = 60     # while something is down, add a reminder to the issue this often
CHANGE_NOTE_MINUTES = 15  # at most one "what is down changed" comment per this many minutes
CLOSE_AFTER_OK_RUNS = 2   # healthy runs in a row before an outage issue is closed (stops flapping)
COLOMBO = dt.timezone(dt.timedelta(hours=5, minutes=30))

# Each check: (url, expected HTTP status, text the body must contain).
# The APIs have no public health route yet, so they are checked with a path that does not exist:
# the app's own JSON reply ("message":"Cannot GET ...") proves the app itself answered, while
# Traefik alone would say "404 page not found". This proves the app is up, not that every feature
# works; replace with /health once the APIs have one.
SOMS_API = ("https://api.klc.lk/zz-status-probe", 404, '"message":"Cannot GET /zz-status-probe"')
SERVICES = [
    {"id": "soms", "name": "SOMS (staff)", "checks": [
        ("https://soms.klc.lk/login", 200, "<title>KLC SOMS</title>"), SOMS_API]},
    {"id": "parent", "name": "Parent Portal", "checks": [
        ("https://parent.klc.lk/", 200, "<title>KLC Parent Portal</title>"), SOMS_API]},
    {"id": "teacher", "name": "Teacher Portal", "checks": [
        ("https://teacher.klc.lk/", 200, "<title>KLC SOMS</title>"), SOMS_API]},
    {"id": "finance", "name": "Finance Portal", "checks": [
        ("https://finance.klc.lk/", 200, "<title>KLC SOMS</title>"),
        ("https://finance-api.klc.lk/api/v1/zz-status-probe", 404, '"message":"Cannot GET /api/v1/zz-status-probe"')]},
    {"id": "hr", "name": "HR", "checks": [
        ("https://hr.klc.lk/", 200, "<title>Careers at KLC"),  # public careers site (12-09); title start only — the 12-12 SEO redesign changed the rest
        ("https://hr.klc.lk/dashboard", 200, "<title>KLC HR Portal</title>"),     # staff HR system
        ("https://hr-api.klc.lk/api/zz-status-probe", 404, '"message":"Cannot GET /api/zz-status-probe"')]},
    {"id": "call", "name": "Call Centre", "checks": [
        ("https://call.klc.lk/", 200, "<title>KLC &amp; CC Communication</title>"),
        # this health route also reports the shared database, so it doubles as a database-down check
        ("https://call-api.klc.lk/api/v1/health", 200, '"db":"connected"')]},
    {"id": "reports", "name": "Academic Reports", "checks": [
        ("https://report.klc.lk/", 200, "<title>KLC Academic Reports</title>")]},
    {"id": "website", "name": "Website", "checks": [
        ("https://www.klc.lk/", 200, "<title>KLC Cambridge English")]},
    {"id": "studio", "name": "Studio (teaching videos)", "checks": [
        # the public sign-in page proves the frontend answers; /api/health is the API's real health
        # route: "ok" only when it reaches both its own database and SOMS (a 200 "degraded" means it
        # cannot check sign-ins, so it counts as down here)
        ("https://studio.cambridgecouncil.lk/signed-out", 200, "<title>Signed out"),
        ("https://studio.cambridgecouncil.lk/api/health", 200, '"status":"ok"')]},
    {"id": "teachers", "name": "TKT Teacher Portal", "checks": [
        # the public home page proves the frontend answers; /api/health is the API's real health route ("db":true only
        # when it reaches its own database). Security audit S9, 2026-10-31.
        ("https://teachers.cambridgecouncil.lk/", 200, "Cambridge Council</title>"),
        ("https://teachers.cambridgecouncil.lk/api/health", 200, '"db":true')]},
    {"id": "whatsapp", "name": "Daily WhatsApp message (News Competition)", "checks": [
        # OK or PROBLEM only (no reason, name or number). PROBLEM = the WhatsApp link has been down for 10 minutes, or
        # today's message failed, is late or reached nobody. The reason: SOMS > Competitions > News Competition. 2026-12-26.
        ("https://api.klc.lk/news-quiz/public/message-health", 200, '"state":"OK"')]},
]
# A site outside KLC: if this also fails, the problem is the runner's own network, not KLC.
CONTROL = ("https://www.githubstatus.com/", 200, "GitHub")

# Written by the nightly backup on the server (no secrets: times, sizes, free disk space).
BACKUP_HEARTBEAT = "https://call.klc.lk/downloads/backup-heartbeat.json"
BACKUP_MAX_AGE_HOURS = 30
DISK_MIN_FREE_PCT = 15
# Written by the monthly restore drill (restores the newest Drive backup into a throw-away database).
RESTORE_DRILL = "https://call.klc.lk/downloads/restore-drill.json"
RESTORE_DRILL_MAX_AGE_DAYS = 35
# SOMS automatic assessment reminders: the public health route answers only fixed words and times (no names,
# numbers, counts or reasons). A SYSTEM hold means the automatic sender stopped after repeated failed sends.
REMINDER_HEALTH = os.environ.get("REMINDER_HEALTH_URL", "https://api.klc.lk/public/assessment-reminders/health")
REMINDER_REMIND_HOURS = 24

CERT_HOSTS = ["soms.klc.lk", "parent.klc.lk", "teacher.klc.lk", "finance.klc.lk", "api.klc.lk",
              "finance-api.klc.lk", "hr.klc.lk", "hr-api.klc.lk", "call.klc.lk", "call-api.klc.lk",
              "report.klc.lk", "www.klc.lk", "studio.cambridgecouncil.lk", "teachers.cambridgecouncil.lk"]

# Written every 5 minutes by the TKT Teacher Portal watch on the server (/opt/klc-watch/teach-watch.sh, security audit S8):
# a verdict in words (server errors, bursts of refused sign-ins), no names or counts.
TEACH_WATCH = "https://call.klc.lk/downloads/teach-watch.json"
TEACH_WATCH_MAX_AGE_MINUTES = 30


def now_utc():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def parse_iso(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def colombo(t):
    return t.astimezone(COLOMBO).strftime("%d %b %Y, %I:%M %p") + " Sri Lanka time"


def when(s, missing="never"):
    """A time read from a server file (UTC, e.g. 2026-11-22T21:42:49Z) as Sri Lanka time for the alert text.
    The nightly backup runs at 21:00 UTC, which is 02:30 AM the NEXT day in Sri Lanka, so the raw value
    showed the wrong day to the reader."""
    t = parse_iso(s) if isinstance(s, str) and s else None
    if not t:
        return missing
    if not t.tzinfo:
        t = t.replace(tzinfo=dt.timezone.utc)
    return colombo(t)


def safe(s):
    """Network text going into a public issue: keep it plain and inside a code span
    (no @mentions, links, images or HTML can render)."""
    return "`" + re.sub(r"[^\w .,:;/()'=+\-]", "?", str(s))[:200] + "`"


def fetch(url):
    """Return (status, body_text, error_text)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read(400_000).decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read(400_000).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return e.code, body, ""
    except Exception as e:  # noqa: BLE001 - timeouts, refused connections, TLS errors
        return 0, "", f"{type(e).__name__}: {e}"


def check_once(url, want_status, want_text):
    """Return (ok, detail, answered). answered is False only when nothing came back at all (a timeout, a
    refused connection, a certificate or name-lookup failure): then the fault may be on the road between
    this runner and the server rather than in the server."""
    status, body, err = fetch(url)
    if err:
        return False, err, False
    if status != want_status:
        return False, f"HTTP {status} (expected {want_status})", True
    if want_text not in body:
        return False, f"HTTP {status} but the expected page content was missing", True
    return True, f"HTTP {status}", True


def check(url, want_status, want_text):
    ok, detail, answered = check_once(url, want_status, want_text)
    for _ in range(RETRIES):
        if ok:
            break
        time.sleep(RETRY_WAIT)
        ok, detail, answered = check_once(url, want_status, want_text)
    return ok, detail, answered


def needs_second_opinion(any_down, klc_answered, control_ok):
    """True when what this one runner saw cannot be trusted on its own: something looks down AND either not
    one KLC address answered it at all, or the control site outside KLC did not answer it either. Both mean
    "this runner may simply be unable to reach the server", which only a look from another place can settle."""
    return bool(any_down) and (not klc_answered or not control_ok)


# Third opinion (2026-12-14, issues #25 and #26): both GitHub runners are in the same cloud, so a broken road from that
# cloud to the server reached both of them, while the server kept serving everyone else. When the second runner ALSO
# gets no answer from any KLC address, ask check-host.net's machines in other countries (outside GitHub's cloud). If
# most of them reach KLC, KLC is up and nothing is recorded. If check-host cannot be asked, the alert goes out as before.
THIRD_OPINION_URLS = ["https://soms.klc.lk/login", "https://www.klc.lk/"]
THIRD_OPINION_NODES = 4
THIRD_OPINION_API = "https://check-host.net"


def _json_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8", "replace"))


def third_opinion(urls=None, get=_json_get, wait=time.sleep):
    """Ask check-host.net's machines to open each KLC address. Returns (reached, asked, detail): how many of their
    answers were a working page (HTTP 2xx/3xx), out of how many came back. (0, 0, why) when it could not be asked."""
    reached = asked = 0
    try:
        ids = [get(f"{THIRD_OPINION_API}/check-http?host={u}&max_nodes={THIRD_OPINION_NODES}")["request_id"]
               for u in (urls or THIRD_OPINION_URLS)]
        results = {}
        for _ in range(6):                      # the machines answer within a few seconds; give them up to ~30 s
            wait(5)
            results = {i: get(f"{THIRD_OPINION_API}/check-result/{i}") for i in ids}
            if all(r and all(v is not None for v in r.values()) for r in results.values()):
                break
        for r in results.values():
            for v in (r or {}).values():
                if not v or not isinstance(v, list) or not v[0]:
                    continue
                first = v[0]
                if not isinstance(first, list):
                    continue
                asked += 1
                code = str(first[3]) if len(first) > 3 else ""
                if first[0] == 1 and code[:1] in ("2", "3"):
                    reached += 1
    except Exception as e:  # noqa: BLE001 - any failure here only means "no third opinion"
        return 0, 0, f"check-host.net could not be asked ({e.__class__.__name__})"
    return reached, asked, f"{reached} of {asked} check-host.net answers from other countries reached KLC"


def third_opinion_says_up(reached, asked):
    """KLC counts as up when at least 2 answers came back and most of them reached it."""
    return asked >= 2 and reached * 2 > asked


def set_outputs(**values):
    """Hand values to the workflow (later steps and jobs read them). Does nothing outside GitHub Actions."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("".join(f"{k}={v}\n" for k, v in values.items()))


def cert_days_left(host):
    """Days until the certificate expires, or None if it could not be read (that host's own
    service check already reports invalid or unreachable certificates)."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                not_after = tls.getpeercert()["notAfter"]
        expires = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), dt.timezone.utc)
        return (expires - now_utc()).days
    except Exception:  # noqa: BLE001
        return None


def gh_api(method, path, payload=None):
    """Best-effort GitHub API call. Returns the parsed reply, or None on any failure.
    Without a token (local dry run) it only prints what it would do and returns None."""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print(f"[dry-run] would call GitHub API: {method} {path}")
        return None
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": USER_AGENT, "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        print(f"::warning::GitHub API {method} {path} failed: {type(e).__name__}: {e}")
        return None


def open_issue_numbers(label):
    found = gh_api("GET", f"/issues?state=open&labels={label}&per_page=20")
    return [i["number"] for i in found if "pull_request" not in i] if isinstance(found, list) else []


def create_issue(title, body, label):
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    payload = {"title": title, "body": body, "labels": [label]}
    if owner:
        payload["assignees"] = [owner]   # makes the owner a participant: the most reliably emailed case
    issue = gh_api("POST", "/issues", payload)
    return issue.get("number") if isinstance(issue, dict) else None


def ensure_label(name, color, description):
    """Best-effort: create a label the monitor needs (the run's token may manage issues). An existing label
    answers 422, which gh_api reports as a warning and which changes nothing."""
    return gh_api("POST", "/labels", {"name": name, "color": color, "description": description}) is not None


def comment(number, body):
    return gh_api("POST", f"/issues/{number}/comments", {"body": body}) is not None


def close(number, body):
    comment(number, body)
    return gh_api("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"}) is not None


def load_previous():
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except OSError:
        return {}
    except ValueError:
        print("::error::site/status.json is not valid JSON; starting from a clean state")
        return {}


def send_test_alert():
    """Manual check that alert emails reach the owner: opens and closes a clearly labelled test issue."""
    t = now_utc()
    number = create_issue("Test alert from the KLC status monitor (no action needed)",
                          f"This is a test sent at {colombo(t)} to confirm that alert emails reach you. "
                          "If you received this email, real alerts will reach you too.", "test")
    if number:
        close(number, "Test finished. This issue is closed automatically.")
    print(f"test alert issue: {number}")
    return 0 if number else 1


REMINDER_STATES = {"OK", "SYSTEM_HOLD", "ADMIN_HOLD", "PAUSED", "OFF", "UNKNOWN"}


def reminder_warnings(status, body, err, soms_api_down):
    """The SOMS automatic reminders' health, from its public route. Returns (warnings, verdict):
    HELD (a system hold: open / keep the issue), OK (healthy: counts towards closing it), NOT_DEPLOYED
    (the route does not exist yet: silent), UNREADABLE (anything else: a log warning only, no issue).
    Only the known keys are read and their values checked against fixed enums; nothing else from the
    body is ever printed or written into an issue."""
    if err or status != 200:
        if status == 404 and '"message":"Cannot GET' in (body or ""):
            return [], "NOT_DEPLOYED"
        if soms_api_down:
            return [], "UNREADABLE"   # the outage issue already covers a SOMS API that does not answer
        return [f"the reminder health check could not be read (HTTP {status or 'no answer'})"], "UNREADABLE"
    try:
        doc = json.loads(body)
    except ValueError:
        return ["the reminder health check did not answer JSON"], "UNREADABLE"
    if not isinstance(doc, dict) or doc.get("service") != "assessment-reminders" or doc.get("state") not in REMINDER_STATES:
        return ["the reminder health check answered something unexpected"], "UNREADABLE"
    hold = doc.get("systemHold")
    if hold is True:
        since = parse_iso(doc.get("heldSince")) if isinstance(doc.get("heldSince"), str) else None
        held = colombo(since) if since and since.tzinfo else "an unknown time"
        return [f"automatic assessment reminders are on a system hold after repeated failed sends (since {held})"], "HELD"
    if hold is False:
        return [], "OK"
    return ["the reminder health check could not tell whether there is a system hold"], "UNREADABLE"


def reminder_issue_step(verdict, warnings, issue_no, last_note, ok_streak, t):
    """One run of the reminders issue. Returns (issue_no, last_note, ok_streak). HELD opens the issue (or finds
    the open one) and comments at most once a day; OK counts towards closing it after CLOSE_AFTER_OK_RUNS runs
    in a row; NOT_DEPLOYED and UNREADABLE neither close nor reopen it and leave the count as it is."""
    if verdict == "HELD":
        ok_streak = 0
        text = "\n".join("- " + safe(w) for w in warnings)
        if not issue_no:
            existing = open_issue_numbers("reminders")
            issue_no = existing[0] if existing else None
        if not issue_no:
            ensure_label("reminders", "b60205", "SOMS automatic reminders are on a system hold (opened by the monitor)")
            issue_no = create_issue(
                "SOMS automatic reminders are on a system hold",
                f"Found by the outside monitor at {colombo(t)}.\n\n{text}\n\n"
                "Review the failed reminders in SOMS \u2192 Reminder Automation (sign-in required), then press Resume.",
                "reminders")
            if issue_no:
                last_note = t
        elif not last_note or (t - last_note).total_seconds() >= REMINDER_REMIND_HOURS * 3600:
            if comment(issue_no, f"Still on a system hold at {colombo(t)}:\n\n{text}"):
                last_note = t
    elif verdict == "OK" and issue_no:
        ok_streak += 1
        if ok_streak >= CLOSE_AFTER_OK_RUNS:
            if close(issue_no, f"Automatic reminders are no longer on a system hold at {colombo(t)}."):
                issue_no, last_note, ok_streak = None, None, 0
    elif verdict == "OK":
        ok_streak = 0
    return issue_no, last_note, ok_streak


def main():
    if os.environ.get("TEST_ALERT") == "true":
        return send_test_alert()
    second_opinion = os.environ.get("SECOND_OPINION") == "true"   # this run IS the look from another place
    t = now_utc()
    prev = load_previous()
    internal = prev.get("_monitor", {}) if isinstance(prev.get("_monitor"), dict) else {}

    # 1. service checks, run in parallel (a check shared by several services is fetched once)
    unique = sorted({c for svc in SERVICES for c in svc["checks"]} | {CONTROL})
    with ThreadPoolExecutor(max_workers=len(unique)) as pool:
        cache = dict(zip(unique, pool.map(lambda c: check(*c), unique)))
    results = []
    for svc in SERVICES:
        problems = [f"{c[0]}: {cache[c][1]}" for c in svc["checks"] if not cache[c][0]]
        results.append({"id": svc["id"], "name": svc["name"], "ok": not problems, "problems": problems})
    down = [r for r in results if not r["ok"]]

    for r in results:
        print(("OK   " if r["ok"] else "DOWN ") + r["name"] + "".join("\n       " + p for p in r["problems"]))

    # 1b. Is this runner's view enough? If not one KLC address answered it (or the control site did not
    # either), record nothing and let another runner look. TEST_SECOND_OPINION=true forces that path by hand
    # (gh workflow run monitor.yml -f test_second_opinion=true) to prove the second look works end to end.
    klc_answered = any(cache[c][2] for c in unique if c != CONTROL)
    control_ok = cache[CONTROL][0]
    forced = os.environ.get("TEST_SECOND_OPINION") == "true"
    if not second_opinion and (forced or needs_second_opinion(down, klc_answered, control_ok)):
        why = ("this is a manual test of the second look" if forced else
               "no KLC address answered this runner" if not klc_answered else
               f"the control site did not answer this runner ({cache[CONTROL][1]})")
        print(f"::notice::Second opinion needed: {why}. Nothing is recorded by this run; "
              "another runner at another address checks again now.")
        set_outputs(second_opinion="true", written="false", deploy="false")
        return 0
    if down and not control_ok:
        print(f"::warning::The monitor's own network looks broken ({cache[CONTROL][1]}); nothing recorded this run.")
        return 0
    if second_opinion and down and not klc_answered:
        reached, asked, detail = third_opinion()
        print(f"Third opinion: {detail}.")
        if third_opinion_says_up(reached, asked):
            print("::notice::Neither GitHub runner could reach KLC, but machines in other countries can: the problem is "
                  "on the road between GitHub's cloud and the server, not KLC. Nothing is recorded and no alert is sent.")
            set_outputs(written="false", deploy="false", third_opinion="up")
            return 0
    if second_opinion:
        print("Second opinion: " + ("this runner also sees a problem; it is recorded." if down else
                                    "everything answers from here, so KLC is fine. What the first runner saw was on "
                                    "its own road to the server (or this was a manual test)."))

    state = "operational" if not down else ("outage" if len(down) == len(results) else "partial")
    down_ids = sorted(r["id"] for r in down)
    prev_down_ids = sorted(s.get("id") for s in prev.get("services", []) if not s.get("ok", True))
    changed = state != prev.get("state") or down_ids != prev_down_ids

    # 2. certificates close to expiry. When not one KLC address answered (already seen from two places), the
    # certificates and the server's own files below cannot be read either. Do not wait 20 seconds for each of
    # them: the outage alert must not be held up. (They then count as "could not be read", exactly as a
    # failed read always has: no certificate, backup, portal-watch or reminder warning comes from it.)
    if klc_answered:
        with ThreadPoolExecutor(max_workers=len(CERT_HOSTS)) as pool:
            days_left = dict(zip(CERT_HOSTS, pool.map(cert_days_left, CERT_HOSTS)))
        read = fetch
    else:
        days_left = {h: None for h in CERT_HOSTS}

        def read(url):
            return 0, "", "not tried: no KLC address answered"
    cert_warnings = [f"{h}: certificate expires in {d} days" for h, d in days_left.items()
                     if d is not None and d < CERT_WARN_DAYS]
    for w in cert_warnings:
        print("CERT " + w)

    # 2b. nightly backup and disk space, from the heartbeat the backup job publishes
    backup_warnings = []
    hb_status, hb_body, hb_err = read(BACKUP_HEARTBEAT)
    if hb_status == 200:
        try:
            hb = json.loads(hb_body)
            last = parse_iso(hb.get("last_success", ""))
            if hb.get("ok") is not True:
                backup_warnings.append(f"the last backup run at {when(hb.get('last_attempt'), '?')} had {hb.get('errors', '?')} error(s)")
            if not last or (t - last).total_seconds() > BACKUP_MAX_AGE_HOURS * 3600:
                backup_warnings.append(f"no successful backup for over {BACKUP_MAX_AGE_HOURS} hours (last: {when(hb.get('last_success'))})")
            if int(hb.get("disk_free_pct", 100)) < DISK_MIN_FREE_PCT:
                backup_warnings.append(f"the server disk is almost full ({hb.get('disk_free_pct')}% free)")
        except (ValueError, TypeError):
            backup_warnings.append("the backup heartbeat file could not be read")
    elif klc_answered and not any("call.klc.lk" in p for r in down for p in r["problems"]):
        backup_warnings.append(f"the backup heartbeat is missing (HTTP {hb_status or hb_err})")
    dr_status, dr_body, _ = read(RESTORE_DRILL)
    if dr_status == 200:
        try:
            dr = json.loads(dr_body)
            drill_at = parse_iso(dr.get("drill_at", ""))
            if dr.get("ok") is not True:
                backup_warnings.append(f"the restore drill on {when(dr.get('drill_at'), '?')} failed ({dr.get('errors', '?')} error(s))")
            if not drill_at or (t - drill_at).days > RESTORE_DRILL_MAX_AGE_DAYS:
                backup_warnings.append(f"no restore drill for over {RESTORE_DRILL_MAX_AGE_DAYS} days (last: {when(dr.get('drill_at'))})")
        except (ValueError, TypeError):
            backup_warnings.append("the restore drill result could not be read")
    elif klc_answered and not any("call.klc.lk" in p for r in down for p in r["problems"]):
        backup_warnings.append(f"the restore drill result is missing (HTTP {dr_status})")
    for w in backup_warnings:
        print("BACKUP " + w)

    # 2b2. the TKT Teacher Portal's own watch: server errors and refused sign-ins in the last hour
    teach_warnings = []
    tw_status, tw_body, tw_err = read(TEACH_WATCH)
    if tw_status == 200:
        try:
            tw = json.loads(tw_body)
            checked = parse_iso(tw.get("checked_at", ""))
            if tw.get("ok") is not True:
                teach_warnings += [str(a) for a in tw.get("alerts", [])] or ["the portal watch reported a problem"]
            if not checked or (t - checked).total_seconds() > TEACH_WATCH_MAX_AGE_MINUTES * 60:
                teach_warnings.append(f"the portal watch has not run for over {TEACH_WATCH_MAX_AGE_MINUTES} minutes "
                                      f"(last: {when(tw.get('checked_at'))})")
        except (ValueError, TypeError, AttributeError):
            teach_warnings.append("the portal watch result could not be read")
    elif klc_answered and not any("call.klc.lk" in p for r in down for p in r["problems"]):
        teach_warnings.append(f"the portal watch result is missing (HTTP {tw_status or tw_err})")
    for w in teach_warnings:
        print("TEACHERS " + w)

    # 2c. SOMS automatic assessment reminders: a system hold after repeated failed sends
    soms_api_down = not cache[SOMS_API][0]
    rm_status, rm_body, rm_err = read(REMINDER_HEALTH)
    reminder_warns, reminder_verdict = reminder_warnings(rm_status, rm_body, rm_err, soms_api_down)
    if reminder_verdict == "UNREADABLE":
        for w in reminder_warns:
            print("::warning::REMINDERS " + w)
    else:
        print(f"REMINDERS {reminder_verdict}" + "".join(" - " + w for w in reminder_warns))
    print(f"state={state} changed={changed}")

    # 3. outage issue (best-effort; GitHub emails the owner about new issues and comments)
    names = ", ".join(r["name"] for r in down)
    details = "\n".join(f"- **{r['name']}**: " + "; ".join(safe(p) for p in r["problems"]) for r in down)
    issue_no = internal.get("incident_issue")
    last_note = parse_iso(internal.get("incident_last_notice", ""))
    ok_streak = internal.get("ok_streak", 0) + 1 if state == "operational" else 0
    if state != "operational":
        if not issue_no:
            existing = open_issue_numbers("outage")
            issue_no = existing[0] if existing else None
        if not issue_no:
            seen_twice = " (checked from two separate monitor locations)" if second_opinion else ""
            issue_no = create_issue(
                f"KLC systems not answering: {names}",
                f"Detected by the outside monitor at {colombo(t)}{seen_twice}.\n\n{details}\n\n"
                "This issue closes itself when everything answers again. Status page: https://status.klc.lk",
                "outage")
            if issue_no:
                last_note = t
        else:
            mins = (t - last_note).total_seconds() / 60 if last_note else 1e9
            if (changed and mins >= CHANGE_NOTE_MINUTES) or mins >= REMIND_MINUTES:
                if comment(issue_no, f"Still not answering at {colombo(t)}: {names}.\n\n{details}"):
                    last_note = t
    elif issue_no and ok_streak >= CLOSE_AFTER_OK_RUNS:
        if close(issue_no, f"All KLC systems are answering again at {colombo(t)}."):
            for extra in open_issue_numbers("outage"):   # tidy any duplicates from earlier failures
                if extra != issue_no:
                    close(extra, "Closed together with the main outage issue: everything is answering again.")
            issue_no, last_note = None, None

    # certificate issue (only real "expires soon" warnings)
    cert_issue = internal.get("cert_issue")
    cert_last = parse_iso(internal.get("cert_last_notice", ""))
    if cert_warnings:
        text = "\n".join("- " + safe(w) for w in cert_warnings)
        if not cert_issue:
            existing = open_issue_numbers("certificate")
            cert_issue = existing[0] if existing else None
        if not cert_issue:
            cert_issue = create_issue(
                "KLC security certificate needs attention",
                f"Found by the outside monitor at {colombo(t)}.\n\n{text}\n\n"
                "Certificates normally renew themselves about 30 days before they expire, "
                "so this usually means renewal is failing on the server.",
                "certificate")
            if cert_issue:
                cert_last = t
        elif not cert_last or (t - cert_last).total_seconds() >= 24 * 3600:
            if comment(cert_issue, f"Still needs attention at {colombo(t)}:\n\n{text}"):
                cert_last = t
    elif cert_issue:
        if close(cert_issue, f"All certificates are fine again at {colombo(t)}."):
            cert_issue, cert_last = None, None

    # backup / disk issue (daily reminder while it lasts)
    backup_issue = internal.get("backup_issue")
    backup_last = parse_iso(internal.get("backup_last_notice", ""))
    if backup_warnings:
        text = "\n".join("- " + safe(w) for w in backup_warnings)
        if not backup_issue:
            existing = open_issue_numbers("backup")
            backup_issue = existing[0] if existing else None
        if not backup_issue:
            backup_issue = create_issue(
                "KLC backups need attention",
                f"Found by the outside monitor at {colombo(t)}.\n\n{text}\n\n"
                "The nightly backup runs at 02:30 Sri Lanka time and copies encrypted backups to Google Drive "
                "(klc.info@gmail.com, folder KLC-Server-Backups).",
                "backup")
            if backup_issue:
                backup_last = t
        elif not backup_last or (t - backup_last).total_seconds() >= 24 * 3600:
            if comment(backup_issue, f"Still needs attention at {colombo(t)}:\n\n{text}"):
                backup_last = t
    elif backup_issue:
        if close(backup_issue, f"Backups are healthy again at {colombo(t)}."):
            backup_issue, backup_last = None, None

    # TKT Teacher Portal watch issue (daily reminder while it lasts)
    teach_issue = internal.get("teach_issue")
    teach_last = parse_iso(internal.get("teach_last_notice", ""))
    if teach_warnings:
        text = "\n".join("- " + safe(w) for w in teach_warnings)
        if not teach_issue:
            existing = open_issue_numbers("teachers-portal")
            teach_issue = existing[0] if existing else None
        if not teach_issue:
            ensure_label("teachers-portal", "d93f0b", "TKT Teacher Portal: server errors or refused sign-ins (opened by the monitor)")
            teach_issue = create_issue(
                "TKT Teacher Portal needs attention",
                f"Found by the outside monitor at {colombo(t)}.\n\n{text}\n\n"
                "The details (counts and log lines) are on the server: /var/log/klc-apps/teach-watch.log and "
                "/var/log/klc-apps/klc-soms-teach-api-sglct8-jevpid.log. Refused sign-ins are listed on each teacher's "
                "page in CC SOMS (TKT teachers).",
                "teachers-portal")
            if teach_issue:
                teach_last = t
        elif not teach_last or (t - teach_last).total_seconds() >= 24 * 3600:
            if comment(teach_issue, f"Still needs attention at {colombo(t)}:\n\n{text}"):
                teach_last = t
    elif teach_issue:
        if close(teach_issue, f"The TKT Teacher Portal watch is clear again at {colombo(t)}."):
            teach_issue, teach_last = None, None

    # reminders issue (system hold of the SOMS automatic assessment reminders; daily reminder while it lasts)
    reminder_issue, reminder_last, reminder_streak = reminder_issue_step(
        reminder_verdict, reminder_warns, internal.get("reminder_issue"),
        parse_iso(internal.get("reminder_last_notice", "")), int(internal.get("reminder_ok_streak", 0) or 0), t)

    # 4. status.json: on any change, and at least once an hour as a freshness heartbeat
    new_internal = {
        "incident_issue": issue_no,
        "incident_last_notice": iso(last_note) if last_note else "",
        "ok_streak": ok_streak if issue_no else 0,
        "cert_issue": cert_issue,
        "cert_last_notice": iso(cert_last) if cert_last else "",
        "backup_issue": backup_issue,
        "backup_last_notice": iso(backup_last) if backup_last else "",
        "teach_issue": teach_issue,
        "teach_last_notice": iso(teach_last) if teach_last else "",
        "reminder_issue": reminder_issue,
        "reminder_last_notice": iso(reminder_last) if reminder_last else "",
        "reminder_ok_streak": reminder_streak if reminder_issue else 0,
    }
    heartbeat = str(prev.get("checked_at", ""))[:13] != iso(t)[:13]
    # A manual test of the second look also republishes the page (with this real check's time), so one test
    # run proves the whole chain: first runner hands over, second runner records, the page is published.
    publish = changed or heartbeat or (second_opinion and forced)
    written = publish or new_internal != internal
    if written:
        doc = {
            "state": state,
            "since": iso(t) if changed else prev.get("since", iso(t)),
            "checked_at": iso(t) if publish else prev.get("checked_at", iso(t)),
            "services": [{"id": r["id"], "name": r["name"], "ok": r["ok"]} for r in results],
            "_monitor": new_internal,
        }
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("status.json updated")

    set_outputs(state=state, written="true" if written else "false", deploy="true" if publish else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
