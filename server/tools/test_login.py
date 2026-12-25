"""test_login.py -- offline checks for login: register, password check, throttle, pre-login guard, bans and the
admin commands.

Uses a temporary accounts file; nothing real is changed. Usage: python -I tools/test_login.py"""
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I leaves the tools folder out
import tmpdir  # noqa: E402  (removes the temporary folders at exit)
tmpdir.isolate()  # never the real save files or databases
import loginserver as ls  # noqa: E402

real_log, ls.log = ls.log, lambda *a, **k: None
ls.STORE.save = lambda: None
tmp = tmpdir.make()
ls.Accounts.path = os.path.join(tmp, "accounts.db")
ls.ACCOUNTS = ls.Accounts()
ls.Bans.path = os.path.join(tmp, "accounts.db")
ls.BANS = ls.Bans()
ls.ADMIN_LOG = os.path.join(tmp, "admin.log")


class FakeSession(ls.Session):
    def __init__(self, ip="1.1.1.1"):
        super().__init__(None, (ip, 1))
        self.sent = []

    def send_message(self, msg):
        self.sent.append(msg)


def login_body(account, password):
    a, p = account.encode("latin-1"), password.encode("latin-1")
    return (struct.pack("<I", 1) + bytes([len(a)]) + a + bytes([len(p)]) + p + struct.pack("<II", 10102, 1)
            + bytes([4]) + b"hash")


def login(account, password, ip="1.1.1.1"):
    s = FakeSession(ip)
    s.handle(ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=login_body(account, password)))
    return s.sent[-1].result, s.account


def check(name, got, want):
    print(("ok  " if got == want else "FAIL") + f" {name}: {got!r}" + ("" if got == want else f" (want {want!r})"))
    return got == want


ok = True
ok &= check("new account registers", login("alice", "pw1"), (0, "alice"))
ok &= check("same password logs in", login("alice", "pw1"), (0, "alice"))
ok &= check("wrong password refused", login("alice", "nope", ip="2.2.2.2"), (ls.LOGIN_FAILED, None))
ok &= check("bad account name refused", login("a b'; --", "x", ip="3.3.3.3"), (ls.LOGIN_FAILED, None))
ok &= check("an account name ending in a newline refused", login("alice\n", "x", ip="3.3.3.4"), (ls.LOGIN_FAILED, None))

# character names: the create request with names the client's own check might let through
s = FakeSession(ip="3.3.3.5")
s.handle(ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=login_body("namer", "pw")))


def create(name):
    s.handle(ls.Message(13, 13006, token=1, flags=ls.MSG_REQUEST,
                        body=ls.wstr(name) + bytes([1]) + struct.pack("<I", 1) + bytes(8)))
    return s.sent[-1].result


for bad, why in [("Alpha\n", "a newline at the end"), ("Server", "the server's own name"), ("gM", "staff, any case"),
                 ("\uff21lpha", "fullwidth letters"), ("\u0410dmin", "a Cyrillic letter among ASCII ones"),
                 ("ab\u00b2", "a superscript digit"), ("a", "too short"), ("a b", "a space"), ("x\u200d", "a joiner"),
                 ("\u115f\u115f", "Hangul fillers (draws blank)"), ("\u3164\uac00\u3164", "a filler among letters"),
                 ("__", "only underscores"), ("GM_Admin", "staff words joined"), ("Server1", "a staff word and digits")]:
    ok &= check(f"character name refused: {why}", create(bad) != 0, True)
ok &= check("a name with a staff word inside another word is fine", create("Modesty"), 0)


# the shop's buy window: for yourself, or a gift for the character named (24,24021)
giver = ls.STORE.id_of_name("Modesty")
receiver = ls.STORE.create("receiver", "Lucky", gender=0, model=1, state=1, raw="")
CHEAP = min(range(1, len(ls.SHOP) + 1), key=lambda g: max(ls.SHOP[g - 1][1:3]))
PRESENT = next(g for g, goods in enumerate(ls.SHOP, 1) if goods[1] < 0)  # sold for Credit: the only goods to give


def buy(name, cid=giver, cut=0, goods=PRESENT):
    body = struct.pack("<I", cid) + ls.wstr(name) + struct.pack("<BI", 1 if goods == CHEAP else 2, goods)
    s.handle(ls.Message(24, 24021, token=1, flags=ls.MSG_REQUEST, body=body[:len(body) - cut]))
    return s.sent[-1].result


def shop_state():
    return [(len(ls.STORE.items(c)), dict(ls.STORE.stats(c))) for c in (giver, receiver)]


ok &= check("bought for yourself", (buy("", goods=CHEAP), len(ls.STORE.items(giver))), (0, 1))
ls.STORE.by_id(giver)["stats"]["honor"] = 0
before = shop_state()
ok &= check("gift: not from a character with no rank", buy("Lucky"), 24012)
ls.STORE.by_id(giver)["stats"]["honor"] = 1_000_000
before[0][1]["honor"] = 1_000_000
ls.STORE.by_id(giver)["stats"]["points"] = before[0][1]["points"] = 10_000
ok &= check("gift: nothing sold for Crystal", buy("Lucky", goods=CHEAP), 24006)
ok &= check("gift: nobody by that name", [buy(n) for n in ("Nobody", "x' OR 1=1 --", "a" * 100, "\n")], [24501] * 4)
ls.STORE.set_contact(receiver, "blocked", giver, True)
ok &= check("gift: not to someone who blocked you", buy("Lucky"), 24006)
ls.STORE.set_contact(receiver, "blocked", giver, False)
limit, ls.GIFT_ITEMS = ls.GIFT_ITEMS, 0
ok &= check("gift: not to a full warehouse", buy("Lucky"), 24009)
ls.GIFT_ITEMS = limit
ok &= check("gift: not with another character's money", buy("Modesty", cid=receiver), 24004)
ok &= check("gift: a request cut short", [buy("Lucky", cut=n) for n in (2, 5, 9)], [ls.ERR_PROTOCOL] * 3)
ok &= check("gift: nothing moved and nothing was paid", shop_state(), before)
ok &= check("gift: given, whatever the case of the name", buy("LUCKY"), 0)
after = shop_state()
field, price = "points", ls.SHOP[PRESENT - 1][2]
ok &= check("gift: the other one has it", (after[0][0], after[1][0]), (before[0][0], before[1][0] + 1))
ok &= check("gift: only the giver paid", (before[0][1][field] - after[0][1][field], after[1][1]), (price, before[1][1]))
ok &= check("gift: both event logs have it", (ls.STORE.by_id(giver)["log"][-1][2].startswith("Gave Lucky "),
                                              ls.STORE.by_id(receiver)["log"][-1][2].startswith("Modesty gave you ")), (True, True))
