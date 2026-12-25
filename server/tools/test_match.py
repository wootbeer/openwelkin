"""test_match.py -- offline match tests: tickets, join, movement relay, PvP kill, leaving, close packets,
rejoining, match size cap, batching, far culling and resends.

Fake clients talk to a real fdp.Server through a fake socket; the game loop is stepped by hand (game_tick), with
a fake clock where timers must fire. Nothing is saved.
Usage: python -I tools/test_match.py"""
import copy
import math
import os
import random
import struct
import sys
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I leaves the tools folder out
import tmpdir  # noqa: E402  (removes the temporary folders at exit)
tmpdir.isolate()  # never the real save files or databases
import fdp  # noqa: E402
import loginserver as ls  # noqa: E402

ls.log = lambda *a, **k: None
ls.MOVE_CHECK = False  # on only for its own tests below: the others move robots around freely
ls.STORE.save = lambda: None
ls.DIVISIONS.con = None  # nothing is saved: divisions stay in memory too
ls.STORE.data = copy.deepcopy(ls.STORE.data)
sent = []     # (addr, catalog, type, body)
packets = []  # (addr, number of messages)


class Sock:
    def sendto(self, data, addr):
        pkt = fdp.Packet.parse(data)
        msgs = fdp.messages(pkt.payload)
        packets.append((addr, len(msgs), pkt.flags))
        for raw, cat, typ in msgs:
            m = ls.Message.parse(raw)
            sent.append((addr, cat, typ, m.body[8:] if cat in (9, 19) else m.body))  # strip the event envelope


server = fdp.Server(Sock(), lambda *a: None, ls.hexdump)
server.on_message = ls.on_game_message
server.on_close = ls.on_game_close
server.allow = ls.admit_game_session
a_cid = ls.STORE.create("acctA", "Alpha", gender=1, model=1, state=1, raw="")
b_cid = ls.STORE.create("acctB", "Bravo", gender=1, model=1, state=1, raw="")
c_cid = ls.STORE.create("acctC", "Charlie", gender=1, model=1, state=1, raw="")
clock = [time.time()]
GAP = ls.VEL_GAP + 0.01  # a little over VEL_GAP: the clock's large numbers round


def step(dt=0.0):
    """Advance the fake clock and run one game loop step."""
    clock[0] += dt
    for p in server.peers.values():
        p.last_seen = clock[0]  # everyone keeps talking
    ls.game_tick(server, clock[0])


def connect(addr, cid, ticket=None, session=9):
    t = ticket if ticket is not None else ls.issue_ticket(cid, 1)
    stream = struct.pack("<III", t, 9, t)
    server.handle(fdp.Packet(0x07, 1, session, 12, fdp.SPLIT_SYN, 0, 0, struct.pack("<I", len(stream)) + stream).pack(),
                  addr)
    return server.peers[addr]


def msg(addr, typ, body, flush=True):
    raw = bytes([0x80, 9]) + struct.pack("<H", typ) + body
    payload = struct.pack("<H", len(raw)) + raw
    peer = server.peers[addr]
    server.handle(fdp.Packet(0x01, 1, peer.server_session, 12 + len(payload), 0, 0, 0, payload).pack(), addr)
    if flush:
        step()


def join(addr, cid, **kw):
    p = connect(addr, cid, **kw)
    msg(addr, 40851, b"\0" * 4)
    msg(addr, 30050, b"\0" * 4)
    return p


def system(addr, split, ack=0):
    peer = server.peers[addr]
    server.handle(fdp.Packet(0x05 if split == 1 else 0x07, 1, peer.server_session, 12, split, ack, 2).pack(), addr)


def got(addr, typ):
    return [b for a, c, t, b in sent if a == addr and t == typ]


def check(name, ok):
    print(("ok  " if ok else "FAIL") + " " + name)
    return ok


A, B, C, X = ("1.1.1.1", 1), ("2.2.2.2", 2), ("3.3.3.3", 3), ("4.4.4.4", 4)
ok = True
pa = connect(A, a_cid)
msg(A, 40851, b"\0" * 4)
ok &= check("A gets battle init", len(got(A, 40050)) == 1)
try:
    connect(X, a_cid, ticket=12345)
except KeyError:
    pass
ok &= check("no ticket, no session", X not in server.peers and not any(a == X for a, *_ in packets))
for port in range(ls.MAX_GAME_PER_IP + 2):
    try:
        connect(("9.9.9.9", 100 + port), a_cid)
    except KeyError:
        pass
ok &= check("sessions per address are capped", sum(a[0] == "9.9.9.9" for a in server.peers) == ls.MAX_GAME_PER_IP)
for a in [a for a in server.peers if a[0] == "9.9.9.9"]:
    server.close(server.peers[a], "test")
ids = [server.new_session_id() for _ in range(2000)]
ok &= check("server session ids are random u16s, never 0 nor one in use",
            all(1 <= i <= 0xFFFF and i != pa.server_session for i in ids) and len(set(ids)) > 1900)
before = len(sent)
server.handle(fdp.Packet(0x07, 1, pa.server_session ^ 1, 12, fdp.SPLIT_FIN, 0, 0).pack(), A)
raw = bytes([0x80, 9]) + struct.pack("<H", 30050) + b"\0" * 4
server.handle(fdp.Packet(0x01, 1, pa.server_session ^ 1, 14 + len(raw), 0, 0, 0,
                         struct.pack("<H", len(raw)) + raw).pack(), A)
step()
ok &= check("packets without our session id are dropped (a forged close or spawn)",
            server.peers.get(A) is pa and not getattr(pa, "spawned", False))
try:
    connect(A, a_cid, session=10)
except KeyError:
    pass
ok &= check("a new session over an open one right away is ignored",
            server.peers[A] is pa and pa.client_session == 9)
msg(A, 30050, b"\0" * 4)
ok &= check("A spawned as Alpha", pa.name == "Alpha" and pa.player_rid == ls.PLAYER_RID_STEP + 1)
before = len(packets)
pb = join(B, b_cid)
m = pa.match
ok &= check("same match, 2 players", m is pb.match and len(m.peers) == 2)
b_pkts = [n for a, n, f in packets[before:] if a == B and f & 0x80]
ok &= check(f"join events batched ({sum(b_pkts)} messages in {len(b_pkts)} packets)",
            len(b_pkts) < sum(b_pkts) / 2)
a_rid, b_rid = pa.player_rid, pb.player_rid
ok &= check("A was told about B's robot", any(struct.unpack_from("<III", x)[2] == b_rid for x in got(A, 50001)))
ok &= check("B was told about A's robot", any(struct.unpack_from("<III", x)[2] == a_rid for x in got(B, 50001)))
ok &= check("character ids distinct from dummies", all(t["cid"] >= ls.DUMMY_CID_BASE for t in m.targets.values()))

# movement: relayed, not echoed, only the newest per tick
before = len(got(B, 50100))
msg(A, 40130, struct.pack("<I3f", 0, 1.0, 2.0, 3.0))
moves = got(B, 50100)[before:]
ok &= check("A's move relayed to B", any(struct.unpack_from("<I", x)[0] == a_rid and struct.unpack_from("<3f", x, 8) == (1.0, 2.0, 3.0) for x in moves))
ok &= check("A's move not echoed to A", not any(struct.unpack_from("<I", x)[0] == a_rid for x in got(A, 50100)))
before = len(got(B, 50100))
for x in (4.0, 5.0, 6.0):
    msg(A, 40130, struct.pack("<I3f", 0, x, 2.0, 3.0), flush=False)
step()
moves = [x for x in got(B, 50100)[before:] if struct.unpack_from("<I", x)[0] == a_rid]
ok &= check("three moves in one tick: B gets only the newest", [struct.unpack_from("<f", x, 8)[0] for x in moves] == [6.0])
# robots farther away get fewer updates, and ones standing still almost none


def moves_of_a(n, x=None):
    """A reports n positions, one per tick (moving unless x is given); A's moves B got meanwhile."""
    before = len(got(B, 50100))
    for i in range(n):
        msg(A, 40130, struct.pack("<I3f", 0, 10.0 + i if x is None else x, 2.0, 3.0))
    return [x for x in got(B, 50100)[before:] if struct.unpack_from("<I", x)[0] == a_rid]


near = max(ls.NEAR_DISTANCE, pa.fire_range, pb.fire_range)
for away, every in ((near + ls.MID_BAND + 100, ls.FAR_EVERY), (near + ls.MID_BAND / 2, ls.MID_EVERY)):
    pb.pos = (10.0 + away, 2.0, 3.0)
    thinned = moves_of_a(every * 3)  # 3 at most; 2 when the window starts just after a send
    ok &= check(f"robot {away:.0f} away: {len(thinned)} of {every * 3} moves sent", len(thinned) in (2, 3))
pb.pos = (10.0 + near - 1, 2.0, 3.0)
ok &= check(f"a robot in weapon range ({near:.0f}): every move", len(moves_of_a(10)) == 10)
range_b, pb.fire_range = pb.fire_range, ls.fire_range(3105)
pb.pos = (1010.0, 2.0, 3.0)
ok &= check("a ThunderStrike 1000 away: every move", pb.fire_range >= 1000 and len(moves_of_a(10)) == 10)
pb.fire_range, pa.fire_range = range_b, ls.fire_range(3105)
seen = moves_of_a(10)
ok &= check(f"seen by someone 1000 away from a ThunderStrike: {len(seen)} of 10", len(seen) == 10)
pa.fire_range = range_b
pb.pos = (10.0, 0.0, 0.0)
moves_of_a(1, x=50.0)
still = moves_of_a(ls.STILL_EVERY * 2, x=50.0)
heights = [struct.unpack_from("<f", x, 12)[0] for x in still]
ok &= check(f"a robot standing still: sent again once a second ({heights})", len(still) == 4)
ok &= check("each time first raised, so the client puts it in place at once",
            heights == [2.0 + ls.SNAP_RISE, 2.0] * 2)
moving = [struct.unpack_from("<f", x, 12)[0] for x in moves_of_a(5)]
ok &= check("a walking robot is never raised", moving == [2.0] * 5)

# walking velocity (19,50132): the other clients only take a new direction when the robot lands, so the server sends
# it whenever a robot starts, stops or turns (measured on a real client 2026-11-12)
wv = ls.walk_velocity
ok &= check("walk velocity: forward, right, back, left, forward+right, none",
            [tuple(round(v, 2) for v in wv(f, (0.0, 0.0, 1.0))) for f in (1, 8, 2, 4, 9, 0)]
            == [(0, 0, 8), (8, 0, 0), (0, 0, -6), (-8, 0, 0), (5.66, 0, 5.66), (0, 0, 0)])
ok &= check("walk velocity: right of a robot facing +x is -z", tuple(round(v, 2) for v in wv(8, (1.0, 0.0, 0.0))) == (0, 0, -8))


def a_steers(steer, facing=(0.0, 0.0, 1.0)):
    step(GAP)  # one player's velocity changes go out at most every VEL_GAP
    before = len(got(B, 50132)), len(got(A, 50132))
    msg(A, 40100, struct.pack("<fI3f3f", 0.0, steer, *pa.pos, *facing))
    return [struct.unpack("<Iff3f", y) for y in got(B, 50132)[before[0]:]], got(A, 50132)[before[1]:]


theirs, mine = a_steers(1)
ok &= check("A walks forward: B gets A's velocity, A does not", theirs == [(a_rid, 8.0, 5.0, 0.0, 0.0, 8.0)] and not mine)
ok &= check("the same steer flags again: nothing new", a_steers(1)[0] == [])
step(0.2)
before = len(got(B, 50132))
msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] + 1.6, pa.pos[1], pa.pos[2]))  # turned with the mouse: now going +x
vel = [struct.unpack("<Iff3f", y)[3:] for y in got(B, 50132)[before:]]
ok &= check(f"a mouse turn while walking: B gets the new way ({vel})", [tuple(round(v, 2) for v in x) for x in vel] == [(8, 0, 0)])
ok &= check("and A's robot faces that way in the moves (a landing recomputes the velocity from it)",
            tuple(round(v, 2) for v in pa.facing) == (1, 0, 0))
step(0.2)
before = len(got(B, 50132))
msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] + 1.6, pa.pos[1], pa.pos[2]))
ok &= check("going on the same way: nothing new", len(got(B, 50132)) == before)
a_steers(8, (1.0, 0.0, 0.0))  # strafing right while facing +x goes -z ...
step(0.2)
msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] - 1.6, pa.pos[1], pa.pos[2]))  # ... but it goes -x: turned to face -z
ok &= check(f"a mouse turn while strafing: the facing that makes D go that way ({pa.facing})",
            tuple(round(v, 2) for v in pa.facing) == (0, 0, -1)
            and tuple(round(v, 2) for v in pa.sent_vel) == (-8, 0, 0))
ok &= check("A stops: B gets velocity 0", a_steers(0)[0] == [(a_rid, 8.0, 5.0, 0.0, 0.0, 0.0)])


def b_vels():
    return [tuple(round(v, 2) for v in struct.unpack("<Iff3f", y)[3:]) for y in got(B, 50132)
            if struct.unpack_from("<I", y)[0] == a_rid]


# turning (9,40101): f32 | vec3 facing. B sees A look, and walk, the new way
a_steers(1, (0.0, 0.0, 1.0))
step(GAP)
before = len(b_vels())
msg(A, 40101, struct.pack("<f3f", 0.0, 2.0, 0.0, 0.0))
ok &= check(f"a turn while walking: B gets the new way ({b_vels()[before:]})",
            b_vels()[before:] == [(8, 0, 0)] and tuple(round(v, 2) for v in pa.facing) == (1, 0, 0))
