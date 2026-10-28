"""Definitive migration test.

One clean subprocess for each scenario, running the EXACT production startup
path (init_db -> stdlib legacy cleanup -> create_all) and then the real ORM
new-user insert. Prints a single JSON verdict line for the parent to parse.

Scenarios:
  fresh  - no DB file at all (first install)
  legacy - v2 DB: users.plan_id NOT NULL -> plans(id), plans/payments/subscriptions
  second - run init_db twice on an already-migrated legacy DB (idempotency)
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys

PY = "/root/mail2tg/.venv/bin/python"
CWD = "/root/mail2tg"
SEED = "/tmp/legacy_t_seed.db"          # pristine v2 snapshot of the live DB
ENCKEY = base64.urlsafe_b64encode(b"m2tg-test-fernet-key-000").decode()


def child(db: str) -> int:
    """Clean-process run of the real startup path + ORM insert probe."""
    prog = f'''
import os, asyncio, sqlite3
os.environ["DB_PATH"] = {db!r}
import app.db.database as DB
DB._engine = None; DB._session_factory = None
import app.imap._syncdb as s
s._engine = None; s._SFactory = None
import app.crypto as C
C._fernet = None

asyncio.run(DB.init_db())               # == production startup

# the insert that used to fail (new user via the real bot code path)
import app.bot.bot as bot
u = asyncio.run(bot.ensure_user(777777))
assert u.status == "active", u.status

c = sqlite3.connect({db!r}); c.execute("PRAGMA foreign_keys=ON")
cols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
tables = {{r[0] for r in c.execute("select name from sqlite_master where type='table'")}}
users = c.execute("select tg_id,status from users").fetchall()
fk = c.execute("PRAGMA foreign_key_check").fetchall()
mb = c.execute("select count(*) from mailboxes").fetchone()[0]
c.close()
import json
print(json.dumps(dict(cols=cols, tables=sorted(tables), users=users,
                      fk=fk, mailboxes=mb)))
'''
    env = {**os.environ, "PYTHONPATH": CWD, "BOT_TOKEN": "123:test",
           "ADMIN_PASSWORD": "x", "ENCRYPTION_KEY": ENCKEY, "DB_PATH": db}
    r = subprocess.run([PY, "-c", prog], cwd=CWD, env=env,
                       capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    if r.returncode:
        print(f"    child rc={r.returncode}")
        print("    " + "\n    ".join((r.stderr or "") .splitlines()[-12:]))
        return 2
    data = json.loads(r.stdout.strip().splitlines()[-1])

    users = data["users"]            # list of [tg_id, status]
    ver = (
        "plans" not in data["tables"]
        and "payments" not in data["tables"]
        and "subscriptions" not in data["tables"]
        and "plan_id" not in data["cols"]
        and "credits_cents" not in data["cols"]
        and any(u[0] == 777777 and u[1] == "active" for u in users)
        and not data["fk"]
    )
    print("    " + json.dumps(data))
    return 1 if ver else 3


def prep_legacy(db: str) -> bool:
    for e in ("", "-wal", "-shm", "-journal"):
        pathlib.Path(db + e).unlink(missing_ok=True)
    shutil.copy(SEED, db)
    c = sqlite3.connect(db)
    is_v2 = ("plan_id" in [r[1] for r in c.execute("PRAGMA table_info(users)")]
             and "payments" in [r[0] for r in
                               c.execute("select name from sqlite_master where type='table'")])
    c.close()
    return is_v2


def prep_fresh(db: str) -> None:
    for e in ("", "-wal", "-shm", "-journal"):
        pathlib.Path(db + e).unlink(missing_ok=True)


def main() -> int:
    codes = {}
    is_v2 = prep_legacy("/tmp/mig_legacy.db")
    print(f"seed is v2-legacy: {is_v2}")
    print("LEGACY:  startup + new-user insert")
    codes["legacy"] = child("/tmp/mig_legacy.db")
    print("LEGACY:  second init (idempotency)")
    codes["legacy2"] = child("/tmp/mig_legacy.db")
    prep_fresh("/tmp/mig_fresh.db")
    print("FRESH:   startup + new-user insert")
    codes["fresh"] = child("/tmp/mig_fresh.db")

    print()
    for k in ("legacy", "fresh", "legacy2"):
        print(f"  {'PASS' if codes.get(k) == 1 else 'FAIL'}  {k}")
    return 0 if all(v == 1 for v in codes.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
