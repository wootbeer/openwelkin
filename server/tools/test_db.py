# MarsWar server emulator. Copyright (C) 2026 the MarsWar emulator contributors.
# Licensed under the GNU Affero General Public License v3 or later; see LICENSE.
"""test_db.py -- the storage: everything survives a restart, old JSON files are imported once, a character name is
taken only once, and hostile text stays plain text. Runs in a temporary folder, on SQLite.

To run the same checks on MariaDB, give two empty test databases (every table in them is dropped first, so their
names must contain "test"): MW_TEST_ACCOUNTS_DB=mariadb://user@host/mw_test_accounts,
MW_TEST_CHARACTERS_DB=mariadb://user@host/mw_test_characters, and MW_DB_PASSWORD. The JSON import and old-database
checks always use SQLite files."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TOOLS))
sys.path.insert(0, TOOLS)  # to_mariadb
root = tempfile.mkdtemp(prefix="mw-db-")
import tmpdir  # noqa: E402
tmpdir.isolate(state=root)
import db  # noqa: E402

MARIADB = tmpdir.MARIADB
print("storage:", ", ".join(f"{k.lower()} in MariaDB" if u else f"{k.lower()} in SQLite" for k, u in MARIADB.items()))
import loginserver as ls  # noqa: E402

fails = []
EVIL = "x'); DROP TABLE characters;--"


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def reopen():
    """What a restart sees."""
    ls.STORE.flush()
    ls.STORE.con.close()
    ls.STORE.reader.close()
    ls.STORE = ls.Store()


def counts(table):
    return ls.STORE.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def characters():
    cid = ls.STORE.create("alice", "Alpha", gender=1, model=32, state=1, raw="00ff")
    check("second use of a name is refused", ls.STORE.create("bob", "ALPHA", gender=0, model=0, state=1, raw="") is None)
    ls.STORE.add_stats(cid, kills=2, money=-50, battle_time=1.5)
    ls.STORE.add_log(cid, "first")
    ls.STORE.add_log(cid, EVIL)
    ls.STORE.buy(cid, {"goods": 3, "item": 3103, "days": 30, "expires": 0, "active": False}, "money", 100)
    ls.STORE.activate(cid, 1)
    talent = next(iter(ls.TALENTS))
    ls.STORE.learn_talent(cid, talent, 5)
    before = json.dumps(ls.STORE.by_id(cid), sort_keys=True)
    reopen()
    check("a character survives a restart unchanged", json.dumps(ls.STORE.by_id(cid), sort_keys=True) == before,
          f"{before}\n{ls.STORE.by_id(cid)}")
    check("money stays a whole number", isinstance(ls.STORE.stats(cid)["money"], int))
    check("ids carry on after a restart", ls.STORE.create("bob", "Bravo", gender=0, model=0, state=1, raw="") == cid + 1)
    check("names are remembered after a restart", ls.STORE.name_taken("alpha"))
    ls.STORE.add_stats(cid, talent_reset=0)
    money = ls.STORE.stats(cid)["money"]
    check("forgetting talents works", ls.STORE.reset_talents(cid) == 0 and not ls.STORE.talents(cid))
    check("and costs crystal", ls.STORE.stats(cid)["money"] == money - ls.TALENT_RESET_CRYSTAL)
    check("and goes back to the basic robot", "robot" not in ls.STORE.by_id(cid))
    reopen()
    check("forgotten talents stay forgotten", not ls.STORE.talents(cid))
    check("no talents, nothing to forget", ls.STORE.reset_talents(cid) == 14005)
    ls.STORE.learn_talent(cid, talent, 5)
    check("forgetting again has to wait", ls.STORE.reset_talents(cid) == 14003 and ls.STORE.talents(cid))
    ls.STORE.add_stats(cid, talent_reset=-ls.TALENT_RESET_WAIT * 2 - ls.STORE.stats(cid)["talent_reset"])
    ls.STORE.add_stats(cid, money=-ls.STORE.stats(cid)["money"])
    check("forgetting needs the crystal", ls.STORE.reset_talents(cid) == 24010 and ls.STORE.talents(cid))
    check("a name finds its character after a restart", ls.STORE.id_of_name("ALPHA") == cid)
    ls.TOP_EVERY = 0
    ls.STORE.add_stats(cid + 1, kills=5)
    top = ls.STORE.top("kills")
    check("rankings sort best first", [r[0] for r in top[:2]] == [cid + 1, cid] and top[0][3] == 5, str(top))
    ls.TOP_EVERY = 60
    ls.STORE.add_stats(cid, kills=50)
    ls.STORE.top("kills")
    check("and are kept for a while", ls.STORE.top("kills")[0][0] == cid + 1)
    ls.TOP_EVERY = 0
    check("today counts too", ls.STORE.stats(cid)["kills_day"] == 52 and ls.STORE.stats(cid)["kills_month"] == 52)
    day = ls.STORE.top("kills", "day")
    check("a period ranks what was earned in it", [r[:4:3] for r in day[:2]] == [(cid, 52), (cid + 1, 5)], str(day))
    ls.STORE.add_stats(cid + 1, kills=-ls.STORE.stats(cid + 1)["kills"], talent_reset=0)
    ls.STORE.add_stats(cid, money=3)
    check("other stats leave the periods alone", ls.STORE.stats(cid)["kills_day"] == 52)
    with ls.STORE.lock:  # as if the kills were yesterday
        ls.STORE.by_id(cid)["stats"]["at_day"] -= 1
        ls.STORE.mark_dirty(cid, stats={"at_day"})
    check("yesterday is not today, and nothing earned is not listed", ls.STORE.top("kills", "day") == [],
          str(ls.STORE.top("kills", "day")))
    ls.STORE.add_stats(cid, kills=1)
    reopen()
    st = ls.STORE.stats(cid)
    check("a new day starts again", st["kills_day"] == 1 and st["kills_week"] == 53 and st["at_day"] == ls.period_now("day"),
          str(st))
    check("and a new period is saved as such", ls.STORE.top("kills", "day")[0][:4:3] == (cid, 1))
    ls.STORE.add_stats(cid, weapon3101=2)
    check("kills with a weapon list only who made them", [r[:4:3] for r in ls.STORE.top("weapon3101")] == [(cid, 2)]
          and [r[:4:3] for r in ls.STORE.top("weapon3101", "week")] == [(cid, 2)])
    ls.STORE.by_id(cid)["stats"]["at_week"] -= 1
    ls.STORE.add_stats(cid, honor=1)
    check("a new week starts weapon kills again too", ls.STORE.stats(cid)["weapon3101_week"] == 0
          and ls.STORE.top("weapon3101", "week") == [] and ls.STORE.stats(cid)["weapon3101"] == 2)
    ls.TOP_EVERY = 60
    with ls.STORE.lock:  # a whole-character change waiting for the batch, then a stats-only one on top of it
        ls.STORE.by_id(cid)["state"] = 7
        ls.STORE.mark_dirty(cid)
    ls.STORE.add_stats(cid, honor=2)
    honor = ls.STORE.stats(cid)["honor"]
    reopen()
    check("a stats change does not hide another waiting change", ls.STORE.by_id(cid)["state"] == 7
          and ls.STORE.stats(cid)["honor"] == honor)
    ls.STORE.add_stats(cid, kills=1)
    check("a stats-only batch writes only those stats", ls.STORE.changed == {cid: {"kills", "kills_day", "kills_week",
                                                                                  "kills_month"}}, str(ls.STORE.changed))
    reopen()
    check("and they are saved", ls.STORE.stats(cid)["kills_day"] == 2)
    ls.STORE.set_contact(cid, "friends", cid + 1, True)
    ls.STORE.set_contact(cid, "blocked", cid + 1, True)
    ls.STORE.set_contact(cid, "friends", cid + 1, True)
    reopen()
    check("friend and block lists survive a restart", ls.STORE.contacts(cid, "friends") == [cid + 1]
          and ls.STORE.contacts(cid, "blocked") == [cid + 1])
    ls.STORE.set_contact(cid, "friends", cid + 1, False)
    reopen()
    check("a removed friend stays removed", not ls.STORE.contacts(cid, "friends"))
    for n in range(ls.MAX_CONTACTS):
        ls.STORE.set_contact(cid, "blocked", 100000 + n, True)
    check("the lists have a limit", len(ls.STORE.contacts(cid, "blocked")) == ls.MAX_CONTACTS)
    with ls.STORE.lock:
        ls.STORE.by_id(cid).setdefault("items", []).append({"item": 3101, "days": 0, "expires": 0, "active": True})
    check("an item goes in use", ls.STORE.set_in_use(cid, 3101, 7))
    reopen()
    check("its in-use slot survives a restart", [it.get("equipped") for it in ls.STORE.items(cid)
                                                 if it["item"] == 3101 and it.get("active")][-1:] == [7])
    with ls.STORE.lock:
        ls.STORE.by_id(cid)["items"].append({"item": 3102, "days": 1, "expires": int(time.time()) - 5, "active": True})
    with ls.STORE.lock:
        ls.STORE.by_id(cid)["items"].append({"item": 3104, "days": 0, "expires": 0, "active": True})
    ls.STORE.set_in_use(cid, 3101, 0)
    check("the newest weapon goes to battle", ls.loadout_weapon(cid) == 3104)
    check("unless another is in use", ls.STORE.set_in_use(cid, 3101, 2) and ls.loadout_weapon(cid) == 3101)
    check("the lowest slot wins", ls.STORE.set_in_use(cid, 3104, 1) and ls.loadout_weapon(cid) == 3104)
    ls.STORE.set_in_use(cid, 3104, 0)
    if 1301 in ls.ROBOTS:  # needs the client's data (setup_data.py)
        check("a heavy robot gets its body's slot", ls.ROBOTS[1301][3:] == (1, 0) and ls.ROBOTS[1311][3:] == (2, 2))
        with ls.STORE.lock:
            ls.STORE.by_id(cid)["robot"] = 1301
        ls.HEAVY_ROBOTS = False
        check("heavies can be switched off", ls.player_robot(cid) == ls.DEFAULT_ROBOT)
        ls.HEAVY_ROBOTS = True
        check("switched on: a heavy gets a heavy weapon, not the walker's in use",
              ls.player_robot(cid) == 1301 and ls.loadout_weapon(cid) == 3302)
        parts = ls.robot_parts(cid, 5000001, (0.0, 0.0, 0.0))
        check("and one slot with that weapon", len(parts) == 4 and parts[3][0] == 3302)
        ls.HEAVY_ROBOTS = False
        with ls.STORE.lock:
            ls.STORE.by_id(cid)["robot"] = ls.DEFAULT_ROBOT
    check("an expired item is listed", 3102 in ls.STORE.expired(cid) and 3101 not in ls.STORE.expired(cid))
    check("and cannot go in use", not ls.STORE.set_in_use(cid, 3102, 1))
    ls.STORE.save_suite(cid, 7, "Fast 1311 0 0 0 2 3101 3102 0")
    ls.STORE.save_suite(cid, 8, EVIL)
    ls.STORE.save_suite(cid, 7, "Faster 1311 0 0 0 0 0")
    reopen()
    check("loadout presets survive a restart", ls.STORE.suites(cid) == {7: "Faster 1311 0 0 0 0 0", 8: EVIL})
    for n in range(ls.MAX_SUITES):
        ls.STORE.save_suite(cid, 100 + n, "x")
    check("presets have a limit", len(ls.STORE.suites(cid)) == ls.MAX_SUITES
          and ls.STORE.save_suite(cid, 7, "changed"), str(len(ls.STORE.suites(cid))))
    for n in range(ls.LOG_KEEP + 20):
        ls.STORE.add_log(cid, f"line {n}")
    reopen()
    log_ = ls.STORE.event_log(cid)
    check("the event log keeps the newest lines", len(log_) == ls.LOG_KEEP and log_[-1][2] == f"line {ls.LOG_KEEP + 19}")
    check("the database trims it too", counts("event_log") == ls.LOG_KEEP)


def hostile():
    """Text a player controls, sent straight to the storage calls (the handlers refuse most of it earlier)."""
    cid = ls.STORE.create(EVIL, EVIL, gender=0, model=0, state=1, raw="")
    ls.STORE.add_log(cid, EVIL)
    reopen()
    check("hostile character text is stored as text", ls.STORE.by_id(cid)["name"] == EVIL and ls.STORE.account_of(cid) == EVIL)
    check("the characters table is still there", counts("characters") >= 3)
    check("hostile login makes one plain account", ls.ACCOUNTS.check(EVIL, b"pw") == "created" and ls.ACCOUNTS.exists(EVIL))
    check("' OR '1'='1 finds nothing", not ls.ACCOUNTS.exists("' OR '1'='1"))
    ls.BANS.add("accounts", EVIL, 0, EVIL, EVIL)
    ls.BANS = ls.Bans()
    check("a ban survives a restart", ls.BANS.account(EVIL)["reason"] == EVIL)
    check("unban", ls.BANS.remove("accounts", EVIL) and not ls.Bans().account(EVIL))
    source = open(db.__file__, encoding="utf-8").read() + open(ls.__file__, encoding="utf-8").read()
    built = re.findall(r'(?:execute|executemany)\(f["\']|(?:execute|executemany)\([^)\n]*["\'] *[%+]', source)
    check("no query is built from strings", not built, str(built))


def accounts():
    check("new account", ls.ACCOUNTS.check("erin", b"pw") == "created")
    check("right password", ls.ACCOUNTS.check("erin", b"pw") == "ok")
    check("wrong password", ls.ACCOUNTS.check("erin", b"no") == "bad")
    check("role", ls.ACCOUNTS.set_role("erin", "gm") and ls.ACCOUNTS.role("erin") == "gm")
    check("role of nobody", not ls.ACCOUNTS.set_role("nobody", "gm") and ls.ACCOUNTS.role("nobody") == "player")


def help_log():
    """The tutorial video plays once: at rank level 1, then the help log has its event. New player tips are off."""
    check("new player tips are off unless MW_HELP_TIPS=1", ls.HELP_TIPS == (os.environ.get("MW_HELP_TIPS") == "1"))
    cid = ls.STORE.create("hana", "Hotel", gender=0, model=0, state=1, raw="")
    check("help log: empty, and not marked below rank level 1", ls.help_log_for(cid) == "" and ls.help_log_for(cid) == "")
    ls.STORE.add_stats(cid, honor=ls.RANK_THRESHOLDS[1])
    check("at rank level 1 the first answer is empty (the video plays)", ls.help_log_for(cid) == "")
    check("then the event is there", ls.help_log_for(cid) == f"{ls.TUTORIAL_EVENT}|")
    reopen()
    check("and kept after a restart", ls.help_log_for(cid) == f"{ls.TUTORIAL_EVENT}|"
          and ls.STORE.help_log(cid, seen=ls.TUTORIAL_EVENT) == f"{ls.TUTORIAL_EVENT}|")


def daily_missions():
    """A mission is paid once, also when the server restarts in between."""
    cid = ls.STORE.create("mia", "Mike", gender=0, model=0, state=1, raw="")
    ls.DAILY_MISSIONS = True
    _, stat, goal, unit, text, pay = ls.missions()[0]
    ls.STORE.add_stats(cid, **{stat: goal * unit - 1})
    reopen()
    check("mission: progress is kept after a restart, nothing paid yet", ls.STORE.stats(cid)["money"] == ls.START_MONEY
          and ls.mission_states(ls.STORE.stats(cid))[0] == (ls.MISSION_OPEN, f"{goal - 1} / {goal}"))
    ls.STORE.add_stats(cid, **{stat: unit})
    check("mission: done and paid", ls.STORE.stats(cid)["money"] == ls.START_MONEY + pay
          and any(text in line[2] for line in ls.STORE.event_log(cid)))
    reopen()
    ls.STORE.add_stats(cid, **{stat: goal * unit})
    check("mission: not paid again after a restart", ls.STORE.stats(cid)["money"] == ls.START_MONEY + pay
          and ls.mission_states(ls.STORE.stats(cid))[0][0] == ls.MISSION_DONE)
    ls.DAILY_MISSIONS = False


def rollback():
    """A failed save loses nothing: the change is kept and written by the next one."""
    cid = ls.STORE.create("carl", "Charlie", gender=0, model=0, state=1, raw="")
    ls.STORE.add_stats(cid, kills=7)
    ls.STORE.lines.append((999999, 0, 0, "no such character", 1 << 40))
    ls.STORE.flush()
    check("a log line of an unknown character is dropped, the rest saved", not ls.STORE.lines and not ls.STORE.dirty)
    reopen()
    check("a failed save loses nothing", ls.STORE.stats(cid).get("kills") == 7)
    # a value the client controls at its largest: the character create message's u32 model
    big = ls.STORE.create("dora", "Delta", gender=255, model=0xFFFFFFFF, state=1, raw="ff" * 2000)
    ls.STORE.flush()
    reopen()
    check("the largest client numbers are saved", ls.STORE.by_id(big)["model"] == 0xFFFFFFFF)
    # one character that cannot be saved (NaN is refused by both databases) must not stop the others
    bad = ls.STORE.create("eve", "Echo", gender=0, model=0, state=1, raw="")
    ls.STORE.flush()
    ls.STORE.by_id(bad).setdefault("stats", {})["kills"] = float("nan")
    ls.STORE.mark_dirty(bad, stats=["kills"])
    ls.STORE.add_stats(cid, kills=1)
    ls.STORE.add_log(cid, "still saved")
    ls.STORE.flush()
    check("one bad character does not stop the others' saves", bad in ls.STORE.changed and cid not in ls.STORE.changed
          and ls.STORE.dirty, str(ls.STORE.changed))
    ls.STORE.by_id(bad)["stats"]["kills"] = 3
    ls.STORE.flush()
    check("it is saved once it can be", not ls.STORE.changed and not ls.STORE.dirty)
    reopen()
    check("both are saved", ls.STORE.stats(cid).get("kills") == 8 and ls.STORE.stats(bad).get("kills") == 3
          and ls.STORE.event_log(cid)[-1][2] == "still saved", str(ls.STORE.event_log(cid)[-1:]))
    # the link drops during a COMMIT the database applied anyway: the same lines are written again
    def rows():
        return ls.STORE.con.execute("SELECT COUNT(*) FROM event_log WHERE character_id = ?", (cid,)).fetchone()[0]
    before = rows()
    ls.STORE.add_log(cid, "once")
    ls.STORE.add_log(cid, "twice?")
    again = list(ls.STORE.lines)
    ls.STORE.flush()
    with ls.STORE.lock:
        ls.STORE.lines += again
        ls.STORE.dirty = True
    ls.STORE.flush()
    check("a batch written again adds no lines", rows() == before + 2, f"{before} -> {rows()}")
    reopen()
    ls.STORE.add_log(cid, "after a restart")
    ls.STORE.flush()
    reopen()
    check("line numbers go on after a restart", rows() == before + 3
          and [x[2] for x in ls.STORE.event_log(cid)[-3:]] == ["once", "twice?", "after a restart"],
          str(ls.STORE.event_log(cid)[-3:]))


def loading():
    """Only accounts in use are in memory; the rest is read from characters.db when needed."""
    ids = [ls.STORE.create(f"many{n}", f"Many{n}", gender=0, model=0, state=1, raw="") for n in range(5)]
    ls.STORE.add_stats(ids[3], kills=1000)
    reopen()
    check("nothing is loaded at start", not ls.STORE.data["accounts"] and ls.STORE.name_taken("many2"))
    check("a name is found without loading", ls.STORE.id_of_name("Many2") == ids[2] and not ls.STORE.data["accounts"])
    check("ids carry on without loading", ls.STORE.create("late", "Late", gender=0, model=0, state=1, raw="") > ids[4])
    top = ls.STORE.top("kills")
    check("rankings include characters not loaded", top[0][:2] == (ids[3], "Many3") and "many3" not in ls.STORE.used,
          str(top[:2]))
    check("a character loads when used", ls.STORE.by_id(ids[1])["name"] == "Many1" and "many1" in ls.STORE.used)
    check("an account loads when used", [c["id"] for c in ls.STORE.characters("many4")] == [ids[4]])
    keep, ls.CACHE_ACCOUNTS = ls.CACHE_ACCOUNTS, 2
    ls.STORE.add_stats(ids[1], kills=1)  # not saved yet: must stay
    ls.STORE.by_id(ids[0])
    ls.STORE.by_id(ids[2])
    check("old accounts are dropped, unsaved ones kept", sorted(ls.STORE.used) == ["many1", "many2"],
          str(list(ls.STORE.used)))
    check("a dropped character loads again", ls.STORE.stats(ids[4]).get("kills", 0) == 0
          and ls.STORE.stats(ids[1])["kills"] == 1)
    ls.CACHE_ACCOUNTS = keep
    reopen()
    check("changes to a kept account are saved", ls.STORE.stats(ids[1])["kills"] == 1)
    check("an unknown id loads nothing", ls.STORE.by_id(99999999) is None and ls.STORE.characters("nobody") == [])


def importing():
    folder = os.path.join(root, "old")
    os.makedirs(folder)
    salt = os.urandom(16)
    with open(os.path.join(folder, "accounts.json"), "w", encoding="utf-8") as f:
        json.dump({"old": {"salt": salt.hex(), "hash": ls.Accounts.hash(b"pw", salt).hex(), "created": 5, "role": "gm"}}, f)
    with open(os.path.join(folder, "bans.json"), "w", encoding="utf-8") as f:
        json.dump({"accounts": {"old": {"until": 0, "reason": "r", "by": "me", "at": 1}}, "ips": {}}, f)
    old = {"id": 1000, "name": "tester", "gender": 0, "model": 32, "state": 1, "raw": "00", "robot": 1311,
           "stats": {"kills": 11, "money": 97755, "battle_time": 2258.9},
           "items": [{"item": 3101, "expires": 1795053302, "goods": 1, "active": True, "days": 30}],
           "talents": {"5": 1}, "log": [[1792513811, 0, "Bought Viper"]]}
    with open(os.path.join(folder, "characters.json"), "w", encoding="utf-8") as f:
        json.dump({"next_id": 1001, "accounts": {"old": [old]}}, f)
    con = db.open_characters(os.path.join(folder, "characters.db"))
    data = db.load_characters(con)
    con.close()
    check("old characters are imported", data["accounts"]["old"][0] == old and data["next_id"] == 1001,
          str(data["accounts"]["old"][0]))
    con = db.open_accounts(os.path.join(folder, "accounts.db"))
    check("old accounts are imported", con.execute("SELECT role FROM accounts WHERE name = 'old'").fetchone() == ("gm",))
    check("old bans are imported", db.load_bans(con)["accounts"]["old"]["reason"] == "r")
    con.close()
    check("old files are kept, renamed", sorted(f for f in os.listdir(folder) if f.endswith(".imported")) == [
        "accounts.json.imported", "bans.json.imported", "characters.json.imported"])
    bad = os.path.join(root, "bad")
    os.makedirs(bad)
    with open(os.path.join(bad, "characters.json"), "w", encoding="utf-8") as f:
        f.write("{not json")
    try:
        db.open_characters(os.path.join(bad, "characters.db"))
        check("a broken old file stops the server", False)
    except ValueError:
        check("a broken old file stops the server and stays", os.path.exists(os.path.join(bad, "characters.json")))


def old_divisions():
    """A characters.db made before members had the donated and title columns gets them, and they are kept."""
    import sqlite3
    path = os.path.join(root, "olddiv.db")
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE division_members (character_id INTEGER PRIMARY KEY, division_id INTEGER NOT NULL, "
                      "state INTEGER NOT NULL, since INTEGER NOT NULL); "
                      "CREATE TABLE divisions (id INTEGER PRIMARY KEY, name TEXT, name_key TEXT, short TEXT, "
                      "short_key TEXT, leader INTEGER, nation INTEGER, created INTEGER, money INTEGER, points INTEGER, "
                      "member_limit INTEGER); INSERT INTO division_members VALUES (7, 1, 3, 100);")
    _, members = db.load_divisions(con)
    check("old member rows get donated and title 0", members == {7: [1, 3, 100, 0, 0]}, members)
    with con:
        db.write_division_member(con, 7, [1, 3, 100, 250, 6])
        db.write_division_member(con, 8, [1, 0, 200])
    check("donated and title are saved; rows without them start at 0",
          db.load_divisions(con)[1] == {7: [1, 3, 100, 250, 6], 8: [1, 0, 200, 0, 0]}, db.load_divisions(con)[1])
    con.close()


def mariadb():
    """MariaDB only: a dropped connection is made again, and a failed transaction leaves nothing behind."""
    con = ls.STORE.con
    first = con.execute("SELECT CONNECTION_ID()").fetchone()[0]
    other = db.MariaDB(MARIADB["CHARACTERS"])
    other.execute("KILL ?", (first,))
    other.close()
    check("a dropped connection is made again", con.execute("SELECT COUNT(*) FROM characters").fetchone()[0] >= 1
          and con.execute("SELECT CONNECTION_ID()").fetchone()[0] != first)
    other = db.MariaDB(MARIADB["CHARACTERS"])
    other.execute("KILL ?", (con.execute("SELECT CONNECTION_ID()").fetchone()[0],))
    other.close()
    try:
        with con:  # dropped just now (not idle): the transaction starts on a new connection
            con.execute("UPDATE characters SET state = state WHERE id = ?", (ls.STORE.id_of_name("Alpha"),))
        check("a transaction right after a drop works", True)
    except db.Error as e:
        check("a transaction right after a drop works", False, repr(e))
    check("names compare exactly ('alpha ' is not 'alpha')",
          not con.execute("SELECT 1 FROM characters WHERE name_key = ?", ("alpha ",)).fetchone()
          and con.execute("SELECT 1 FROM characters WHERE name_key = ?", ("alpha",)).fetchone())
    before = counts("characters")
    try:
        with con:
            con.execute("INSERT INTO event_log (character_id, at, kind, text) VALUES (?, ?, ?, ?)",
                        (ls.STORE.id_of_name("Alpha"), 0, 0, "kept?"))
            con.execute("INSERT INTO event_log (character_id, at, kind, text) VALUES (?, ?, ?, ?)", (999999, 0, 0, "x"))
        check("a bad transaction fails", False)
    except db.Error:
        pass
    check("and leaves nothing behind", counts("characters") == before
          and not con.execute("SELECT 1 FROM event_log WHERE text = ?", ("kept?",)).fetchone())
    check("rankings work on the read-only connection", ls.STORE.top("kills") is not None)
    try:
        ls.STORE.reader.execute("DELETE FROM reports")
        check("the ranking connection cannot write", False)
    except db.Error:
        check("the ranking connection cannot write", True)


def moving():
    """MariaDB only: tools/to_mariadb.py copies the SQLite files importing() made, and refuses a database with rows."""
    import to_mariadb
    folder = os.path.join(root, "old")
    try:
        to_mariadb.copy(os.path.join(folder, "characters.db"), MARIADB["CHARACTERS"], out=lambda line: None)
        check("moving refuses a database that has rows", False)
    except SystemExit as e:
        check("moving refuses a database that has rows", "already has rows" in str(e), str(e))
    for con in (ls.STORE.con, ls.STORE.reader, ls.ACCOUNTS.con, ls.BANS.con):
        con.close()
    for url in MARIADB.values():
        tmpdir.empty(url)
    to_mariadb.copy(os.path.join(folder, "characters.db"), MARIADB["CHARACTERS"], out=lambda line: None)
    to_mariadb.copy(os.path.join(folder, "accounts.db"), MARIADB["ACCOUNTS"], out=lambda line: None)
    lite = sqlite3.connect(os.path.join(folder, "characters.db"))
    maria = db.MariaDB(MARIADB["CHARACTERS"])
    check("a moved characters database reads the same", db.load_characters(maria) == db.load_characters(lite))
    lite.close()
    maria.close()
    maria = db.MariaDB(MARIADB["ACCOUNTS"])
    check("moved accounts and bans", maria.execute("SELECT role FROM accounts WHERE name = ?", ("old",)).fetchone()
          == ("gm",) and db.load_bans(maria)["accounts"]["old"]["reason"] == "r")
    maria.close()
    ls.STORE = ls.Store()  # main() closes these
    ls.ACCOUNTS, ls.BANS = ls.Accounts(), ls.Bans()


def live_data():
    """The test tools never use the databases or the folder of the server on this machine."""
    live = os.path.join(root, "live")
    os.makedirs(live)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("MW_TEST_", "MW_ACCOUNTS", "MW_CHARACTERS"))}
    base |= {"MW_STATE_DIR": live, "MW_ACCOUNTS_DB": "mariadb://u@127.0.0.1:1/live",
             "MW_CHARACTERS_DB": "mariadb://u@127.0.0.1:1/live"}

    def run(tool, **env):
        code = f"import sys; sys.path[:0] = {[os.path.dirname(TOOLS), TOOLS]!r}; import {tool}, loginserver as ls; " \
               "print(ls.STATE_DIR, ls.Store.path, ls.Accounts.path)"
        return subprocess.run([sys.executable, "-c", code], env=base | env, text=True, capture_output=True, timeout=60)

    for tool in ("test_split", "loadtest"):
        r = run(tool)
        check(f"{tool} leaves a live server's data alone", r.returncode == 0 and "live" not in r.stdout
              and not os.listdir(live), r.stdout + r.stderr[-500:])
    for url in ("mariadb://u@127.0.0.1:1/live", "mariadb://test@127.0.0.1:1/live?test"):
        r = run("test_split", MW_TEST_ACCOUNTS_DB=url)
        check("a database not named test is refused", r.returncode != 0 and "must contain 'test'" in r.stderr, r.stderr[-500:])


def main():
    try:
        live_data()
        characters()
        hostile()
        if MARIADB["CHARACTERS"]:
            mariadb()
        accounts()
        help_log()
        daily_missions()
        rollback()
        loading()
        importing()
        old_divisions()
        if MARIADB["CHARACTERS"] and MARIADB["ACCOUNTS"]:
            moving()
    finally:
        ls.STORE.con.close()
        ls.STORE.reader.close()
        ls.ACCOUNTS.con.close()
        ls.BANS.con.close()
        shutil.rmtree(root, ignore_errors=True)
    print(f"{len(fails)} failed" if fails else "all ok")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