step()
ok &= check("and a move showing A facing that way",
            struct.unpack_from("<3f", [x for x in got(B, 50100) if struct.unpack_from("<I", x)[0] == a_rid][-1], 20)
            == (1.0, 0.0, 0.0))
for bad in ((0.0, 0.0, 0.0), (float("nan"), 0.0, 1.0), (0.0, 1.0, 0.0)):
    msg(A, 40101, struct.pack("<f3f", 0.0, *bad))
ok &= check("a turn to nowhere, NaN or straight up is ignored", tuple(round(v, 2) for v in pa.facing) == (1, 0, 0))
msg(A, 40101, struct.pack("<f3f", 0.0, 1e38, 0.0, 1e38))
ok &= check("a huge facing is made length 1", round(math.hypot(*pa.facing), 3) == 1.0)
msg(A, 40101, struct.pack("<f3f", 0.0, 1.0, 0.0, 0.0))

# the stop (9,40100 steer 0) is sent unreliably: if it is lost, a robot that stays put is shown standing
before = len(b_vels())
for _ in range(3):
    step(0.2)
    msg(A, 40130, struct.pack("<I3f", 0, *pa.pos))
ok &= check(f"stop lost: A stays put, B sees it stand ({b_vels()[before:]})",
            b_vels()[before:] == [(0, 0, 0)] and pa.steer == 0)
step(GAP)
before = len(b_vels())
msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] + 1.6, pa.pos[1], pa.pos[2]))
ok &= check(f"it walks on: walking again ({b_vels()[before:]})", b_vels()[before:] == [(8, 0, 0)] and pa.steer == 1)
for _ in range(4):
    step(0.2)
    msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] + 1.6, pa.pos[1], pa.pos[2]))
ok &= check("walking on: never shown standing", pa.steer == 1)
a_steers(0)
ok &= check("a real stop clears it", pa.steer == 0 and not pa.lost_steer)
step(1.0)
msg(A, 40130, struct.pack("<I3f", 0, pa.pos[0] + 1.6, pa.pos[1], pa.pos[2]))
ok &= check("moved after a real stop: still standing", pa.steer == 0)

# velocity changes go to everyone reliably, so a client flipping its steer flags can not make the server flood them
step(1.0)
before = len(b_vels())
for i in range(20):
    msg(A, 40100, struct.pack("<fI3f3f", 0.0, (1, 8)[i % 2], *pa.pos, 0.0, 0.0, 1.0))
ok &= check(f"20 flips at once: B gets one velocity ({b_vels()[before:]})", b_vels()[before:] == [(0, 0, 8)])
step(GAP)
ok &= check(f"and the newest a moment later ({b_vels()[before:]})", b_vels()[before:] == [(0, 0, 8), (8, 0, 0)])
a_steers(0)
before = len(got(B, 50132))
shield = pa.protected_until, pb.protected_until
pa.protected_until = pb.protected_until = clock[0] + 1000  # dummies that see no player patrol
step(4 * ls.AI_PATROL / ls.AI_SPEED + 1)
pa.protected_until, pb.protected_until = shield
dummy_vels = [struct.unpack("<Iff3f", y) for y in got(B, 50132)[before:]]
dummy_vels = [v[3:] for v in dummy_vels if v[0] in m.targets]
ok &= check(f"patrolling dummies send their velocity at each turn ({len(dummy_vels)})",
            dummy_vels and all(round(math.hypot(v[0], v[2]), 2) in (0.0, ls.AI_SPEED) for v in dummy_vels))


# jumps (9,40102): shown at once (19,50102) to players near, not echoed, not faster than JUMP_GAP
def a_jumps(x):
    before = len(got(B, 50102)), len(got(B, 50100)), len(got(A, 50102))
    msg(A, 40102, struct.pack("<fI3f3f", 0.0, 1, x, 2.0, 3.0, 1.0, 0.0, 0.0))
    jumps = got(B, 50102)[before[0]:]
    moves = [y for y in got(B, 50100)[before[1]:] if struct.unpack_from("<I", y)[0] == a_rid]
    return jumps, moves, got(A, 50102)[before[2]:]


step(1.0)
jumps, moves, echo = a_jumps(51.0)
ok &= check("A's jump shown to B on the next tick",
            [struct.unpack_from("<II3f", y) for y in jumps] == [(a_rid, 1, 51.0, 2.0, 3.0)])
ok &= check("the jump is not echoed to A, nor sent again as a move", not echo and not moves)
jumps, _, _ = a_jumps(52.0)
ok &= check("a second jump at once is not shown, but the robot still moved", not jumps and pa.pos == (52.0, 2.0, 3.0))
step(ls.JUMP_GAP)
ok &= check("a jump after JUMP_GAP is shown", len(a_jumps(53.0)[0]) == 1)
pb.pos = (10.0 + near + ls.MID_BAND + 100, 2.0, 3.0)
step(ls.JUMP_GAP)
ok &= check("a jump far away is not sent", not a_jumps(54.0)[0])
pb.pos = (10.0, 0.0, 0.0)
step(ls.JUMP_GAP)
pa.player_dead = True
ok &= check("a destroyed robot can not jump", not a_jumps(55.0)[0] and pa.pos == (54.0, 2.0, 3.0))
pa.player_dead = False

# weapon switch (9,40105): confirmed to the player, shown to the others when it changes
sent.clear()
msg(A, 40105, struct.pack("<ii", 0, 0))
ok &= check("putting the weapon away is confirmed and shown to B",
            got(A, 50105) == got(B, 50105) == [struct.pack("<Iii", a_rid, 0, -1)] and pa.equip_slot == 0)
sent.clear()
msg(A, 40105, struct.pack("<ii", 0, 0))
ok &= check("the same slot again is not sent to B", len(got(A, 50105)) == 1 and not got(B, 50105))
sent.clear()
msg(A, 40122, struct.pack("<III3f3fII", 0, 0, 0, 0.0, 2.5, 0.0, 10.0, 2.5, 0.0, 0, 0))
step(1.0)
ok &= check("no shots with the weapon put away", not got(B, 50122))
msg(A, 40125, b"")
sent.clear()
msg(A, 40105, struct.pack("<ii", 0, 5))
ok &= check("a slot with no weapon is ignored", not got(A, 50105) and not got(B, 50105) and pa.equip_slot == 0)
step(ls.SWITCH_GAP + 0.01)
msg(A, 40105, struct.pack("<ii", 0, 1))
ok &= check("taking it up again is shown to B", got(B, 50105) == [struct.pack("<Iii", a_rid, 1, -1)]
            and pa.equip_slot == 1)
msg(A, 40105, struct.pack("<ii", 0, 0))
ok &= check("switching again at once is ignored (flood guard)", len(got(B, 50105)) == 1 and pa.equip_slot == 1)

# enemy report (9,40137): on the radar (19,50176) of the player and their side, at most once per REPORT_GAP
models = ls.STORE.by_id(a_cid)["model"], ls.STORE.by_id(b_cid)["model"]
ls.STORE.by_id(a_cid)["model"], ls.STORE.by_id(b_cid)["model"] = ls.ALLIANCE, ls.FEDERAL
pa.pos, pb.pos = (0.0, 0.0, 0.0), (40.0, 0.0, 0.0)
d_rid, dummy = next(iter(m.targets.items()))
dummy_at = dummy["pos"], dummy["home"]
dummy["pos"] = dummy["home"] = (0.0, 0.0, 30.0)


def report(rid, dt=ls.REPORT_GAP):
    step(dt)
    sent.clear()
    msg(A, 40137, struct.pack("<fI", 0.0, rid))
    return got(A, 50176), got(B, 50176)


mine, theirs = report(d_rid)
ok &= check("a reported dummy is on A's radar",
            mine == [struct.pack("<I3ffI", d_rid, 0.0, 0.0, 30.0, ls.REPORT_SECONDS, ls.DEFAULT_ROBOT)] and not theirs)
ok &= check("a second report at once is ignored", report(d_rid, 0.0) == ([], []))
mine, theirs = report(b_rid)
ok &= check("an enemy player reported: on A's radar, not B's",
            len(mine) == 1 and struct.unpack_from("<I3f", mine[0]) == (b_rid, 40.0, 0.0, 0.0) and not theirs)
ok &= check("A can not report itself", report(a_rid) == ([], []))
ls.STORE.by_id(b_cid)["model"] = ls.ALLIANCE
mine, theirs = report(d_rid)
ok &= check("A's side sees the report too", len(mine) == 1 and theirs == mine)
ok &= check("nor a player of its own side", report(b_rid) == ([], []))
dummy["pos"] = dummy["home"] = (0.0, 0.0, ls.REPORT_RANGE + 10)
ok &= check("an enemy out of range can not be reported", report(d_rid) == ([], []))
ok &= check("nor an unknown object", report(12345) == ([], []))
dummy["pos"], dummy["home"] = dummy_at
ls.STORE.by_id(a_cid)["model"], ls.STORE.by_id(b_cid)["model"] = models
pb.pos = (10.0, 0.0, 0.0)

# PvP: A shoots straight at B until B dies
pb.protected_until = pa.protected_until = 0
for target in m.targets.values():
    target["pos"] = target["home"] = (500.0, 0.0, 500.0)  # dummies out of the way
pa.pos = (0.0, 0.0, 0.0)
shots = 0
while not pb.player_dead and shots < 200:
    msg(A, 40122, struct.pack("<III3f3fII", 0, 0, 0, 0.0, 2.5, 0.0, 10.0, 2.5, 0.0, 0, 0))
    step(pa.fire_interval)
    shots += 1
ok &= check(f"B destroyed by A ({shots} bursts)", pb.player_dead and pb.deaths == 1)
hp_a, hp_b = pa.player_hp, pb.player_hp
for _ in range(5):
    msg(A, 40122, struct.pack("<III3f3fII", 0, 0, 0, 0.0, 2.5, 0.0, 10.0, 2.5, 0.0, 0, 0))
    msg(B, 40122, struct.pack("<III3f3fII", 0, 0, 0, 10.0, 2.5, 0.0, 0.0, 2.5, 0.0, 0, 0))
    step(pa.fire_interval)
ok &= check("shots at a dead robot do nothing", pb.player_hp == hp_b and pb.deaths == 1 and pa.kills == 1)
ok &= check("a dead robot's shots do no damage", pa.player_hp == hp_a)
step(ls.RESPAWN_DELAY + 0.1)
ok &= check("B respawned after the delay", not pb.player_dead)
ok &= check("A credited a kill", pa.kills == 1)
feed = [x for x in got(B, 50151)]
ok &= check("kill feed reached B", any(b"Alpha" in x and b"Bravo" in x for x in feed))
ok &= check("shots shown to B, not A", len(got(B, 50122)) > 0 and not any(struct.unpack_from("<I", x)[0] == a_rid for x in got(A, 50122)))
ok &= check("stats saved per character", ls.STORE.stats(a_cid).get("kills") == 1 and ls.STORE.stats(b_cid).get("deaths") == 1)
ok &= check("and kills per weapon, today too", ls.STORE.stats(a_cid).get(f"weapon{ls.DEFAULT_WEAPON}") == 1
            and ls.STORE.stats(a_cid).get(f"weapon{ls.DEFAULT_WEAPON}_day") == 1)

# F12 suicide: B just respawned (spawn protection is on) and destroys itself
ok &= check("B is spawn protected", pb.protected_until > ls.time.time())
n_feed = len(got(A, 50151))
msg(B, 40110, b"")
feed = got(A, 50151)[n_feed:]
ok &= check("F12 suicide destroys you, even spawn protected", pb.player_dead and pb.deaths == 2)
ok &= check("and gives nobody a kill", pa.kills == 1 and pb.kills == 0 and len(feed) == 1
            and feed[0].endswith(ls.wstr("") + struct.pack("<II", ls.nation_of(b_cid), 0)))
msg(B, 40110, b"")
ok &= check("a dead robot cannot suicide again", pb.deaths == 2)
step(ls.RESPAWN_DELAY + 0.1)
ok &= check("you respawn after a suicide", not pb.player_dead)

# cheating shots
def pull(origin=(0.0, 2.5, 0.0), aim=(10.0, 2.5, 0.0)):
    msg(A, 40122, struct.pack("<III3f3fII", 0, 0, 0, *origin, *aim, 0, 0))


def shoot(**kw):
    msg(A, 40125, b"\0" * 4)  # let go of the trigger and wait: nothing left over from the last shot
    step(pa.fire_interval)
    pull(**kw)


pa.pos, pb.pos = (0.0, 0.0, 0.0), (10.0, 0.0, 0.0)  # the respawn moved B
pb.protected_until = 0
step(pa.fire_interval)
hp = pb.player_hp
shoot()
ok &= check("a fair shot hits", pb.player_hp < hp)
hp = pb.player_hp
for _ in range(50):
    pull()
