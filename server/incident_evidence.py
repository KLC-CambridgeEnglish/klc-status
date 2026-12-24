#!/usr/bin/env python3
"""
KLC incident evidence collector (owner 2026-12-14). Runs on the VPS as root every 5 minutes (systemd timer
klc-incident-evidence.timer). Copy: /opt/klc-watch/incident_evidence.py — the source of truth is this file in the
klc-status repo (server/incident_evidence.py).

What it does each run (standard library only):
  1. Records what the SERVER saw in the last minutes — the evidence the Marketing Hub's incident agent reads when a
     klc-status issue opens:
       - road:    did the outside monitor's probes reach the server (zz-status-probe requests from outside), how many
                  outside visitors were served, how many server errors (5xx), from Traefik's access log;
       - inside:  each monitored address opened from the server itself (through Traefik on 127.0.0.1): HTTP status,
                  whether the monitor's expected text is there, and the page title;
       - services: production services that are not running (replicas below what they should be);
       - database: connections in use and the limit; server load, free memory and disk.
     Written as one row into mkt.system_snapshot in klc_marketing (live Hub) and klc_marketing_test (test Hub).
  2. Carries out corrective actions the Hub approved (live Hub only — the test Hub can never restart anything):
     RESTART_SERVICE on an allow-listed production service (never the database, Dokploy or Traefik). An automatic
     approval ("Automatic") is carried out only while this run's own inside check of that service still fails.
     The outcome is written back on the action row.
  3. (2026-12-24) Keeps the disk from filling up: when the disk is 85% full or more — or 75% or more in the half hour
     before the 02:30 nightly backup, which needs about 11% of the disk while it runs — it clears old Docker build
     files (`docker builder prune -f`: copies left over from earlier app updates; nothing in use) and unused image
     layers without a name. Never while Dokploy is building or waiting to build an app; at most once every 6 hours.
     Also carries out CLEAN_DISK actions the live Hub approved. Each clean-up is written into the snapshot
     ("housekeeping") and the Hub records it as an incident.
  4. (2026-12-24) Reports the last nightly backup's result (finished at, errors, uploaded to Google Drive) for the
     Hub's morning summary.
No secrets, no names, no message contents are collected.
"""
import datetime as dt
import json
import re
import subprocess
import sys

DB_FILTER = "klc-soms-soms-database"
LIVE_DB = "klc_marketing"
TEST_DB = "klc_marketing_test"
SNAPSHOT_MINUTES = 5
KEEP_DAYS = 30

# system id (same ids as klc-status/monitor.py) -> (checks [(url, expected status, expected text)], services)
SYSTEMS = {
    "soms": ([("https://soms.klc.lk/login", 200, "<title>KLC SOMS</title>"),
              ("https://api.klc.lk/zz-status-probe", 404, '"message":"Cannot GET /zz-status-probe"')],
             ["klc-soms-soms-frontend-paqnwk", "klc-soms-soms-backend-hvhf7n"]),
    "parent": ([("https://parent.klc.lk/", 200, "<title>KLC Parent Portal</title>")], ["klc-soms-soms-frontend-paqnwk"]),
    "teacher": ([("https://teacher.klc.lk/", 200, "<title>KLC SOMS</title>")], ["klc-soms-soms-frontend-paqnwk"]),
    "finance": ([("https://finance.klc.lk/", 200, "<title>KLC SOMS</title>"),
                 ("https://finance-api.klc.lk/api/v1/zz-status-probe", 404, '"message":"Cannot GET /api/v1/zz-status-probe"')],
                ["klc-soms-soms-frontend-paqnwk", "klc-soms-finance-api-o26ohf"]),
    "hr": ([("https://hr.klc.lk/", 200, "<title>Careers at KLC"),
            ("https://hr.klc.lk/dashboard", 200, "<title>KLC HR Portal</title>"),
            ("https://hr-api.klc.lk/api/zz-status-probe", 404, '"message":"Cannot GET /api/zz-status-probe"')],
           ["klc-soms-klchrfrontend-ghnagb", "klc-soms-klchrapi-hkampw"]),
    "call": ([("https://call.klc.lk/", 200, "<title>KLC &amp; CC Communication</title>"),
              ("https://call-api.klc.lk/api/v1/health", 200, '"db":"connected"')],
             ["klc-soms-call-frontend-48df31", "klc-soms-call-api-9dc20f"]),
    "reports": ([("https://report.klc.lk/", 200, "<title>KLC Academic Reports</title>")], ["klc-soms-reports-frontend-6jsaiw"]),
    "website": ([("https://www.klc.lk/", 200, "<title>KLC Cambridge English")], ["klc-website-web-uodoid"]),
    "studio": ([("https://studio.cambridgecouncil.lk/signed-out", 200, "<title>Signed out"),
                ("https://studio.cambridgecouncil.lk/api/health", 200, '"status":"ok"')],
               ["klc-soms-studio-frontend-mixzys", "klc-soms-studio-api-vd5fre"]),
    "teachers": ([("https://teachers.cambridgecouncil.lk/", 200, "Cambridge Council</title>"),
                  ("https://teachers.cambridgecouncil.lk/api/health", 200, '"db":true')],
                 ["klc-soms-teach-frontend-c85qov", "klc-soms-teach-api-sglct8-jevpid"]),
}
RESTARTABLE = sorted({s for _, svcs in SYSTEMS.values() for s in svcs})

