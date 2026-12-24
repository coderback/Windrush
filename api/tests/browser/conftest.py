"""Real-browser tests: every temporary file they make goes in one folder, removed when they finish.

browser-use gives each session a temporary profile folder it never removes (about 10 MB each), and a full run makes
over a hundred, so without this they pile up in the system temp folder."""
import shutil
import tempfile

import pytest


@pytest.fixture(scope="session", autouse=True)
def _one_temp_folder():
    root = tempfile.mkdtemp(prefix="windrush-browser-tests-")
    before = tempfile.tempdir
    tempfile.tempdir = root
    try:
        yield
    finally:
        tempfile.tempdir = before
        shutil.rmtree(root, ignore_errors=True)