ok &= check("spamming the trigger does not beat the fire rate", pb.player_hp == hp)
msg(A, 40125, b"\0" * 4)
step(pa.fire_interval)
ok &= check("the spammed shots land at most once", pb.player_hp >= hp - ls.WEAPON_DAMAGE)
pa.pos = (500.0, 0.0, 500.0)
hp = pb.player_hp
shoot(origin=(9.0, 2.5, 0.0))
ok &= check("a shot not fired from the robot does nothing", pb.player_hp == hp)
far = pa.fire_range + 50
pa.pos, pb.pos = (0.0, 0.0, 0.0), (far, 0.0, 0.0)
shoot(aim=(far, 2.5, 0.0))
ok &= check("a shot past the weapon's range does nothing", pb.player_hp == hp)
pb.pos = (pa.fire_range - 20, 0.0, 0.0)
shoot(aim=(pb.pos[0], 2.5, 0.0))
ok &= check("a shot inside the range hits", pb.player_hp < hp)
hp = pb.player_hp
pb.pos = (far, 0.0, 0.0)
step(pa.fire_interval)
step(pa.fire_interval)
ok &= check("a held trigger stops at the range limit", pb.player_hp == hp)
msg(A, 40125, b"\0" * 4)
pb.pos = (10.0, 0.0, 0.0)
step(pa.fire_interval)
hp = pb.player_hp
shoot(aim=(3.0, 2.5, 0.0))
ok &= check("a shot that landed on a wall in front of the robot does nothing", pb.player_hp == hp)
shoot(aim=(14.0, 2.5, 0.0))
ok &= check("a shot that landed on the ground behind it hits", pb.player_hp < hp)
sky = pa.fire_range / ls.RANGE_MARGIN
pb.pos = (sky + 20, 0.0, 0.0)
hp = pb.player_hp
shoot(aim=(sky, 2.5, 0.0))
ok &= check("a shot at open sky reaches the whole range", sky + 20 < pa.fire_range and pb.player_hp < hp)
msg(B, 40130, struct.pack("<I3f", 0, 10.0, 0.0, 0.0))
step(0.1)
msg(B, 40130, struct.pack("<I3f", 0, 10.0, 0.0, 30.0))  # B walked away; A's client still draws it where it was
step(0.5)
hp = pb.player_hp
shoot(aim=(14.0, 2.5, 0.0))
ok &= check("a shot at where a robot was half a second ago hits", pb.player_hp < hp)
step(ls.TRAIL_SECONDS + 0.2)
hp = pb.player_hp
shoot(aim=(14.0, 2.5, 0.0))
ok &= check("but not after the trail runs out", pb.player_hp == hp)
msg(B, 40130, struct.pack("<I3f", 0, 10.0, 0.0, 0.0))
step(0.1)
# which robot takes a shot: the nearest in front of the muzzle (real client 2026-11-12: a dummy beside the shooter
# took a shot aimed at a player 12 units away, and dummies were checked before players whatever the distance)
v_rid = next(r for r, t in m.targets.items() if not t["dead"])
v_saved, v_trail = m.targets[v_rid]["pos"], m.trails.pop(v_rid, None)
for r in m.targets:
    m.trails.pop(r, None)
others = {r: t["pos"] for r, t in m.targets.items() if r != v_rid}
for r in others:
    m.targets[r]["pos"] = (0.0, 0.0, 500.0)
m.targets[v_rid]["pos"] = (-0.3, 0.0, 1.5)
ok &= check("a dummy beside the shooter (just behind the muzzle) does not take the shot",
            ls.pick_victim(m, pa, (0.0, 2.5, 0.0), (14.0, 2.5, 0.0)) is pb)
m.targets[v_rid]["pos"] = (20.0, 0.0, 0.0)
ok &= check("a dummy behind the player does not take the shot", ls.pick_victim(m, pa, (0.0, 2.5, 0.0), (30.0, 2.5, 0.0)) is pb)
m.targets[v_rid]["pos"] = (5.0, 0.0, 0.0)
ok &= check("a dummy in front of the player takes it", ls.pick_victim(m, pa, (0.0, 2.5, 0.0), (30.0, 2.5, 0.0)) == v_rid)
m.targets[v_rid]["pos"] = (1.5, 0.0, 1.3)  # real client 2026-11-12: 1.5 ahead, 1.3 to the side, out of view
ok &= check("a dummy just off the line near the muzzle does not take a shot aimed at the player",
            ls.pick_victim(m, pa, (0.0, 2.5, 0.0), (10.0, 0.0, 0.0)) is pb)
m.targets[v_rid]["pos"] = (5.0, 0.0, 0.5)
ok &= check("but one the shot goes through still does", ls.pick_victim(m, pa, (0.0, 2.5, 0.0), (10.0, 0.0, 0.0)) == v_rid)
m.targets[v_rid]["pos"] = v_saved
for r, pos in others.items():
    m.targets[r]["pos"] = pos
if v_trail is not None:
    m.trails[v_rid] = v_trail
# aim bot check: far shots at a player are counted, and too many hits are flagged
step(ls.TRAIL_SECONDS + 0.2)  # B's old places near A are out of the trail
kept_hp = pb.player_hp
pa.aim_shots = pa.aim_hits = 0
pb.pos = (150.0, 0.0, 0.0)
for _ in range(5):
    shoot(aim=(150.0, 2.5, 60.0))  # 22 degrees off: not a shot at B
ok &= check("shots far from any player are not counted", pa.aim_shots == 0)
pb.pos = (50.0, 0.0, 0.0)
shoot(aim=(50.0, 2.5, 0.0))
ok &= check("shots at a near player are not counted", pa.aim_shots == 0)
pb.pos = (150.0, 0.0, 0.0)
for i in range(ls.AIM_SHOTS):
    pb.player_hp, pb.player_dead = ls.PLAYER_HP, False
    shoot(aim=(150.0, 2.5, 0.0) if i % 2 else (150.0, 2.5, 12.0))  # every other one misses by 12
