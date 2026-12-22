"""Gmail tracking: connecting (read-only), reading job emails, and what they change on the applications."""
import asyncio
import base64
import sqlite3
import time
from urllib.parse import parse_qs, urlparse

import pytest

from app import agent, gmail, tracker


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(mid: str, sender: str, subject: str, body: str, minutes_ago: int = 60, html: bool = False) -> dict:
    return {"id": mid, "threadId": f"t{mid}", "internalDate": str(int((time.time() - minutes_ago * 60) * 1000)),
            "snippet": body[:80],
            "payload": {"mimeType": "multipart/alternative",
                        "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
                        "parts": [{"mimeType": "text/html" if html else "text/plain", "body": {"data": _b64(body)}}]}}


class FakeGoogle:
    def __init__(self):
        self.messages: dict[str, dict] = {}
        self.queries: list[str] = []
        self.revoked: list[str] = []
        self.refresh_error = ""
        self.scope = gmail.SCOPE
        self.slow_down: set[str] = set()     # paths that get Gmail's quota error once

    async def post_form(self, url, data):
        if url == gmail._REVOKE_URL:
            self.revoked.append(data["token"])
            return {}
        if data["grant_type"] == "authorization_code":
            assert data["code"] == "good-code"
            return {"access_token": "at-1", "refresh_token": "rt-secret", "expires_in": 3600, "scope": self.scope}
        if self.refresh_error:
            raise gmail.GmailError(f"Google said: {self.refresh_error}")
        return {"access_token": "at-2", "expires_in": 3600}

    async def get(self, token, path, params=None):
        if path in self.slow_down:
            self.slow_down.discard(path)
            raise gmail._SlowDown()
        if path == "/profile":
            return {"emailAddress": "ada@gmail.com"}
        if path == "/messages":
            self.queries.append(params["q"])
            return {"messages": [{"id": m} for m in self.messages]}
        return self.messages[path.rsplit("/", 1)[1]]