# Disk housekeeping (2026-12-24)
CLEAN_AT_PCT = 85            # any time
CLEAN_BEFORE_BACKUP_PCT = 75  # 20:30-20:59 UTC = 02:00-02:29 Sri Lanka, before the 21:00 UTC backup
CLEAN_COOLDOWN_HOURS = 6
APPROVED_CLEAN_MAX_WAIT_HOURS = 2
STATE_FILE = "/opt/klc-watch/state/housekeeping.json"


def sh(cmd, timeout=60, stdin=None):
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def db_container():
    _, out, _ = sh(["docker", "ps", "-q", "-f", f"name={DB_FILTER}"])
    return out.split()[0] if out.split() else None


def psql(db, sql, container, timeout=30):
    """Runs SQL through stdin (never through the command line); -At output."""
    return sh(["docker", "exec", "-i", container, "psql", "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1", "-At", "-q"],
              timeout=timeout, stdin=sql)


def road(since):
    """From Traefik's access log since `since`: the monitor's probes and the outside traffic."""
    rc, out, err = sh(["docker", "logs", "--since", iso(since), "dokploy-traefik"], timeout=90)
    probes, sources, outside, by_class, five = 0, set(), 0, {}, {}
    for line in (out + err).splitlines():
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        host = str(d.get("ClientHost", ""))
        if host.startswith(("172.", "10.", "127.")):
            continue
        outside += 1
        st = int(d.get("DownstreamStatus") or 0)
        k = f"{st // 100}xx" if st else "none"
        by_class[k] = by_class.get(k, 0) + 1
        if st >= 500:
            h = str(d.get("RequestHost") or d.get("RequestAddr") or "?")
            five[h] = five.get(h, 0) + 1
        if str(d.get("RequestPath", "")).endswith("zz-status-probe"):
            probes += 1
            sources.add(re.sub(r"\.\d+$", ".x", host))   # the runner's network, not a full address
    return {"monitor_probes": probes, "monitor_sources": sorted(sources)[:6], "outside_requests": outside,
            "outside_by_status": by_class, "server_errors_by_host": dict(sorted(five.items(), key=lambda x: -x[1])[:8])}


def inside_check(url, want_status, want_text):
    host = re.sub(r"^https://([^/]+).*$", r"\1", url)
    rc, out, _ = sh(["curl", "-sk", "-m", "12", "--resolve", f"{host}:443:127.0.0.1", "-A", "KLC-Incident-Evidence/1.0",
                     "-w", "\n__STATUS__%{http_code}__TIME__%{time_total}", url], timeout=20)
    m = re.search(r"__STATUS__(\d+)__TIME__([\d.]+)$", out)
    status = int(m.group(1)) if m else 0
    body = out[:m.start()] if m else ""
    title = re.search(r"<title[^>]*>([^<]{0,120})", body, re.I)
    return {"url": url, "status": status, "ms": int(float(m.group(2)) * 1000) if m else None,
            "text_found": want_text in body, "ok": status == want_status and want_text in body,
            "title": title.group(1).strip() if title else None, "expected_status": want_status, "expected_text": want_text}


