"""Prints the error lines of a run log with the user's details masked (run in the container, on the data copy)."""
import re
import sqlite3
import sys

sys.path.insert(0, "/tmp/sb")
from app import tracker  # noqa: E402

tracker.init_db()
uid = sqlite3.connect("/tmp/appdata-sb/applications.db").execute("select user_id from autopilot_runs limit 1").fetchone()[0]
persona = tracker.get_user_persona(uid) or {}
vals = set()


def walk(v):
    if isinstance(v, dict):
        for x in v.values():
            walk(x)
    elif isinstance(v, list):
        for x in v:
            walk(x)
    elif isinstance(v, (str, int, float)) and len(str(v).strip()) >= 3:
        vals.add(str(v).strip())


walk(persona.get("core_info") or {})


def mask(t):
    for v in sorted(vals, key=len, reverse=True):
        t = t.replace(v, "<hidden>")
    t = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", t)
    return re.sub(r"\+?\d[\d ]{7,}\d", "<number>", t)


for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    for m in re.finditer(sys.argv[2], line):
        print(mask(line[max(0, m.start() - 160): m.start() + 260]).replace("\\n", " "))
        print("---")