@pytest.fixture
def google(db, monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(gmail, "_FETCH_GAP_S", 0)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(gmail, "_post_form", fake.post_form)
    monkeypatch.setattr(gmail, "_get", fake.get)
    gmail._tokens.clear()
    gmail._states.clear()
    gmail._syncing.clear()
    return fake


@pytest.fixture
def readings(monkeypatch):
    """subject → the model's reading of that email (a dict), or None for a model that can't be reached."""
    by_subject: dict[str, dict | None] = {}

    async def llm_json(system, user, max_tokens=2048, label=""):
        subject = next(line[9:] for line in user.splitlines() if line.startswith("Subject: "))
        return by_subject.get(subject)
    monkeypatch.setattr(agent, "_llm_json", llm_json)
    return by_subject


def _app(uid, company, title, status):
    return tracker.add_application(uid, {"job_id": company, "title": title, "company": company}, {}, "", {},
                                   status=status)


def _connect(client) -> None:
    url = client.get("/gmail/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    resp = client.get(f"/gmail/callback?state={state}&code=good-code", follow_redirects=False)
    assert resp.headers["location"] == "/inbox?gmail=connected"


def _status(uid, app_id):
    return tracker.get_application(uid, app_id)["status"]


# ── Connecting ────────────────────────────────────────────────────────────────

def test_not_set_up_says_so(db, client, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    assert client.get("/gmail").json()["configured"] is False
    assert "GOOGLE_CLIENT_ID" in client.get("/gmail/connect").json()["detail"]


def test_connecting_asks_only_for_read_access_and_stores_the_token_encrypted(google, client, user, monkeypatch):
    monkeypatch.setattr(gmail, "start_sync", lambda uid: True)
    url = client.get("/gmail/connect").json()["url"]
    query = parse_qs(urlparse(url).query)
    assert query["scope"] == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert query["access_type"] == ["offline"] and query["redirect_uri"] == ["http://localhost/api/gmail/callback"]

    bad = client.get("/gmail/callback?state=forged&code=good-code", follow_redirects=False)
    assert bad.headers["location"].startswith("/inbox?gmail=error") and tracker.get_gmail_account(user) is None
    _connect(client)
    status = client.get("/gmail").json()
    assert status["connected"] and status["email"] == "ada@gmail.com"
    con = sqlite3.connect(tracker._DB_PATH)
    stored = con.execute("SELECT refresh_token_enc FROM gmail_accounts").fetchone()[0]
    con.close()
    assert "rt-secret" not in stored and tracker.get_gmail_account(user)["refresh_token"] == "rt-secret"


def test_a_grant_without_gmail_read_access_is_refused(google, client, user):
    google.scope = "openid email"
    url = client.get("/gmail/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    resp = client.get(f"/gmail/callback?state={state}&code=good-code", follow_redirects=False)
    assert "gmail=error" in resp.headers["location"] and tracker.get_gmail_account(user) is None


def test_declining_on_googles_page_comes_back_as_an_error(google, client):
    resp = client.get("/gmail/callback?error=access_denied&state=x", follow_redirects=False)
    assert resp.headers["location"].startswith("/inbox?gmail=error&reason=You%20didn")


def test_disconnecting_revokes_access(google, client, user, monkeypatch):
    monkeypatch.setattr(gmail, "start_sync", lambda uid: True)
    _connect(client)
    assert client.delete("/gmail").json() == {"connected": False}
    assert google.revoked == ["rt-secret"] and tracker.get_gmail_account(user) is None


def test_google_ending_access_asks_to_connect_again(google, client, user, monkeypatch):
    monkeypatch.setattr(gmail, "start_sync", lambda uid: True)
    _connect(client)
    gmail._tokens.clear()
    google.refresh_error = "invalid_grant"
    with pytest.raises(gmail.GmailError):
        asyncio.run(gmail.sync(user))
    assert "every 7 days" in client.get("/gmail").json()["problem"]
    assert client.post("/gmail/sync").status_code == 400
    assert user not in tracker.gmail_users()


# ── Syncing ───────────────────────────────────────────────────────────────────

@pytest.fixture
def inbox(google, readings, client, user, monkeypatch):
    monkeypatch.setattr(gmail, "start_sync", lambda uid: True)
    _connect(client)
    apps = {"catapult": _app(user, "Catapult", "Graduate Software Engineer", "Applied"),
            "cambridge": _app(user, "Cambridge Consultants", "Graduate Cloud Engineer", "Pending Review"),
            "dv": _app(user, "DV Trading", "Graduate Software Engineer", "Interview"),
            "acme": _app(user, "Acme", "Junior Developer", "Discarded")}

    def mail(mid, sender, subject, body, reading=None, minutes_ago=60):
        google.messages[mid] = message(mid, sender, subject, body, minutes_ago)
        readings[subject] = reading
    return apps, mail


def _reading(kind, n, confidence="high", summary="", company=""):
    return {"kind": kind, "application": n, "confidence": confidence, "company": company, "role": "", "summary": summary}


def test_clear_news_moves_applications_forward_and_the_rest_waits(inbox, client, user, google):
    apps, mail = inbox
    order = [a["id"] for a in tracker.list_applications(user)]        # how they're numbered for the model
    n = lambda key: order.index(apps[key]) + 1                          # noqa: E731
    mail("m1", "Catapult Talent <no-reply@greenhouse.io>", "Interview invitation - Catapult",
         "Hi Ada, we'd like to invite you to interview for Graduate Software Engineer at Catapult.",
         _reading("interview", n("catapult"), summary="Invites you to a first interview"))
    mail("m2", "Cambridge Consultants <careers@cambridgeconsultants.com>", "Thank you for applying",
         "We have received your application.", _reading("received", n("cambridge")))
    mail("m3", "DV Trading <jobs@dvtrading.co>", "Your application", "Unfortunately we won't be moving forward.",
         _reading("rejected", n("dv")))
    mail("m4", "Acme Recruiting <talent@acme.com>", "Interview at Acme", "We'd like to interview you at Acme.",
         _reading("interview", n("acme")))
    mail("m5", "LinkedIn Job Alerts <jobs-noreply@linkedin.com>", "New jobs for you: Software Engineer",
         "30 new jobs match your preferences.", _reading("unrelated", None))
    mail("m6", "Globex <careers@globex.com>", "Your application to Globex", "Unfortunately we have decided not to "
         "progress your application.", _reading("rejected", None, company="Globex"))
    mail("m7", "Recruiter <hello@agency.io>", "Interview opportunity", "A great interview opportunity for you.",
         _reading("interview", n("catapult")))           # the model's match, but the email never names Catapult
    asyncio.run(gmail.sync(user))

    assert _status(user, apps["catapult"]) == "Interview"
    assert _status(user, apps["cambridge"]) == "Applied"
    assert _status(user, apps["dv"]) == "Rejected"
    assert _status(user, apps["acme"]) == "Discarded"             # discarded: never changed by itself
    events = {e["gmail_id"]: e for e in client.get("/gmail/events").json()}
    assert {k: e["decision"] for k, e in events.items()} == {
        "m1": "applied", "m2": "applied", "m3": "applied", "m4": "suggested", "m6": "unmatched", "m7": "unmatched"}
    assert events["m1"]["summary"] == "Invites you to a first interview" and events["m1"]["status_before"] == "Applied"
    assert events["m4"]["proposed"] == "Interview" and events["m6"]["proposed"] == "Rejected"

    # The job alert left nothing of its content, and isn't listed.
    con = sqlite3.connect(tracker._DB_PATH)
    assert con.execute("SELECT sender, subject, snippet, decision FROM email_events WHERE gmail_id='m5'").fetchone() == \
        ("", "", "", "ignored")
    con.close()
    # The search asked Gmail only for likely job mail, and never sent mail or promotions.
    assert "-in:sent" in google.queries[0] and "-category:promotions" in google.queries[0]
    assert "greenhouse.io" in google.queries[0] and '"Catapult"' in google.queries[0]

    # A second sync doesn't read them again.
    asyncio.run(gmail.sync(user))
    assert len(client.get("/gmail/events").json()) == 6


def test_unsure_or_backward_news_is_only_suggested(inbox, user, client):
    apps, mail = inbox
    order = [a["id"] for a in tracker.list_applications(user)]
    n = lambda key: order.index(apps[key]) + 1                          # noqa: E731
    mail("m1", "Catapult <jobs@catapult.com>", "Catapult: next steps", "Catapult would like to set up a call.",
         _reading("interview", n("catapult"), confidence="medium"))
    mail("m2", "DV Trading <jobs@dvtrading.co>", "Application received - DV Trading", "Thanks for applying to DV Trading.",
         _reading("received", n("dv")))                   # it's at Interview already: an old confirmation
    asyncio.run(gmail.sync(user))
    events = {e["gmail_id"]: e for e in client.get("/gmail/events").json()}
    assert events["m1"]["decision"] == "suggested" and _status(user, apps["catapult"]) == "Applied"
    assert events["m2"]["decision"] == "noted" and _status(user, apps["dv"]) == "Interview"


def test_without_the_model_nothing_changes_by_itself(inbox, user, client):
    apps, mail = inbox
    mail("m1", "Catapult <jobs@catapult.com>", "Catapult update", "Unfortunately we will not be moving forward.", None)
    asyncio.run(gmail.sync(user))
    event = client.get("/gmail/events").json()[0]
    assert (event["kind"], event["decision"], event["application_id"]) == ("rejected", "suggested", apps["catapult"])
    assert _status(user, apps["catapult"]) == "Applied"


# ── What the user does ────────────────────────────────────────────────────────

def test_undo_confirm_link_and_dismiss(inbox, user, client, make_user, client_for):
    apps, mail = inbox
    order = [a["id"] for a in tracker.list_applications(user)]
    n = lambda key: order.index(apps[key]) + 1                          # noqa: E731
    mail("m1", "Catapult <jobs@catapult.com>", "Interview - Catapult", "Catapult invites you to interview.",
         _reading("interview", n("catapult")))
    mail("m2", "Acme <talent@acme.com>", "Interview at Acme", "Acme would like to interview you.",
         _reading("interview", n("acme")))
    mail("m3", "Globex <careers@globex.com>", "Offer from Globex", "We are pleased to offer you the role.",
         _reading("offer", None))
    mail("m4", "Initech <jobs@initech.com>", "Your application", "Initech is reviewing your application.",
         _reading("other", None))
    asyncio.run(gmail.sync(user))
    ev = {e["gmail_id"]: e["id"] for e in client.get("/gmail/events").json()}

    # Undo puts it back; a second undo has nothing to do.
    assert client.post(f"/gmail/events/{ev['m1']}/undo").json()["decision"] == "undone"
    assert _status(user, apps["catapult"]) == "Applied"
    assert client.post(f"/gmail/events/{ev['m1']}/undo").status_code == 400

    # Confirming a suggestion makes the change.
    assert client.post(f"/gmail/events/{ev['m2']}/confirm", json={}).json()["decision"] == "confirmed"
    assert _status(user, apps["acme"]) == "Interview"
    # An unmatched email needs the application it's about.
    assert client.post(f"/gmail/events/{ev['m3']}/confirm", json={}).status_code == 400
    linked = client.post(f"/gmail/events/{ev['m3']}/confirm", json={"application_id": apps["cambridge"]}).json()
    assert linked["application_id"] == apps["cambridge"] and _status(user, apps["cambridge"]) == "Offer"
    # An undo after the application moved on is refused.
    tracker.update_status(apps["cambridge"], "Rejected", user_id=user)
    assert "moved on" in client.post(f"/gmail/events/{ev['m3']}/undo").json()["detail"]

    assert client.post(f"/gmail/events/{ev['m4']}/dismiss").json() == {"dismissed": ev["m4"]}
    assert client.post(f"/gmail/events/{ev['m4']}/dismiss").status_code == 400

    other = client_for(make_user("eve@example.com"))
    assert other.get("/gmail/events").json() == []
    assert other.post(f"/gmail/events/{ev['m2']}/undo").status_code == 404
    # Eve can't link Ada's email to her own application, or Ada's application to her email.
    assert other.post(f"/gmail/events/{ev['m3']}/confirm", json={}).status_code == 404


# ── Reading ───────────────────────────────────────────────────────────────────

def test_message_text_drops_html_and_quoted_replies():
    body = ("<html><style>p{}</style><p>Hi Ada,</p><p>We&rsquo;d like to invite you&nbsp;to interview.</p>"
            "<div>On Mon, 1 Oct 2026 at 09:00 Ada &lt;ada@gmail.com&gt; wrote:</div><p>&gt; my application</p></html>")
    text = gmail.parse(message("x", "a@b.com", "s", body, html=True))["text"]
    assert "We’d like to invite you to interview." in text and "my application" not in text and "p{}" not in text


def test_a_company_is_named_by_words_or_by_the_sender_domain():
    email = {"sender": "Careers <careers@cambridgeconsultants.com>", "sender_address": "careers@cambridgeconsultants.com",
             "subject": "Your application", "text": "Thanks for applying."}
    assert gmail.names_company(email, "Cambridge Consultants Ltd")
    assert not gmail.names_company(email, "Cambridge")       # 'cambridge' is in the domain, but too loosely
    assert gmail.names_company({**email, "text": "Thanks for applying to Cambridge."}, "Cambridge")
    assert not gmail.names_company({**email, "text": "the catapults"}, "Catapult")


@pytest.mark.parametrize("current, kind, expected", [
    ("Applied", "interview", ("Interview", True)),
    ("Pending Review", "received", ("Applied", True)),
    ("Interview", "received", (None, False)),
    ("Interview", "rejected", ("Rejected", True)),
    ("Offer", "rejected", ("Rejected", False)),
    ("Rejected", "interview", ("Interview", False)),
    ("Discarded", "offer", ("Offer", False)),
    ("Applied", "other", (None, False)),
])
def test_only_steps_forward_are_automatic(current, kind, expected):
    assert gmail.proposed_change(current, kind) == expected


# ── Looking back, catching up, and adding what isn't tracked ──────────────────

def test_the_first_sync_reads_back_sixty_days_whatever_is_tracked(inbox, user, google):
    asyncio.run(gmail.sync(user))
    after = int(google.queries[0].split("after:")[1].split()[0])
    assert abs(after - (time.time() - 60 * 86400)) < 120


def test_a_backlog_is_read_oldest_first_over_several_syncs(inbox, user, google, monkeypatch):
    apps, mail = inbox
    monkeypatch.setattr(gmail, "_MAX_MESSAGES", 2)
    for i, minutes in enumerate((10, 20, 30, 40, 50)):       # newest first, as Gmail lists them
        mail(f"b{i}", "Initech <jobs@initech.com>", f"Your application to Initech ({i})", "About your application.",
             _reading("other", None), minutes_ago=minutes)
    first = asyncio.run(gmail.sync(user))
    assert first["counts"]["waiting"] == 3
    read = {e["gmail_id"] for e in tracker.list_email_events(user)}
    assert read == {"b4", "b3"}                               # the two oldest
    start = tracker.get_gmail_account(user)["synced_until"]
    asyncio.run(gmail.sync(user))
    asyncio.run(gmail.sync(user))
    assert {e["gmail_id"] for e in tracker.list_email_events(user)} == {f"b{i}" for i in range(5)}
    syncs = [q for q in google.queries if "linkedin.com" not in q]     # not the job alerts' (job_alerts.read)
    assert syncs[1].split()[0] == f"after:{start}" and tracker.get_gmail_account(user)["synced_until"] > start


def test_an_email_about_an_untracked_application_can_be_added(inbox, user, client, make_user, client_for):
    apps, mail = inbox
    mail("u1", "Globex Careers <careers@globex.com>", "Interview invitation - Globex",
         "We'd like to invite you to interview for Graduate Data Engineer at Globex.",
         _reading("interview", None, company="Globex"))
    asyncio.run(gmail.sync(user))
    event = client.get("/gmail/events").json()[0]
    assert event["decision"] == "unmatched"
    assert client.post(f"/gmail/events/{event['id']}/track", json={"company": "Globex", "role": " "}).status_code == 400

    added = client.post(f"/gmail/events/{event['id']}/track",
                        json={"company": "Globex", "role": "Graduate Data Engineer"}).json()
    assert added["decision"] == "confirmed" and added["proposed"] == "Interview"
    app = tracker.get_application(user, added["application_id"])
    assert (app["company"], app["job_title"], app["status"]) == ("Globex", "Graduate Data Engineer", "Interview")
    assert client.post(f"/gmail/events/{event['id']}/track",
                       json={"company": "Globex", "role": "Graduate Data Engineer"}).status_code == 400
    other = client_for(make_user("eve@example.com"))           # (the shared test client is Eve's from here)
    assert other.post(f"/gmail/events/{event['id']}/track", json={"company": "Globex", "role": "x"}).status_code == 404


def _targets(user, *titles):
    persona = tracker.get_user_persona(user) or {}
    persona.setdefault("preferences", {})["target_titles"] = list(titles)
    tracker.update_user_persona(user, persona)


def _received(company, role, confidence="high"):
    return {**_reading("received", None, confidence, company=company), "role": role}


def test_a_clear_confirmation_records_the_application_by_itself(inbox, user, client):
    apps, mail = inbox
    _targets(user, "Machine Learning Engineer")
    saved = _app(user, "Initech", "Graduate Developer", "Saved")
    mail("c1", "Globex <careers@globex.com>", "Thanks for applying to Globex", "We've received your application.",
         _received("Globex - Early Careers", "Data Engineer"), minutes_ago=300)
    mail("c2", "Globex <careers@globex.com>", "Your Globex application is in", "We've received your application.",
         _received("Globex", "Data Engineer"), minutes_ago=200)                # a second one for the same job
    mail("c3", "Initech <jobs@initech.com>", "Your application to Initech", "Received, thanks.",
         _received("Initech", "Graduate Developer"), minutes_ago=100)           # one they'd saved
    asyncio.run(gmail.sync(user))

    events = {e["gmail_id"]: e for e in client.get("/gmail/events").json()}
    assert {k: e["decision"] for k, e in events.items()} == {"c1": "applied", "c2": "noted", "c3": "applied"}
    assert events["c1"]["application_id"] == events["c2"]["application_id"]
    assert _status(user, events["c1"]["application_id"]) == "Applied"
    assert events["c3"]["application_id"] == saved and _status(user, saved) == "Applied"
    # So its job is one they've dealt with.
    applied = tracker.application_index(user, {"Applied"})
    assert applied.find({"title": "Data Engineer", "company": "Globex Ltd"}, certain_only=True)


@pytest.mark.parametrize("sender, body, reading", [
    ("Globex <careers@globex.com>", "Received.", _received("Globex", "Data Engineer", "medium")),    # unsure
    ("Globex <careers@globex.com>", "Received.", _received("Globex", "")),                           # no role
    ("Globex <careers@globex.com>", "Received.", _received("Globex", "Not specified")),
    ("Adzuna <no-reply@adzuna.co.uk>", "Copy of your application.", _received("", "Data Engineer")),  # no employer
    ("Adzuna <no-reply@adzuna.co.uk>", "Copy of your application.", _received("Adzuna", "Data Engineer")),
    ("Adzuna <no-reply@adzuna.co.uk>", "Copy of your application.", _received("Hooli", "Data Engineer")),  # not in the email
    ("Globex <careers@globex.com>", "Received.", _received("Globex", "Kitchen Assistant")),          # not their field
])
def test_a_confirmation_that_isnt_clear_waits_for_the_user(inbox, user, client, sender, body, reading):
    apps, mail = inbox
    _targets(user, "Machine Learning Engineer")
    before = len(tracker.list_applications(user))
    mail("w1", sender, "Your application", body, reading)
    asyncio.run(gmail.sync(user))
    assert client.get("/gmail/events").json()[0]["decision"] == "unmatched"
    assert len(tracker.list_applications(user)) == before


def test_undoing_an_application_an_email_added_takes_it_out_again(inbox, user, client):
    apps, mail = inbox
    _targets(user, "Machine Learning Engineer")
    mail("c1", "Globex <careers@globex.com>", "Thanks for applying to Globex", "Received.", _received("Globex", "Data Engineer"))
    mail("c2", "Hooli <hr@hooli.com>", "Thanks for applying to Hooli", "Received.", _received("Hooli", "Data Engineer"))
    asyncio.run(gmail.sync(user))
    events = {e["gmail_id"]: e for e in client.get("/gmail/events").json()}

    undone = client.post(f"/gmail/events/{events['c1']['id']}/undo").json()
    assert (undone["decision"], undone["application_id"]) == ("unmatched", None)      # theirs to say, or dismiss
    assert tracker.get_application(user, events["c1"]["application_id"]) is None
    # One that has moved on since stays.
    tracker.update_status(events["c2"]["application_id"], "Interview", user_id=user)
    assert client.post(f"/gmail/events/{events['c2']['id']}/undo").status_code == 400
    assert _status(user, events["c2"]["application_id"]) == "Interview"


def test_googles_one_time_code_stays_out_of_the_access_log():
    import logging
    from app import main
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/gmail/callback?state=abc&iss=x&code=4/0SECRET&scope=y", "1.1",
                                303), None)
    main._HideOAuthCode().filter(record)
    line = record.getMessage()
    assert "SECRET" not in line and "abc" not in line and "code=<hidden>" in line and "scope=y" in line


def test_gmails_quota_pauses_a_sync_and_the_next_one_carries_on(inbox, user, google):
    apps, mail = inbox
    for i, minutes in enumerate((10, 20, 30)):
        mail(f"q{i}", "Initech <jobs@initech.com>", f"Your application to Initech ({i})", "About your application.",
             _reading("other", None), minutes_ago=minutes)
    google.slow_down.add("/messages/q1")                    # the second oldest hits the quota
    first = asyncio.run(gmail.sync(user))
    assert first["counts"] == {"unmatched": 1, "waiting": 2}
    asyncio.run(gmail.sync(user))
    assert {e["gmail_id"] for e in tracker.list_email_events(user)} == {"q0", "q1", "q2"}


def test_add_all_makes_one_application_per_company_and_role_at_its_latest_status(inbox, user, client):
    apps, mail = inbox
    r = lambda kind, company, role: {**_reading(kind, None, company=company), "role": role}   # noqa: E731
    mail("a1", "Globex <careers@globex.com>", "Thanks for applying to Globex", "Received.",
         r("received", "Globex", "Data Engineer"), minutes_ago=300)
    mail("a2", "Globex <careers@globex.com>", "Your Globex application", "Unfortunately not.",
         r("rejected", "Globex", "Data Engineer"), minutes_ago=100)
    mail("a3", "Initech <jobs@initech.com>", "Initech assessment", "Please do the test.",
         r("assessment", "Initech Ltd", "Graduate Developer"), minutes_ago=200)
    mail("a4", "Initech <jobs@initech.com>", "An update on your application to Initech", "Still reviewing.",
         r("other", "Initech", ""), minutes_ago=50)                 # no role: Initech's only role is used
    mail("a5", "Hooli <hr@hooli.com>", "Your application to Hooli", "Thanks.", r("received", "Hooli", ""))   # no role at all
    mail("a6", "Catapult <jobs@catapult.com>", "Your application to Catapult", "Received, thanks.",
         r("received", "Catapult", "Graduate Software Engineer"))  # already tracked: linked, not added again
    asyncio.run(gmail.sync(user))

    result = client.post("/gmail/events/track-all").json()
    # (a6 confirmed one that's tracked already, so it was linked as it arrived.)
    assert result == {"added": 2, "linked": 0, "emails": 4, "left": 1}
    tracked = {(a["company"], a["job_title"]): a["status"] for a in tracker.list_applications(user)}
    assert tracked[("Globex", "Data Engineer")] == "Rejected"
    assert tracked[("Initech", "Graduate Developer")] == "Responded"      # named as its newest email names it
    assert ("Hooli", "") not in tracked and _status(user, apps["catapult"]) == "Applied"
    left = [e for e in client.get("/gmail/events").json() if e["decision"] == "unmatched"]
    assert [e["gmail_id"] for e in left] == ["a5"]


# ── Job alerts, and reading older mail ────────────────────────────────────────────────────────

def _email(sender: str, subject: str) -> dict:
    return {"sender": sender, "sender_address": sender, "subject": subject, "text": "", "snippet": ""}


@pytest.mark.parametrize("sender, subject", [
    ("jobalerts-noreply@linkedin.com", "Graduate Software Engineer at Catapult and 12 more jobs"),
    ("jobs-noreply@linkedin.com", "Junior Application Software Engineer at One Big Circle Ltd: up to £45K/year"),
    ("noreply@jobalert.indeed.com", "Application Support Analyst at Nisbets. 12 more jobs in BS1 1AA"),
    ("noreply@jobalert.indeed.com", "BS1 1AA: Full Stack Application Developer at Savills and 9 more new jobs"),
    ("noreply@match.indeed.com", "Junior Managed Application Services Analyst @ Evotix Limited"),
    ("alert@indeed.com", "Interview-ready roles near you"),
    ("noreply@gradcracker.com", "3 application deadlines this week"),
    ("careers@jobalerts-uk.pwc.com", "New opportunities at PwC"),
    ("hello@board.example", "This job fits you: Application Engineer"),
    ("hello@board.example", "Graduate roles recommended for you"),
])
def test_job_alerts_arent_read_as_applications(sender, subject):
    assert gmail.is_job_alert(_email(sender, subject))


@pytest.mark.parametrize("sender, subject", [
    ("jobs-noreply@linkedin.com", "Timothy Oluwatobi, your application was sent to Clearwater"),
    ("jobs-noreply@linkedin.com", "Your application to Full Stack Engineer (AI systems) at Digital Waffle"),
    ("jobs-noreply@linkedin.com", "Your application was viewed by Neurochase"),
    ("indeedapply@indeed.com", "Indeed Application: Junior Marketing Assistant"),
    ("noreply@indeed.com", "An update on your application from No Code Sage"),
    ("no-reply@greenhouse.io", "Thank you for applying to Catapult"),
    ("noreply@jobalert.example", "Your Baringa application"),
    ("careers@hirevue.com", "Your interview with Optiver"),
])
def test_real_application_emails_arent_taken_for_alerts(sender, subject):
    assert not gmail.is_job_alert(_email(sender, subject))


def test_a_sync_never_sends_a_job_alert_to_the_model(inbox, user, google, readings):
    apps, mail = inbox
    mail("m1", "LinkedIn <jobs-noreply@linkedin.com>", "Application Engineer at Catapult: up to £45K/year", "See the job.",
         _reading("interview", 1))                       # were it read, this would move Catapult on
    asyncio.run(gmail.sync(user))
    assert _status(user, apps["catapult"]) == "Applied"


async def _finish(user):
    gmail.start_backfill(user, "6m")
    await gmail._backfills[user]["task"]
    return gmail.backfill_status(user)


@pytest.fixture
def past(google, readings, client, user, monkeypatch):
    monkeypatch.setattr(gmail, "start_sync", lambda uid: True)
    gmail._backfills.clear()
    _connect(client)

    def mail(mid, sender, subject, body, reading=None, days_ago=30):
        google.messages[mid] = message(mid, sender, subject, body, days_ago * 24 * 60)
        readings[subject] = reading
    return mail


def _past(kind, n=None, company="Globex", role="Graduate Engineer", confidence="high"):
    return {"kind": kind, "application": n, "confidence": confidence, "company": company, "role": role, "summary": ""}


def _app_named(user, company):
    return next((a for a in tracker.list_applications(user) if a["company"] == company), None)


def test_older_mail_adds_applications_it_shows_were_made_with_the_path_they_took(past, user):
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thank you for applying.",
         _past("received"), days_ago=60)
    past("m2", "Globex <talent@globex.com>", "Interview at Globex", "We'd like to interview you.",
         _past("interview"), days_ago=45)
    past("m3", "Globex <talent@globex.com>", "Your application to Globex", "Unfortunately not.",
         _past("rejected"), days_ago=30)
    state = asyncio.run(_finish(user))

    app = _app_named(user, "Globex")
    assert state["added"]["added"] == 1 and state["read"] == 3 and not state["error"]
    assert app["status"] == "Rejected" and app["job_id"].startswith("email:")
    assert [(s["status"], s["source"]) for s in app["history"]] == [
        ("Applied", "email"), ("Interview", "email"), ("Rejected", "email")]
    assert app["date_applied"] == app["history"][0]["changed_at"][:10]
    assert app["history"][0]["changed_at"] < app["history"][1]["changed_at"] < app["history"][2]["changed_at"]


def test_a_recruiters_approach_doesnt_add_an_application(past, user, client):
    past("m1", "Sarah <sarah@techrecruit.co.uk>", "Interview this week?", "Could I arrange an interview?",
         _past("interview", company="Fintech Co"))
    state = asyncio.run(_finish(user))
    assert _app_named(user, "Fintech Co") is None and state["counts"] == {"dismissed": 1}
    assert [e["decision"] for e in client.get("/gmail/events").json()] == ["dismissed"]


def test_an_unsure_reading_doesnt_add_an_application(past, user):
    past("m1", "Globex <no-reply@greenhouse.io>", "Your application", "Thanks.", _past("received", confidence="medium"))
    asyncio.run(_finish(user))
    assert _app_named(user, "Globex") is None


def test_older_mail_skips_job_alerts_without_the_model(past, user):
    past("m1", "LinkedIn <jobalerts-noreply@linkedin.com>", "Application Engineer at Globex and 5 more jobs", "Jobs.",
         _past("received"))
    state = asyncio.run(_finish(user))
    assert state["counts"] == {"ignored": 1} and _app_named(user, "Globex") is None


def test_an_old_email_fills_in_history_without_moving_the_application_back(past, user):
    app_id = _app(user, "Catapult", "Graduate Software Engineer", "Rejected")
    past("m1", "Catapult <jobs@catapult.com>", "Interview at Catapult", "Catapult would like to interview you.",
         _past("interview", 1, company="Catapult"))
    state = asyncio.run(_finish(user))
    app = _app_named(user, "Catapult")
    assert app["status"] == "Rejected" and state["counts"] == {"noted": 1}
    assert "Interview" in [s["status"] for s in app["history"]]
    assert app["id"] == app_id


def test_an_earlier_confirmation_moves_the_applied_date_back(past, user):
    _app(user, "Catapult", "Graduate Software Engineer", "Applied")
    past("m1", "Catapult <jobs@catapult.com>", "Thanks for applying to Catapult", "Catapult received it.",
         _past("received", 1, company="Catapult"), days_ago=90)
    asyncio.run(_finish(user))
    app = _app_named(user, "Catapult")
    assert app["date_applied"] < time.strftime("%Y-%m-%d") and app["status"] == "Applied"


def test_a_run_carries_on_where_the_last_stopped(past, user, client):
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.", _past("received"))
    asyncio.run(_finish(user))
    past("m2", "Initech <no-reply@greenhouse.io>", "Thanks for applying to Initech", "Thanks.",
         _past("received", company="Initech"))
    assert client.get("/gmail/backfill/count?period=6m").json() == {"period": "6m", "total": 2, "to_read": 1}
    assert asyncio.run(_finish(user))["read"] == 1


def test_stopping_keeps_what_it_found(past, user, google):
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.", _past("received"), days_ago=40)
    past("m2", "Initech <no-reply@greenhouse.io>", "Thanks for applying to Initech", "Thanks.",
         _past("received", company="Initech"), days_ago=20)
    google.messages = dict(reversed(list(google.messages.items())))     # Gmail lists the newest first
    real_read = gmail.read

    async def stop_after_first(email, applications):
        gmail.stop_backfill(user)
        return await real_read(email, applications)
    gmail.read = stop_after_first
    try:
        state = asyncio.run(_finish(user))
    finally:
        gmail.read = real_read
    assert state["read"] == 1 and _app_named(user, "Globex") and not _app_named(user, "Initech")


def test_a_model_that_cant_be_reached_stops_the_run_and_leaves_the_email_unread(past, user):
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.", None)
    state = asyncio.run(_finish(user))
    assert "model" in state["error"] and not tracker.email_seen(user, "m1")


def test_gmail_saying_slow_down_makes_it_wait_and_carry_on(past, user, google, monkeypatch):
    monkeypatch.setattr(gmail, "_QUOTA_WAIT_S", 0)
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.", _past("received"))
    google.slow_down.add("/messages/m1")
    assert asyncio.run(_finish(user))["read"] == 1 and _app_named(user, "Globex")


def test_the_backfill_only_takes_the_periods_it_offers(past, client):
    assert client.post("/gmail/backfill", json={"period": "10y"}).status_code == 400
    assert client.get("/gmail/backfill/count?period=10y").status_code == 400


def test_a_job_board_isnt_taken_for_the_employer(past, user):
    past("m1", "Indeed Apply <indeedapply@indeed.com>", "Indeed Application: Cafe Bar Assistant", "Your application was sent.",
         _past("received", company="Indeed", role="Cafe Bar Assistant"))
    past("m2", "Indeed Apply <indeedapply@indeed.com>", "Indeed Application: Front of House", "Your application was sent.",
         _past("received", company="Unknown", role="Front of House", confidence="medium"))
    asyncio.run(_finish(user))
    apps = {a["job_title"]: a["company"] for a in tracker.list_applications(user)}
    assert apps == {"Cafe Bar Assistant": "Employer not named (via Indeed)", "Front of House": "Employer not named (via Indeed)"}


def test_an_application_whose_emails_name_no_role_is_still_added(past, user):
    past("m1", "Fractile <no-reply@greenhouse.io>", "Thank you for applying to Fractile", "Thanks.",
         _past("received", company="Fractile", role="unspecified position"))
    state = asyncio.run(_finish(user))
    assert _app_named(user, "Fractile")["job_title"] == "Role not stated" and state["added"]["left"] == 0


def test_a_role_from_another_email_fills_in_one_that_names_none(past, user):
    past("m2", "Globex <talent@globex.com>", "Regarding your application", "Unfortunately not.",
         _past("rejected", role=""), days_ago=20)
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.", _past("received"), days_ago=40)
    asyncio.run(_finish(user))
    app = _app_named(user, "Globex")
    assert app["job_title"] == "Graduate Engineer" and app["status"] == "Rejected"


def test_an_interview_from_the_employers_own_address_adds_the_application(past, user):
    past("m1", "Apple <no-reply@apple.com>", "Invitation to interview", "We'd like to interview you.",
         _past("interview", company="Apple", role="Seasonal Specialist"))
    asyncio.run(_finish(user))
    assert _app_named(user, "Apple")["status"] == "Interview"


# ── Replies that don't look like application emails ───────────────────────────────────────────

def test_a_rejection_from_a_job_alerts_address_isnt_taken_for_an_alert():
    email = _email("noreply@jobalerts.leonardojobs.co.uk", "Leonardo Application")
    assert gmail.is_job_alert(email)
    assert not gmail.is_job_alert({**email, "text": "Thank you for applying for the position of Graduate Software "
                                                    "Engineer. We regret that the position you have applied for has been filled."})


def test_an_alert_that_only_mentions_applying_stays_an_alert():
    email = _email("jobalerts-noreply@linkedin.com", "Graduate Software Engineer at Catapult and 12 more jobs")
    assert gmail.is_job_alert({**email, "text": "Apply now with one click. Be an early applicant to these jobs."})


def test_workables_replies_are_searched_for_and_read(past, user):
    assert "workablemail.com" in gmail._past_query("6m")
    _app(user, "Validus", "Junior Python Software Engineer", "Applied")
    past("m1", "Validus <noreply@candidates.workablemail.com>", "Junior Python Software Engineer - Validus",
         "We regret to inform you that your application has not been selected.",
         _past("rejected", 1, company="Validus", role="Junior Python Software Engineer"), days_ago=-1)
    state = asyncio.run(_finish(user))
    assert state["counts"] == {"applied": 1} and _app_named(user, "Validus")["status"] == "Rejected"


# ── One application, however its emails word it ───────────────────────────────────────────────

def _apps_at(user, company):
    return [a for a in tracker.list_applications(user) if a["company"] == company]


def test_follow_ups_that_word_the_role_differently_stay_on_one_application(past, user):
    past("m1", "LinkedIn <jobs-noreply@linkedin.com>", "Ada, your application was sent to CarbonTrac", "Sent.",
         _past("received", company="CarbonTrac", role="Full Stack Engineer - Intern"), days_ago=30)
    past("m2", "CarbonTrac <hr@carbontrac.io>", "Interview - CarbonTrac Intern", "Let's talk.",
         _past("interview", company="CarbonTrac", role="Full Stack Engineer Intern"), days_ago=25)
    past("m3", "CarbonTrac <hr@carbontrac.io>", "Follow-up on your application", "We'd like to offer you the role.",
         _past("offer", company="CarbonTrac", role="Full Stack Developer Intern"), days_ago=15)
    asyncio.run(_finish(user))
    apps = _apps_at(user, "CarbonTrac")
    assert len(apps) == 1 and apps[0]["status"] == "Offer" and apps[0]["job_title"] == "Full Stack Engineer - Intern"
    assert [s["status"] for s in apps[0]["history"]] == ["Applied", "Interview", "Offer"]


def test_a_reply_in_the_same_thread_is_the_same_application_whatever_it_calls_the_role(past, user, google):
    past("m1", "Alvan <hr@alvan.co.uk>", "Invitation to Interview", "Please come in.",
         _past("interview", company="Alvan", role="Made Smarter"), days_ago=20)
    past("m2", "Alvan <hr@alvan.co.uk>", "RE: Invitation to Interview", "See you then.",
         _past("interview", company="Alvan", role="Digital placement"), days_ago=18)
    google.messages["m2"]["threadId"] = google.messages["m1"]["threadId"]
    asyncio.run(_finish(user))
    assert len(_apps_at(user, "Alvan")) == 1


def test_two_confirmations_are_two_applications_however_alike_their_roles(past, user):
    past("m1", "LinkedIn <jobs-noreply@linkedin.com>", "Ada, your application was sent to Hunter Bond", "Sent.",
         _past("received", company="Hunter Bond", role="Graduate Software Engineer - Python"), days_ago=30)
    past("m2", "LinkedIn <jobs-noreply@linkedin.com>", "Ada, your application was sent to Hunter Bond again", "Sent.",
         _past("received", company="Hunter Bond", role="Junior Software Engineer - Finance"), days_ago=28)
    asyncio.run(_finish(user))
    assert len(_apps_at(user, "Hunter Bond")) == 2


def test_a_follow_up_that_could_be_about_several_applications_isnt_guessed(past, user):
    # (A "Technology Graduate Scheme" would be the same job as the "Technology Graduate Programme": see same_job.)
    past("m1", "Glencore <hr@glencore.com>", "Your Glencore graduate application", "Received.",
         _past("received", company="Glencore", role="Technology Analyst Scheme"), days_ago=40)
    past("m2", "Glencore <hr@glencore.com>", "Your Glencore technology application", "Received.",
         _past("received", company="Glencore", role="Technology Programme"), days_ago=38)
    past("m3", "Glencore <hr@glencore.com>", "Your Glencore application", "Unfortunately not.",
         _past("rejected", company="Glencore", role="Technology Graduate Programme"), days_ago=20)
    asyncio.run(_finish(user))
    assert {a["job_title"]: a["status"] for a in _apps_at(user, "Glencore")} == {
        "Technology Analyst Scheme": "Applied", "Technology Programme": "Applied",
        "Technology Graduate Programme": "Rejected"}


def test_a_follow_up_long_after_isnt_tied_to_an_old_application(past, user):
    past("m1", "Globex <no-reply@greenhouse.io>", "Thanks for applying to Globex", "Thanks.",
         _past("received", role="Data Engineer"), days_ago=300)
    past("m2", "Globex <no-reply@greenhouse.io>", "Your application to Globex", "Unfortunately not.",
         _past("rejected", role="Senior Data Engineer II"), days_ago=20)
    asyncio.run(_finish(user))
    assert {a["job_title"]: a["status"] for a in _apps_at(user, "Globex")} == {
        "Data Engineer": "Applied", "Senior Data Engineer II": "Rejected"}


def test_an_assessment_name_isnt_taken_for_the_role(past, user):
    past("m1", "PwC <no-reply@myworkday.com>", "Confirming your PwC job application", "Thanks.",
         _past("received", company="PwC", role="Graduate Technology"), days_ago=20)
    past("m2", "PwC <careers@pwc.com>", "Reminder: complete your PwC assessment", "Please complete it.",
         _past("assessment", company="PwC", role="Online Assessment"), days_ago=15)
    asyncio.run(_finish(user))
    apps = _apps_at(user, "PwC")
    assert [(a["job_title"], a["status"]) for a in apps] == [("Graduate Technology", "Responded")]


def test_a_confirmation_just_after_a_step_doesnt_undo_it(past, user):
    past("m1", "Optiver <jobs@optiver.com>", "Optiver - Assessment invitation coming soon", "A test follows.",
         _past("assessment", company="Optiver", role="Graduate Software Engineer"), days_ago=20)
    past("m2", "Optiver <jobs@optiver.com>", "Thank you for applying to Optiver", "Thanks.",
         _past("received", company="Optiver", role="Graduate Software Engineer"), days_ago=20)
    asyncio.run(_finish(user))
    assert _app_named(user, "Optiver")["status"] == "Responded"


def test_a_confirmation_well_after_a_rejection_means_they_applied_again(past, user):
    past("m1", "Roku <jobs@roku.com>", "Thank you for applying to Roku", "Thanks.",
         _past("received", company="Roku", role="Software Engineer Intern"), days_ago=200)
    past("m2", "Roku <jobs@roku.com>", "Your application for an internship with Roku", "Unfortunately not.",
         _past("rejected", company="Roku", role="Software Engineer Intern"), days_ago=120)
    past("m3", "Roku <jobs@roku.com>", "Thank you for applying again to Roku", "Thanks.",
         _past("received", company="Roku", role="Software Engineer Intern"), days_ago=30)
    asyncio.run(_finish(user))
    app = _app_named(user, "Roku")
    assert app["status"] == "Applied" and [s["status"] for s in app["history"]] == ["Applied", "Rejected", "Applied"]


def test_a_boards_confirmation_for_another_role_is_another_application(past, user):
    _app(user, "Intellect Group", "Junior AI Engineer", "Applied")
    past("m1", "LinkedIn <jobs-noreply@linkedin.com>", "Ada, your application was sent to Intellect Group", "Sent.",
         _past("received", 1, company="Intellect Group", role="Junior Data Scientist"))
    past("m2", "LinkedIn <jobs-noreply@linkedin.com>", "Ada, your application was sent to Intellect Group Ltd", "Sent.",
         _past("received", 1, company="Intellect Group", role="Graduate AI Engineer"))    # the same job, by its words
    asyncio.run(_finish(user))
    assert sorted(a["job_title"] for a in _apps_at(user, "Intellect Group")) == ["Junior AI Engineer", "Junior Data Scientist"]


def test_add_all_moves_an_application_it_links_a_rejection_to(inbox, user, client):
    apps, mail = inbox
    con = sqlite3.connect(tracker._DB_PATH)     # applied last week, turned down an hour ago
    con.execute("UPDATE status_history SET changed_at='2020-01-01T00:00:00+00:00' WHERE application_id=?", (apps["catapult"],))
    con.commit()
    con.close()
    mail("a1", "Catapult <jobs@catapult.com>", "Your application to Catapult", "Unfortunately not.",
         {**_reading("rejected", None, company="Catapult"), "role": "Graduate Software Engineer"})
    asyncio.run(gmail.sync(user))
    assert client.post("/gmail/events/track-all").json()["linked"] == 1
    assert _status(user, apps["catapult"]) == "Rejected"


def test_add_all_doesnt_let_an_old_email_undo_a_newer_status(inbox, user, client):
    apps, mail = inbox
    tracker.update_status(apps["catapult"], "Interview", user_id=user)
    mail("a1", "Catapult <jobs@catapult.com>", "Thanks for applying to Catapult", "Received.",
         {**_reading("received", None, company="Catapult"), "role": "Graduate Software Engineer"}, minutes_ago=5000)
    asyncio.run(gmail.sync(user))
    client.post("/gmail/events/track-all")
    assert _status(user, apps["catapult"]) == "Interview"


# ── A survey about the hiring process isn't a step in the application ─────

_SURVEY = "Hi Timothy, Thanks for applying to Zego. To improve our hiring practices, we are asking that you complete our " \
          "anonymous survey. It's optional, but your help would be greatly appreciated."


def _read_survey_as(monkeypatch, kind, subject, text):
    async def model(system, user, **kwargs):
        return {"kind": kind, "application": 1, "confidence": "high", "company": "Zego", "role": "", "summary": "x"}
    monkeypatch.setattr(agent, "_llm_json", model)
    email = {**_email("noreply@candidates.workablemail.com", subject), "text": text, "received_at": "2026-09-01T18:15:51+00:00"}
    apps = [{"id": "a", "company": "Zego", "job_title": "Software Engineer", "status": "Applied"}]
    return asyncio.run(gmail.read(email, apps))


def test_a_hiring_survey_read_survey_as_an_assessment_changes_nothing(monkeypatch):
    reading = _read_survey_as(monkeypatch, "assessment", "Complete our anonymous survey - Zego", _SURVEY)
    assert reading["kind"] == "other"
    assert gmail.proposed_change("Applied", reading["kind"]) == (None, False)


@pytest.mark.parametrize("subject, text", [
    ("Zego: your online assessment", "Please complete the assessment by Friday. Afterwards, a short survey about our hiring process is optional."),
    ("Next steps at Zego", "Please complete this coding challenge. We also run a recruitment survey."),
    ("Your Zego video interview", "Record your video interview by Friday. Our candidate experience survey follows."),
])
def test_a_real_test_that_also_mentions_a_survey_stays_an_assessment(monkeypatch, subject, text):
    assert _read_survey_as(monkeypatch, "assessment", subject, text)["kind"] == "assessment"


def test_a_questionnaire_for_the_job_stays_an_assessment(monkeypatch):
    text = "Please complete these few short questions to finish your application for the Software Engineer role."
    assert _read_survey_as(monkeypatch, "assessment", "Finish your application", text)["kind"] == "assessment"


def test_a_survey_only_ever_stops_an_assessment_reading(monkeypatch):
    # A rejection that happens to ask for feedback on the hiring process is still a rejection
    text = "Unfortunately we won't be progressing your application. Please take our survey on our hiring process."
    assert _read_survey_as(monkeypatch, "rejected", "Your application to Zego", text)["kind"] == "rejected"