ls.STORE.by_id(giver)["stats"][field] = price - 1
ok &= check("gift: not without the money", (buy("Lucky") != 0, len(ls.STORE.items(receiver))), (True, after[1][0]))
ok &= check("a plain name is fine", create("Alpha_2"), 0)
ok &= check("so is one in another script", create("\u5c0f\u660e"), 0)
ok &= check("a name taken in another case refused", create("ALPHA_2"), 13002)
ok &= check("a name drawn alike in Cyrillic refused (Моԁеѕту for Modesty)",
            create("Моԁеѕту"), 13002)
ok &= check("digits passing for letters refused (A1pha_2 for Alpha_2)", create("A1pha_2"), 13002)
ok &= check("Cyrillic СОВА and Latin COBA look the same", ls.name_skeleton("СОВА"),
            ls.name_skeleton("COBA"))
ok &= check("a staff word in look-alike letters is refused (Cyrillic system)",
            ls.valid_name("ѕуѕтем"), False)
for _ in range(ls.LOGIN_FAILS_MAX):
    login("alice", "guess", ip="4.4.4.4")
ok &= check("throttled after failures (even right password)", login("alice", "pw1", ip="4.4.4.4"), (ls.LOGIN_LOCKED, None))
ok &= check("other IPs unaffected", login("alice", "pw1", ip="5.5.5.5"), (0, "alice"))
ok &= check("password not stored in clear", "pw1" in open(ls.Accounts.path).read(), False)
s = FakeSession()
s.handle(ls.Message(13, 13000, token=1, flags=ls.MSG_REQUEST, body=b""))
ok &= check("requests before login ignored", len(s.sent), 0)

# new accounts: REGISTER_MAX per address per window (each costs a slow hash and a database row)
made = [login(f"new{i}", "pw", ip="7.7.7.7")[0] for i in range(ls.REGISTER_MAX)]
ok &= check(f"{ls.REGISTER_MAX} new accounts from one address", made, [0] * ls.REGISTER_MAX)
ok &= check("one more is refused", login("new_extra", "pw", ip="7.7.7.7"), (ls.LOGIN_LOCKED, None))
ok &= check("and was not made", ls.ACCOUNTS.exists("new_extra"), False)
ok &= check("an existing account still logs in from there", login("new0", "pw", ip="7.7.7.7"), (0, "new0"))
ok &= check("another address may still make one", login("new_extra", "pw", ip="7.7.7.8"), (0, "new_extra"))

# the login port only logs in: hall requests on it would get past kicks and bans (they close the gate connection)
s = FakeSession(ip="5.5.5.5")
s.port = ls.LOGIN_PORT
s.handle(ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=login_body("alice", "pw1")))
n = len(s.sent)
s.handle(ls.Message(13, 13000, token=1, flags=ls.MSG_REQUEST, body=b""))
ok &= check("a hall request on the login port is ignored", (s.account, len(s.sent) - n), ("alice", 0))