ok &= check(f"far shots counted: {pa.aim_hits} of {pa.aim_shots} hit, not flagged",
            pa.aim_shots == ls.AIM_SHOTS and pa.aim_hits == ls.AIM_SHOTS // 2 and not pa.aim_warned)
pa.aim_shots = pa.aim_hits = 0
for _ in range(ls.AIM_SHOTS):
    pb.player_hp, pb.player_dead = ls.PLAYER_HP, False
    shoot(aim=(150.0, 2.5, 0.0))
rows = ls.admin_command("aim", "test")
ok &= check("every far shot hits: flagged, and the aim command shows it",
            pa.aim_warned and "Alpha: 30 of 30 far shots hit (100%)" in rows and "too good" in rows)
msg(A, 40125, b"\0" * 4)
pb.pos, pb.player_hp = (10.0, 0.0, 0.0), kept_hp
step(pa.fire_interval)
ls.STORE.by_id(a_cid)["model"] = ls.STORE.by_id(b_cid)["model"] = ls.ALLIANCE  # the nation chosen at creation
shoot()
ok &= check("no damage to a player on your own side", pb.player_hp == hp)
ls.STORE.by_id(b_cid)["model"] = ls.FEDERAL
shoot()
ok &= check("but the other side's players are hit", pb.player_hp < hp)

# terrain: a flat map at height 0 with a ridge 20 high across x = 20..30
hmd = os.path.join(tmpdir.make("mw-hmd-"), "ridge.hmd")
heights = [20.0 if c in (12, 13) else 0.0 for r in range(21) for c in range(21)]
with open(hmd, "wb") as f:
    f.write(struct.pack("<II", 21, 21) + struct.pack(f"<{len(heights)}f", *heights))
ridge = ls.mapdata.Terrain(hmd)
ok &= check("terrain: heights from the file, 10 apart, centered",
            ridge.height(0.0, 0.0) == 0.0 and ridge.height(20.0, 5.0) == 20.0 and ridge.height(500.0, 0.0) is None)
ok &= check("terrain: between two samples, the lower way of cutting the cell",
            ridge.height(15.0, 5.0) <= 10.0 and ridge.height(15.0, 0.0) == 10.0)
ok &= check("terrain: over the ridge is clear, through it is not",
            ridge.clear((0.0, 25.0, 0.0), (50.0, 25.0, 0.0)) and not ridge.clear((0.0, 2.5, 0.0), (50.0, 2.5, 0.0)))
ok &= check("terrain: a shot from under the ground (a tunnel) is not checked",
            ridge.clear((0.0, -10.0, 0.0), (50.0, 2.5, 0.0)))


def clear_by_samples(t, a, b):
    """Terrain.clear without its highest-ground shortcut: every sample looked up."""
    if any(t.height(x, z) is None or y < t.height(x, z) - ls.mapdata.TERRAIN_MARGIN for x, y, z in (a, b)):
        return True
    n = math.dist(a, b)
    steps = int(n / (ls.mapdata.TERRAIN_STEP / 2))
    for k in range(1, steps):
        if ls.mapdata.SIGHT_END < k / steps * n < n - ls.mapdata.SIGHT_END:
            x, y, z = (p + (q - p) * k / steps for p, q in zip(a, b))
            g = t.height(x, z)
            if g is not None and g > y + ls.mapdata.TERRAIN_MARGIN:
                return False
    return True


rng = random.Random(5)
shots = [((rng.uniform(-110, 110), rng.uniform(-3, 26), rng.uniform(-110, 110)),
          (rng.uniform(-110, 110), rng.uniform(-3, 26), rng.uniform(-110, 110))) for _ in range(3000)]
ok &= check("terrain: skipping stretches above the highest ground gives the same answers",
            all(ridge.clear(a, b) == clear_by_samples(ridge, a, b) for a, b in shots)
            and any(not ridge.clear(a, b) for a, b in shots))
saved_terrain, m.terrain = m.terrain, ridge
pb.pos = (60.0, 0.0, 0.0)
hp = pb.player_hp
shoot(aim=(60.0, 2.5, 0.0))
ok &= check("a shot through a hill does nothing", pb.player_hp == hp)
pa.pos = (0.0, 50.0, 0.0)
shoot(origin=(0.0, 52.5, 0.0), aim=(60.0, 2.5, 0.0))
ok &= check("the same robot shot from above the hill is hit", pb.player_hp < hp)
pa.pos = (0.0, 0.0, 0.0)
m.terrain = saved_terrain

# walls: one model, a 10 x 10 square in its own x-y plane, placed twice: at x = 20 turned to face along x, and
# at x = 500 as it is
md = ls.mapdata
quad = [(0.0, -5.0, -5.0), (0.0, 5.0, -5.0), (0.0, 5.0, 5.0), (0.0, -5.0, 5.0)]
flat = [(x, y, z) for z, y, x in quad]  # the same square lying in the x-y plane
turn = [0.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0]  # swaps x and z
walls_file = os.path.join(tmpdir.make("mw-walls-"), "w.walls")
with open(walls_file, "wb") as f:
    f.write(md.pack_walls([md.build_tree(flat, [0, 1, 2, 0, 2, 3])],
                          [(0, turn + [20.0, 2.5, 0.0]), (0, [1, 0, 0, 0, 1, 0, 0, 0, 1, 500.0, 0.0, 0.0])]))
wall = md.Walls(walls_file)
ok &= check("walls: a shot through the wall is stopped, past its edge or over it is not",
            not wall.clear((0.0, 2.5, 0.0), (40.0, 2.5, 0.0)) and wall.clear((0.0, 2.5, 8.0), (40.0, 2.5, 8.0))
            and wall.clear((0.0, 9.0, 0.0), (40.0, 9.0, 0.0)))
ok &= check("walls: a robot right at the wall still hits (the ends are not checked)",
            wall.clear((0.0, 2.5, 0.0), (21.0, 2.5, 0.0)))
ok &= check("walls: the placement moves and turns the model",
            not wall.clear((500.0, 0.0, -10.0), (500.0, 0.0, 10.0)) and wall.clear((0.0, 2.5, -10.0), (0.0, 2.5, 10.0)))


def cells_by_samples(w, a, b):
    """The grid cells a shot touches, looked up every 4 units along it."""
    steps = max(1, int(math.dist(a, b) / 4) + 1)
    return {(math.floor((a[0] + (b[0] - a[0]) * k / steps) / md.CELL), math.floor((a[2] + (b[2] - a[2]) * k / steps) / md.CELL))
            for k in range(steps + 1)}


wall.grid = {cell: [cell] for cell in ((i, j) for i in range(-6, 7) for j in range(-6, 7))}  # each cell lists itself
shots = [((rng.uniform(-300, 300), 0.0, rng.uniform(-300, 300)), (rng.uniform(-300, 300), 0.0, rng.uniform(-300, 300)))
         for _ in range(2000)] + [((0.0, 0.0, 0.0), (128.0, 0.0, 128.0)), ((64.0, 0.0, -50.0), (64.0, 0.0, 50.0))]
ok &= check("walls: a shot looks in every grid cell it crosses",
            all(cells_by_samples(wall, a, b) <= wall.near(a, b) for a, b in shots))
wall = md.Walls(walls_file)
saved_walls, m.walls = m.walls, wall
pb.pos = (40.0, 0.0, 0.0)
hp = pb.player_hp
shoot(aim=(40.0, 2.5, 0.0))
ok &= check("a shot through a wall does nothing", pb.player_hp == hp)
pb.pos = (40.0, 0.0, 24.0)
shoot(aim=(40.0, 2.5, 24.0))
ok &= check("the same robot next to the wall is hit", pb.player_hp < hp)
m.walls = saved_walls
pb.pos = (10.0, 0.0, 0.0)
real, solid = ls.terrain("Atrain01.reb"), ls.map_sight("Atrain01.reb", "walls")
if real and solid:  # only after setup_data.py
    bf = ls.BATTLEFIELDS[1]
    sp = bf["spawn"]
    ok &= check("Training Ground: spawn stands on the ground, the dummies are in sight",
                abs(real.height(sp[0], sp[2]) + 1 - sp[1]) < 0.5
                and all(real.clear((sp[0], sp[1] + 4, sp[2]), (x, y + 2.5, z))
                        and solid.clear((sp[0], sp[1] + 4, sp[2]), (x, y + 2.5, z)) for x, y, z in bf["dummies"]))

ls.STORE.by_id(a_cid)["model"] = ls.STORE.by_id(b_cid)["model"] = 1
ls.WEAPONS[1] = (100.0, 0.5, 2.0)
ok &= check("a melee weapon can reach a robot", ls.fire_range(1) > ls.HIT_RADIUS + ls.MUZZLE_REACH)
del ls.WEAPONS[1]
rh, o = ls.ray_hits_robot, (0.0, 2.5, 0.0)
ok &= check("hit shape: shoulder, head and feet hit", rh(o, (40.0, 2.5, 2.2), (40.0, 0.0, 0.0))
            and rh(o, (40.0, 7.0, 0.0), (40.0, 0.0, 0.0)) and rh(o, (40.0, -2.0, 0.0), (40.0, 0.0, 0.0)))
ok &= check("hit shape: 4 to the side or over the head misses", not rh(o, (40.0, 2.5, 4.0), (40.0, 0.0, 0.0))
            and not rh(o, (40.0, 8.5, 0.0), (40.0, 0.0, 0.0)))
ok &= check("hit shape: a shot down into the ground beside it misses", not rh(o, (40.0, 0.0, 5.0), (40.0, 0.0, 0.0)))
ok &= check("hit shape: straight down from above hits, behind the muzzle misses",
            rh((40.0, 30.0, 0.0), (40.0, 0.0, 1.0), (40.0, 0.0, 0.0)) and not rh(o, (40.0, 2.5, 0.0), (-10.0, 0.0, 0.0)))
# real client 2026-11-12 (Mars Front, Target 1): muzzle, where the shot landed, the dummy
o2, land, dummy = (36.0, 81.6, -60.0), (37.3, 80.0, -57.3), (38.6, 81.0, -54.6)
ok &= check("hit shape: a shot into the ground 3 in front of the feet misses",
            not rh(o2, land, dummy, reach=ls.shot_reach(300.0, o2, land)))
ok &= check("hit shape: a shot into the ground at the feet hits",
            rh(o2, (38.4, 80.9, -55.0), dummy, reach=ls.shot_reach(300.0, o2, (38.4, 80.9, -55.0))))
ok &= check("hit shape: a shot at open sky keeps the whole range", ls.shot_reach(300.0, o2, (36.0, 81.6, 180.0)) == 300.0)
ok &= check("hit shape: past the reach misses", not rh(o, (40.0, 2.5, 0.0), (40.0, 0.0, 0.0), reach=30.0))
msg(A, 40125, b"\0" * 4)
pb.pos = (10.0, 0.0, 0.0)

# resend: the client repeats the ack of a packet it never got
server.peers[A].unacked.clear()
ls.send_game_event(server, pa, 19, 30204, struct.pack("<IiI", 0, 0, 0))
step()
lost = next(iter(server.peers[A].unacked))
resent = server.stats["resent"]
for _ in range(fdp.DUP_ACKS + 1):
    system(A, fdp.SPLIT_ACK, ack=lost)
ok &= check("lost packet resent after repeated acks", server.stats["resent"] == resent + 1)
system(A, fdp.SPLIT_ACK, ack=(lost + 1) & 0xFFFF)
ok &= check("ack clears it", lost not in server.peers[A].unacked)

# leaving: the close packet takes B out, and the others are told
system(B, fdp.SPLIT_FIN)
step()
ok &= check("B's close packet: B left, A remains", m.peers == [pa] and B not in server.peers)
ok &= check("A told to remove B's robot and character",
            struct.pack("<I", b_rid) in got(A, 50002) and struct.pack("<I", b_cid) in got(A, 30002))
# the same character joining again (client restarted) replaces its old connection
pb = join(B, b_cid)
pb2 = join(("2.2.2.2", 22), b_cid)
ok &= check("rejoin replaces the old connection", pb not in m.peers and pb2 in m.peers and B not in server.peers)
# quiet players time out
pb2.last_seen = 0
ls.game_tick(server, clock[0])
ok &= check("quiet player taken out", pb2 not in m.peers and m.peers == [pa])

# a full match opens a second match of the same battlefield
ls.MAX_MATCH_PLAYERS = 2
pb = join(B, b_cid)
pc = join(C, c_cid)
ok &= check("full match: third player gets a new match", pc.match is not m and pc.match.bfid == m.bfid
            and len(ls.MATCHES) == 2)
ls.MAX_MATCH_PLAYERS = 32

# speed check: the clock is the real one, so waiting is done by moving the check's own times back
def wait(peer, dt):
    peer.move_at -= dt
    peer.placed_at -= dt


def a_moves_to(pos, typ=40130):
    msg(A, typ, struct.pack("<I3f", 0, *pos) if typ == 40130 else struct.pack("<fI3f3f", 0.0, 1, *pos, 1.0, 0.0, 0.0))
    return pa.pos == pos


ls.MOVE_CHECK = True
kept = pa.match.terrain, pa.match.walls
pa.match.terrain = None  # these moves are not on the map's real ground
pa.pos = (0.0, 0.0, 0.0)
ls.placed(pa)
wait(pa, 5)
sent.clear()
ok &= check("speed check: walking passes", a_moves_to((10.0, 0.0, 0.0)) and not got(A, 33000))
wait(pa, 1)
ok &= check("speed check: a second later another 16 passes", a_moves_to((10.0, 0.0, 16.0)))
before = len(got(B, 50100))
ok &= check("speed check: a jump of 200 is refused", not a_moves_to((210.0, 0.0, 16.0)) and pa.pos == (10.0, 0.0, 16.0))
ok &= check("speed check: the player is put back", got(A, 33000) == [struct.pack("<3f", 10.0, ls.PUT_LIFT, 16.0)]
            and pa.pos == (10.0, 0.0, 16.0))
ok &= check("speed check: the others never see the jump",
            not any(struct.unpack_from("<f", x, 8)[0] == 210.0 for x in got(B, 50100)[before:]))
ok &= check("speed check: GC_Robot_Action is checked too", not a_moves_to((10.0, 0.0, 300.0), typ=40100))
step(GAP)
msg(A, 40100, struct.pack("<fI3f3f", 0.0, 0, 10.0, 0.0, 300.0, 1.0, 0.0, 0.0))
ok &= check("speed check: a stop counts even when its position does not", pa.steer == 0 and pa.sent_vel == (0.0, 0.0, 0.0))
ok &= check("speed check: put back at most every half second", len(got(A, 33000)) == 1)
ok &= check("speed check: falling is free", a_moves_to((10.0, -100.0, 16.0)))
wait(pa, 3)
ok &= check("speed check: reports bunched up after lag pass",
            all(a_moves_to((10.0, -100.0, 16.0 + 12 * i)) for i in (1, 2, 3)))
sent.clear()
ls.placed(pa)
ok &= check("speed check: right after a respawn or goto, an old report is dropped quietly",
            not a_moves_to((500.0, 0.0, 500.0)) and not got(A, 33000))
ls.MOVE_CHECK = False


# a robot that falls through the ground is put back on it; the heights are a real fall's (2026-12-17)
class Plain:
    clear = staticmethod(lambda a, b: True)  # as Terrain and as Walls: nothing in the way
    height = staticmethod(lambda x, z: -70.0)


class Tunnel(Plain):
    clear = staticmethod(lambda a, b: not a[1] > -200.0 > b[1])  # a floor at -200


FALL = (-74.95, -83.96, -95.96, -110.26)

def a_falls(walls, ys=FALL, gap=0.5):
    """Fall from standing at 10,-69,-38; the y of the places sent back."""
    sent.clear()
    pa.match.terrain, pa.match.walls, pa.pos = Plain, walls, (10.0, -69.0, -38.0)
    pa.match.trails.pop(pa.player_rid, None)
    for y in (-69.0, *ys):
        trail = pa.match.trails.get(pa.player_rid, ())
        for i, (when, at) in enumerate(trail):  # gap seconds pass
            trail[i] = (when - gap, at)
        a_moves_to((10.0, y, -38.0))
    return [struct.unpack("<3f", b) for b in got(A, 33000)]


ok &= check("fall: put back on the ground above", a_falls(Plain) == [(10.0, -68.0, -38.0)] and pa.pos == (10.0, -68.0, -38.0))
sent.clear()
ok &= check("fall: a late report from under the map is dropped", not a_moves_to((10.0, -125.8, -38.0))
            and pa.pos == (10.0, -68.0, -38.0) and not got(A, 33000))
pa.rescued_at -= 5
ok &= check("fall: again soon after goes to the spawn point",
            a_falls(Plain) == [struct.unpack("<3f", struct.pack("<3f", *ls.spawn_point(pa.match, pa.slot, ls.nation_of(pa.cid))))])
pa.rescued_at = -1e9
ok &= check("fall: into a tunnel is left alone", a_falls(Tunnel) == [] and round(pa.pos[1], 2) == -110.26)
ok &= check("fall: walking down slowly under the ground is left alone", a_falls(Plain, gap=5.0) == [])
ok &= check("fall: a drop that ends above the ground is left alone", a_falls(Plain, ys=(-20.0, -69.0)) == [])
ok &= check("fall: no model data, left alone", a_falls(None) == [])
pa.vehicle = (1, 0)
ok &= check("fall: in a vehicle, left alone", a_falls(Plain) == [])
pa.vehicle = None
pa.player_dead = True
ok &= check("fall: dead, left alone", a_falls(Plain) == [])
pa.player_dead = False
pa.match.terrain, pa.match.walls = kept

# account logout (gate closed) takes its characters out of the game
ls.GAME_SERVER = server
sent.clear()
moved = ls.teleport("acctA", (5.0, 6.0, 7.0))
step(0.1)
spot = ls.put_height(pa.match, (5.0, 6.0, 7.0))
ok &= check("goto moves a player in battle", moved and pa.pos == spot and got(A, 33000) == [struct.pack("<3f", *spot)])
ok &= check("the others see it move", any(struct.unpack_from("<I3f", b, 0)[0] == pa.player_rid
                                          and struct.unpack_from("<3f", b, 8) == spot for b in got(B, 50100)))
ok &= check("goto someone not in battle", not ls.teleport("nobody", (0.0, 0.0, 0.0)))

# where the server puts a robot: never at the very height of the ground, it could fall through it
class Hill:
    height = staticmethod(lambda x, z: None if x > 100 else 20.0)


def put_y(y, x=0.0, hill=Hill):
    return ls.put_height(types.SimpleNamespace(terrain=hill), (x, y, 0.0))[1]


ok &= check("put: on or just under the ground comes out above it", (put_y(20.0), put_y(21.0), put_y(15.0)) == (22.0, 22.0, 22.0))
ok &= check("put: higher up is only lifted a little", put_y(50.0) == 51.0)
ok &= check("put: a tunnel far under the ground stays one", put_y(5.0) == 6.0)
ok &= check("put: off the map or without ground data", put_y(5.0, x=200.0) == 6.0 and put_y(5.0, hill=None) == 6.0)

# the client's own GM /moveto <character>: (9,11000) u32 11 | str name
sent.clear()
moveto = struct.pack("<I", 11) + ls.wstr("Bravo")
msg(A, 11000, moveto)
ok &= check("/moveto: refused without a GM level", pa.gm_level == 0 and not got(A, 33000))
pa.gm_level = ls.GM_LEVEL["gm"]  # what a GM's battle ticket gives
msg(A, 11000, moveto)
there = ls.put_height(pa.match, (pb.pos[0] + ls.SLOT_OFFSET, pb.pos[1], pb.pos[2]))
ok &= check("/moveto: a GM goes next to the player", got(A, 33000) == [struct.pack("<3f", *there)] and pa.pos == there)
sent.clear()
msg(A, 11000, struct.pack("<I", 11) + ls.wstr("Nobody"))
msg(A, 11000, struct.pack("<II", 7, 1))
msg(A, 11000, struct.pack("<I", 11) + b"\xff\xff\xff\xff\xff")
ok &= check("/moveto: nobody by that name, other commands and bad names move nothing", not got(A, 33000))
t = ls.issue_ticket(a_cid, 1, 101)
ok &= check("a battle ticket carries the GM level", ls.TICKETS[t][3] == 101)
ls.leave_game("acctC", "logged out")
ok &= check("logout closes the game session", C not in server.peers and pc.match is None)
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
ok &= check("empty matches closed", not ls.MATCHES)


# --- rounds, on a battlefield that has them ---
class FakeTime:
    """Timers use time.time(): here they follow the fake clock, so a round can be timed exactly."""
    def __getattr__(self, name):
        return (lambda: clock[0]) if name == "time" else getattr(time, name)


ls.time = FakeTime()

def kill(by, victim):
    victim.protected_until = 0.0
    ls.hit_player(server, by.match, victim, ls.PLAYER_HP, by.name, by)


def join_front(addr, cid):
    return join(addr, cid, ticket=ls.issue_ticket(cid, 2))


wins = ls.STORE.stats(a_cid).get("wins", 0)
front1 = ls.STORE.stats(a_cid).get("front1", 0)
ls.ROUND_KILLS = 2
pa, pb = join_front(A, a_cid), join_front(B, b_cid)
m = pa.match
kill(pa, pb)
step(ls.RESPAWN_DELAY + 1)
ok &= check("one kill does not end the round", not m.over and not got(A, 30150))
pa.next_shot = 0.0
for rid in list(m.targets):
    ls.hit_dummy(server, m, pa, rid)
ok &= check("target robots do not count", pa.player_kills == 1 and not m.over)
kill(pa, pb)
step()
ok &= check("the kill limit ends the round", m.over and len(got(A, 30150)) == 1 and len(got(B, 30150)) == 1)
ok &= check("kills on a battlefront count as contribution",
            ls.STORE.stats(a_cid).get("front1", 0) == 2 * ls.KILL_HONOR + front1)
ok &= check("the winner gets a win", ls.STORE.stats(a_cid).get("wins") == wins + 1
            and not ls.STORE.stats(b_cid).get("wins"))
ls.notice_game("maintenance")
step()
ok &= check("a notice shows in battle", any(b"maintenance" in x for x in got(A, 30250)))
ok &= check("everyone is told who won", any(b"Alpha" in x for x in got(B, 30250)))
step(ls.RESPAWN_DELAY + 1)
ok &= check("nobody respawns after the end", pb.player_dead)
pc = join_front(C, c_cid)
ok &= check("a new player gets a new round", pc.match is not m)
step(ls.RECORD_SECONDS + ls.RECORD_GRACE + 1)
ok &= check("players who stay are closed after the Record window", A not in server.peers and B not in server.peers)
ok &= check("the ended match is gone", m.id not in ls.MATCHES)

pa = join_front(A, a_cid)
m2 = pa.match
ok &= check("a player alone keeps playing", m2 is pc.match)
server.close(server.peers[C], "test over")
step(ls.ROUND_SECONDS + 1)
ok &= check("the timer does not end a round for one player", not m2.over and A in server.peers)
pb = join_front(B, b_cid)
step(ls.ROUND_SECONDS - ls.ROUND_WARNING + 1)
ok &= check("players are warned", any(b"one minute" in x for x in got(B, 30250)))
step(ls.ROUND_WARNING)
ok &= check("the timer ends the round", m2.over and len(got(B, 30150)) == 2)
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()

# Kill mode: the two nations against each other
ls.KILL_MODE, ls.ROUND_KILLS = True, 2
ls.STORE.by_id(a_cid)["model"], ls.STORE.by_id(b_cid)["model"], ls.STORE.by_id(c_cid)["model"] = (
    ls.FEDERAL, ls.ALLIANCE, ls.ALLIANCE)
wins_a, wins_c = ls.STORE.stats(a_cid).get("wins", 0), ls.STORE.stats(c_cid).get("wins", 0)
sent.clear()
pa, pb = join_front(A, a_cid), join_front(B, b_cid)
pc = join_front(C, c_cid)
m3 = pa.match
step()
ok &= check("kill mode: arena logic 5 with both nations", m3.kill_mode and got(A, 40050)[-1].endswith(
    struct.pack("<IBBf", ls.ARENA_KILL, ls.FEDERAL, ls.ALLIANCE, float(ls.ROUND_SECONDS))))
ok &= check("kill mode: a joining player gets both scores and the time left",
            sorted(got(C, 52001)) == sorted([struct.pack("<Bi", ls.FEDERAL, 0), struct.pack("<Bi", ls.ALLIANCE, 0)])
            and len(got(C, 49000)) == 1 and 0 < struct.unpack_from("<f", got(C, 49000)[0])[0] <= ls.ROUND_SECONDS)
ok &= check("the lobby is told both sides' players", ls.battles_here().get("2", [])[:3] == [1, 2, 1]
            and ls.battle_state(2)[:3] == (1, 2, 1))
ok &= check("honor bonus as the client works it out", [ls.honor_bonus(*x) for x in ((1, 1), (1, 2), (2, 1), (1, 9), (9, 1), (3, 0), (0, 0))]
            == [0, 41, -41, 100, -100, 0, 0])
ok &= check("honor: more for the smaller side, less for the bigger, on players only",
            [ls.kill_honor(pa, True), ls.kill_honor(pb, True), ls.kill_honor(pa, False)] == [14, 6, ls.KILL_HONOR])
honor = ls.STORE.stats(a_cid).get("honor", 0)
kill(pa, pb)
step()
ok &= check("and that is what a kill pays", ls.STORE.stats(a_cid)["honor"] == honor + 14 and got(A, 50130)[-1][:4] == struct.pack("<I", 14))
ok &= check("kill mode: a kill scores for the killer's side", struct.pack("<Bi", ls.FEDERAL, 1) in got(B, 52001))
kill(pc, pb)
step()
ok &= check("kill mode: a kill on your own side scores nothing", m3.side_kills == {ls.FEDERAL: 1, ls.ALLIANCE: 0})
kill(pa, pc)
step()
ok &= check("kill mode: the side reaching the limit wins", m3.over and any(b"Federal" in x for x in got(B, 30250)))


def score_rows(body):
    n, at = struct.unpack_from("<I", body)[0], 4
    rows = []
    for _ in range(n):
        row = []
        for _ in range(6):
            size = body[at]  # short strings: a one-byte length
            row.append(body[at + 1:at + 1 + size].decode())
            at += 1 + size
        rows.append(row)
    return rows, struct.unpack_from("<I", body, at)[0], at + 4 == len(body)


tables = got(B, 20130)
rows, seconds, whole = score_rows(tables[0]) if tables else ([], 0, False)
ok &= check("kill mode: the score table is sent in place of DisconnectByServer", len(tables) == 1 and not got(B, 30150) and whole)
ok &= check("score table: winner and both sides' kills, with the countdown",
            [r[1:4] for r in rows] == [["Winner", "1", "Federal"], ["Federal kills", "1", "2"],
                                       ["Alliance kills", "1", "0"]]
            and all(r[0].endswith(".dds") and r[4] == "14" and r[5] == "ff22cf00" for r in rows)
            and seconds == int(ls.RECORD_SECONDS))
ok &= check("kill mode: its players get a win", ls.STORE.stats(a_cid).get("wins") == wins_a + 1
            and ls.STORE.stats(c_cid).get("wins", 0) == wins_c)
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
ls.KILL_MODE = False
step()

# Comm. Credits: a squad leader earns one for each enemy a member of the squad destroys
sent.clear()
pa, pb, pc = join_front(A, a_cid), join_front(B, b_cid), join_front(C, c_cid)
step()
ls.squad_join(pc, 1, create=True)
ls.squad_join(pb, 1, create=False)
before_c, before_b = ls.STORE.stats(c_cid).get("command", 0), ls.STORE.stats(b_cid).get("command", 0)
kill(pb, pa)
step(ls.RESPAWN_DELAY + 1)
ok &= check("a squad member's kill gives the leader a Comm. Credit",
            ls.STORE.stats(c_cid).get("command", 0) == before_c + 1 and ls.STORE.stats(b_cid).get("command", 0) == before_b)
pc.next_shot = 0.0
kill(pc, pa)
step()
ok &= check("the leader's own kill does not", ls.STORE.stats(c_cid).get("command", 0) == before_c + 1)
ls.credit_kill(server, pb, "a target robot")
ok &= check("nor a member's target robot kill", ls.STORE.stats(c_cid).get("command", 0) == before_c + 1)
step(ls.RESPAWN_DELAY + 1)
pb.next_shot = 0.0
st_b, kills_b = dict(ls.STORE.stats(b_cid)), pb.player_kills
kill(pb, pc)
step()
ok &= check("nor a member killing a team mate", ls.STORE.stats(c_cid).get("command", 0) == before_c + 1)
ok &= check("a team kill gives no kill, honor or crystal", pc.player_dead and pb.player_kills == kills_b
            and all(ls.STORE.stats(b_cid).get(k, 0) == st_b.get(k, 0) for k in ("kills", "honor", "crystal", "money"))
            and ls.STORE.event_log(b_cid)[-1][2] == "Destroyed team mate Charlie (no reward)")
ok &= check("Comm. Lvl: grade 1 from no credits, then by the table", ls.command_grade(0) == 1
            and ls.command_grade(ls.COMMAND_GRADES[1] - 1) == 1 and ls.command_grade(ls.COMMAND_GRADES[1]) == 2
            and ls.command_grade(10 ** 9) == len(ls.COMMAND_GRADES))
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()

# vehicles (MW_TEST_VEHICLE): a parked Cavy per match; getting in and out
ls.VEHICLE_TEST = True
sent.clear()
pa, pb = join_front(A, a_cid), join_front(B, b_cid)
step()
mv = pa.match
vid, v = next(iter(mv.vehicles.items()))
shown = [b for b in got(A, 50001) if struct.unpack_from("<I", b, 8)[0] == vid]
ok &= check("vehicles: the test vehicle is shown on join, a Cavy with two empty seats", len(shown) == 1
            and struct.unpack_from("<II", shown[0], 4) == (4001, vid) and v["seats"] == [None, None])


def board(addr, seat, typ=40320, who=vid):
    msg(addr, typ, struct.pack("<fII", 0.0, who, seat))
    step()


pa.pos = v["pos"]
pb.pos = (v["pos"][0] + 500.0, v["pos"][1], v["pos"][2])
board(B, vid + 1)
ok &= check("vehicles: too far away to get in", v["seats"] == [None, None] and not got(A, 50320))
board(A, vid + 1)
ok &= check("vehicles: getting in, told to everyone", v["seats"] == [pa, None] and pa.vehicle == (vid, 0)
            and struct.pack("<III", pa.player_rid, vid, 0) in got(B, 50320))

ok &= check("vehicles: no base info for your own character on getting in (it would empty the presets)",
            not [b for b in got(A, 30040) if struct.unpack_from("<I", b)[0] == a_cid])
pb.pos = v["pos"]
board(B, 0)
ok &= check("vehicles: a taken seat stays taken (a seat by number)", v["seats"] == [pa, None])
board(A, vid + 2)
ok &= check("vehicles: one seat at a time", v["seats"] == [pa, None])
board(B, 7)
board(B, vid + 2, who=vid + 99)
ok &= check("vehicles: no such seat or vehicle", v["seats"] == [pa, None])
board(B, 1)
ok &= check("vehicles: the other seat", v["seats"] == [pa, pb])
board(A, vid + 1, typ=40321)
out = got(B, 50321)
ok &= check("vehicles: getting out puts the robot beside the vehicle", v["seats"] == [None, pb] and pa.vehicle is None
            and len(out) == 1 and struct.unpack_from("<III", out[0]) == (pa.player_rid, vid, 0)
            and struct.unpack_from("<3f", out[0], 12) == tuple(a + b for a, b in zip(v["pos"], ls.UNBOARD_OFFSET)))
sunk = dict(v, pos=(v["home"][0], v["home"][1] - 4.0, v["home"][2]))
ok &= check("vehicles: out of a vehicle that sank, the robot is put above where it stood at first",
            ls.unboard_spot(sunk)[1] == v["home"][1] + ls.UNBOARD_OFFSET[1])


class FlatGround:
    def __init__(self, y):
        self.y = y

    def height(self, x, z):
        return self.y


class Blocked:
    def clear(self, a, b):
        return False


def settled(pos, terrain=FlatGround(v["home"][1] - 1.0), walls=None, rot=None):
    car = dict(v, pos=pos, **({"rot": rot} if rot else {}))
    ls.settle_vehicle(types.SimpleNamespace(terrain=terrain, walls=walls), car)
    return car


hx, hy, hz = v["home"]
yaw = (0.6, 0.0, 0.8, 0.0, 1.0, 0.0, -0.8, 0.0, 0.6)
tilted = (0.3, 0.866, 0.4, -0.52, 0.5, -0.69, -0.8, 0.0, 0.6)  # same heading, nose up
up = settled((hx + 30.0, hy + 40.0, hz), rot=tilted)
ok &= check("vehicles: left in the air, it is put on the ground under it, leveled with its heading kept",
            up["pos"] == (hx + 30.0, hy, hz) and all(abs(a - b) < 1e-6 for a, b in zip(up["rot"], yaw)))
ok &= check("vehicles: not brought down when near the ground, with no ground data, off the map or over a building",
            settled((hx, hy + 2.0, hz))["pos"] == (hx, hy + 2.0, hz)
            and settled((hx, hy + 40.0, hz), terrain=None)["pos"] == (hx, hy + 40.0, hz)
            and settled((hx, hy + 40.0, hz), terrain=types.SimpleNamespace(height=lambda x, z: None))["pos"]
            == (hx, hy + 40.0, hz)
            and settled((hx, hy + 40.0, hz), walls=Blocked())["pos"] == (hx, hy + 40.0, hz))
ok &= check("vehicles: a heading that can not be read levels to upright",
            ls.level((0.0, 1.0, 0.0) * 3) == ls.UPRIGHT and ls.level((float("nan"),) * 9) == ls.UPRIGHT)
def test_row(terrain):
    stub = types.SimpleNamespace(id=7, vehicles={}, bf={"spawn": (10.0, 83.0, -60.0)}, terrain=terrain)
    ls.add_test_vehicle(stub)
    return [v2["pos"] for v2 in stub.vehicles.values()]


ok &= check("vehicles: the test row stands on the map's ground (Mars Front's spawn is a drop height above it)",
            all(p[1] == 80.0 + ls.VEHICLE_ABOVE_GROUND for p in test_row(FlatGround(80.0)))
            and all(p[1] == 83.0 + ls.VEHICLE_OFFSET[1] for p in test_row(None))
            and all(p[1] == 83.0 + ls.VEHICLE_OFFSET[1] for p in test_row(types.SimpleNamespace(height=lambda x, z: None))))
mv.terrain, mv.walls, keep = FlatGround(hy - 1.0), None, (mv.terrain, mv.walls)
board(A, vid + 1)
v["pos"] = (hx, hy + 40.0, hz)
board(A, vid + 1, typ=40321)
ok &= check("vehicles: the driver getting out in the air drops the robot there and the vehicle to the ground",
            v["pos"] == (hx, hy, hz) and pa.pos[1] == hy + 40.0 + ls.UNBOARD_OFFSET[1])
mv.terrain, mv.walls = keep
v["pos"] = v["home"]
pb.protected_until = 0.0
ls.hit_player(server, mv, pb, ls.PLAYER_HP, "test")
ok &= check("vehicles: a player who dies gets out", v["seats"] == [None, None] and pb.vehicle is None)
step(ls.RESPAWN_DELAY + 1)
board(A, vid + 1)
server.close(server.peers[A], "test over")
step()
ok &= check("vehicles: a player who leaves gets out", v["seats"] == [None, None])
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()

# driving: the driver's moves and heartbeats go to the others as their own readers take them
sent.clear()
pa, pb = join_front(A, a_cid), join_front(B, b_cid)
step()
mv = pa.match
vid, v = next(iter(mv.vehicles.items()))
pa.pos = pb.pos = v["pos"]
board(A, vid + 1, who=vid)
board(B, vid + 2, who=vid)
sent.clear()
where = (v["pos"][0] + 30.0, v["pos"][1], v["pos"][2] - 5.0)
move = struct.pack("<IIIB", vid, 1, 0, 1) + struct.pack("<3f", *where) + struct.pack("<4f", 0.0, 0.0, 0.0, 1.0) \
    + struct.pack("<9f", 1.0, 0.0, 0.0, *([0.0] * 6))
msg(A, 40350, struct.pack("<f", 0.0) + move)
step()
ok &= check("driving: the driver's move goes to the others, as sent", got(B, 50350) == [move] and not got(A, 50350))
ok &= check("driving: the server follows the vehicle and everyone in it", v["pos"] == where and pa.pos == pb.pos == where)
msg(A, 40350, struct.pack("<f", 0.0) + move)
step()
ok &= check("driving: no more than 30 a second", len(got(B, 50350)) == 1)
step(0.1)
msg(B, 40350, struct.pack("<f", 0.0) + move)
step()
ok &= check("driving: only from the driver's seat", len(got(A, 50350)) == 0)
bad = move[:13] + struct.pack("<f", float("nan")) + move[17:]
msg(A, 40350, struct.pack("<f", 0.0) + bad)
msg(A, 40350, struct.pack("<f", 0.0) + struct.pack("<I", vid + 99) + move[4:])
msg(A, 40350, struct.pack("<f", 0.0) + move[:40])
step()
ok &= check("driving: bad numbers, another vehicle or a short move are dropped", len(got(B, 50350)) == 1)
near = (where[0] + 2.0, where[1], where[2])
turned = (0.6, 0.0, 0.8, 0.0, 1.0, 0.0, -0.8, 0.0, 0.6)
beat = struct.pack("<I", vid) + struct.pack("<24f", *turned, *near, *([0.5] * 12))
for skew in ([0.5] * 9, [2.0, 0, 0, 0, 1, 0, 0, 0, 1], [1, 0, 0, 0, 1, 0, 0, 0, -1], [0.0] * 9):
    step(0.1)  # stretched, flattened, mirrored, nothing: dropped
    msg(A, 40357, struct.pack("<f", 0.0) + struct.pack("<I", vid) + struct.pack("<24f", *skew, *near, *([0.5] * 12)))
step()
ok &= check("driving: a heartbeat whose rotation is not one is dropped", not got(B, 50363) and "rot" not in v
            and ls.is_rotation(turned) and ls.is_rotation(ls.UPRIGHT))
step(0.1)
msg(A, 40357, struct.pack("<f", 0.0) + beat)
step()
ok &= check("driving: the heartbeat goes to the others too", got(B, 50363) == [beat])
ok &= check("driving: the heartbeat's rotation and position are kept", all(abs(a - b) < 1e-6 for a, b in zip(v["rot"], turned))
            and v["pos"] == near and pa.pos == pb.pos == v["pos"])
# speed check: a Cavy (MaxVelocity 22) may cover 44 units a second, 88 banked; falling is free
ls.MOVE_CHECK = True
sent.clear()
step(0.1)
jump = move[:13] + struct.pack("<3f", near[0] + 500.0, near[1], near[2]) + move[25:]
msg(A, 40350, struct.pack("<f", 0.0) + jump)
step()
snap = struct.pack("<I9f3f12f", vid, *turned, *near, *([0.0] * 12))
ok &= check("vehicle speed: a jump across the map is dropped, the driver told where the vehicle is",
            v["pos"] == near and pa.pos == near and not got(B, 50350) and got(A, 50363) == [snap])
step(0.1)
fall = move[:13] + struct.pack("<3f", near[0], near[1] - 200.0, near[2]) + move[25:]
msg(A, 40350, struct.pack("<f", 0.0) + fall)
step()
ok &= check("vehicle speed: falling is free", v["pos"] == (near[0], near[1] - 200.0, near[2]) and got(B, 50350) == [fall])
step(0.1)
msg(A, 40350, struct.pack("<f", 0.0) + move[:13] + struct.pack("<3f", *near) + move[25:])
step()
ok &= check("vehicle speed: and climbing back up counts", v["pos"][1] == near[1] - 200.0)
step(5.0)
msg(A, 40350, struct.pack("<f", 0.0) + move[:13] + struct.pack("<3f", near[0], near[1] - 120.0, near[2]) + move[25:])
step()
ok &= check("vehicle speed: the budget fills again with time", v["pos"][1] == near[1] - 120.0)
ls.MOVE_CHECK = False
sent.clear()
ls.hold_parked(mv)
step()
ok &= check("parked: a vehicle with a driver is left alone", not got(A, 50363) and not got(B, 50363))
msg(B, 40323, struct.pack("<fII", 0.0, vid, 0))
msg(B, 40323, struct.pack("<fII", 0.0, vid, 9))
step()
ok &= check("seats: no change to a taken seat or one that is not there", v["seats"] == [pa, pb] and not got(A, 50323))
msg(A, 40321, struct.pack("<fII", 0.0, vid, vid + 1))
step()
sent.clear()
ls.hold_parked(mv)
step()
held = struct.pack("<I9f3f12f", vid, *turned, *v["pos"], *([0.0] * 12))
ok &= check("parked: no driver, so everyone is told it stands still where it was left",
            got(A, 50363) == [held] and got(B, 50363) == [held])
msg(B, 40323, struct.pack("<fII", 0.0, vid, 0))
step()
ok &= check("seats: the gunner moves to the free driver seat, told to everyone", v["seats"] == [pb, None]
            and pb.vehicle == (vid, 0) and struct.pack("<IIII", pb.player_rid, vid, 1, 0) in got(A, 50323))
step(0.1)
msg(B, 40350, struct.pack("<f", 0.0) + move)
step()
ok &= check("seats: and drives", got(A, 50350)[-1:] == [move])
ls.VEHICLE_TEST = False
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()

# one vehicle of each kind; each takes only its own kind's moves
ok &= check("test vehicles: names from the setting", ls.test_vehicle_names("1") == ["cavy"]
            and ls.test_vehicle_names(" Wolf,falcon,nope") == ["wolf", "falcon"] and ls.test_vehicle_names("") == [])
ls.VEHICLE_TEST, ls.TEST_VEHICLE_NAMES = True, ["cavy", "wolf", "lancer", "falcon"]
sent.clear()
pa, pb = join_front(A, a_cid), join_front(B, b_cid)
step()
mv = pa.match
kinds = {v["fw"]: v for v in mv.vehicles.values()}
shown = {struct.unpack_from("<I", b, 4)[0] for b in got(A, 50001)}
ok &= check("test vehicles: a row of four kinds, each shown", sorted(kinds) == [4001, 4008, 4011, 4012]
            and {4001, 4008, 4011, 4012} <= shown and len({v["pos"] for v in mv.vehicles.values()}) == 4)
falcon = kinds[4008]
pa.pos = falcon["pos"]
board(A, falcon["id"] + 1, who=falcon["id"])
ok &= check("test vehicles: the aircraft's driver seat", falcon["seats"] == [pa])
sent.clear()
up = (falcon["pos"][0] + 5.0, falcon["pos"][1] + 30.0, falcon["pos"][2])
fly = struct.pack("<4I", falcon["id"], 0, 1, 0) + struct.pack("<10f", *up, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
msg(A, 40353, struct.pack("<f", 0.0) + fly)
step()
ok &= check("test vehicles: an aircraft's move goes to the others", got(B, 50353) == [fly] and falcon["pos"] == up)
step(0.1)
msg(A, 40350, struct.pack("<f", 0.0) + struct.pack("<IIIB", falcon["id"], 0, 0, 0) + struct.pack("<16f", *([0.0] * 16)))
step()
ok &= check("test vehicles: a wheeled move for an aircraft is dropped", not got(B, 50350))
# the seats' guns: in the seat snapshots, and only those fire from a vehicle, each at its own rate
fid = falcon["id"]
ok &= check("vehicle guns: the Falcon pilot's gun and rockets get ids after the seat",
            falcon["guns"] == [{fid + 2: 400832, fid + 3: 400831}]
            and kinds[4001]["guns"] == [{}, {kinds[4001]["id"] + 3: 400131}])
ls.show_vehicle(server, pa, falcon)
step()
falcon_shown = next(b for b in got(A, 50001) if struct.unpack_from("<I", b, 8)[0] == fid)
ok &= check("vehicle guns: sent in the seat's snapshot", struct.pack("<II", 400832, fid + 2) in falcon_shown
            and struct.pack("<II", 400831, fid + 3) in falcon_shown)
step(1.0)
sent.clear()
robot_gun = ls.part_base(pa, pa.player_rid) + 4
muzzle, target = (up[0], up[1] + 1.0, up[2]), (up[0], up[1], up[2] + 50.0)
msg(A, 40122, struct.pack("<III3f3fII", 0, robot_gun, 0, *muzzle, *target, 0, 0))
step(0.5)
ok &= check("vehicle guns: the robot's own gun does not fire from a seat", not got(B, 50122))
msg(A, 40125, b"")
msg(A, 40122, struct.pack("<III3f3fII", 0, fid + 3, 0, *muzzle, *target, 0, 0))
step()
shots = got(B, 50122)
ok &= check("vehicle guns: the rockets fire, shown with their own id",
            shots and struct.unpack_from("<II", shots[0]) == (pa.player_rid, fid + 3) and pa.fire_interval == 0.25)
step(0.26)
ok &= check("vehicle guns: at the rockets' rate", len(got(B, 50122)) == 2)
msg(A, 40125, b"")
sent.clear()
step(ls.SWITCH_GAP)
msg(A, 40325, struct.pack("<fIII", 0.0, fid, 0, 5))
msg(A, 40325, struct.pack("<fIII", 0.0, fid, 1, 1))
ok &= check("vehicle guns: no such gun or not your seat", not got(A, 50325))
msg(A, 40325, struct.pack("<fIII", 0.0, fid, 0, 1))
msg(A, 40325, struct.pack("<fIII", 0.0, fid, 0, 0))
ok &= check("vehicle guns: Q takes the rockets, told to everyone; again at once is ignored",
            got(A, 50325) == got(B, 50325) == [struct.pack("<III", fid, 0, 1)] and falcon["gun_in_hand"] == [1])
sent.clear()
aim = (0.1, -0.4, 0.0)
msg(A, 40380, struct.pack("<fII3f", 0.0, fid, 1, *aim))
msg(A, 40380, struct.pack("<fII3f", 0.0, fid + 1, 0, *aim))
msg(A, 40380, struct.pack("<fII3f", 0.0, fid, 0, float("nan"), 0.0, 0.0))
msg(A, 40380, struct.pack("<fII", 0.0, fid, 0))
ok &= check("seat aim: not your seat, not your vehicle, not a number or cut short: not passed on", not got(B, 50380))
msg(A, 40380, struct.pack("<fII3f", 0.0, fid, 0, *aim))
msg(A, 40380, struct.pack("<fII3f", 0.0, fid, 0, 0.2, -0.4, 0.0))
ok &= check("seat aim: the pilot's aim goes to the others as the client reads it, at most every 1/30 s",
            got(B, 50380) == [struct.pack("<II3f", fid, 0, *aim)] and not got(A, 50380))
step(ls.VEHICLE_MOVE_GAP)
sent.clear()
ls.show_vehicle(server, pb, falcon)
step()
ok &= check("seat aim: kept, and sent in the seat snapshot to a player who sees the vehicle later",
            struct.pack("<3f", *falcon["aims"][0]) == struct.pack("<3f", *aim) and any(struct.pack("<i3f", pa.player_rid, *aim) in b for b in got(B, 50001)))
ls.show_vehicle(server, pb, falcon)
step()
ok &= check("vehicle guns: the seat snapshot says which gun is in use",
            any(struct.pack("<IiiI", 1, -1, -1, 0) in b for b in got(B, 50001)))
ok &= check("vehicle ranking: a kill from a seat counts for the vehicle, the feed shows the gun",
            ls.kill_weapon(pa) == 4008 and ls.feed_weapon(pa) == 400831)
body = ls.ranked_weapons_body()
tabs, off = [], 4
for _ in range(struct.unpack_from("<I", body)[0]):
    kind, wid = struct.unpack_from("<II", body, off)
    name, off = ls.read_wstr(body, off + 8)
    tabs.append((kind, wid, name))
ok &= check("vehicle ranking: the Vehicle tab lists the vehicles there", tabs[-4:] == [
    (2, 4001, "Cavy"), (2, 4011, "Dark Wolf"), (2, 4012, "Lancer"), (2, 4008, "Falcon")] and tabs[0][0] == 1)
ok &= check("vehicle ranking: and has their lists", ls.Session.ranked(4008) and not ls.Session.ranked(4024))
board(A, fid + 1, typ=40321, who=fid)
ok &= check("vehicle ranking: out of it, for the robot's weapon", ls.kill_weapon(pa) == ls.loadout_weapon(a_cid))
ok &= check("vehicle guns: getting out gives back the robot's gun", pa.fire_interval == ls.weapon_stats(
    ls.loadout_weapon(a_cid))[1][0] and pa.fire_gun is None)
# damage to vehicles: its armor from the data; shots at a crewed one of the other side hit it, not the crew inside
lancer = kinds[4012]
lid, b_model = lancer["id"], ls.STORE.by_id(b_cid)["model"]
ls.STORE.by_id(b_cid)["model"] = ls.FEDERAL if ls.nation_of(a_cid) != ls.FEDERAL else ls.ALLIANCE
ls.show_vehicle(server, pa, lancer)
step()
ok &= check("vehicle damage: armor from the data", (lancer["max_hp"], kinds[4011]["hp"]) == (1850.0, 3000.0)
            and ls.snapshots.armor_info(1850.0) in next(b for b in got(A, 50001) if struct.unpack_from("<I", b, 8)[0] == lid))
pb.pos = lancer["pos"]
board(B, lid + 1, who=lid)
step(1.0)
at = (lancer["pos"][0], lancer["pos"][1] + ls.HIT_HEIGHT, lancer["pos"][2])
pa.pos = (at[0], at[1] + 18.0, at[2])  # from above: the test map's hills would stop a shot from the side
origin = (pa.pos[0], at[1] + 20.0, at[2])
ok &= check("vehicle damage: a shot at a crewed vehicle hits it, not who is in it",
            lancer["seats"][0] is pb and ls.pick_victim(mv, pa, origin, at) is lancer)
ok &= check("vehicle damage: the crew's own side does not hit it", ls.pick_victim(mv, pb, origin, at) is not lancer)
wolf = kinds[4011]
side = (at[0], at[1], at[2] + 5.8 * (1 if wolf["pos"][2] > lancer["pos"][2] else -1))  # toward the Wolf's side
ok &= check("vehicle damage: the vehicle hit is the one nearest where the shot landed",
            ls.landed_on_vehicle(mv, pa, (side[0], side[1] + 20.0, side[2]), side, 250.0) is lancer
            and ls.landed_on_vehicle(mv, pa, (side[0], side[1] + 20.0, side[2]), (side[0], side[1] - 30.0, side[2]),
                                     250.0) is None)
far = (at[0], at[1] + 250.0 / ls.RANGE_MARGIN, at[2])
ok &= check("vehicle damage: a shot at open sky lands on nothing",
            ls.landed_on_vehicle(mv, pa, far, at, 250.0) is None)
sent.clear()
msg(A, 40122, struct.pack("<III3f3fII", 0, ls.part_base(pa, pa.player_rid) + 4, 0, *origin, *at, 0, 0))
step()
msg(A, 40125, b"")
ok &= check("vehicle damage: a hit lowers its armor, told to everyone (50308)", lancer["hp"] == 1850.0 - ls.WEAPON_DAMAGE
            and got(B, 50308) == [struct.pack("<II4f", lid, 4, *(lancer["hp"],) * 4)])
lancer["hp"], pb.protected_until = 10.0, 0.0
sent.clear()
ok &= check("vehicle damage: at zero it is destroyed", ls.hit_vehicle(server, mv, lancer, ls.WEAPON_DAMAGE, pa))
step()
ok &= check("vehicle damage: state 3 to everyone, the crew dies with it, a vehicle destroyed for the shooter",
            struct.pack("<IB", lid, 3) in got(B, 50221) and pb.player_dead and pb.vehicle is None
            and lancer["seats"] == [None, None] and ls.STORE.stats(a_cid).get("vehicles") == 1)
ok &= check("vehicle damage: a wreck takes no more hits", not ls.hit_vehicle(server, mv, lancer, 40.0, pa)
            and ls.pick_victim(mv, pa, origin, at) is None)
pa.pos = lancer["pos"]
board(A, lid + 1, who=lid)
ok &= check("vehicle damage: no getting in a wreck", lancer["seats"][0] is None)
ls.show_vehicle(server, pa, lancer)
step()
ok &= check("vehicle damage: a wreck is shown as one", any(ls.snapshots.armor_info(1850.0, 0.0) in b
                                                         for b in got(A, 50001)))
sent.clear()
step(ls.VEHICLE_RESPAWN)
fresh = next((v for v in mv.vehicles.values() if v["fw"] == 4012), None)
ok &= check("vehicle damage: later the wreck is taken away and a new one stands where it was put",
            lid not in mv.vehicles and fresh and fresh["id"] not in (v["id"] for v in kinds.values())
            and fresh["hp"] == 1850.0 and fresh["pos"] == lancer["home"] and not fresh["dead"]
            and got(A, 50002) == [struct.pack("<I", lid)]
            and any(struct.unpack_from("<I", b, 8)[0] == fresh["id"] for b in got(A, 50001)))
ok &= check("vehicle damage: new ids stay under 2**32", max(mv.vehicles) + 9 < 2 ** 32
            and ls.VEHICLE_ID + 1000 * 39_999 + 999 < 2 ** 32)
ls.STORE.by_id(b_cid)["model"] = b_model
ls.VEHICLE_TEST, ls.TEST_VEHICLE_NAMES = False, []
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()

# own character: no base info (it would empty the loadout presets); a Respawn Platform (MW_PLATFORM) can be used
ls.PLATFORM = True
before = len(sent)
squad, _ = ls.DIVISIONS.create(b_cid, "Test Squad", "TS", ls.nation_of(b_cid), 0)
pa = join(A, a_cid)
pb = join(B, b_cid)
infos = [struct.unpack_from("<I", b)[0] for a, c, t, b in sent[before:] if a == A and t == 30040]
ok &= check("no base info for your own character, but for the others", a_cid not in infos and b_cid in infos)


def team_in_info(viewer, cid):
    """The team id of cid's last base info (19,30040) sent to viewer."""
    for a, c, t, b in reversed(sent):
        if a == viewer and t == 30040 and struct.unpack_from("<I", b)[0] == cid:
            return struct.unpack_from("<i", b, ls.read_wstr(b, 4)[1] + 8)[0]


ok &= check("base info carries the division id (the nameplate's [tag])", squad and team_in_info(A, b_cid) == squad)
ok &= check("no division: team -1, no tag", team_in_info(B, a_cid) == ls.NO_TEAM)


class RankStub:
    def reply(self, req, body=b"", result=0):
        self.body = body


stub = RankStub()
ls.Session.send_rank_rows(stub, None, [(b_cid, "b", 0, 1), (a_cid, "a", 0, 1)], 0, 9)
row_b = ls.read_wstr(stub.body, 12)[1]
row_a = ls.read_wstr(stub.body, ls.read_wstr(stub.body, row_b + 5)[1] + 5 + 4)[1]
ok &= check("ranking rows carry the division id, 0 for none",
            struct.unpack_from("<I", stub.body, row_b + 1)[0] == squad and struct.unpack_from("<I", stub.body, row_a + 1)[0] == 0)
attach = [b for a, c, t, b in sent[before:] if a == A and t == 50001 and struct.unpack_from("<I", b, 4)[0] == 403002]
ok &= check("the platform stands on the ground below the drop-in point",
            pa.platform[1] == ls.spawn_point(pa.match, pa.slot)[1] - ls.SPAWN_DROP)
ok &= check("the platform is shown", len(attach) == 1 and struct.unpack_from("<I", attach[0], 8)[0] == ls.PLATFORM_ID)
fid = ls.PLATFORM_ID + 1
msg(A, 40301, struct.pack("<II", 0, fid))
ok &= check("E at the platform: FunctionUse", got(A, 50301)[-1:] == [struct.pack("<I", fid)])


def stock(kind, f=None):
    msg(A, 40312, struct.pack("<IIIi", 0, fid if f is None else f, kind, -1))
    res = got(A, 50311)
    if not res:
        return None
    f2, n = struct.unpack_from("<II", res[-1])
    return f2, [struct.unpack_from("<Ii", res[-1], 8 + 8 * i) for i in range(n)]


mine = [r for r in ls.owned_robots(a_cid) if ls.usable_robot(r)]
ok &= check("the roof's robots go out as their bodies, armors and cores",
            all(stock(k) == (fid, [(p, 1) for p in sorted({ls.ROBOTS[r][i] for r in mine})]) for i, k in enumerate((1, 2, 4)))
            and stock(2)[1] and ls.ROBOTS[ls.DEFAULT_ROBOT][1] in [p for p, _ in stock(2)[1]])
ok &= check("the roof's weapon list holds the default weapon", (ls.DEFAULT_WEAPON, 1) in stock(8)[1])
ok &= check("other lists are empty", stock(16) == (fid, []))
n_stock = len(got(A, 50311))
stock(1, f=fid + 1)
msg(A, 40312, bytes(7))
ok &= check("no list for another station or a broken body", len(got(A, 50311)) == n_stock)


def order(robot, *weapons, f=None):
    ids = (robot,) + weapons
    msg(A, 40310, struct.pack(f"<III{len(ids)}IB", 0, fid if f is None else f, len(ids), *ids, 1))
    res = got(A, 50312)
    return struct.unpack_from("<III", res[-1])[1] if res else None


rebuilt = len(got(B, 50104))
ok &= check("Respawn in the Robot Roof: OK, the robot is rebuilt for everyone",
            order(ls.DEFAULT_ROBOT, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF) == ls.ORDER_OK  # empty slots: -1 and len(got(B, 50104)) == rebuilt + 1
            and ls.BATTLE_CHOICE.get(a_cid) == (ls.DEFAULT_ROBOT, ls.DEFAULT_WEAPON))
ok &= check("not again right away", order(ls.DEFAULT_ROBOT, 0) == ls.ORDER_COOLDOWN)
pa.ordered_at = 0.0
heavy = next(r for r in ls.ROBOTS if ls.ROBOT_BODY.get(r, (1,))[0] == 2 and ls.usable_robot(r, True))
ok &= check("not a robot the character did not learn", heavy not in ls.owned_robots(a_cid)
            and order(heavy) == ls.ORDER_NO_RIGHT)
unowned = next(w for w in sorted(ls.WEAPONS) if w > 0 and w != ls.DEFAULT_WEAPON
               and ls.fits(w, ls.DEFAULT_ROBOT) and w not in {it["item"] for it in ls.STORE.items(a_cid)})
ok &= check("not a weapon the character does not own", order(ls.DEFAULT_ROBOT, unowned) == ls.ORDER_NOT_SUIT)
n_res = len(got(A, 50312))
order(ls.DEFAULT_ROBOT, f=12345)
msg(A, 40310, struct.pack("<IIII", 0, fid, 999, 1))
msg(A, 40310, struct.pack("<II", 0, fid))
ok &= check("no answer for another function or a broken order", len(got(A, 50312)) == n_res)
msg(A, 40302, b"")
ok &= check("leaving it: FunctionEndUse", got(A, 50302)[-1:] == [struct.pack("<I", fid)])
pa.ordered_at = 0.0
n_res = len(got(A, 50312))
order(ls.DEFAULT_ROBOT)
ok &= check("no order once you left the platform", len(got(A, 50312)) == n_res)
n = len(got(A, 50301))
pa.pos = (pa.platform[0] + 50.0, pa.platform[1], pa.platform[2])
msg(A, 40301, struct.pack("<II", 0, fid))
msg(A, 40301, struct.pack("<II", 0, 12345))
ok &= check("not from far away, not another function", len(got(A, 50301)) == n)
msg(A, 40331, struct.pack("<II", 0, fid))
ok &= check("no respawn point pick while alive", not got(A, 50330))
pa.platform = spawned_at = (pa.platform[0] + 30.0, pa.platform[1], pa.platform[2] + 20.0)  # away from the spawn point
kill(pb, pa)
step()
ok &= check("the respawn points go out at death", len(got(A, 50331)) == 1)
step(ls.REBORN_EVERY + 0.1)
ok &= check("and again while dead", len(got(A, 50331)) == 2)
msg(A, 40332, b"")
locs = got(A, 50331)
ok &= check("the death map lists the platform", len(locs) == 3 and locs[0] == locs[2]
            and locs[2][:12] == struct.pack("<III", 1, 0, 1) and struct.unpack_from("<I", locs[2], 12)[0] == fid
            and locs[2].endswith(struct.pack("<ff", spawned_at[0], spawned_at[2])))
msg(A, 40331, struct.pack("<II", 0, 777))
ok &= check("not a respawn point that is not there", not got(A, 50330))
msg(A, 40331, struct.pack("<II", 0, fid))
sel = got(A, 50330)
ok &= check("picking it: SelectRebornLoc with the platform's function",
            len(sel) == 1 and struct.unpack_from("<3f", sel[0]) == tuple(ls.struct.unpack("<3f", ls.struct.pack("<3f", *spawned_at)))
            and struct.unpack_from("<I", sel[0], 28)[0] == fid)
step(ls.RESPAWN_DELAY + 0.1)
ok &= check("and the player respawns there, dropped in above it", not pa.player_dead and pa.reborn is None
            and pa.pos == (spawned_at[0], spawned_at[1] + ls.SPAWN_DROP, spawned_at[2]))
n_locs = len(got(A, 50331))
step(ls.REBORN_EVERY + 0.1)
ok &= check("no more respawn point lists once alive", len(got(A, 50331)) == n_locs)
ls.PLATFORM = False
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()
ok &= check("leaving the battle forgets the robot picked", a_cid not in ls.BATTLE_CHOICE)

# the maps' own Respawn Platforms (MW_MAP_STATIONS, data/maps/<map>.stations): shown to everyone, used by their side
ok &= check("a bad stations file gives no stations", ls.parse_stations({"x": 1}) == [] and ls.parse_stations(
    [{"pos": [0, 0], "use": [0, 0, 0], "respawn": [0, 0, 0], "nation": 1, "radius": 6, "height": 4}]) == []
    and ls.parse_stations([{"pos": [0, 0, float("nan")], "use": [0, 0, 0], "respawn": [0, 0, 0], "nation": 1,
                            "radius": 6, "height": 4}]) == [])
ls.STORE.by_id(a_cid)["model"] = ls.FEDERAL


def station(nation, x):
    return {"pos": [x, 60, 0], "use": [x + 5, 62, 0], "respawn": [x + 10, 64, 0], "nation": nation, "radius": 6,
            "height": 4}


saved_stations, ls.MAP_STATIONS = ls.STATIONS.get("B01"), True
ls.STATIONS["B01"] = ls.parse_stations([station(ls.FEDERAL, 100), station(ls.ALLIANCE, 200), station(1, 300)])
# the same platforms are the map's zones for the squad target (/t), sent in GS_Battle_Initialize
body = ls.zones_body("B01.reb")
zones, off = [], 4
for _ in range(struct.unpack_from("<I", body)[0]):
    first = struct.unpack_from("<I", body, off)[0]
    name, off = ls.read_wstr(body, off + 4)
    off = ls.read_wstr(body, ls.read_wstr(body, off)[1])[1] + 9
    pos = struct.unpack_from("<3f", body, off)
    zones.append((first, name, pos, body[off + 13]))
    off += 14
ok &= check("zones: one per platform, named and placed", off == len(body) and zones == [
    (1, "Federal Base 1", (100.0, 60.0, 0.0), 1), (2, "Alliance Base 2", (200.0, 60.0, 0.0), 2),
    (3, "Outpost 3", (300.0, 60.0, 0.0), 3)])
ok &= check("a map without platforms has no zones", ls.zones_body("nosuchmap.reb") == bytes(4))
ls.MATCHES.clear()
pa = join_front(A, a_cid)
own, theirs, city = pa.match.stations
ok &= check("you start at your side's platform", pa.pos == (
    own["respawn"][0] + ls.SLOT_OFFSET * ((pa.slot - 1) % 8), own["respawn"][1] + ls.SPAWN_DROP, own["respawn"][2]))
shown = [struct.unpack_from("<I", b, 8)[0] for b in got(A, 50001) if struct.unpack_from("<I", b, 4)[0] == 403002]
ok &= check("all of the map's platforms are shown on join",
            sorted(e for e in shown if e < ls.PLATFORM_ID) == [own["esb"], theirs["esb"], city["esb"]])
n = len(got(A, 50301))
pa.pos = (105.0, 62.0, 0.0)
msg(A, 40301, struct.pack("<II", 0, own["fid"]))
ok &= check("E at a platform of your side opens it", got(A, 50301)[n:] == [struct.pack("<I", own["fid"])])
end_use = len(got(A, 50302))
msg(A, 40302, b"")
for st in (theirs, city):
    pa.pos = tuple(st["use"])
    msg(A, 40301, struct.pack("<II", 0, st["fid"]))
ok &= check("not one of the other side or of no side", len(got(A, 50301)) == n + 1 and len(got(A, 50302)) == end_use + 1)
pa.pos = (105.0 + 20.0, 62.0, 0.0)
msg(A, 40301, struct.pack("<II", 0, own["fid"]))
ok &= check("not from too far away", len(got(A, 50301)) == n + 1)
pa.protected_until = 0.0
ls.hit_player(server, pa.match, pa, ls.PLAYER_HP, "Target 1")
step()
locs = got(A, 50331)
ok &= check("the death map lists only your side's platform", locs and struct.unpack_from("<III", locs[-1]) == (1, 0, 1)
            and struct.unpack_from("<I", locs[-1], 12)[0] == own["fid"]
            and locs[-1].endswith(struct.pack("<ff", own["respawn"][0], own["respawn"][2])))
n = len(got(A, 50330))
msg(A, 40335, struct.pack("<II", 0, 1000))  # n far too big: ignored
msg(A, 40335, struct.pack("<II", 0, 0))
ok &= check("a broken quick relive is ignored", len(got(A, 50330)) == n and getattr(pa, "reborn", None) is None)
msg(A, 40335, struct.pack("<IIIII", 0, 3, theirs["fid"], 12345, own["fid"]))
sel = got(A, 50330)[n:]
ok &= check("the death dialog's Respawn picks the first listed station you may use",
            pa.reborn == own["fid"] and len(sel) == 1 and struct.unpack_from("<I", sel[0], 28)[0] == own["fid"])
msg(A, 40331, struct.pack("<II", 0, own["fid"]))
ok &= check("a pick restarts the speed check at the station (the client moves its dead robot there)",
            pa.pos == tuple(own["respawn"]) and ls.move_allowed(server, pa, tuple(own["respawn"])))
step(ls.RESPAWN_DELAY + 0.1)
ok &= check("and you respawn at its produce point", not pa.player_dead and pa.pos == (
    own["respawn"][0], own["respawn"][1] + ls.SPAWN_DROP, own["respawn"][2]))
# a platform of no side can be taken at its camp's control computer: B, (9,40011)
def skill_msg(peer, sid=None, pos=None):
    return struct.pack("<I6fIf", sid or peer.player_rid + 11, *(pos or peer.pos), 0, 0, 1, 0xFFFFFFFF, 0.0)


def camp(nation, x, **control):
    return dict(station(nation, x), control=dict({"name": "Esb_Camp_Energy", "pos": [x, 55, 0], "crack": [x + 2, 55, 0],
                                                  "radius": 2.0}, **control))


ok &= check("bad control computers give no stations", all(ls.parse_stations([camp(1, 0, **c)]) == [] for c in (
    {"name": "Esb_Door"}, {"pos": [0, 0]}, {"crack": [0, 0, float("inf")]}, {"radius": "x"})))
ls.STATIONS["B01"] = ls.parse_stations([camp(ls.FEDERAL, 100), camp(ls.ALLIANCE, 200), camp(1, 300), camp(1, 400)])
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()
ls.MATCHES.clear()
ls.STORE.by_id(b_cid)["model"] = ls.ALLIANCE
before = len(got(A, 50001))
pa = join_front(A, a_cid)
pb = join_front(B, b_cid)
m = pa.match
own, theirs, city, city2 = m.stations
made = [struct.unpack_from("<III", b) for b in got(A, 50001)[before:]]
ok &= check("the control computers of the camps in between are shown, not the bases' own",
            [i[2] for i in made if i[1] == 402001] == [city["control"]["esb"], city2["control"]["esb"]])
skill = struct.pack("<iI", 909101, pa.player_rid + 11) + ls.snapshots.skill()
robots = {struct.unpack_from("<I", b, 8)[0]: b for b in got(A, 50001)[before:]}
ok &= check("only your own robot can crack", robots[pa.player_rid].endswith(skill + b"\0")
            and robots[pb.player_rid].endswith(struct.pack("<i", -1) + b"\0"))


def crack(addr, peer, st=None, **kw):
    if st:
        peer.pos = tuple(st["control"]["crack"])
    n = len(got(addr, 50011)), len(got(addr, 50012))
    msg(addr, 40011, skill_msg(peer, **kw))
    return len(got(addr, 50011)) - n[0], len(got(addr, 50012)) - n[1]


pa.pos = (city["control"]["crack"][0] + 7.0, 55.0, 0.0)
ok &= check("too far from the computer: refused, ready again", crack(A, pa) == (0, 1))
ok &= check("nor at the bases' own", crack(A, pa, theirs) == (0, 1) and crack(A, pa, own) == (0, 1))
ok &= check("another skill or a short message is ignored", crack(A, pa, city, sid=pa.player_rid + 12) == (0, 0)
            and msg(A, 40011, b"\0" * 8) is None and getattr(pa, "crack", None) is None)
ok &= check("a made up position is refused", crack(A, pa, city, pos=(1e6, 0, 0)) == (0, 1)
            and crack(A, pa, city, pos=(float("nan"), 0, 0)) == (0, 1))
ls.ROBOT_BODY[ls.player_robot(a_cid)], body_kind = (2, ""), ls.ROBOT_BODY.get(ls.player_robot(a_cid))
ok &= check("a heavy robot can not crack", crack(A, pa, city) == (0, 1))
if body_kind is None:
    del ls.ROBOT_BODY[ls.player_robot(a_cid)]
else:
    ls.ROBOT_BODY[ls.player_robot(a_cid)] = body_kind
ok &= check("at a camp of no side it starts", crack(A, pa, city) == (1, 0)
            and got(A, 50211)[-1] == struct.pack("<3f", ls.CRACK_SECONDS, 0.0, 1.0))
ok &= check("one player at a time", crack(B, pb, city) == (0, 1) and crack(A, pa, city) == (0, 0))
step(ls.CRACK_SECONDS / 2)
msg(A, 40012, skill_msg(pa) + b"\0")
step(ls.CRACK_SECONDS)
ok &= check("stopping half way leaves it as it was", city["nation"] == 1 and len(got(A, 50212)) == 1 and not city["cracker"])
crack(A, pa, city)
pa.pos = (0.0, 55.0, 0.0)
step(ls.CRACK_EVERY + 0.1)
ok &= check("walking away stops it", pa.crack is None and city["nation"] == 1 and len(got(A, 50212)) == 2)
crack(A, pa, city)
step(ls.CRACK_SECONDS + 0.1)
owner = [struct.pack("<II", o, ls.FEDERAL) for o in (city["control"]["esb"], city["esb"])]
ok &= check("then it is your side's, for everyone", city["nation"] == ls.FEDERAL and got(A, 50213)[-2:] == owner
            and got(B, 50213)[-2:] == owner and got(B, 50324)[-1] == ls.wstr("Outpost 3") and pa.crack is None)
ok &= check("the side can use and respawn at it", ls.station_for(pa, city["fid"]) is city
            and len(ls.reborn_locations(pa)) == 2 and ls.station_for(pb, city["fid"]) is None)
ok &= check("players still start at their base", ls.spawn_point(m, 1, ls.FEDERAL)[0] == own["respawn"][0])
ok &= check("your own needs no cracking", crack(A, pa, city) == (0, 1))
crack(B, pb, city)
step(ls.CRACK_SECONDS + 0.1)
ok &= check("the other side first ends your hold", city["nation"] == 1 and len(got(B, 50210)) == 1 and pb.crack
            and got(A, 50213)[-1] == struct.pack("<II", city["esb"], 1))
step(ls.CRACK_SECONDS + 0.1)
ok &= check("and then takes it", city["nation"] == ls.ALLIANCE and pb.crack is None)
crack(A, pa, city2)
pa.protected_until = 0.0
ls.hit_player(server, m, pa, ls.PLAYER_HP, "Target 1")
step()
ok &= check("dying stops it", pa.crack is None and not city2["cracker"] and crack(A, pa, city2) == (0, 1))
crack(B, pb, city2)
ls.leave_match(pb)
step(ls.CRACK_SECONDS + 0.1)
ok &= check("so does leaving", city2["nation"] == 1 and not city2["cracker"])
ok &= check("the next match starts with the map's own", [s["nation"] for s in ls.map_stations("B01.reb")]
            == [ls.FEDERAL, ls.ALLIANCE, 1, 1])
ls.MAP_STATIONS = False
if saved_stations is None:
    ls.STATIONS.pop("B01", None)
else:
    ls.STATIONS["B01"] = saved_stations
for addr in list(server.peers):
    server.close(server.peers[addr], "test over")
step()
ls.MATCHES.clear()

# a session flooding messages is cut down, then closed
pa = join_front(A, a_cid)
flood = b"".join(struct.pack("<H", 4) + bytes([0x80, 9]) + struct.pack("<H", 1) for _ in range(250))
for _ in range(2):
    server.handle(fdp.Packet(0x01, 1, pa.server_session, 12 + len(flood), 0, 0, 0, flood).pack(), A)
ok &= check("a message flood is dropped past the burst", pa.dropped > 0 and A in server.peers)
for _ in range(fdp.MSG_DROP_CLOSE // 250 + 1):
    server.handle(fdp.Packet(0x01, 1, pa.server_session, 12 + len(flood), 0, 0, 0, flood).pack(), A)
ok &= check("a session that keeps flooding is closed", A not in server.peers)

# MapInfo (17,17008) carries the big map's picture size; without it the death map's icons all sit in a corner
class FakeHall:
    def reply(self, m, body=b"", result=None):
        self.body = body


hall = FakeHall()
ls.Session.on_map_info(hall, type("M", (), {"body": struct.pack("<I", 2)})())
ok &= check("MapInfo for Mars Front carries its 1024 x 1024 map picture", struct.pack("<IIII", 1024, 1024, 0, 0) in hall.body
            and hall.body.index(struct.pack("<IIII", 1024, 1024, 0, 0)) + 16 < hall.body.index(b"B01.reb"))
print("all ok" if ok else "FAILURES")
sys.exit(0 if ok else 1)