def services():
    _, out, _ = sh(["docker", "service", "ls", "--format", "{{.Name}} {{.Replicas}}"])
    down = []
    for line in out.splitlines():
        try:
            name, rep = line.split()
            have, want = rep.split("/")[:2]
            if int(want) > 0 and int(have) < int(want):
                down.append({"service": name, "running": int(have), "wanted": int(want)})
        except ValueError:
            continue
    return down


def machine(container):
    load = open("/proc/loadavg").read().split()[:3]
    mem = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in open("/proc/meminfo")) if k in ("MemTotal", "MemAvailable")}
    _, df, _ = sh(["df", "-P", "/"])
    used = int(df.splitlines()[1].split()[4].rstrip("%")) if len(df.splitlines()) > 1 else None
    conns = limit = None
    if container:
        rc, out, _ = psql("postgres", "SELECT count(*) || ' ' || current_setting('max_connections') FROM pg_stat_activity;", container)
        if rc == 0 and out.strip():
            conns, limit = (int(x) for x in out.strip().split()[:2])
    return {"load_1_5_15": [float(x) for x in load], "memory_free_mb": mem.get("MemAvailable", 0) // 1024,
            "memory_total_mb": mem.get("MemTotal", 0) // 1024, "disk_used_pct": used,
            "db_connections": conns, "db_max_connections": limit}


def sql_text(v):
    return "$snap$" + str(v).replace("$snap$", "") + "$snap$"


def run_actions(container, inside):
    """Approved RESTART_SERVICE actions of the live Hub."""
    rc, out, err = psql(LIVE_DB, """SELECT id || '|' || target || '|' || coalesce(decided_by_name, '')
        FROM mkt.system_incident_action WHERE status = 'APPROVED' AND kind = 'RESTART_SERVICE' ORDER BY created_at LIMIT 3;""", container)
    if rc != 0:
        return []
    failing_services = {s for sid, res in inside.items() if not all(c["ok"] for c in res) for s in SYSTEMS[sid][1]}
    done = []
    for line in out.strip().splitlines():
        aid, target, by = (line.split("|") + ["", "", ""])[:3]
        if not re.fullmatch(r"[0-9a-f-]{36}", aid):
            continue
        if target not in RESTARTABLE:
            status, result = "FAILED", f"Refused: {target} is not on the list of services that may be restarted."
        elif by == "Automatic" and target not in failing_services:
            status, result = "EXPIRED", "Not needed any more: the service answered from inside the server when the restart was due."
        else:
            psql(LIVE_DB, f"UPDATE mkt.system_incident_action SET status = 'RUNNING' WHERE id = '{aid}';", container)
            rc2, o2, e2 = sh(["docker", "service", "update", "--force", "--detach=false", target], timeout=300)
            ok = rc2 == 0
            status = "DONE" if ok else "FAILED"
            result = (f"Restarted {target} at {iso(now())}." if ok else
                      f"The restart of {target} failed: {(e2 or o2).strip()[-300:]}")
        psql(LIVE_DB, f"UPDATE mkt.system_incident_action SET status = '{status}', done_at = now(), result = {sql_text(result)} WHERE id = '{aid}';", container)
        done.append({"action": aid, "status": status})
    return done


def disk_usage():
    """(used %, free bytes) of the root disk."""
    _, df, _ = sh(["df", "-P", "-B1", "/"])
    parts = df.splitlines()[1].split() if len(df.splitlines()) > 1 else []
    if len(parts) < 5:
        return None, None
    return int(parts[4].rstrip("%")), int(parts[3])


