"""fuzz_handlers.py -- call every gate/login handler with random and edge-case request bodies, offline.

Runs against a throwaway copy of the character store (nothing is saved, nothing is logged), and reports any
handler that raises. A raised exception drops the client's connection, so every handler should survive any body.
Usage: python -I tools/fuzz_handlers.py [rounds]"""
import copy
import re
import os
import random
import struct
import sys
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I leaves the tools folder out
import tmpdir  # noqa: E402  (removes the temporary folders at exit)
os.environ.setdefault("MW_STATE_DIR", tmpdir.make("mw-test-"))  # never the real save files
import loginserver as ls  # noqa: E402

ls.log = lambda *a, **k: None
ls.STORE.save = lambda: None
ls.DIVISIONS.con = None  # divisions stay in memory too
ls.STORE.data = copy.deepcopy(ls.STORE.data)
ls.Accounts.path = os.path.join(tmpdir.make(), "accounts.db")
ls.ACCOUNTS = ls.Accounts()
ls.login_throttled = lambda ip, failed=False: False

# a test account with one character, so "own character" paths run too
acct = "fuzzacct"
cid = ls.STORE.create(acct, "Fuzzer", gender=1, model=1, state=1, raw="")
# ...who leads a division with an officer in it, so the division handlers get past "who are you"
ls.STORE.by_id(cid).setdefault("stats", {})["honor"] = 1_000_000  # a rank, which gifts and the market ask for
mate = ls.STORE.create("fuzzmate", "Fuzzmate", gender=1, model=1, state=1, raw="")
did = ls.DIVISIONS.create(cid, "Fuzz Corps", "FZZC", 0, 0)[0]
ls.DIVISIONS.join(mate, did, 0)
ls.DIVISIONS.set_title(cid, mate, 7)


class FakeSession(ls.Session):
    def __init__(self, account):
        super().__init__(None, ("fuzz", 0))
        self.account = account
        self.sent = []
        self.character = ls.STORE.by_id(cid) if account == acct else None

    def send_message(self, msg):
        self.sent.append(msg)


def bodies(rng):
    yield b""
    for n in (1, 2, 3, 4, 5, 8, 9, 10, 12, 13, 16, 64):
        yield bytes(n)
        yield b"\xff" * n
        yield rng.randbytes(n)
    for v in (cid, 0, 1, 0x7FFFFFFF, 0xFFFFFFFF):
        yield v.to_bytes(4, "little") + rng.randbytes(rng.randint(0, 12))
    yield cid.to_bytes(4, "little") + b"\x00\x01" + (1).to_bytes(4, "little")       # buy goods 1
    yield cid.to_bytes(4, "little") + (5).to_bytes(4, "little")                     # learn talent / activate
    yield b"\x80" * 40                                                              # endless varint
    yield struct.pack("<IIHBI", cid, mate, rng.choice((0, 4, 6, 7, 0xFFFF)), 3, did)  # appoint
    yield struct.pack("<II", cid, rng.choice((cid, mate, 0)))                          # remove a title
    yield struct.pack("<BI", 3, did)                                                  # list titles
    yield struct.pack("<IBII", cid, rng.choice((1, 2)), rng.choice((10, 500, 0, 0xFFFFFFFF)), rng.choice((1, 50, 0xFFFFFFFF)))  # market order
    yield struct.pack("<IBI", cid, rng.choice((1, 2)), rng.randint(1, 3))              # close one
    yield rng.randbytes(5000)


def main():
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    rng = random.Random(1)
    failures = {}
    calls = 0
    skip = set()
    for (cat, typ), handler in sorted(ls.HANDLERS.items()):
        if (cat, typ) in skip:
            continue
        for _ in range(rounds):
            for account in (acct, None, "nobody"):
                for body in bodies(rng):
                    s = FakeSession(account)
                    msg = ls.Message(cat, typ, token=1, flags=ls.MSG_REQUEST, body=body)
                    calls += 1
                    try:
                        handler(s, msg)
                    except Exception as e:  # noqa: BLE001 -- report everything
                        key = (cat, typ, type(e).__name__, re.sub(r"\d+", "N", str(e))[:60])
                        if key not in failures:
                            failures[key] = (body[:24].hex(), account, traceback.format_exc(limit=3))
    print(f"{calls} calls, {len(failures)} distinct failures")
    for (cat, typ, name, text), (body, account, tb) in sorted(failures.items()):
        print(f"\n({cat},{typ}) {handler_name(cat, typ)} {name}: {text}\n  body={body} account={account}")
        print("  " + tb.strip().splitlines()[-2].strip())
    return 1 if failures else 0


def handler_name(cat, typ):
    h = ls.HANDLERS.get((cat, typ))
    return h.__name__ if h else "?"


if __name__ == "__main__":
    sys.exit(main())
