"""tmpdir.py -- temporary folders for the test tools, removed when the tool exits, and never a live server's data.

isolate() comes before loginserver is imported: whatever this machine's own server uses (MW_STATE_DIR,
MW_ACCOUNTS_DB, MW_CHARACTERS_DB) is replaced by an empty folder and the test databases, if any are given.

make(prefix) returns a new folder under the system temp folder. At exit it closes the store's database files if
loginserver was imported, and its log (Windows will not delete open files) and removes the folder."""
import atexit
import os
import shutil
import sys
import tempfile
import urllib.parse

_dirs = []
_state = None
MARIADB = {"ACCOUNTS": "", "CHARACTERS": ""}  # the test databases in use


def make(prefix="mw-test-"):
    path = tempfile.mkdtemp(prefix=prefix)
    _dirs.append(path)
    return path


def empty(url):
    """Drop every table in a MariaDB test database."""
    if "test" not in urllib.parse.unquote(urllib.parse.urlsplit(url).path):
        sys.exit(f"{url}: the name of a test database must contain 'test' (its tables are dropped)")
    import db
    con = db.MariaDB(url)
    con.execute("SET foreign_key_checks = 0")
    for (table,) in con.execute("SHOW TABLES").fetchall():
        con.execute(f"DROP TABLE `{table}`")
    con.close()


def isolate(prefix="mw-test-", state=None, databases=True):
    """Point the server code at an empty folder (state, or a new one). With MW_TEST_ACCOUNTS_DB /
    MW_TEST_CHARACTERS_DB it uses those MariaDB databases, after dropping every table in them. Only the first call
    does anything, so a test can import another one. Returns the folder."""
    global _state
    if _state:
        return _state
    _state = state or make(prefix)
    os.makedirs(_state, exist_ok=True)
    os.environ["MW_STATE_DIR"] = _state
    for kind in MARIADB:
        os.environ.pop(f"MW_{kind}_DB", None)
        url = os.environ.get(f"MW_TEST_{kind}_DB", "") if databases else ""
        if url:
            empty(url)
            os.environ[f"MW_{kind}_DB"] = MARIADB[kind] = url
    return _state


@atexit.register
def _clean():
    ls = sys.modules.get("loginserver")
    store = getattr(ls, "STORE", None) if ls else None
    for name in ("con", "reader"):
        try:
            getattr(store, name).close()
        except Exception:  # noqa: BLE001 -- not opened, or already closed
            pass
    try:
        ls.LOG.close()
    except Exception:  # noqa: BLE001
        pass
    for name in ("ACCOUNTS", "BANS"):
        try:
            getattr(ls, name).con.close()
        except Exception:  # noqa: BLE001
            pass
    for path in _dirs:
        shutil.rmtree(path, ignore_errors=True)