def dokploy_busy():
    """True while Dokploy builds or has an app waiting to build (pruning then could break that build), or when unsure."""
    _, out, _ = sh(["docker", "ps", "-q", "-f", "name=dokploy-redis"])
    rc = out.split()[0] if out.split() else None
    if not rc:
        return True
    total = 0
    for lst in ("active", "wait"):
        code, n, _ = sh(["docker", "exec", rc, "redis-cli", "LLEN", f"bull:deployments:{lst}"])
        if code != 0 or not n.strip().isdigit():
            return True
        total += int(n.strip())
    return total > 0


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    import os
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def clean_disk():
    """Clears old build files and nameless unused image layers. Returns (ok, before %, after %, freed MB, error)."""
    before, free_before = disk_usage()
    errors = []
    for cmd in (["docker", "builder", "prune", "-f"], ["docker", "image", "prune", "-f"]):
        try:
            code, _, err = sh(cmd, timeout=300)
            if code != 0:
                errors.append(f"{' '.join(cmd[:3])}: {err.strip()[-200:]}")
        except subprocess.TimeoutExpired:
            errors.append(f"{' '.join(cmd[:3])}: took longer than 5 minutes")
    after, free_after = disk_usage()
    freed = max(0, (free_after or 0) - (free_before or 0)) // (1024 * 1024)
    return (not errors), before, after, freed, "; ".join(errors) or None