# balances: only of your own characters
rich = ls.STORE.create("richacct", "Rich", gender=1, model=1, state=1, raw="")
s.port = None  # a gate connection, logged in as alice
for typ, what in ((24019, "money"), (24020, "credit")):
    s.handle(ls.Message(24, typ, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", rich)))
    ok &= check(f"another account's {what} reads 0", s.sent[-1].body, struct.pack("<I", 0))
s.handle(ls.Message(14, 14057, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", rich)))
ok &= check("another account's battle report reads 0", s.sent[-1].body, bytes(40))
own = FakeSession(ip="5.5.5.6")
own.account = "richacct"
own.handle(ls.Message(24, 24019, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", rich)))
ok &= check("your own money reads right", own.sent[-1].body, struct.pack("<I", int(ls.STORE.stats(rich)["money"])))

# today's battle report, and the daily missions (MW_DAILY_MISSIONS)
ls.STORE.add_stats(rich, kills=2, deaths=1, honor=20, crystal=10, battle_time=61.5)
own.handle(ls.Message(14, 14057, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", rich)))
ok &= check("the battle report counts today", struct.unpack("<10I", own.sent[-1].body), (61, 2, 1, 20, 10, 0, 0, 0, 0, 0))
with ls.STORE.lock:  # as if that was yesterday
    ls.STORE.by_id(rich)["stats"]["at_day"] -= 1
own.handle(ls.Message(14, 14057, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", rich)))
ok &= check("and yesterday no longer", own.sent[-1].body, bytes(40))


def pushed(session):
    out = [(m.catalog, m.type, m.body) for m in session.outbox]
    session.outbox.clear()
    return out


def mission_rows(body, whole):
    """[(id, state, progress)] of a 20138 (whole) or 20139 body, which must end where the client stops reading."""
    rows, off = [], 4
    for _ in range(struct.unpack_from("<I", body)[0]):
        mid, off = ls.read_wstr(body, off)
        if whole:
            assert body[off] == ls.MISSION_EVERYDAY
            _, off = ls.read_wstr(body, off + 1)
            _, off = ls.read_wstr(body, off)
        state, progress, off = body[off], "", off + 1
        if state == ls.MISSION_OPEN:
            a, off = ls.read_wstr(body, off)
            b, off = ls.read_wstr(body, off)
            progress = a + b
        rows.append((mid, state, progress))
    assert off == len(body)
    return rows


hold = ls.Message(20, 20116, token=1, flags=ls.MSG_REQUEST, body=bytes(4))
own.character = ls.STORE.by_id(rich)
ls.ONLINE["richacct"] = own
own.handle(hold)
ls.STORE.add_stats(rich, kills=1)
ok &= check("missions off: nothing is sent", pushed(own), [])
ls.DAILY_MISSIONS = True
own.handle(hold)
got = pushed(own)
ok &= check("missions: the list comes after the held missions", ([g[:2] for g in got], own.sent[-1].body), ([(20, 20138)], bytes(4)))
(kid, _, kills, _, _, kpay), (tid, _, mins, unit, _, _), (hid, _, honor, _, _, _) = ls.missions()
ok &= check("missions: open, with what was done today", mission_rows(got[0][2], True),
            [(kid, 1, f"1 / {kills}"), (tid, 1, f"0 / {mins}"), (hid, 1, f"0 / {honor}")])
own.handle(hold)
ok &= check("missions: not sent again on the way back from a battle", pushed(own), [])
money = ls.STORE.stats(rich).get("money", ls.START_MONEY)
ls.STORE.add_stats(rich, kills=1, battle_time=5)
got = pushed(own)
ok &= check("missions: only a change is sent", (len(got), got[0][:2], mission_rows(got[0][2], False)),
            (1, (20, 20139), [(kid, 1, f"2 / {kills}")]))
ls.STORE.add_stats(rich, deaths=1, battle_time=5)
ok &= check("missions: nothing new, nothing sent", pushed(own), [])
ls.STORE.add_stats(rich, kills=kills - 2)
got = pushed(own)
ok &= check("missions: done and paid", (mission_rows(got[0][2], False), got[1][:2], ls.STORE.stats(rich)["money"] - money),
            ([(kid, 3, "")], (21, 21200), kpay))
ls.STORE.add_stats(rich, kills=50)
ok &= check("missions: paid once", (pushed(own), ls.STORE.stats(rich)["money"] - money), ([], kpay))
ls.STORE.add_stats(rich, honor=honor, battle_time=mins * 60)
ok &= check("missions: all done", (len(pushed(own)), ls.STORE.stats(rich)["money"] - money),
            (3, sum(m[5] for m in ls.missions())))
own.missions_day = None
own.handle(hold)
ok &= check("missions: no window when all are done", pushed(own), [])
with ls.STORE.lock:
    ls.STORE.by_id(rich)["stats"]["at_day"] -= 1
own.missions_day = ls.period_now("day") - 1
own.handle(hold)
got = pushed(own)
ok &= check("missions: a new day takes the old ones away and brings new ones",
            ([g[1] for g in got], got[0][2], [r[1] for r in mission_rows(got[-1][2], True)]),
            ([20009] * 3 + [20138], ls.wstr(ls.missions(own.missions_day - 1)[0][0]), [1, 1, 1]))
ls.STORE.add_stats(rich, kills=1)
ok &= check("missions: and starts from nothing", mission_rows(pushed(own)[0][2], False), [(kid, 1, f"1 / {kills}")])
second = ls.STORE.create("richacct", "Richard", gender=1, model=1, state=1, raw="")
ls.STORE.add_stats(second, kills=kills)
ok &= check("missions: another character of the account changes nothing here", pushed(own), [])
remote = ls.RemoteStore()
remote.announce("richacct", {"id": rich, "name": "Rich", "stats": {}})
remote.add_stats(rich, kills=kills)
ok &= check("missions: a game server pays nothing itself, the gate does",
            (remote.stats(rich)["money"], [r[1] for r in remote.unsent]), (ls.START_MONEY, ["stats"]))
ls.DAILY_MISSIONS = False
del ls.ONLINE["richacct"]

# TCP connections per address are capped (loopback is this machine)
taken = [ls.take_ip("8.8.8.8") for _ in range(ls.MAX_CONNECTIONS_PER_IP + 1)]
ok &= check("connections from one address capped", taken.count(True), ls.MAX_CONNECTIONS_PER_IP)
ls.release_ip("8.8.8.8")
ok &= check("a closed one frees a slot", ls.take_ip("8.8.8.8"), True)
for _ in range(ls.MAX_CONNECTIONS_PER_IP):
    ls.release_ip("8.8.8.8")
ok &= check("all closed: the address is forgotten", "8.8.8.8" in ls.IP_CONNECTIONS, False)
ok &= check("loopback not capped", all(ls.take_ip("127.0.0.1") for _ in range(ls.MAX_CONNECTIONS_PER_IP + 5)), True)
s = FakeSession()
s.handle(ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=b"\x01\x00"))
ok &= check("malformed login refused", s.sent[-1].result, ls.LOGIN_FAILED)

# a flood of requests is cut down, then closed
s = FakeSession(ip="6.6.6.6")
s.handle(ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=login_body("flood", "pw")))
closed = []
s.close = lambda: closed.append(1)
for n in range(int(ls.REQ_BURST) + 50):
    s.handle(ls.Message(13, 13000, token=n, flags=ls.MSG_REQUEST, body=b""))
ok &= check("a burst is answered, past it requests are dropped", int(ls.REQ_BURST) - 5 <= len(s.sent) <= int(ls.REQ_BURST) + 5,
            True)
for n in range(ls.REQ_DROP_CLOSE):
    s.handle(ls.Message(13, 13000, token=n, flags=ls.MSG_REQUEST, body=b""))
ok &= check("a client that keeps flooding is closed", bool(closed), True)

# bans and admin commands
admin = lambda line: ls.admin_command(line, "test")  # noqa: E731
login("carol", "pw3", ip="7.7.7.7")
ok &= check("ban unknown account refused", admin("ban nobody"), "no account 'nobody'")
ok &= check("permanent ban", admin("ban alice cheating a lot"), "banned alice permanent: cheating a lot")
ok &= check("banned account refused (locked text)", login("alice", "pw1", ip="8.8.8.1"), (ls.ACCOUNT_BANNED, None))
ok &= check("banned account, wrong password: no hint", login("alice", "x", ip="8.8.8.2"), (ls.LOGIN_FAILED, None))
ok &= check("timed ban", admin("ban alice 2h spam").startswith("banned alice until "), True)
ok &= check("timed ban refused (punished text)", login("alice", "pw1", ip="8.8.8.3"), (ls.ACCOUNT_SUSPENDED, None))
ok &= check("bans lists it", "account alice" in admin("bans") and "spam" in admin("bans"), True)
ls.BANS.data["accounts"]["alice"]["until"] = 1  # expired long ago
ok &= check("expired ban ignored", login("alice", "pw1", ip="8.8.8.4"), (0, "alice"))
ok &= check("unban", admin("unban alice"), "unbanned alice")
ok &= check("unban again", admin("unban alice"), "alice is not banned")
reply = admin("ipban 9.9.0.0/16 1d bots")
ok &= check("ip ban of a network", reply.startswith("banned 9.9.0.0/16 until ") and reply.endswith(": bots; kicked 0"), True)
ok &= check("IP in the network refused", login("carol", "pw3", ip="9.9.4.5"), (ls.IP_BANNED, None))
ok &= check("IP outside it fine", login("carol", "pw3", ip="9.10.0.1"), (0, "carol"))
ok &= check("single address ban", admin("ipban 10.1.2.3"), "banned 10.1.2.3/32 permanent; kicked 0")
ok &= check("game sessions refuse banned IPs", ls.BANS.ip("10.1.2.3") is not None and ls.BANS.ip("10.1.2.4") is None, True)
ok &= check("bad address", admin("ipban 999.1.1.1"), "usage: ipban <address or network> [time] [reason]")
ok &= check("unipban", admin("unipban 9.9.0.0/16"), "unbanned 9.9.0.0/16")
ok &= check("role set", admin("role carol gm"), "carol is now gm")
ok &= check("role shown", admin("role carol"), "carol: gm")
ok &= check("bad role", admin("role carol king"), "usage: role <account> [player|gm|admin]")
ok &= check("unknown command", admin("explode").startswith("unknown command 'explode'"), True)


class Gate(FakeSession):  # an online hall connection
    closed = False

    def close(self):
        self.closed = True


g = Gate("7.7.7.7")
g.account = "carol"
ls.go_online(g)
ok &= check("who lists online accounts", admin("who"), "carol  7.7.7.7  in the hall")
g2 = Gate("7.7.7.8")
g2.account = "carol"
ls.go_online(g2)
ok &= check("second login closes the first", (g.closed, ls.ONLINE["carol"] is g2), (True, True))
ok &= check("kick", (admin("kick carol"), g2.closed), ("kicked carol", True))
ls.go_offline(g2)
ok &= check("kick offline account", admin("kick carol"), "carol is not online")
ok &= check("every command in the audit log", sum(1 for _ in open(ls.ADMIN_LOG)), 18)
ok &= check("durations", [ls.parse_duration(x) for x in ("30m", "12h", "7d", "2w", "perm", "soon")],
            [1800, 43200, 604800, 1209600, 0, None])
ls.AUTO_REGISTER = False
ok &= check("no auto-register when off", login("bob", "pw", ip="6.6.6.6"), (ls.LOGIN_FAILED, None))

# log lines: text from players can not start a line of its own, nor carry escape codes; any script can be logged
size = os.path.getsize(ls.LOG.name)
real_log("[chat] \u5c0f\u660e: hi\n12:00:00 [admin] forged\x1b[2J \u202eevil")
with open(ls.LOG.name, encoding="utf-8") as f:
    f.seek(size)
    written = f.read()
ok &= check("a newline in a log line starts an indented line", written.splitlines()[1], "  12:00:00 [admin] forged\\x1b[2J \\u202eevil")
ok &= check("and a Chinese name is logged as it is", "\u5c0f\u660e" in written.splitlines()[0], True)

# --- the question window: ask the staff, read the answers ---
del ls.STORE.save  # from here on characters are really saved (in the temporary folder): these tables point at them
admin = lambda line: ls.admin_command(line, "test")  # noqa: E731
EVIL = "x'); DROP TABLE questions;-- <b>\r\n\x1b[2J"
asker, other = FakeSession(ip="5.5.6.1"), FakeSession(ip="5.5.6.2")
for sess, acc, who in ((asker, "askacct", "Asker"), (other, "otheracct", "Other")):
    sess.account = acc
    cid = ls.STORE.create(acc, who, gender=1, model=1, state=1, raw="")
    sess.character = ls.STORE.by_id(cid)
ask_id, other_id = asker.character["id"], other.character["id"]


def req(sess, typ, body, cat=21):
    sess.next_service = sess.next_card = 0
    sess.tokens = ls.REQ_BURST  # the flood limit has its own test
    sess.handle(ls.Message(cat, typ, token=1, flags=ls.MSG_REQUEST, body=body))
    return sess.sent[-1]


def question(text, cid=ask_id, parent=0, kind=2, sess=asker):
    return req(sess, 21529, struct.pack("<IIB", cid, parent, kind) + ls.wstr(text)).result


def questions(sess=asker, cid=ask_id, skip=0, most=10):
    """[(number, parent, kind, gm, question, answer, state)] as the client reads the list."""
    r = req(sess, 21533, struct.pack("<III", cid, skip, most))
    if r.result:
        return r.result
    n, off, out = struct.unpack_from("<I", r.body)[0], 4, []
    for _ in range(n):
        num, parent, kind, _ = struct.unpack_from("<IIBI", r.body, off)
        _, off = ls.read_wstr(r.body, off + 13)
        gm, off = ls.read_wstr(r.body, off + 4)
        text, off = ls.read_wstr(r.body, off)
        answer, off = ls.read_wstr(r.body, off)
        state = r.body[off]
        asked, off = ls.read_wstr(r.body, off + 1)
        answered, off = ls.read_wstr(r.body, off)
        out.append((num, parent, kind, gm, text, answer, state, bool(asked), bool(answered)))
    assert off == len(r.body)
    return out


ok &= check("no questions yet", questions(), [])
ok &= check("a question is taken", question(EVIL), 0)
clean = "x'); DROP TABLE questions;-- <b>[2J"
ok &= check("and listed as waiting, cleaned", questions(), [(1, 0, 2, "Staff", clean, "", 1, True, False)])
asker.next_service = ls.time.time() + 5
asker.handle(ls.Message(21, 21529, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<IIB", ask_id, 0, 1) + ls.wstr("again")))
ok &= check("not too fast", asker.sent[-1].result, ls.ERR_UNKNOWN)
ok &= check("nor in another's name, of no kind, empty", [question("hi", cid=other_id), question("hi", kind=5), question(" \n")],
            [ls.ERR_UNKNOWN] * 3)
ok &= check("nor cut short", [req(asker, 21529, struct.pack("<IIB", ask_id, 0, 1)[:n]).result for n in (0, 4, 9)], [ls.ERR_PROTOCOL] * 3)
ok &= check("nobody reads another's questions", questions(sess=other), ls.ERR_UNKNOWN)
ok &= check("asks shows it", "Asker [Bug]: " + clean in admin("asks"), True)
ok &= check("answer", (admin("answer 1 Fixed; thank you"), questions()[0][5:7]), ("answered question 1", ("Fixed; thank you", 2)))
ok &= check("an answered one leaves the list, but can be read", ("no questions" in admin("asks"), "Answer: Fixed" in admin("asks 1")), (True, True))
ok &= check("no such question", [admin("answer 99 hi"), admin("asks 99"), admin("answer x hi")[:5], admin("answer 1")[:5]],
            ["no question 99", "no question 99", "usage", "usage"])
ok &= check("a follow-up", (question("still broken", parent=1), questions()[0][:3]), (0, (2, 1, 2)))
ok &= check("a follow-up to another's question starts a new one", (question("mine?", cid=other_id, parent=1, sess=other),
                                                                 questions(other, other_id)[0][1]), (0, 0))
ls.ACCOUNTS.set_role("carol", "gm")
question("he cheats", kind=4)
gm = lambda line: ls.gm_command("carol", line)  # noqa: E731
n = questions()[0][0]
ok &= check("a GM does not see complaints about GMs", ("he cheats" in gm("asks"), "still broken" in gm("asks"), gm(f"asks {n}"),
                                                     gm(f"answer {n} no")), (False, True, f"no question {n}", f"no question {n}"))
ok &= check("an admin does", "he cheats" in admin("asks") and "he cheats" in admin(f"asks {n}"), True)
ok &= check("five may wait, not six", [question(f"q{i}") for i in range(4)], [0, 0, 0, ls.ERR_UNKNOWN])
for i in range(40):
    for q in questions():
        if q[6] == 1:
            admin(f"answer {q[0]} ok")
    question(f"more {i} " + "y" * 900)
ok &= check("old ones go, long ones are cut", (ls.STORE.con.execute("SELECT COUNT(*), MAX(LENGTH(text)) FROM questions WHERE character_id = ?",
                                                        (ask_id,)).fetchone()), (ls.QUESTIONS.KEEP, ls.QUESTIONS.TEXT_MAX))
ok &= check("a list is one page, whatever is asked", (len(questions(most=0xFFFFFFFF)), questions(skip=0xFFFFFFFF)), (ls.QUESTIONS.PAGE, []))

# --- gift cards ---


def card(code, sess=asker, cid=ask_id):
    r = req(sess, 24023, struct.pack("<I", cid) + ls.wstr(code), cat=24)
    return r.result or ls.read_wstr(r.body, 0)[0]


reply = admin("card crystal 500 2")
code = reply.splitlines()[1]
ok &= check("a card is made", (reply.splitlines()[0], len(code)), ("gift card #1: 500 Crystal, 2 use(s). The code is shown only now:", 16))
money = ls.STORE.stats(ask_id)["money"]
ok &= check("bad codes", [card(c) for c in ("", "x", "A" * 16, "' OR 1=1 --", "A" * 900, code[:15])], [54001] * 6)
ok &= check("not for another's character", card(code, cid=other_id), 59999)
typed = "-".join(code[i:i + 4] for i in range(0, 16, 4)).lower()
ok &= check("the code works, typed any way", (card(typed), ls.STORE.stats(ask_id)["money"] - money), ("500 Crystal", 500))
ok &= check("once per account", (card(code), ls.STORE.stats(ask_id)["money"] - money), (54005, 500))
twin = ls.STORE.create("askacct", "Twin", gender=1, model=1, state=1, raw="")
ok &= check("another character of the account does not help", card(code, cid=twin), 54005)
ok &= check("another account may", card(code, other, other_id), "500 Crystal")
third = FakeSession(ip="5.5.6.3")
third.account = "thirdacct"
third_id = ls.STORE.create("thirdacct", "Third", gender=1, model=1, state=1, raw="")
ok &= check("then it is used up", card(code, third, third_id), 54002)
asker.next_card = ls.time.time() + 5
asker.handle(ls.Message(24, 24023, token=1, flags=ls.MSG_REQUEST, body=struct.pack("<I", ask_id) + ls.wstr(code)))
ok &= check("no fast guessing", asker.sent[-1].result, 59999)
pkg = admin("card package 9000").splitlines()[1]
ok &= check("a package card fills the warehouse", (card(pkg), len(ls.STORE.items(ask_id))), ("Infantry 30 Days Package", 3))
gone = admin("card credit 5").splitlines()[1]
ok &= check("a deleted card", (admin("uncard 3"), admin("uncard 3"), card(gone)), ("gift card 3 no longer works", "no gift card 3", 54003))
ok &= check("bad card commands", [admin(f"card {a}")[:5] for a in ("", "crystal", "crystal 0", "crystal -5", "crystal 2000000", "gold 5",
                                                              "package 5", "credit 5 0", "credit 5 5 5")], ["usage"] * 9)
ok &= check("cards lists them, without codes", ("#1 500 Crystal, used 2 of 2" in admin("cards"), code in admin("cards")), (True, False))
ok &= check("a GM can not make cards", gm("card crystal 5"), "not allowed")
with ls.STORE.con:  # commits
    pass
kept = b"".join(open(os.path.join(d, f), "rb").read() for d, _, fs in os.walk(ls.STATE_DIR) for f in fs)
kept += repr(ls.STORE.con.execute("SELECT * FROM gift_cards").fetchall()).encode()  # on MariaDB the rows are not in a file
ok &= check("no code is written to disk", [c.encode() in kept for c in (code, pkg, gone)], [False] * 3)

# --- the currency exchange ---
SELL, BUY = 1, 2
traders = []
for name in ("Seller", "Buyer", "Third2", "Poor"):
    sess = FakeSession(ip="5.5.7.1")
    sess.account = "mk" + name.lower()
    sess.character = ls.STORE.by_id(ls.STORE.create(sess.account, name, gender=1, model=1, state=1, raw=""))
    sess.cid = sess.character["id"]
    ls.STORE.by_id(sess.cid).setdefault("stats", {}).update(honor=1_000_000, points=5000, money=1_000_000)
    ls.ONLINE[sess.account] = sess
    traders.append(sess)
a, b, c, poor = traders
ls.STORE.by_id(poor.cid).setdefault("stats", {}).update(honor=0)


def order(sess, side, amount, price, cid=None):
    sess.next_order = 0
    return req(sess, 36001, struct.pack("<IBII", cid or sess.cid, side, amount, price), cat=36).result


def mine(sess, side, cid=None):
    r = req(sess, 36003, struct.pack("<IB", cid or sess.cid, side), cat=36)
    return r.result or (struct.unpack_from("<5I", r.body, 4) if struct.unpack_from("<I", r.body)[0] else None)


def close(sess, side, n=None, cid=None):
    n = n if n is not None else (mine(sess, side) or (0,))[0]
    return req(sess, 36002, struct.pack("<IBI", cid or sess.cid, side, n), cat=36).result


def top(side):
    r = req(a, 36006, bytes([side]), cat=36).body
    return [struct.unpack_from("<2I", r, 4 + 14 * i + 4) for i in range(struct.unpack_from("<I", r)[0])]


def has(sess):
    st = ls.STORE.stats(sess.cid)
    return st["points"], st["money"]


def everything():
    """All credits and Crystal of the traders: in their hands and in their orders."""
    held = ls.STORE.con.execute("SELECT COALESCE(SUM(points), 0), COALESCE(SUM(money), 0) FROM market_orders").fetchone()
    return tuple(sum(has(s)[i] for s in traders) + held[i] for i in (0, 1))


def pushed(sess):
    sides = [m.body[0] for m in sess.outbox if m.type == 36007]
    sess.outbox.clear()
    return sides


start = everything()
ok &= check("market: empty at first", (mine(a, SELL), top(SELL), top(BUY), req(a, 36010, b"", cat=36).body,
                                       req(a, 36008, b"", cat=36).body), (None, [], [], bytes(4), bytes(4)))
ok &= check("refused: amounts, prices and sides out of range",
            [order(a, *o) for o in ((1, 9, 5), (1, 10001, 5), (1, 10, 0), (1, 10, 10001), (0, 10, 5), (3, 10, 5),
                                    (1, 0xFFFFFFFF, 5), (2, 0xFFFFFFFF, 0xFFFFFFFF))], [36001] * 8)
ok &= check("refused: more than you have", (order(a, SELL, 5001, 1), order(a, BUY, 1000, 1001)), (55001, 24010))
ok &= check("refused: with no rank, or for another's character", (order(poor, SELL, 10, 1), order(a, SELL, 10, 1, cid=b.cid)),
            (24012, ls.ERR_UNKNOWN))
ok &= check("refused: cut short", [req(a, t, bytes(n), cat=36).result for t, n in ((36001, 12), (36002, 8), (36003, 4), (36005, 11), (36006, 0))],
            [ls.ERR_PROTOCOL] * 5)
ok &= check("nothing moved", (everything(), has(a)), (start, (5000, 1_000_000)))
ok &= check("sell 100 at 50", (order(a, SELL, 100, 50), has(a), mine(a, SELL)[1:]), (0, (4900, 1_000_000), (100, 50, 100, 0)))
ok &= check("one order a side", order(a, SELL, 100, 50), 36003)
ok &= check("nobody reads or closes another's", (mine(b, SELL, cid=a.cid), close(b, SELL, mine(a, SELL)[0], cid=a.cid),
                                                close(b, SELL, mine(a, SELL)[0])), (ls.ERR_UNKNOWN, ls.ERR_UNKNOWN, 36004))
ok &= check("a lower bid only waits", (order(b, BUY, 40, 49), top(SELL), top(BUY), pushed(a)), (0, [(100, 50)], [(40, 49)], []))
ok &= check("closed: the Crystal is back", (close(b, BUY), has(b), close(b, BUY)), (0, (5000, 1_000_000), 36005))
ok &= check("a higher bid trades at the seller's price", (order(b, BUY, 40, 60), mine(b, BUY)[1:], mine(a, SELL)[1:]),
            (0, (40, 60, 40, 400), (100, 50, 60, 2000)))
ok &= check("the seller is told, the lists follow", (pushed(a), top(SELL), top(BUY)), ([SELL], [(60, 50)], []))
ok &= check("closing pays out: 40 credits for 2000", (close(b, BUY), has(b)), (0, (5040, 998_000)))
ok &= check("and the seller too, traded or not", (close(a, SELL), has(a), everything()), (0, (4960, 1_002_000), start))
twin = FakeSession(ip="5.5.7.2")
twin.account, twin.cid = a.account, ls.STORE.create(a.account, "Selltwin", gender=1, model=1, state=1, raw="")
ls.STORE.by_id(twin.cid).setdefault("stats", {}).update(honor=1_000_000, points=1000, money=100_000)
order(a, SELL, 10, 5)
ok &= check("an account does not trade with itself", (order(twin, BUY, 10, 5), mine(twin, BUY)[3], mine(a, SELL)[3]), (0, 0, 10))
close(a, SELL), close(twin, BUY)
order(a, SELL, 10, 7), order(b, SELL, 10, 6)
ok &= check("the best price goes first", (order(c, BUY, 15, 9), mine(c, BUY)[3:], mine(b, SELL)[3:], mine(a, SELL)[3:]),
            (0, (15, 135 - 60 - 35), (0, 60), (5, 35)))
r = req(c, 36005, struct.pack("<3I", c.cid, 1, 50), cat=36).body
ok &= check("trades are listed, newest first", (struct.unpack_from("<II", r), struct.unpack_from("<3IB", r, 12)), ((2, 2), (5, 7, 35, BUY)))
ok &= check("a page past the end is empty", req(c, 36005, struct.pack("<3I", c.cid, 0xFFFFFFFF, 0xFFFFFFFF), cat=36).body, struct.pack("<II", 2, 0))
ls.MARKET.curves.clear()
day, month = (req(a, t, b"", cat=36).body for t in (36008, 36009))
ok &= check("curves", (struct.unpack_from("<I", day)[0], struct.unpack_from("<I", month)[0], struct.unpack_from("<4I", month, len(month) - 36)),
            (24, 30, (3, 55, 2095, 38)))
ok &= check("the last price", req(a, 36010, b"", cat=36).body, struct.pack("<I", 7))
kept, add = everything(), ls.db.add_market_trade


def broken(*args):
    raise ls.db.sqlite3.OperationalError("disk full")


ls.db.add_market_trade = broken
before = has(a), has(b), mine(a, SELL), mine(b, SELL)
close(c, BUY)
held = has(c)
ok &= check("a failed save changes nothing", (order(c, BUY, 10, 9), mine(c, BUY), has(c), (has(a), has(b), mine(a, SELL), mine(b, SELL))),
            (ls.ERR_UNKNOWN, None, held, before))
ls.db.add_market_trade = add
rng, good = __import__("random").Random(7), True
for _ in range(1500):
    sess, side = rng.choice(traders[:3]), rng.choice((SELL, BUY))
    if rng.random() < 0.6:
        order(sess, side, rng.randint(10, 400), rng.randint(1, 60))
    else:
        close(sess, side)
    good = good and everything() == kept and all(min(has(s)) >= 0 for s in traders)
ok &= check("1500 random orders and closes: nothing made, nothing lost", (good, everything()), (True, start))
saved = {(cid, k): v for cid, k, v in ls.STORE.con.execute("SELECT character_id, stat, value FROM stats")}
ok &= check("and the database says the same", [(saved[s.cid, "points"], saved[s.cid, "money"]) for s in traders[:3]], [has(s) for s in traders[:3]])


def full(path, copy):
    raise ls.db.sqlite3.OperationalError("disk full")


kept_backup, ls.db.backup = ls.db.backup, full
ok &= check("a failed backup says why", [r.endswith("backup failed: disk full") for r in ls.backup_here()], [True, True])
ls.db.backup = kept_backup

# --- the link to the database drops during a COMMIT: the write may be in or not ---
class Link:
    """The database connection, whose first commit fails, after it went in (goes) or instead of that."""
    def __init__(self, con, goes):
        self.con, self.goes, self.lost = con, goes, False

    def __enter__(self):
        self.con.__enter__()

    def __exit__(self, kind, value, tb):
        error = ls.db.sqlite3.OperationalError("link lost")
        self.lost = True
        self.con.__exit__(*(None, None, None) if self.goes else (type(error), error, None))
        raise error

    def __getattr__(self, name):
        return getattr(self.con, name)


class Away(Link):
    """The same database for everything else: away from the moment that commit failed."""
    def __enter__(self):
        if self.goes.lost:
            raise ls.db.sqlite3.OperationalError("away")
        self.con.__enter__()

    def __exit__(self, kind, value, tb):
        return self.con.__exit__(kind, value, tb)


def dropped(goes, away, call):
    """(what call returns, how many writes are still unsure right after it); then the save thread's next try"""
    ls.STORE.flush()
    con = ls.STORE.con
    ls.MARKET.con = ls.GIFT_CARDS.con = link = Link(con, goes)
    if away:
        ls.STORE.con = Away(con, link)
    try:
        got = call(), len(ls.STORE.unsure)
    finally:
        ls.STORE.con = ls.MARKET.con = ls.GIFT_CARDS.con = con
    ls.STORE.flush()
    return got


def on_disk(s):
    rows = dict(ls.STORE.con.execute("SELECT stat, value FROM stats WHERE character_id = ? AND stat IN ('points', 'money')", (s.cid,)).fetchall())
    return rows["points"], rows["money"]


for s in traders[:3]:
    close(s, SELL), close(s, BUY)
whole = everything()
for goes in (True, False):
    for away in (0, 1):
        name = f"commit {'went in' if goes else 'lost'}, database {'away' if away else 'back'}: "
        want = 0 if goes and not away else ls.ERR_UNKNOWN
        before = has(a)
        got = dropped(goes, away, lambda: order(a, SELL, 10, 9999))
        ok &= check(name + "order", (got, mine(a, SELL) is not None, has(a), on_disk(a), everything()),
                    ((want, away), goes, (before[0] - 10 * goes, before[1]), has(a), whole))
        if not goes:
            order(a, SELL, 10, 9999)
        got = dropped(goes, away, lambda: close(a, SELL))
        ok &= check(name + "close", (got, mine(a, SELL) is None, has(a) == before, on_disk(a), everything()),
                    ((want, away), goes, goes, has(a), whole))
        close(a, SELL)
        ls.GIFT_CARDS.tried = {}
        n, new = ls.GIFT_CARDS.make("crystal", 5, 1, "test")
        got = dropped(goes, away, lambda: ls.GIFT_CARDS.redeem("trader", a.cid, new)[1])
        ok &= check(name + "gift card", (got, has(a), on_disk(a)), ((0 if want == 0 else ls.GIFT_CARDS.UNKNOWN, away),
                                                                   (before[0], before[1] + 5 * goes), has(a)))
        ls.STORE.add_stats(a.cid, money=-5 * goes)

# --- a link between servers when the other side cannot answer ---
def broken_side(link, msg):
    if msg["t"] == "fine":
        return "yes"
    raise ls.db.sqlite3.OperationalError("away")


ends = [ls.cluster.Link(sock, b"s" * 32, broken_side) for sock in ls.socket.socketpair()]
shaking = ls.threading.Thread(target=ends[1].handshake, kwargs={"connecting": False})
shaking.start()
ends[0].handshake(connecting=True)
shaking.join()
running = [ls.threading.Thread(target=e.run, daemon=True) for e in ends]
for t in running:
    t.start()
try:
    told = ends[0].request("bad")
except ConnectionError as e:
    told = str(e)
ok &= check("link: the one who asked hears of an error", "away" in told, True)
ok &= check("link: and it stays up", ends[0].request("fine"), "yes")
ends[0].send("report")
running[1].join(5)
ok &= check("link: a report that was not taken closes it, without a crash", (ends[1].closed, "away" in repr(ends[1].error)), (True, True))

# --- the database is away for a while: nobody is thrown out, nothing is lost ---
class Gone:
    def __getattr__(self, name):
        raise ls.db.sqlite3.OperationalError("away")

    def __enter__(self):
        raise ls.db.sqlite3.OperationalError("away")

    def __exit__(self, *e):
        pass


def away(call):
    """call() while every database connection is gone."""
    holders = [(o, n) for o, n in ((ls.STORE, "con"), (ls.STORE, "reader"), (ls.DIVISIONS, "con"), (ls.QUESTIONS, "con"),
                                   (ls.GIFT_CARDS, "con"), (ls.MARKET, "con"), (ls.ACCOUNTS, "con"), (ls.BANS, "con"))]
    was = [getattr(o, n) for o, n in holders]
    for o, n in holders:
        setattr(o, n, Gone())
    try:
        return call()
    finally:
        for (o, n), con in zip(holders, was):
            setattr(o, n, con)


ls.STORE.flush()
bought = {"goods": 1, "item": 3101, "days": 0, "expires": 0, "active": False}
before, had = has(a), len(ls.STORE.items(a.cid))
ok &= check("away: buying works", away(lambda: (ls.STORE.buy(a.cid, dict(bought), "money", 7), ls.STORE.dirty)), (True, True))
ls.STORE.characters("late")  # the client asks for the list first
ok &= check("away: a new character too", away(lambda: ls.STORE.create("late", "Latecomer", gender=0, model=0x10, state=1, raw="")) is not None, True)
log_in = ls.Message(10, 10000, token=1, flags=ls.MSG_REQUEST, body=login_body("alice", "pw1"))
s = FakeSession("8.8.8.8")
away(lambda: s.handle(log_in))
ok &= check("away: a login gets an answer", (s.sent[-1].result, s.account), (ls.ERR_TIMEOUT, None))
unlucky = []
for cat, typ in [k for k in ls.HANDLERS if k[0] != 10]:
    s = Gate("8.8.8.9")
    s.account, s.gm_level = "trader", 0
    for body in (b"", struct.pack("<I", a.cid) + bytes([1, 0, 0, 0]) * 12):
        try:
            away(lambda: s.handle(ls.Message(cat, typ, token=1, flags=ls.MSG_REQUEST, body=body)))
        except ls.db.Error as e:
            unlucky.append((cat, typ, repr(e)))
        except Exception:  # noqa: BLE001 -- a body that makes no sense: test with fuzz_handlers.py
            pass
ok &= check("away: no request throws a player out", unlucky, [])

dv, now = ls.DIVISIONS, int(ls.time.time())
leader = [ls.STORE.create(f"lead{i}", f"Leader{'ABC'[i]}", gender=0, model=0x10, state=1, raw="") for i in range(3)]
for c in leader:
    ls.STORE.add_stats(c, money=10 * ls.DIVISION_PRICE)
old = dv.create(leader[0], "Old Guard", "OLD", 0x10, now)[0]


def swap():
    dv.dismiss(leader[0])
    new = dv.create(leader[1], "New Guard", "NEW", 0x10, now)[0]
    dv.apply(leader[2], new, 0x10, now)
    return new


def same():
    known = {d: v["name"] for d, v in dv.by_id.items()}
    divs, rows = ls.db.load_divisions(ls.STORE.con)
    return ({d: v["name"] for d, v in divs.items()} == known, {c: r[:2] for c, r in rows.items()} == {c: r[:2] for c, r in dv.rows.items()})


new = away(swap)
ok &= check("away: a division goes and a new one gets its number", (new == old, len(dv.late) > 0, same() == (True, True)), (True, True, False))
ls.STORE.flush()
ok &= check("back: divisions are saved", (dv.late, same()), (set(), (True, True)))
away(lambda: dv.dismiss(leader[1]))
dv.create(leader[2], "Third Guard", "TRD", 0x10, now)
ok &= check("back: the next change takes the late ones along", (dv.late, same()), (set(), (True, True)))
dv.dismiss(leader[2])
disk = dict(ls.STORE.con.execute("SELECT stat, value FROM stats WHERE character_id = ?", (a.cid,)).fetchall())
ok &= check("back: the purchase is saved", (disk["money"] == has(a)[1], has(a)[1] <= before[1] - 7, len(ls.STORE.items(a.cid)) > had,
            ls.STORE.con.execute("SELECT COUNT(*) FROM items WHERE character_id = ?", (a.cid,)).fetchone()[0] == len(ls.STORE.items(a.cid))),
            (True, True, True, True))
ok &= check("back: so is the new character", ls.STORE.con.execute("SELECT account FROM characters WHERE name = ?", ("Latecomer",)).fetchone(), ("late",))

# --- battlefields in the lobby: names, battle time, players per side ---
def front(typ, fid):
    r = req(asker, typ, struct.pack("<I", fid), cat=17)
    return r.result or r.body


def status(fed, alliance, matches=1):
    ls.battles_here = lambda: {"2": [fed, alliance, matches, 3723]}
    return req(asker, 18021, struct.pack("<I", 2), cat=18).body


here = ls.battles_here
ok &= check("nobody there: room, no sides", status(0, 0, 0), struct.pack("<II", 1, 0))
ok &= check("one side alone: no sides", status(5, 0), struct.pack("<II", ls.MAX_MATCH_PLAYERS, 0))
ok &= check("both sides", status(3, 1), struct.pack("<IIBIBI", ls.MAX_MATCH_PLAYERS, 2, ls.FEDERAL, 3, ls.ALLIANCE, 1))
ok &= check("never full", struct.unpack_from("<I", status(40, 40, 2))[0], 81)
ok &= check("a joined front's name", front(17111, 1), ls.wstr(ls.FRONT_NAMES[1]) + ls.wstr("") + b"\0")
ok &= check("its campaigns and battle time", front(17112, 1), struct.pack("<III", 3723, 1, 1) + ls.wstr("Mars Campaign") + b"\0")
ok &= check("no such front", (front(17111, 9), front(17112, 9)), (ls.ERR_FRONT_GONE,) * 2)
ok &= check("a short request", [req(asker, t, b"\1", cat=c).result for c, t in ((17, 17111), (17, 17112), (18, 18021))],
            [ls.ERR_FRONT_GONE, ls.ERR_FRONT_GONE, 0])
ls.battles_here = here
print("all ok" if ok else "FAILURES")
sys.exit(0 if ok else 1)
