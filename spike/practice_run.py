"""
A practice autopilot run of one job in the shared browser: the worktree's code, a COPY of the app data
(/tmp/appdata-sb, see copy_appdata.py), and the Windrush Chrome on the host. Practice only: `live` is forced off,
so nothing is sent. Prints what happened with the user's details masked and no field values.
Run: docker exec -e APP_DATA_PATH=/tmp/appdata-sb -e WINDRUSH_BROWSER_CDP=http://host.docker.internal:9222
     -w /tmp/sb windrush-api-1 python spike/practice_run.py <job_id>
"""
import asyncio
import json
import logging
import os
import sys

sys.path.insert(0, "/tmp/sb")
assert os.environ.get("APP_DATA_PATH") == "/tmp/appdata-sb", "only ever on the copy of the app data"
assert os.environ.get("WINDRUSH_BROWSER_CDP"), "the shared browser's address is needed"

from app import autopilot, jobs_db, pdf_generator, tracker  # noqa: E402

JOB_ID = sys.argv[1]
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

tracker.init_db()
jobs_db.init_db()
pdf_generator.init_pdf_dir(os.environ["APP_DATA_PATH"])

real_settings = autopilot.settings
autopilot.settings = lambda user_id: {**real_settings(user_id), "live": False}   # practice, whatever is saved

user_id = None
if not user_id:
    import sqlite3
    con = sqlite3.connect(os.path.join(os.environ["APP_DATA_PATH"], "applications.db"))
    user_id = con.execute("select user_id from autopilot_runs where job_id = ?", (JOB_ID,)).fetchone()[0]
    con.close()

persona = tracker.get_user_persona(user_id) or {}
private = set()


def collect(value):
    if isinstance(value, dict):
        for v in value.values():
            collect(v)
    elif isinstance(value, list):
        for v in value:
            collect(v)
    elif isinstance(value, (str, int, float)) and len(str(value).strip()) >= 3:
        private.add(str(value).strip())


collect(persona.get("core_info") or {})


def mask(text) -> str:
    text = str(text)
    for value in sorted(private, key=len, reverse=True):
        text = text.replace(value, "<hidden>")
    return text


async def main():
    from datetime import datetime, timezone
    # As autopilot.start() does, so the step it is on can be followed.
    autopilot._runs[user_id] = autopilot._Run(started_at=datetime.now(timezone.utc).isoformat(), live=False)
    task = asyncio.create_task(autopilot.run(user_id, JOB_ID))
    last = ""
    while not task.done():
        state = autopilot._runs.get(user_id)
        step = getattr(state, "step", "") if state else ""
        if step and step != last:
            print("step:", mask(step), flush=True)
            last = step
        await asyncio.sleep(2)
    return task.result()


result = asyncio.run(main())
print("result:", mask(json.dumps(result)))
row = tracker.autopilot_row(user_id, JOB_ID) or {}
print("outcome:", row.get("outcome"), "| practice:", row.get("practice"), "| hold:", row.get("hold"),
      "| submit clicked:", bool(row.get("submit_clicked_at")))
for reason in row.get("reasons") or []:
    print("reason:", mask(reason)[:300])
receipt = row.get("receipt") or []
if isinstance(receipt, str):
    receipt = json.loads(receipt or "[]")
for item in receipt:
    print("receipt:", item.get("status"), "|", mask(item.get("label"))[:80], "|", mask(item.get("why"))[:120])