def housekeeping(t, disk_pct):
    """The automatic clean-up when the disk is too full. Returns what was done (for the snapshot) or None."""
    if disk_pct is None:
        return None
    before_backup = t.hour == 20 and t.minute >= 30
    if disk_pct >= CLEAN_AT_PCT:
        reason = f"The server's disk reached {disk_pct}% full (the automatic clean-up starts at {CLEAN_AT_PCT}%)."
    elif before_backup and disk_pct >= CLEAN_BEFORE_BACKUP_PCT:
        reason = (f"Half an hour before the 2:30 am backup the disk was {disk_pct}% full; the backup needs about 11% more "
                  f"while it runs, so the server made room first (it does this above {CLEAN_BEFORE_BACKUP_PCT}%).")
    else:
        return None
    state = load_state()
    last = state.get("last_clean_at")
    if last and (t - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() < CLEAN_COOLDOWN_HOURS * 3600:
        return None
    if dokploy_busy():
        return {"trigger": "AUTO", "status": "SKIPPED", "reason": reason, "before_pct": disk_pct,
                "note": "An app update is building or waiting; tried again in 5 minutes."}
    ok, before, after, freed, error = clean_disk()
    state["last_clean_at"] = iso(t)
    save_state(state)
    return {"trigger": "AUTO", "status": "DONE" if ok or freed > 0 else "FAILED", "reason": reason,
            "before_pct": before, "after_pct": after, "freed_mb": freed, "error": error}


def run_clean_actions(container, t):
    """CLEAN_DISK actions the live Hub approved (by the agent at >= 80%, or by an administrator)."""
    rc, out, _ = psql(LIVE_DB, """SELECT id || '|' || extract(epoch from (now() - coalesce(decided_at, created_at)))::int
        FROM mkt.system_incident_action WHERE status = 'APPROVED' AND kind = 'CLEAN_DISK' ORDER BY created_at LIMIT 1;""", container)
    if rc != 0 or not out.strip():
        return None
    aid, age = (out.strip().split("|") + ["0"])[:2]
    if not re.fullmatch(r"[0-9a-f-]{36}", aid):
        return None
    if dokploy_busy():
        if int(age or 0) > APPROVED_CLEAN_MAX_WAIT_HOURS * 3600:
            psql(LIVE_DB, f"UPDATE mkt.system_incident_action SET status = 'EXPIRED', done_at = now(), result = "
                          f"{sql_text('Not done: app updates kept building for 2 hours. Ask for it again if the disk is still full.')} WHERE id = '{aid}';", container)
        return None
    psql(LIVE_DB, f"UPDATE mkt.system_incident_action SET status = 'RUNNING' WHERE id = '{aid}';", container)
    ok, before, after, freed, error = clean_disk()
    state = load_state()
    state["last_clean_at"] = iso(t)
    save_state(state)
    result = (f"Cleared {round(freed / 1024, 1)} GB of old build files; the disk went from {before}% to {after}% full."
              + (f" Some of it failed: {error}" if error else ""))
    status = "DONE" if ok or freed > 0 else "FAILED"
    psql(LIVE_DB, f"UPDATE mkt.system_incident_action SET status = '{status}', done_at = now(), result = {sql_text(result)} WHERE id = '{aid}';", container)
    return {"trigger": "ACTION", "action": aid, "status": status, "before_pct": before, "after_pct": after, "freed_mb": freed, "error": error}


def backup_status():
    """The last nightly backup (klc-backup.service): when it finished, errors, size, whether it reached Google Drive."""
    rc, out, _ = sh(["journalctl", "-u", "klc-backup.service", "--since", "-3 days", "--no-pager", "-o", "short-iso"], timeout=30)
    if rc != 0:
        return None
    lines = out.splitlines()
    fin = [l for l in lines if " finished: errors=" in l]
    running = sh(["systemctl", "is-active", "klc-backup.service"])[1].strip() == "active"
    if not fin:
        return {"running": running, "finished_at": None}
    last = fin[-1]
    m = re.search(r"finished: errors=(\d+) size=(\d+)MB disk_free=(\d+)%", last)
    pid = re.search(r"\[(\d+)\]:", last)
    uploaded = any("ok uploaded to" in l and pid and f"[{pid.group(1)}]:" in l for l in lines)
    when = last.split()[0]
    try:
        finished = iso(dt.datetime.fromisoformat(when.replace("+0000", "+00:00")).astimezone(dt.timezone.utc))
    except ValueError:
        finished = None
    return {"running": running, "finished_at": finished, "errors": int(m.group(1)) if m else None,
            "size_mb": int(m.group(2)) if m else None, "disk_free_pct": int(m.group(3)) if m else None, "uploaded": uploaded}


def main():
    container = db_container()
    if not container:
        print("database container not found", file=sys.stderr)
        return 1
    t = now()
    since = t - dt.timedelta(minutes=SNAPSHOT_MINUTES)
    inside = {sid: [inside_check(*c) for c in checks] for sid, (checks, _) in SYSTEMS.items()}
    snap = {"at": iso(t), "window_from": iso(since), "road": road(since), "services_not_running": services(),
            "machine": machine(container),
            "inside": {sid: [{k: v for k, v in c.items() if k not in ("expected_text",)} for c in res] for sid, res in inside.items()},
            "inside_failing": sorted(sid for sid, res in inside.items() if not all(c["ok"] for c in res))}
    snap["actions"] = run_actions(container, inside)
    try:
        hk = run_clean_actions(container, t) or housekeeping(t, snap["machine"].get("disk_used_pct"))
        if hk:
            snap["housekeeping"] = hk
            if hk.get("after_pct") is not None:
                snap["machine"]["disk_used_pct"] = hk["after_pct"]
    except Exception as e:  # never lose the snapshot over housekeeping
        print(f"housekeeping: {e}", file=sys.stderr)
    try:
        snap["backup"] = backup_status()
    except Exception as e:
        print(f"backup status: {e}", file=sys.stderr)
    data = json.dumps(snap, separators=(",", ":"))
    for db in (LIVE_DB, TEST_DB):
        rc, _, err = psql(db, f"INSERT INTO mkt.system_snapshot (at, data) VALUES ('{iso(t)}', {sql_text(data)}::jsonb);"
                              f"DELETE FROM mkt.system_snapshot WHERE at < now() - interval '{KEEP_DAYS} days';", container)
        if rc != 0:
            print(f"{db}: {err.strip()[-200:]}", file=sys.stderr)
    print(f"snapshot {iso(t)}: probes={snap['road']['monitor_probes']} outside={snap['road']['outside_requests']} "
          f"failing={snap['inside_failing']} not_running={len(snap['services_not_running'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
