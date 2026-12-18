"""
End-to-end test of the Supabase account / cloud-sync features WITHOUT needing a
real Supabase project: a small in-memory fake of Supabase's Auth + REST API is
plugged in through Playwright request interception.

What this proves:  the MediMind front-end logic (sign-up, sign-in, merge of
local data on login, schedule sync up/down, deletes, profile, scan history,
sign-out clean-up, HTML escaping, graceful local-only mode).
What it can NOT prove: your real Supabase project's settings, e-mail delivery,
or that Row Level Security rejects other users' rows. Check those once by hand
(see DEPLOYMENT.md -> "Supabase checklist").

    pip install playwright && playwright install chromium
    python e2e_supabase_test.py
"""
import base64
import csv
import io
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import date
from urllib.parse import urlparse, parse_qs

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
MOCK_URL = "https://mockproj.supabase.co"


def b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def fake_jwt(role):
    return f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64({'role': role, 'iss': 'supabase'})}.sig"


ANON_KEY = fake_jwt("anon")
SERVICE_KEY = fake_jwt("service_role")

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


PUMP = {"page": None}


def wait_until(fn, timeout=6.0, step=0.1):
    """Poll fn(). Uses page.wait_for_timeout (not time.sleep) so Playwright's
    event loop keeps running and the fake-Supabase route handlers get served."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:
            pass
        if PUMP["page"] is not None:
            PUMP["page"].wait_for_timeout(int(step * 1000))
        else:
            time.sleep(step)
    return False


# ------------------------------------------------------------------ fake Supabase
class FakeSupabase:
    def __init__(self):
        self.users = {}            # email -> {id, password}
        self.tokens = {}           # access token -> user id
        self.schedules = {}        # (user_id, id) -> row
        self.profiles = {}         # user_id -> row
        self.scans = {}            # row id -> row
        self.require_confirmation = False

    # -- helpers
    def _cors(self):
        return {
            "access-control-allow-origin": "*",
            "access-control-allow-headers": "*",
            "access-control-allow-methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
            "access-control-expose-headers": "*",
        }

    def _session(self, user):
        tok = "tok_" + uuid.uuid4().hex
        self.tokens[tok] = user["id"]
        now = int(time.time())
        return {
            "access_token": tok, "token_type": "bearer", "expires_in": 3600,
            "expires_at": now + 3600, "refresh_token": "ref_" + uuid.uuid4().hex,
            "user": {"id": user["id"], "aud": "authenticated", "role": "authenticated",
                     "email": user["email"], "app_metadata": {}, "user_metadata": {},
                     "created_at": "2026-01-01T00:00:00Z"},
        }

    def _uid(self, req):
        auth = req.headers.get("authorization", "")
        return self.tokens.get(auth.replace("Bearer ", ""))

    @staticmethod
    def _in_list(v):
        inner = v[len("in.("):-1]
        return next(csv.reader(io.StringIO(inner)))

    # -- route handler
    def handle(self, route):
        req = route.request
        u = urlparse(req.url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        h = self._cors()

        def reply(status=200, body=None, extra=None):
            hdrs = dict(h, **(extra or {}))
            if body is None:
                route.fulfill(status=status, headers=hdrs)
            else:
                route.fulfill(status=status, headers=dict(hdrs, **{"content-type": "application/json"}),
                              body=json.dumps(body))

        if req.method == "OPTIONS":
            return reply(204)

        body = {}
        if req.post_data:
            try:
                body = json.loads(req.post_data)
            except Exception:
                body = {}

        path = u.path
        # ---------------- auth
        if path == "/auth/v1/signup":
            email = body.get("email", "").lower()
            if email in self.users:
                return reply(422, {"code": 422, "error_code": "user_already_exists", "msg": "User already registered"})
            user = {"id": str(uuid.uuid4()), "email": email, "password": body.get("password")}
            self.users[email] = user
            if self.require_confirmation:
                return reply(200, {"id": user["id"], "aud": "authenticated", "role": "", "email": email,
                                   "app_metadata": {}, "user_metadata": {}, "created_at": "2026-01-01T00:00:00Z"})
            return reply(200, self._session(user))
        if path == "/auth/v1/token" and q.get("grant_type") == "password":
            user = self.users.get(body.get("email", "").lower())
            if not user or user["password"] != body.get("password"):
                return reply(400, {"code": 400, "error_code": "invalid_credentials", "msg": "Invalid login credentials"})
            return reply(200, self._session(user))
        if path == "/auth/v1/logout":
            return reply(204)
        if path == "/auth/v1/user":
            uid = self._uid(req)
            user = next((x for x in self.users.values() if x["id"] == uid), None)
            if not user:
                return reply(401, {"msg": "invalid JWT"})
            return reply(200, self._session(user)["user"])

        # ---------------- REST (acts like RLS: only the caller's rows are visible)
        uid = self._uid(req)
        if path.startswith("/rest/v1/"):
            if not uid:
                return reply(401, {"message": "JWT required"})
            table = path.split("/")[-1]
            if table == "schedules":
                return self._schedules(req, q, body, uid, reply)
            if table == "profiles":
                return self._profiles(req, q, body, uid, reply)
            if table == "scan_history":
                return self._scans(req, q, body, uid, reply)
        return reply(404, {"message": "mock: unhandled " + req.method + " " + path})

    def _schedules(self, req, q, body, uid, reply):
        if req.method == "GET":
            rows = [r for (u, _), r in self.schedules.items() if u == uid]
            rows.sort(key=lambda r: (r["date"], r["id"]))
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 1000))
            return reply(200, rows[off:off + lim])
        if req.method == "POST":
            for r in (body if isinstance(body, list) else [body]):
                if r.get("user_id") != uid:
                    return reply(403, {"message": "new row violates row-level security policy"})
                self.schedules[(uid, r["id"])] = r
            return reply(201)
        if req.method == "DELETE":
            ids = set(self._in_list(q["id"])) if q.get("id", "").startswith("in.(") else None
            for k in [k for k in self.schedules if k[0] == uid and (ids is None or k[1] in ids)]:
                del self.schedules[k]
            return reply(204)
        return reply(405, {})

    def _profiles(self, req, q, body, uid, reply):
        if req.method == "GET":
            r = self.profiles.get(uid)
            return reply(200, [r] if r else [])
        if req.method == "POST":
            if body.get("user_id") != uid:
                return reply(403, {"message": "RLS"})
            self.profiles[uid] = body
            return reply(201)
        return reply(405, {})

    def _scans(self, req, q, body, uid, reply):
        if req.method == "GET":
            rows = [r for r in self.scans.values() if r["user_id"] == uid]
            rows.sort(key=lambda r: r["created_at"], reverse=True)
            return reply(200, rows)
        if req.method == "POST":
            if body.get("user_id") != uid:
                return reply(403, {"message": "RLS"})
            row = dict(body, id=str(uuid.uuid4()), created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            self.scans[row["id"]] = row
            return reply(201)
        if req.method == "DELETE":
            if q.get("id", "").startswith("eq."):
                self.scans.pop(q["id"][3:], None)
            else:
                for k in [k for k, r in self.scans.items() if r["user_id"] == uid]:
                    del self.scans[k]
            return reply(204)
        return reply(405, {})


# ------------------------------------------------------------------ server helper
def start_server(port, env_extra):
    env = dict(os.environ, PORT=str(port), FLASK_DEBUG="false")
    for k in ("SUPABASE_URL", "SUPABASE_ANON_KEY"):
        env[k] = ""  # keep key present (empty) so load_dotenv() won't pull .env into local-only tests
    env.update(env_extra)
    proc = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "app.py")], cwd=HERE, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    import urllib.request
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            return proc
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("server did not start:\n" + proc.stdout.read().decode(errors="replace"))


def get_config(port):
    import urllib.request
    return json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config"))


# ------------------------------------------------------------------ tests
def main():
    # ---- A: server-side config guard
    p_off = start_server(5056, {})
    cfg = get_config(5056)
    check("No env vars -> cloud disabled", cfg["cloud_enabled"] is False and cfg["supabase_anon_key"] is None)
    p_off.kill()

    for label, key in (("service_role JWT", SERVICE_KEY), ("sb_secret_ key", "sb_secret_abcdef123")):
        p = start_server(5057, {"SUPABASE_URL": MOCK_URL, "SUPABASE_ANON_KEY": key})
        cfg = get_config(5057)
        check(f"Secret key refused ({label})", cfg["cloud_enabled"] is False and not cfg["supabase_anon_key"])
        p.kill()

    # ---- B: local-only mode in the browser
    p_off = start_server(5056, {})
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        pg = br.new_context().new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto("http://127.0.0.1:5056/")
        pg.wait_for_timeout(800)
        check("Local-only: Account tab + sign-in hidden",
              pg.locator("#accountTabBtn").is_hidden() and pg.locator("#authArea").is_hidden())
        pg.evaluate("""persistSchedule([{id:'x1',medicine:'Test',date:'2030-01-01',time:'08:00 AM',day:'Day 1',instruction:'t',datetime_display:'x',taken:false}])""")
        pg.reload(); pg.wait_for_timeout(500)
        check("Local-only: schedule still persists", pg.evaluate("loadSchedule().length") == 1)
        check("Local-only: no JS errors", not errs, "; ".join(errs))
        br.close()
    p_off.kill()

    # ---- C: full flow against the fake Supabase
    fake = FakeSupabase()
    srv = start_server(5055, {"SUPABASE_URL": MOCK_URL, "SUPABASE_ANON_KEY": ANON_KEY})
    base = "http://127.0.0.1:5055/"
    today = date.today().isoformat()
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch()
            ctx1 = br.new_context()
            ctx1.route(MOCK_URL + "/**", fake.handle)
            pg = ctx1.new_page()
            PUMP["page"] = pg
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.on("dialog", lambda d: d.accept())
            pg.goto(base)
            pg.wait_for_selector("#authArea button")
            check("Configured: sign-in button + Account tab visible",
                  pg.locator("#authArea").is_visible() and pg.locator("#accountTabBtn").is_visible())

            # local data created BEFORE login (must be merged up)
            pg.evaluate("""persistSchedule([{id:'pre_1',medicine:'Paracetamol',date:'%s',time:'08:00 AM',day:'Day 1',instruction:'after food',datetime_display:'x',taken:false}])""" % today)

            # sign-up with e-mail confirmation required
            fake.require_confirmation = True
            pg.click("#authArea button")
            pg.click("#authToggle")
            pg.fill("#authName", "Test User")
            pg.fill("#authEmail", "test@example.com")
            pg.fill("#authPass", "short")
            pg.click("#authSubmit")
            check("Short password rejected client-side", "at least 8" in pg.inner_text("#authMsg"))
            pg.fill("#authPass", "correcthorse1")
            pg.click("#authSubmit")
            pg.wait_for_selector(".modal-ok")
            check("Sign-up with confirmation -> 'check your email' message", "Check your email" in pg.inner_text("#authMsg"))
            check("Nothing synced before sign-in", len(fake.schedules) == 0)

            # wrong password
            pg.fill("#authEmail", "test@example.com")
            pg.fill("#authPass", "wrongpassword")
            pg.click("#authSubmit")
            pg.wait_for_selector(".modal-error")
            check("Wrong password -> readable error", "Invalid login credentials" in pg.inner_text("#authMsg"))

            # correct sign-in
            pg.fill("#authPass", "correcthorse1")
            pg.click("#authSubmit")
            ok = wait_until(lambda: pg.evaluate("!!cloudUser") and not pg.locator("#authModal").is_visible())
            check("Sign-in succeeds, modal closes", ok)
            check("Header shows signed-in email", "test@example.com" in pg.inner_text("#authArea"))
            uid = fake.users["test@example.com"]["id"]
            check("Pre-login local reminder merged UP to cloud", wait_until(lambda: (uid, "pre_1") in fake.schedules))

            # add reminders through the real UI + backend
            pg.evaluate("switchTabProgrammatic('reminder')")
            pg.fill("#reminderMedicine", "Paracetamol")
            dur = pg.locator("#reminderDuration")
            if dur.evaluate("e => e.tagName") == "SELECT":
                dur.select_option(index=1)
            else:
                dur.fill("2")
            pg.fill("#reminderStartDate", today)
            pg.evaluate("generateReminders()")
            n_local = None

            def grew():
                nonlocal n_local
                n_local = pg.evaluate("loadSchedule().length")
                return n_local > 1
            check("Generated reminders saved locally", wait_until(grew, 8), f"{n_local} items")
            check("...and pushed to cloud", wait_until(lambda: len([k for k in fake.schedules if k[0] == uid]) == n_local, 6),
                  f"cloud has {len([k for k in fake.schedules if k[0] == uid])}")

            # mark taken + delete
            first = pg.evaluate("loadSchedule()[0].id")
            pg.evaluate(f"toggleTaken({json.dumps(first)}, true)")
            check("'Taken' change synced", wait_until(lambda: fake.schedules[(uid, first)]["taken"] is True))
            pg.evaluate(f"removeScheduleItem({json.dumps(first)})")
            check("Deleted reminder removed from cloud", wait_until(lambda: (uid, first) not in fake.schedules))

            # profile
            pg.click("#accountTabBtn")
            pg.wait_for_selector("#pf_name")
            pg.fill("#pf_allergies", "Penicillin <b>x</b>")
            pg.select_option("#pf_blood", "O+")
            pg.fill("#pf_ename", "Mom")
            pg.click("#pfSaveBtn")
            check("Profile saved to cloud", wait_until(lambda: fake.profiles.get(uid, {}).get("blood_group") == "O+"))
            pg.click("#authArea button")  # sign out (first button in authArea after chip)
            wait_until(lambda: not pg.evaluate("!!cloudUser"))
            check("Sign-out clears local schedule (shared-computer safety)", pg.evaluate("loadSchedule().length") == 0)
            cloud_count_after_signout = len([k for k in fake.schedules if k[0] == uid])
            check("Cloud rows intact after sign-out", cloud_count_after_signout == n_local - 1, f"{cloud_count_after_signout} rows")

            # ---- second device: fresh browser context, shared fake backend
            ctx2 = br.new_context()
            ctx2.route(MOCK_URL + "/**", fake.handle)
            pg2 = ctx2.new_page()
            PUMP["page"] = pg2
            pg2.on("dialog", lambda d: d.accept())
            pg2.on("pageerror", lambda e: errs.append(str(e)))
            pg2.goto(base)
            pg2.wait_for_selector("#authArea button")
            pg2.click("#authArea button")
            pg2.fill("#authEmail", "test@example.com")
            pg2.fill("#authPass", "correcthorse1")
            pg2.click("#authSubmit")
            check("Second device sees synced schedule after login",
                  wait_until(lambda: pg2.evaluate("loadSchedule().length") == cloud_count_after_signout, 8),
                  f"{pg2.evaluate('loadSchedule().length')} items")
            pg2.evaluate("switchTabProgrammatic('schedule')")
            check("Schedule tab renders synced items", "Paracetamol" in pg2.inner_text("#scheduleList"))

            # profile reload + XSS escaping
            pg2.click("#accountTabBtn")
            pg2.wait_for_selector("#pf_name")
            check("Profile loads on second device", pg2.input_value("#pf_ename") == "Mom" and pg2.input_value("#pf_blood") == "O+")
            check("Profile HTML-escaped (no injected <b> element)",
                  pg2.input_value("#pf_allergies") == "Penicillin <b>x</b>" and pg2.locator("#accountBody b").count() == 0)

            # scan history via the real scanMedicineImage() with a stubbed OCR response
            real = pg2.request.post(base + "api/analyze-medicine", data={"medicine": "Dolo 650"}).json()
            med = real.get("medicine") or real.get("data") or real
            ctx2.route("**/api/scan-medicine", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"success": True, "matched": True, "raw_text": "DOLO 650 <img src=x onerror=window.__xss=1>",
                                 "matched_from_text": "Dolo 650", "medicine": med})))
            pg2.evaluate("switchTabProgrammatic('medicine'); switchMedicineSubtab('scan'); selectedScanImageData='data:image/png;base64,AAAA'")
            pg2.evaluate("scanMedicineImage()")
            check("Scan saved to history table", wait_until(lambda: len(fake.scans) == 1))
            # an unmatched scan with hostile text
            pg2.evaluate("logScan({matched:false, medicine_name:null, matched_from_text:null, raw_text:'<img src=x onerror=window.__xss=1>'})")
            wait_until(lambda: len(fake.scans) == 2)
            pg2.click("#accountTabBtn")
            pg2.wait_for_selector(".history-item")
            check("History lists both scans", pg2.locator(".history-item").count() == 2)
            check("History text is escaped (no XSS)", pg2.evaluate("window.__xss") is None and pg2.locator("#scanHistoryList img").count() == 0)
            pg2.locator(".history-item button").first.click()
            check("Delete one scan", wait_until(lambda: len(fake.scans) == 1))
            pg2.click("text=Clear history")
            check("Clear all history", wait_until(lambda: len(fake.scans) == 0))

            # sign-in as someone else must not see user 1's data (fake enforces RLS semantics)
            ctx3 = br.new_context(); ctx3.route(MOCK_URL + "/**", fake.handle)
            pg3 = ctx3.new_page(); PUMP["page"] = pg3; pg3.goto(base); pg3.wait_for_selector("#authArea button")
            pg3.click("#authArea button"); pg3.click("#authToggle")
            fake.require_confirmation = False
            pg3.fill("#authEmail", "other@example.com"); pg3.fill("#authPass", "anotherpass99")
            pg3.click("#authSubmit")
            wait_until(lambda: pg3.evaluate("!!cloudUser"))
            check("Auto-confirm sign-up logs straight in", pg3.evaluate("!!cloudUser"))
            check("Second user starts with an empty schedule", pg3.evaluate("loadSchedule().length") == 0)

            check("No uncaught JS errors across the whole flow", not errs, "; ".join(errs))
            br.close()
    finally:
        srv.kill()

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
