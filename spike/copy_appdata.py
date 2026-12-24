"""Copies the live app data the practice run needs to /tmp/appdata-sb (the databases through SQLite's backup)."""
import os
import shutil
import sqlite3

SRC, DST = "/appdata", "/tmp/appdata-sb"
shutil.rmtree(DST, ignore_errors=True)
os.makedirs(DST)
for name in ("applications.db", "jobs.db"):
    src, dst = sqlite3.connect(f"{SRC}/{name}"), sqlite3.connect(f"{DST}/{name}")
    src.backup(dst)
    src.close(), dst.close()
for folder in ("cvs", "pdfs", "autopilot"):
    if os.path.isdir(f"{SRC}/{folder}"):
        shutil.copytree(f"{SRC}/{folder}", f"{DST}/{folder}")
print("copied:", sorted(os.listdir(DST)))
