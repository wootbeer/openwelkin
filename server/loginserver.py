# MarsWar server emulator. Copyright (C) 2026 the MarsWar emulator contributors.
# Licensed under the GNU Affero General Public License v3 or later; see LICENSE.
"""MarsWar / Welkin4591 login server emulator.

Wire format (reverse-engineered from System/IONetwork.dll, Outpop::IONetwork):

Key exchange, client -> server (Connect_Bluider_Process::make_commit_data):
    "0001" | u32 len(rest) | u32 status=1 | u32 0 | u32 9 | u32 keylen | X.509 DER RSA-512 pubkey | first-message bytes
Key exchange, server -> client (Accept_Bluider_Process::handle_read_stream + make_respond_packet):
    "0001" | u32 len(rest) | u32 status=1 | RSAES-OAEP-SHA1( i32 rand(1..32) | u16 | 16-byte AES key )

After the handshake every packet is (Stream_Protocol_Head_Process::make_head):
    u8 flags | length (1/2/4 bytes, width in flags bits 6-7) | AES-128-ECB payload | u8 checksum
    flags: bit0 system packet, bit1 "key" flag (NOT encryption: packets without it are encrypted too), bits2-3 sequence,
           bits4-5 priority, bits6-7 length width (1=u8, 2=u16, 3=u32)
    length counts payload + checksum byte.
    plaintext is padded so the last byte holds the pad count (Crypto_Aes1::aes_decrypt_buff).
    checksum = sum(header bytes) + sum(payload[::key_index]) mod 256, key_index from the handshake.

Inside the payload is an Outpop::Message (MessageService.dll):
    u8 flags | u8 event catalog | [u16 event type] | [u32 token] | [u16 result] | [u32 multi id] | body
    flags: 0x80 has type, 0x04 request (token), 0x08 ack (token + result), 0x20/0x40 multicast type (multi id), 0x02 trans

Game server (TODO): after QS_ApplyEnter the client talks to GAME_IP:GAME_PORT over reliable UDP ("FDP",
IONetwork Dgram_* classes). 12-byte header (Outpop::IONetwork::Protocol accessors, HeadSize=12):
    u8 flags | u16 number | u16 session id | u16 mtu length | u8 split id | u16 ack id | u16 order id
    flags: 0x80 reliable, 0x60 order type, 0x18 split type, 0x04 system packet, 0x03 ack type
First packet seen (SYN, resent every 3s, released after 3 tries):
    07 1127 0900 0c00 02 2076 0000 | 0c000000 00000000 09000000 00000000
Server side builder to copy: Dgram_Accept_Bluider_Process::make_respond_packet (IONetwork.dll 0x100407c0).
SAP NAT detection (ADServer, UDP 5876) sends: fb 00 00 dc ff 12 00 00 00 00 00 00 83 04 "1000".
"""
import collections, datetime, hashlib, heapq, hmac, ipaddress, itertools, json, math, os, random, re, secrets, socket, struct, sys
import threading, time, traceback, unicodedata

import cluster
import db
import fdp
import mapdata
import snapshots

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("MW_STATE_DIR") or HERE  # accounts, characters, bans and logs
ROLE = os.environ.get("MW_ROLE", "all").lower()  # all = one program; login, gate, game = split servers (cluster.py)
PORT_OFFSET = int(os.environ.get("MW_PORT_OFFSET", "0") or 0)  # added to every port (a second server on one machine)
LOGIN_PORT = 6001 + PORT_OFFSET
NAT_PORT = 5876 + PORT_OFFSET    # client NAT probe (only logged)
ADMIN_PORT = 6010 + PORT_OFFSET  # admin commands from tools/admin.py; listens on 127.0.0.1 only
MAGIC = b"0001"
# Address clients are told to connect to for the gate and game servers. Set MW_PUBLIC_IP to this machine's
# LAN or internet address when others play; 127.0.0.1 only works for a client on the same PC.
PUBLIC_IP = os.environ.get("MW_PUBLIC_IP", "127.0.0.1")
GATE_IP = int.from_bytes(socket.inet_aton(PUBLIC_IP), "big")  # host byte order
GATE_PORT = 6002 + PORT_OFFSET
GAME_IP = GATE_IP
GAME_PORT = int(os.environ.get("MW_GAME_PORT", "0") or 0) or 6003 + PORT_OFFSET  # one per game server
LOGIN_LINK_PORT = 6011 + PORT_OFFSET  # gates connect here (private)
GATE_LINK_PORT = 6012 + PORT_OFFSET   # game servers connect here (private)
LINK_BIND = os.environ.get("MW_LINK_BIND", "127.0.0.1")  # address the private ports listen on
LOGIN_LINK = os.environ.get("MW_LOGIN_LINK", "127.0.0.1")  # where a gate finds the login server
GATE_LINK = os.environ.get("MW_GATE_LINK", "127.0.0.1")    # where a game server finds its gate
SPAWN_FACING = (0.953, 0.0, -0.304)  # facing used when (re)spawning the player (per-battlefield spawn points: BATTLEFIELDS)
WEAPON_AMMO = 120.0  # Viper (3101): flyweight magazine +0x160 (fire mode 0 costs 4, +0x9d8)
DUMMY_HP, WEAPON_DAMAGE = 1000, 40.0  # target dummy armor, Viper damage per shot
try:  # seconds dead before the respawn (dev: longer to try the death map)
    RESPAWN_DELAY = min(max(float(os.environ.get("MW_RESPAWN_DELAY") or 5.0), 1.0), 60.0)
except ValueError:
    RESPAWN_DELAY = 5.0
PLAYER_HP = 1000  # player robot armor
KILL_HONOR, KILL_PAY = 10, 5  # Honor and Bonus awarded per destroyed dummy
# dummy AI: patrol back and forth, engage the player inside AI_RANGE with bursts of AI_BURST shots
SPAWN_PROTECTION = 4.0  # seconds after a respawn before the dummies open fire
# AI_SPEED is the Walker's body speed (MOVE_SPEED): between moves the client walks a robot on at that speed, so a
# dummy that is slower or changes speed jumps back at every move (seen in game 2026-11-03)
AI_TICK, AI_SPEED, AI_PATROL = 0.2, 8.0, 12.0  # seconds per update, units per second, patrol half-length
AI_RANGE, AI_BURST, AI_PAUSE, AI_HIT_CHANCE, AI_DAMAGE = 70.0, 6, 1.5, 0.5, 15.0
# A robot is hit when the shot passes within HIT_RADIUS of a vertical line from HIT_LOW to HIT_HIGH above its
# position (a capsule). Was a sphere of 6 around HIT_HEIGHT: shots at the ground next to a robot counted. A shot at a
# standing dummy's shoulder passed 2.2 from its center (real client 2026-11-04)
HIT_RADIUS, HIT_HEIGHT, HIT_LOW, HIT_HIGH = 3.0, 2.5, 0.5, 4.5
HIT_BODY = 1.0  # a shot this close to the line goes through the robot's body, so it stops there (pick_victim)
# Robot::MoveTo on a robot in view only glides it to a new position closer than 15 units, and the glide never runs
# for our remote robots (it needs a state bit that only Robot::Revived and RobotCallback::OnEnterLand set). So a robot
# that stopped stayed where the client's own walking left it, up to 9 units off. A move more than 15 units up or away
# puts the robot there at once: a robot standing for a second (sent again unchanged) gets one SNAP_RISE up, then its
# real position, in the same packet. Not sooner: the client lets a robot slide on for about a second after it stops,
# and a snap during that starts the slide again.
SNAP_RISE = 20.0
FEDERAL, ALLIANCE = 0x10, 0x20  # NATION_TYPE: the two sides ("Federal", "Alliance" in Language/ENG.xml)
NATIONS = (FEDERAL, ALLIANCE)
NATION_NAMES = {FEDERAL: "Federal", ALLIANCE: "Alliance"}
NO_TEAM = -1  # team id in base info (19,30040): none, so nameplates get no "[team]" tag
DUMMY_NATION = 0  # target dummies are on no side: everyone's enemy (red names); a side's own robots have white names
TRAIL_SECONDS = 1.5  # a client draws other robots up to about a second behind: shots count against where they were
MUZZLE_REACH = 15.0     # a shot must start this close to where the server last saw the robot
RANGE_MARGIN = 1.25     # weapon range is the data's WP1Range times this, for movement between position reports
DEFAULT_RANGE = 300.0
MIN_RANGE = 25.0        # melee weapons have WP1Range 2, but range is checked from robot center to robot center
# Aim bot check: a "far shot" is a trigger pull aimed within AIM_CONE degrees of an enemy player more than AIM_FAR
# away. After AIM_SHOTS far shots in one match, hitting AIM_WARN of them or more is logged (and shown by the aim
# command). Nobody is kicked for it: a GM looks.
AIM_FAR, AIM_CONE, AIM_SHOTS, AIM_WARN = 100.0, 10.0, 30, 0.9
WEAPON_TIMING = (0.142, 0.015, 0.02, 0.0, 0.0, 0.0)  # Viper fire modes 0/1: flyweight +0x9d4, +0xa34, +0xa38
TRAINING_ROOMS = [(1, "Training Ground 1")]  # (battlefield id, name)
# Battlefield definitions served by MapInfo; "world" is the .reb under ..\Maps\<name>\ (field semantics mostly unknown).
BATTLEFIELDS = {
    # spawn: player spawn point; dummies: target robot positions (Y is up). The client ships no spawn data, so
    # these are found by hand (a robot dropped from above falls to the ground; GetLocation shows the height).
    # u4: the big map's picture width and height (Maps\<name>\<name>.bmp) and two unknown values; with 0 x 0 the
    # map has no picture and its icons (respawn points) all sit in one corner
    1: {"name": "Training Ground 1", "world": "Atrain01.reb", "u4": (512, 512, 0, 0),
        "spawn": (10.0, -69.0, -50.0), "dummies": [(24.3, -69.0, -54.6), (10.0, -69.0, -65.0)]},
    2: {"name": "Mars Front", "world": "B01.reb", "rounds": True, "u4": (1024, 1024, 0, 0),
        "spawn": (30.0, 83.0, -60.0), "dummies": [(45.0, 81.0, -54.6), (40.0, 81.0, -65.0)]},
}
# Grand Battle Field list: (campaign id, campaign name, battlefront id, battlefront name, battlefield id)
CAMPAIGNS = [(1, "Mars Campaign", 1, "Northern Front", 2)]
FRONT_OF = {bfid: fid for _, _, fid, _, bfid in CAMPAIGNS}  # battlefield -> its battlefront, for contribution
FRONT_NAMES = {fid: name for _, _, fid, name, _ in CAMPAIGNS}

# Login hands the client a random session key; the gate handshake echoes it back and we look the account up here.
# Keys are single-use and expire, so nobody can reach the gate as another account by guessing or forging one.
SESSIONS = {}           # session key -> (account, expiry time)
SESSION_TTL = 120.0     # seconds between login and gate connect
AUTO_REGISTER = os.environ.get("MW_AUTO_REGISTER", "1") == "1"  # unknown account name + password = new account
# used with fullmatch: with match, "$" also lets a name end in a newline (a second "bob" account)
ACCOUNT_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
LOGIN_FAILS_MAX, LOGIN_FAILS_WINDOW = 5, 300.0  # failed logins allowed per IP per window (seconds)
REGISTER_MAX, REGISTER_WINDOW = 5, 3600.0  # new accounts (AUTO_REGISTER) per IP per window (seconds)
# Result codes: the client shows Language/ErrorInfoENG.xml text for them.
ERR_FRONT_GONE = 17026  # the client takes the battlefront off its list of battles joined
LOGIN_FAILED = 10001    # "Invalid account or password."
LOGIN_LOCKED = 10002    # "Excessive number of retries, the account is locked, ... waiting for 5 minutes"
IP_BANNED = 10003       # "IP is locked, please contact GM."
ACCOUNT_BANNED = 12001  # "Account has been locked, please contact GM." (permanent ban)
ACCOUNT_SUSPENDED = 12011  # "Account being punished, you can not login game for the time being." (timed ban)
ERR_TIMEOUT, ERR_UNKNOWN, ERR_PROTOCOL = 1, 3, 6
AUTH_TIMEOUT = 30.0     # seconds a connection may stay open without logging in
MAX_CONNECTIONS = 1024  # open TCP connections (login + gate together)
MAX_CONNECTIONS_PER_IP = 16  # of those, from one address (a household or café behind one address is a few players)
PRE_AUTH = {(10, 10000)}  # the only request handled before the connection is authenticated
SESSION_LOCK = threading.Lock()
# Limits on untrusted input: checked before any buffer is allocated
MAX_FRAME = 4096        # key-exchange frame (an RSA-512 key plus a short first message)
MAX_PACKET = 64 * 1024  # one encrypted packet
MAX_STR = 1024          # one string field
# Requests per connection: a bucket of REQ_BURST, refilled at REQ_RATE a second. The real client sends a few dozen at
# once when the hall opens, then a few a second. Requests past it are dropped; a connection that keeps going is closed.
REQ_RATE, REQ_BURST, REQ_DROP_CLOSE = 30.0, 120.0, 300
# Character names: 2-16 letters (any script, so Chinese names work), digits or underscore; see valid_name
MAX_CHARACTERS = 4  # per account
NAME_RE = re.compile(r"[^\W]{2,16}")  # fullmatch only
# Names that would pass for the server's own lines ("Server: You were banned ...") or for staff
RESERVED_NAMES = {"server", "system", "admin", "administrator", "gm", "gamemaster", "moderator", "mod", "support",
                  "staff", "notice", "broadcast"}
# Letters that draw nothing (Hangul fillers, Khmer inherent vowels, Mongolian selectors): a name of them looks blank
BLANK_LETTERS = set("ᅟᅠㅤﾠ឴឵᠋᠌᠍᠎᠏")
# Letters of other scripts that look like Latin ones (after casefold), and digits that pass for letters: a name in
# Cyrillic "СОВА" draws like a Latin "COBA". name_skeleton maps both to the same text, and a new name whose
# skeleton matches a taken one is refused (STORE.name_taken).
LOOKALIKES = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t",
    "у": "y", "х": "x", "ѕ": "s", "і": "i", "ї": "i", "ј": "j", "ӏ": "l", "ԁ": "d", "һ": "h", "ԛ": "q", "ԝ": "w",
    "α": "a", "β": "b", "ε": "e", "ζ": "z", "η": "h", "ι": "i", "κ": "k", "μ": "m", "ν": "n", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "y", "χ": "x", "ϲ": "c", "0": "o", "1": "l"})


def name_skeleton(name):
    """What a name looks like: casefolded, look-alike letters and digits turned into the Latin letters they copy."""
    return name.casefold().translate(LOOKALIKES)
# The hall's scrolling bar: announcements.txt next to the databases, one line each. Made with these on first start;
# edit it while the server runs.
ANNOUNCEMENTS = [
    "Welcome to the MarsWar revival server!",
    "Training Ground is open: Quick Enter to fight the target robots.",
]
START_MONEY, START_POINTS = 100000, 1000
# Military ranks: the client names levels 0..70 itself (ENG.xml CHARACTER_EXPLOIT0..70, Recruit .. Marshal). The
# exploit needed per level came from the original server; this curve is ours. Exploit = total honor earned.
def load_products():
    """ProductID -> {name, type, subtype, intro} from the client's product flyweights (data/flyweights/Product)."""
    import xml.etree.ElementTree as ET
    out = {}
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flyweights", "Product")
    for dirpath, _, files in os.walk(root):
        for f in files:
            if not f.endswith(".xml"):
                continue
            try:
                data = ET.parse(os.path.join(dirpath, f)).getroot().find("FileData")
                vals, key = {}, None
                for el in data:
                    if el.tag == "DataInfo":
                        key = el.get("DataName")
                    elif key:
                        vals[key] = el.get("data", "")
                pid = int(vals.get("ProductID", "0"))
                out[pid] = {"name": vals.get("ProductName", ""), "type": int(vals.get("Type", "0") or 0),
                            "subtype": int(vals.get("SubType", "0") or 0), "intro": vals.get("ProductIntro", "")}
            except (ET.ParseError, ValueError, AttributeError):
                continue
    return out


PRODUCTS = load_products()


def load_weapons(folder=("Weapon",), by="ProductID"):
    """Weapon flyweight id (= product id) -> (magazine, fire interval, range) from data/flyweights/Weapon.
    Vehicle guns (folder Vehicle/VehicleWeapon) are keyed by their ObjectID: their product id is the vehicle's."""
    import xml.etree.ElementTree as ET
    out = {}
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flyweights", *folder)
    for f in os.listdir(root) if os.path.isdir(root) else []:
        try:
            tree = ET.parse(os.path.join(root, f)).getroot()
            data = tree.find("FileData")
            vals, key = {}, None
            for el in data:
                if el.tag == "DataInfo":
                    key = el.get("DataName")
                elif key and key not in vals:
                    vals[key] = el.get("data", "")
            pid = int(tree.find("FileInfo/Info").get("ObjectID") if by == "ObjectID" else vals["ProductID"])
            out[pid] = (float(vals.get("MaxCapacitance") or (120 if by == "ProductID" else 0)),
                        float(vals.get("WP1DaltaShootTime") or 0.142) or 0.142,
                        float(vals.get("WP1Range") or 0) or DEFAULT_RANGE)
            if by == "ProductID":
                WEAPON_FIT[pid] = (int(vals.get("RobotTypeCanUse") or 1), vals.get("MatchBodyName") or "")
        except (ET.ParseError, ValueError, KeyError, AttributeError):
            continue
    return out


WEAPON_FIT = {}  # weapon -> (RobotTypeCanUse, MatchBodyName): 1 = walkers, 2 = heavies; a heavy weapon names its body
WEAPONS = load_weapons()
VEHICLE_WEAPONS = load_weapons(("Vehicle", "VehicleWeapon"), by="ObjectID")  # vehicle gun flyweight -> as WEAPONS


TERRAINS = {}          # (map folder, kind) -> mapdata.Terrain / mapdata.Walls, or None


MAP_STATIONS = os.environ.get("MW_MAP_STATIONS") == "1"  # the maps' own Respawn Platforms
STATION_ID = 4_100_000_000  # map station i: establishment STATION_ID + 2i, its function + 1 (past robot ids)
CONTROL_ID = 4_150_000_000  # the control computer of map station i
STATIONS = {}  # map folder -> [station]


def map_stations(world):
    """A battlefield's Respawn Platforms: "B01.reb" -> data/maps/B01.stations (setup_data.py, mapdata.build_stations).
    Each station: esb / fid (object ids), nation (1 none, FEDERAL, ALLIANCE), pos (the platform), use (its use area,
    reach units around it), respawn (where a robot is put), name. [] if there is no file."""
    name = os.path.splitext(world)[0]
    if name not in STATIONS:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "maps", f"{name}.stations")
        try:
            with open(path) as f:
                STATIONS[name] = parse_stations(json.load(f))
        except (OSError, ValueError):
            STATIONS[name] = []
    return STATIONS[name]


def map_zones(world):
    """A battlefield's zones, for the squad target (/t N): [(zone id, name, pos)]. The client has no zones of its own;
    GS_Battle_Initialize brings them. Ours are the map's Respawn Platforms (data/maps/<map>.stations), numbered from
    1 in file order: a side's own one is "<side> Base <n>", the others "Outpost <n>", n being the zone number /t
    takes. [] if the map has no stations file."""
    zones = []
    for i, st in enumerate(map_stations(world)[:SQUAD_NO_TARGET - 1]):  # zone ids are a u8; 255 means none
        kind = f"{NATION_NAMES[st['nation']]} Base" if st["nation"] in NATION_NAMES else "Outpost"
        zones.append((i + 1, f"{kind} {i + 1}", st["pos"]))
    return zones


def zones_body(world):
    """The zone list of GS_Battle_Initialize: u32 n | n x BFZone. A BFZone (read at Game.dll 0x102f9850, kept by
    LogicWorld::AddBFZone 0x102f95d0 in a 255-slot table at LogicWorld +0xd0, slot = zone id):
    u32 (-1 marks an empty slot) | str name | str | str | u32 | u8 | u32 | 3 x f32 position | u8 | u8 zone id.
    The name is what "Squadron team target battlefield change to %s!" shows; the position is where the target is.
    The other fields are not known and are sent as 0 / empty."""
    zones = map_zones(world)
    body = struct.pack("<I", len(zones))
    for zid, name, pos in zones:
        body += (struct.pack("<I", zid) + wstr(name) + wstr("") + wstr("") + struct.pack("<IBI", 0, 0, 0)
                 + struct.pack("<3f", *pos) + struct.pack("<BB", 0, zid))
    return body


def parse_stations(raw):
    """The stations of a .stations file (a JSON list); a bad file gives []."""
    out = []
    try:
        for i, st in enumerate(raw[:200]):
            pos, use, respawn = (tuple(float(v) for v in st[k][:3]) for k in ("pos", "use", "respawn"))
            if len(pos) + len(use) + len(respawn) != 9 or not all(map(math.isfinite, pos + use + respawn)):
                return []
            radius, height = min(max(float(st["radius"]), 1.0), 30.0), min(max(float(st["height"]), 1.0), 30.0)
            out.append({"esb": STATION_ID + 2 * i, "fid": STATION_ID + 2 * i + 1, "nation": int(st["nation"]),
                        "pos": pos, "use": use, "respawn": respawn, "radius": radius, "height": height,
                        "reach": radius + 5.0, "name": "Respawn Platform"})
            control = st.get("control")  # not in files made before 2026-12-25: those platforms can not be taken
            if control:
                at, crack = (tuple(float(v) for v in control[k][:3]) for k in ("pos", "crack"))
                if len(at) + len(crack) != 6 or not all(map(math.isfinite, at + crack)):
                    return []
                out[-1]["control"] = {"esb": CONTROL_ID + i, "fw": mapdata.CONTROLS[control["name"]], "pos": at,
                                      "crack": crack, "reach": min(max(float(control["radius"]), 1.0), 10.0) + 4.0}
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return []
    return out


def map_sight(world, kind):
    """A battlefield's ground ("hmd") or solid models ("walls"): "B01.reb" -> data/maps/B01.<kind>, made by
    setup_data.py. None (and a warning once) if it was not set up."""
    name = os.path.splitext(world)[0]
    if (name, kind) not in TERRAINS:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "maps", f"{name}.{kind}")
        try:
            TERRAINS[name, kind] = (mapdata.Terrain if kind == "hmd" else mapdata.Walls)(path)
        except (OSError, ValueError, EOFError, struct.error):
            TERRAINS[name, kind] = None
            log(f"no data/maps/{name}.{kind}: shots through {'hills' if kind == 'hmd' else 'walls'} on {world}"
                " are not stopped. Run: python setup_data.py <your MarsWar install folder>")
    return TERRAINS[name, kind]


def terrain(world):
    return map_sight(world, "hmd")


def load_robots():
    """Robot flyweight id -> (body fw, armor fw, core fw, primary slots, secondary slots), from
    data/flyweights/Robot: C_Logic_MA_* name the parts (FIDRobotBody/Armor/Core). Robot::init (Game.dll 0x102425b0)
    adds the body's and the armor's slot counts: walkers have them on the armor, heavies (Intercessor, RockStone,
    Jaguar) one primary slot on the body. Also fills ROBOT_BODY: robot -> (body RobotArmorType, body name)."""
    import xml.etree.ElementTree as ET
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flyweights", "Robot")
    vals = {}
    for f in os.listdir(root) if os.path.isdir(root) else []:
        try:
            d = ET.parse(os.path.join(root, f)).getroot()
            oid = int(d.find("FileInfo/Info").get("ObjectID"))
            v, key = {"": d.find("FileInfo/Info").get("ObjectName") or ""}, None
            for el in d.find("FileData"):
                if el.tag == "DataInfo":
                    key = el.get("DataName")
                elif key and key not in v:
                    v[key] = el.get("data") or ""
            vals[oid] = v
        except (ET.ParseError, ValueError, AttributeError, TypeError):
            continue
    out = {}
    for oid, v in vals.items():  # each part's own snapshot fields (snapshots.body_stats etc.)
        try:
            if "NormalSpeed" in v:
                PART_STATS[oid] = snapshots.body_stats(v)
            elif "RadirRange" in v:
                PART_STATS[oid] = snapshots.armor_stats(v)
            elif "MaxPower" in v:
                PART_STATS[oid] = snapshots.core_stats(v)
        except (ValueError, struct.error):
            continue
    for oid, v in vals.items():
        try:
            body, armor, core = int(v["FIDRobotBody"]), int(v["FIDRobotArmor"]), int(v["FIDRobotCore"])
            a, b = vals[armor], vals[body]
            out[oid] = (body, armor, core,
                        sum(int(x.get("PrimarySlotCount") or 0) for x in (a, b)),
                        sum(int(x.get("SecondarySlotCount") or 0) for x in (a, b)))
            ROBOT_BODY[oid] = (int(b.get("RobotArmorType") or 1), b[""])
        except (KeyError, ValueError):
            continue
    return out


ROBOT_BODY = {}
PART_STATS = {}  # body / armor / core flyweight -> its snapshot fields after SystemPart
ROBOTS = load_robots()
# Heavy robots (RobotArmorType 2 bodies) are built with their body slot and a weapon made for that body (before, with
# no slot at all, the client crashed). Real client 2026-11-06: Intercessor, RockStone and Jaguar spawn and fire; the
# Intercessor died and respawned. MW_HEAVY_ROBOTS=0 gives players who learned one the Walker instead.
HEAVY_ROBOTS = os.environ.get("MW_HEAVY_ROBOTS", "1") != "0"
DEFAULT_ROBOT = 1311  # Walker_Basic (BattleRobot)


BATTLE_CHOICE = {}  # character id -> (robot, weapon) picked at a Respawn Platform in the current battle


def player_robot(cid):
    """The robot type the character fights in: the one picked at a Respawn Platform in this battle, else MW_ROBOT if
    set, else the last robot talent learned (Robot tab)."""
    if cid in BATTLE_CHOICE:
        return BATTLE_CHOICE[cid][0]
    forced = os.environ.get("MW_ROBOT")
    if forced and forced.isdigit() and usable_robot(int(forced), True):
        return int(forced)
    rid = ((STORE.by_id(cid) or {}).get("robot")) or DEFAULT_ROBOT
    return rid if usable_robot(rid) else DEFAULT_ROBOT


def usable_robot(rid, heavy=None):
    """A robot we can build: known parts, at least one equipment slot and a weapon that fits it. Heavies only with
    HEAVY_ROBOTS (or heavy=True)."""
    r = ROBOTS.get(rid)
    if not r or r[3] + r[4] <= 0 or not body_weapons(rid):
        return False
    return ROBOT_BODY.get(rid, (1, ""))[0] == 1 or (HEAVY_ROBOTS if heavy is None else heavy)


def fits(wid, rid):
    """Can this robot hold this weapon: the weapon's RobotTypeCanUse is the body's type, and a weapon that names a
    body (MatchBodyName, the heavies' weapons) names this one. Unknown weapons or robots fit."""
    if wid not in WEAPON_FIT or rid not in ROBOT_BODY:
        return True
    (use, match), (kind, name) = WEAPON_FIT[wid], ROBOT_BODY[rid]
    return use == kind and match in ("", name)


def body_weapons(rid):
    """The weapons that fit a robot, lowest id first."""
    return sorted(w for w in WEAPONS if w > 0 and fits(w, rid)) or ([DEFAULT_WEAPON] if rid not in ROBOT_BODY else [])
DEFAULT_WEAPON = 3101  # Viper


def owned_weapons(cid, robot):
    """The character's activated, unexpired weapon items that fit this robot."""
    now = time.time()
    return [it for it in STORE.items(cid) if it.get("active") and it["item"] in WEAPONS and fits(it["item"], robot)
            and PRODUCTS.get(it["item"], {}).get("type") == 8 and (it["expires"] == 0 or it["expires"] > now)]


def default_weapon(robot):
    """The weapon everyone has: the Viper, or for a heavy robot the first weapon made for its body."""
    return DEFAULT_WEAPON if fits(DEFAULT_WEAPON, robot) else (body_weapons(robot) or [DEFAULT_WEAPON])[0]


def loadout_weapon(cid):
    """The character's weapon for battle: the one picked at a Respawn Platform in this battle; else of the weapons
    that fit its robot, the one in the lowest in-use slot (Warehouse, 24007), else the newest activated, unexpired
    one, else the default weapon."""
    if cid in BATTLE_CHOICE:
        return BATTLE_CHOICE[cid][1]
    robot = player_robot(cid)
    weapons = owned_weapons(cid, robot)
    used = sorted((it for it in weapons if in_use_slot(it)), key=lambda it: it["equipped"])
    return (used or weapons[::-1] or [{"item": default_weapon(robot)}])[0]["item"]


def owned_robots(cid):
    """The robots a character may pick: the default one, those of the robot talents learned, and MW_ROBOT."""
    talents = (STORE.by_id(cid) or {}).get("talents", {})
    robots = {DEFAULT_ROBOT} | {TALENTS[int(t)][0] for t in talents if t.isdigit() and int(t) in TALENTS}
    forced = os.environ.get("MW_ROBOT")
    if forced and forced.isdigit():
        robots.add(int(forced))
    return robots


def in_use_slot(it):
    """The item's in-use slot, or 0. Slots past IN_USE_SLOTS (saved when 32 were sent) count as not in use."""
    slot = it.get("equipped", 0)
    return slot if 1 <= slot <= IN_USE_SLOTS else 0


def package(pkg_id):
    """The PACKAGES row with this id, or None."""
    return next((p for p in PACKAGES if p[0] == pkg_id), None)


def package_items(pkg):
    """The items a PACKAGES row puts in the warehouse."""
    return [{"goods": GOODS_OF[pid], "item": pid, "days": pkg[5], "expires": 0, "active": False} for pid in pkg[2]]


def weapon_stats(wid):
    """(ammo, timing) for the weapon snapshot."""
    ammo, interval = WEAPONS.get(wid, (WEAPON_AMMO, WEAPON_TIMING[0], 0))[:2]
    return ammo, (interval,) + WEAPON_TIMING[1:]
# Shop catalog: (product id, crystal price or -1, credit price, days; 0 = forever)
SHOP = [
    (3101, 800, 80, 30), (3102, 1200, 120, 30), (3103, 1500, 150, 30), (3104, 1800, 180, 30),
    (3105, 2000, 200, 30), (3106, 2400, 240, 30), (3108, 2600, 260, 30), (3110, 3000, 300, 30),
    (3201, 300, 30, 7), (3202, 300, 30, 7), (3205, 200, 20, 7), (3206, 400, 40, 7), (3210, 500, 50, 7),
    (3213, 900, 90, 7), (3215, 600, 60, 7), (3217, 500, 50, 7),
    (3301, -1, 500, 0), (3302, -1, 500, 0),
]
# Shop Package tab (24,24028): (package id, name, item ids, crystal price or -1, credit price, days; 0 = forever).
# Buying one adds each of its items to the warehouse, like buying them one by one. The id is also the picture: the
# client has GoodsPic_9000..9006.dds, gift boxes with the package's name on them (real client 2026-11-05; 9005
# Ground Vehicle and 9006 Air Vehicle wait for vehicles). The contents are the emulator's own. The id is also the
# item id the client asks 24002 for, which no product has.
PACKAGES = [
    (9000, "Infantry 30 Days Package", (3101, 3205, 3206), 1100, 110, 30),
    (9001, "Ultimate Package", (3110, 3108, 3213, 3215, 3217), 7000, 700, 30),
    (9002, "Almighty Package", (3104, 3106, 3201, 3210, 3206), 4500, 450, 30),
    (9003, "Infantry Weapon Package", (3101, 3103, 3105), 3800, 380, 30),
    (9004, "Infantry Gear Package", (3201, 3202, 3205, 3206), 1000, 100, 30),
]
GOODS_OF = {pid: gid for gid, (pid, *_) in enumerate(SHOP, 1)}  # product id -> shop goods id (the warehouse lists goods)
assert all(i in GOODS_OF for p in PACKAGES for i in p[2]), "every package item must be sold in SHOP"
RANKED_WEAPONS = [pid for pid, *_ in SHOP if pid in WEAPONS and PRODUCTS.get(pid, {}).get("type") == 8]  # Ranking, Weapon
RANK_THRESHOLDS = [int(50 * n ** 1.8) for n in range(71)]
# Comm. Credits (the Info window's "Comm. Lvl" bar) are the emulator's own rule: a squad leader earns one for each
# enemy a member of the squad destroys. Grade n needs COMMAND_GRADES[n - 1] credits; grade 1 needs none.
COMMAND_GRADES = [0, 10, 30, 60, 100, 150, 250, 400, 600, 1000]
TUTORIAL_EVENT = 10100  # the help event the client adds when it plays the tutorial video (GetCharacterHelpLog)
# The client's own tips for new players (Language/HelpENG.xml): a small window the first time something happens, like
# a first death or opening the shop. Off until they were seen in the real game.
HELP_TIPS = os.environ.get("MW_HELP_TIPS") == "1"
MAX_HELP_EVENTS = 64  # HelpENG.xml has about 20


def help_events(log_):
    """The event ids in a help log a client sent ("10100|10101|"), or None if it is anything else. A log starting with
    | or holding || hangs the client that gets it back, so nothing but ids is ever kept."""
    if not re.fullmatch(r"(?:10[0-9]{3}\|){0,%d}" % MAX_HELP_EVENTS, log_):
        return None
    return list(dict.fromkeys(log_.split("|")[:-1]))


def help_log_for(cid):
    """The help log GetCharacterHelpLog sends (the log before this answer). At rank level 1 the client plays the
    tutorial video when the log lacks TUTORIAL_EVENT, so the event is saved then: the next answer has it."""
    seen = STORE.help_log(cid)
    if rank_for(STORE.stats(cid).get("honor", 0)) == 1:
        STORE.help_log(cid, seen=TUTORIAL_EVENT)
    return seen


def command_grade(credits):
    """The Comm. Lvl for these credits: 1 to len(COMMAND_GRADES). Never 0: the Info window reads the table row
    before the player's grade, so grade 0 with a table would read before its start."""
    return max(1, sum(1 for need in COMMAND_GRADES if credits >= need))


# Robot tab talents: id -> (robot flyweight, column 0 Battle / 1 Engineer / 2 Scout, row, rank needed, max level)
TALENTS = {1: (1311, 0, 0, 0, 3), 2: (1314, 0, 1, 5, 3), 3: (1301, 0, 2, 10, 3), 4: (1312, 1, 0, 0, 3),
           5: (1313, 2, 0, 0, 3), 6: (1315, 2, 1, 5, 3)}
TOP_ROWS, TOP_EVERY = 20, 60.0  # rows on a Ranking tab, seconds a sorted list is kept: every character is read to make one
CACHE_ACCOUNTS = 5000  # gate: accounts kept loaded after use; online ones always are
# Ranking periods, as the client numbers them: 1 Total, 2 Monthly, 3 Weekly, 4 Daily. Each of PERIOD_STATS is also
# counted per period in stats "<stat>_<period>", next to "at_<period>", the period it counts (server local time).
PERIOD_STATS = ("honor", "kills", "crystal", "deaths", "battle_time", "missions")
PERIODS = {2: "month", 3: "week", 4: "day"}


def by_period(stat):
    """True for a stat that is also counted per period: PERIOD_STATS and kills with one weapon, "weapon<id>"."""
    return stat in PERIOD_STATS or stat.startswith("weapon")


def period_now(name, now=None):
    """The current month, week (from Monday) or day as one number."""
    t = time.localtime(now)
    day = datetime.date(t.tm_year, t.tm_mon, t.tm_mday).toordinal()  # day 1, 0001-01-01, was a Monday
    return {"day": day, "week": (day - 1) // 7, "month": t.tm_year * 12 + t.tm_mon - 1}[name]


def today(stats, stat):
    """What was counted of a stat today (server local time)."""
    return stats.get(f"{stat}_day", 0) if stats.get("at_day") == period_now("day") else 0


# Daily missions: the client only shows what the server sends (the lobby's mission panel, a window at login, "Today
# Mission" in the Record window), so what they ask and pay is the emulator's own. The same three for everyone, new at
# midnight (server local time). Stat missions_day keeps which are paid, one bit each. Off until seen in the real game.
DAILY_MISSIONS = os.environ.get("MW_DAILY_MISSIONS") == "1"
MISSIONS = [  # stat, goal per day of the cycle, what one of the goal is in the stat, text, Crystal
    ("kills", (5, 10, 15, 20), 1, "Destroy {} robots", 300),
    ("battle_time", (15, 10, 30, 20, 10), 60, "Fight for {} minutes", 300),
    ("honor", (150, 100, 200), 1, "Earn {} honor in battle", 500),
]
MISSION_EVERYDAY = 1  # the client's mission type: "Daily", the only one the Record window counts
MISSION_OPEN, MISSION_DONE = 1, 3  # its states: 1 shows our own progress text, 3 "Completed"


def missions(day=None):
    """The missions of a day: [(id, stat, goal, unit, text, Crystal)]."""
    day = day or period_now("day")
    return [(f"{day}-{n}", stat, goals[day % len(goals)], unit, text.format(goals[day % len(goals)]), pay)
            for n, (stat, goals, unit, text, pay) in enumerate(MISSIONS)]


def mission_states(stats):
    """Today's missions for these stats: [(state, "3 / 10")]."""
    paid = int(today(stats, "missions"))
    return [(MISSION_DONE if paid >> n & 1 else MISSION_OPEN,
             f"{max(0, min(int(today(stats, stat) // unit), goal))} / {goal}")
            for n, (_, stat, goal, unit, _, _) in enumerate(missions())]


def mission_state_body(state, progress):
    """u8 state | with state 1 only: two strings the client puts together."""
    return struct.pack("<B", state) + (wstr(progress) + wstr("") if state == MISSION_OPEN else b"")


def missions_body(stats):
    """TaskListUpdate (20,20138), TaskListUpdateObserver 0x103ee7c0: u32 n | n x (str id | u8 type | str goal |
    str reward | state as above)."""
    rows = [wstr(mid) + struct.pack("<B", MISSION_EVERYDAY) + wstr(text) + wstr(f"{pay} Crystal")
            + mission_state_body(*state) for (mid, _, _, _, text, pay), state in zip(missions(), mission_states(stats))]
    return struct.pack("<I", len(rows)) + b"".join(rows)


def tell_missions(account, cid, before, after, paid):
    """Send a player what changed in its missions (gate): TaskStateChange (20,20139), 0x103eed00: u32 n | n x (str id |
    state). May be called with GAME_LOCK held, so like tell_session it takes no lock."""
    session = ONLINE.get(account)
    if not session or not session.character or session.character["id"] != cid:
        return
    rows = [wstr(m[0]) + mission_state_body(*new) for m, old, new in zip(missions(), before, after) if new != old]
    if rows and session.missions_day == period_now("day"):
        session.push(20, 20139, struct.pack("<I", len(rows)) + b"".join(rows))
    for text, pay in paid:
        session.chat_line(21200, "Server", f"Mission completed: {text}. You receive {pay} Crystal.")


TALENT_COST = 1  # talent points per level
TALENT_RESET_CRYSTAL, TALENT_RESET_WAIT = 1000, 86400  # price of forgetting talents, seconds before doing it again
LOG_KEEP = 100   # event log lines kept per character

# Medals: the client ships icons icon_medal_<id>.dds for ids 101xx..105xx (5 kinds x 3 grades); names and rules are
# ours. (stat, label, [(grade threshold), ...]); battle_time is in seconds; "rank" is the rank level.
MEDAL_KINDS = [
    ("kills", "Combat Medal", "Destroy {} enemy robots.", [10, 100, 1000]),
    ("honor", "Honor Medal", "Earn {} honor.", [100, 1000, 10000]),
    ("battle_time", "Service Medal", "Fight for {} hours.", [3600, 36000, 360000]),
    ("crystal", "Bounty Medal", "Earn {} crystal in battle.", [50, 500, 5000]),
    ("rank", "Veteran Medal", "Reach rank level {}.", [5, 15, 30]),
]
GRADES = ["I", "II", "III"]


# Badges: icons icon_badge_<id>_<grade>.dds ship for ids 20101..21101, grades 1..3. Names and rules are ours.
# The client puts "Bronze"/"Silver"/"Gold" straight in front of the name, hence the leading space.
# MW_BADGES=0 turns them off (empty lists).
BADGES_ENABLED = os.environ.get("MW_BADGES", "1") == "1"
BADGE_KINDS = [
    (20101, "kills", " Shooter", "Destroy {} enemy robots.", [5, 50, 500]),
    (20201, "deaths", " Iron Will", "Get back up {} times.", [5, 50, 500]),
    (20301, "battle_time", " Veteran", "Fight for {} hours.", [3600, 36000, 360000]),
    (20401, "items", " Collector", "Own {} items.", [1, 5, 20]),
    (20501, "talents", " Expert", "Learn {} talent levels.", [1, 3, 6]),
]


def badge_counts(cid):
    st = dict(STORE.stats(cid))
    st["items"] = len(STORE.items(cid))
    st["talents"] = sum(STORE.talents(cid).values())
    return st


def badges_earned(cid):
    """[(badge id, best grade)]"""
    st = badge_counts(cid)
    out = []
    for bid, stat, _n, _t, steps in BADGE_KINDS:
        grade = sum(1 for need in steps if st.get(stat, 0) >= need)
        if grade:
            out.append((bid, grade))
    return out


def medal_list():
    """[(medal id, name, description)] for every medal."""
    out = []
    for k, (stat, label, text, steps) in enumerate(MEDAL_KINDS, 1):
        for g, need in enumerate(steps, 1):
            shown = need // 3600 if stat == "battle_time" else need
            out.append((10000 + k * 100 + g, f"{label} {GRADES[g - 1]}", text.format(shown)))
    return out


def medals_earned(stats):
    """Medal ids a character has earned from its saved stats."""
    have = dict(stats, rank=rank_for(stats.get("honor", 0)))
    return [10000 + k * 100 + g for k, (stat, _l, _t, steps) in enumerate(MEDAL_KINDS, 1)
            for g, need in enumerate(steps, 1) if have.get(stat, 0) >= need]


def rank_for(exploit):
    return max(n for n, t in enumerate(RANK_THRESHOLDS) if t <= exploit)  # crystals and points for every character until there is an economy
DEFAULT_REPLY = True  # answer unknown requests with a generic empty success
DEFAULT_REPLY_SIZE = 128  # long enough for every fixed-size reply seen (TodayMilitary reads 10 x u32 = 40 bytes)
# Requests whose zeroed default reply crashes the client ("DataError!!!" from Game::Tick):
#   (14,14057) CGS_GetCharacterTodayMilitary -> CNewHallUI::SetTodayMilitary
DEFAULT_REPLY_SKIP = set() | {tuple(map(int, x.split(":"))) for x in os.environ.get("MW_SKIP", "").split(",") if x}


def load_event_names():
    """(catalog, type) -> client observer names, from tools/eventmap.txt (generated by tools/eventmap.py)."""
    names = {}
    try:
        for line in open(os.path.join(HERE, "tools", "eventmap.txt"), encoding="utf-8"):
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit():
                names[(int(parts[0]), int(parts[1]))] = parts[2].strip()
    except OSError:
        pass
    return names


EVENT_NAMES = load_event_names()
# UTF-8, and a console that can not show a character gets an escape: with the system code page (cp1252), a line with
# a Chinese name raised UnicodeEncodeError inside whatever handler was logging it
LOG = open(os.path.join(STATE_DIR, "loginserver.log"), "a", buffering=1, encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="backslashreplace")


def wstr(s):
    """String as the client reads it: 7-bit varint length (.NET BinaryWriter style) + UTF-8 bytes."""
    b = s.encode("utf-8")
    n, out = len(b), b""
    while True:
        out += bytes([(n & 0x7F) | (0x80 if n > 0x7F else 0)])
        n >>= 7
        if not n:
            return out + b


def read_wstr(b, off):
    """Read a str field; raises ValueError on a malformed or oversized length (input is untrusted)."""
    n = shift = 0
    while True:
        if off >= len(b) or shift > 28:
            raise ValueError("bad string length")
        c = b[off]; off += 1
        n |= (c & 0x7F) << shift; shift += 7
        if not c & 0x80:
            break
    if n > MAX_STR or off + n > len(b):
        raise ValueError(f"string length {n} out of range")
    return b[off:off + n].decode("utf-8", "replace"), off + n


class Store:
    """Accounts and their characters, saved to characters.db (gate only). Every character's id, account and name are
    in memory; the rest is loaded when its account is used, and dropped again a while after."""
    path = os.environ.get("MW_CHARACTERS_DB") or os.path.join(STATE_DIR, "characters.db")  # or mariadb:// (db.py)
    lock = threading.RLock()
    indexed = None  # the data the character id index was built from
    con = None
    index = {}  # character id -> account, for every character
    used = {}
    top_lock = threading.Lock()  # one ranking is made at a time, on its own connection

    def __init__(self):
        self.data = {"next_id": 1000, "accounts": {}}  # accounts: the loaded ones
        self.changed, self.lines = {}, []  # not saved yet: character id -> None (all of it) or the stats that
        # changed; event log lines
        self.done = {}  # gate: game server run -> its last report applied here (saved with the next batch)
        self.saved = {}  # the same, as far as characters.db has it
        self.used = collections.OrderedDict()  # loaded accounts, least recently used first
        self.names = {}
        self.skeletons = set()  # name_skeleton of every name: a new name may not look like a taken one
        self.broken = set()  # characters whose save failed on its own (logged once)
        self.unsure = []  # writes that failed but may be in the database: (character id, happened, act), see settle
        if ROLE in ("all", "gate"):
            self.con = db.open_characters(self.path)
            self.reader = db.reader(self.path)
            known = db.load_index(self.con)
            self.index = {cid: account for cid, (account, _) in known.items()}
            self.names = {name.lower(): cid for cid, (_, name) in known.items()}
            self.skeletons = {name_skeleton(name) for _, name in known.values()}
            self.data["next_id"] = db.next_id(self.con)
            self.log_id = db.next_log_id(self.con)  # the gate is the only writer, so it numbers the log lines
            self.saved = db.load_reports(self.con)
            self.done = dict(self.saved)
        self.tops = {}  # (stat, period) -> (time made, sorted rows)

    dirty = False
    log_id = 1  # the number the next event log line gets
    SAVE_INTERVAL = 5.0  # seconds; battle stats and log lines are written in batches
    REPORTS_KEEP = 30 * 86400  # seconds a game server run's last report number is remembered
    report_lock = threading.Lock()  # gate: a report and its number are applied together, and saved together

    def write(self, changed, lines):
        """Write these changes and log lines (call inside a transaction)."""
        for cid, keys in changed.items():
            account, c = self.lookup(cid)
            if c and keys is None:
                db.write_character(self.con, account, c)
            elif c:
                st = c.get("stats", {})
                db.write_stats(self.con, cid, {k: st[k] for k in keys if k in st})
        db.add_log_lines(self.con, lines, LOG_KEEP)

    def settle(self):
        """Ask the database about writes that failed without telling whether they went in: when the link to MariaDB
        drops during a COMMIT, the transaction may be there. act(True or False) then puts it right in memory. Before
        every save and every trade (call with the lock held); raises while the database is away."""
        while self.unsure:
            cid, happened, act = self.unsure[0]
            with self.con:
                db.wait_for_writes(self.con, cid)
                done = happened()
            del self.unsure[0]
            act(done)

    def find_out(self, cid, happened, act):
        """After a failed write (call with the lock held): settle it now, or with the next save if the database is
        away. Until then memory must hold the lesser of the two, so nothing can be spent twice. True if it is known
        that the write went in after all."""
        known = []
        self.unsure.append((cid, happened, lambda done: (known.append(done), act(done))))
        self.mark_dirty(cid, stats={"points", "money"})  # keeps the character loaded, and the save thread trying
        try:
            self.settle()
        except db.Error as e:
            log(f"store: character {cid}: not known yet whether the last write went in: {e!r}")
        return known == [True]

    def save(self):
        """Write what changed now (call with the lock held): all in one transaction. If that fails, each character
        (with its log lines) is tried in its own, so one bad row cannot stop everyone's saves; what still fails waits
        for the next save and is logged once. A failed save raises only when nothing could be written."""
        self.settle()
        reports = {b: n for b, n in self.done.items() if self.saved.get(b) != n}
        try:
            with self.con:
                self.write(self.changed, self.lines)
                db.write_reports(self.con, reports, int(time.time()), self.REPORTS_KEEP)
            self.changed, self.lines = {}, []
        except Exception as e:  # a database error, or a value the driver refuses: try each character alone
            log(f"store: batch save failed ({e!r}); saving one character at a time")
            changed, lines, saved = self.changed, self.lines, 0
            self.changed, self.lines = {}, []
            for cid in set(changed) | {line[0] for line in lines}:
                mine = [line for line in lines if line[0] == cid]
                if self.lookup(cid)[1] is None:  # gone (or never was): its lines can never be saved
                    log(f"store: dropped {len(mine)} log lines of unknown character {cid}")
                    continue
                part = {cid: changed[cid]} if cid in changed else {}
                try:
                    with self.con:
                        self.write(part, mine)
                    saved += 1
                    self.broken.discard(cid)
                except Exception as err:
                    self.changed.update(part)
                    self.lines += mine[-LOG_KEEP:]  # a character that keeps failing holds only its newest lines
                    if cid not in self.broken:
                        self.broken.add(cid)
                        log(f"store: character {cid} not saved, kept for the next save: {err!r}")
            if not saved and (self.changed or self.lines):
                raise  # nothing went in (the database is away): keep everything, try again later
            with self.con:
                db.write_reports(self.con, reports, int(time.time()), self.REPORTS_KEEP)
        self.saved = dict(self.done)
        self.dirty = bool(self.changed or self.lines)

    def save_now(self):
        """Write what changed at once (call with the lock held). If the database is away the change stays in memory,
        and the save thread tries again: the player has it either way."""
        try:
            self.save()
        except Exception as e:  # as in flush_loop
            log(f"store: save failed, trying again later: {e!r}")

    def mark_dirty(self, cid, line=None, stats=None):
        """Save later (call with the lock held): for frequent, low-value changes like kills and log lines. With
        stats, only those stats changed, and only they are written (unless something else is waiting too)."""
        if line:
            self.lines.append((cid, *line, self.log_id))
            self.log_id += 1
        elif stats is None or (cid in self.changed and self.changed[cid] is None):
            self.changed[cid] = None
        else:
            self.changed.setdefault(cid, set()).update(stats)
        self.dirty = True

    def flush(self):
        with self.report_lock, self.lock:
            if self.dirty:
                self.save()
            if DIVISIONS.late:
                DIVISIONS.catch_up()

    def flush_loop(self):
        while True:
            time.sleep(self.SAVE_INTERVAL)
            try:
                self.flush()
            except Exception as e:  # never let the save thread die: log it and try again next time
                log(f"store: save failed: {e!r}")
            for g in list(LINKS) if ROLE == "gate" else ():
                if getattr(g, "boot", None) in self.saved:  # the game server can forget what is on disk
                    g.send("saved", seq=self.saved[g.boot])

    def new_report(self, boot, seq):
        """gate: True the first time a game server's report arrives (call with report_lock held). A game server
        sends its reports again after a lost link, until it hears they are saved."""
        if seq <= self.done.get(boot, 0):
            return False
        self.done[boot] = seq
        with self.lock:
            self.dirty = True
        return True

    def characters(self, account):
        with self.lock:
            self.load(account)
            return self.data["accounts"].get(account, [])

    def load(self, account):
        """Have the account's characters in memory (call with the lock held)."""
        if self.con is None:
            return
        if account in self.used:
            self.used.move_to_end(account)
            return
        if account not in self.data["accounts"]:
            self.data["accounts"][account] = db.load_account(self.con, account)
            self.lookup(None)  # the id index is up to date before it is added to
            self.ids.update((c["id"], (account, c)) for c in self.data["accounts"][account])
        self.used[account] = None
        self.unload()

    def unload(self):
        """Drop the least recently used accounts past CACHE_ACCOUNTS that are not online and have nothing unsaved
        (call with the lock held)."""
        extra = len(self.used) - CACHE_ACCOUNTS
        if extra <= 0:
            return
        busy = set(ONLINE) | {a for g in list(LINKS) for a in g.accounts}
        busy |= {self.index.get(cid) for cid in self.changed}
        for account in list(itertools.islice(self.used, extra + 100)):
            if extra <= 0:
                break
            if account in busy:
                self.used.move_to_end(account)
                continue
            for c in self.data["accounts"].pop(account, []):
                self.ids.pop(c["id"], None)
            del self.used[account]
            extra -= 1

    def create(self, account, name, **fields):
        """The new character's id, or None if the name was taken."""
        with self.lock:
            if self.name_taken(name):
                return None
            self.load(account)
            cid = self.data["next_id"]; self.data["next_id"] += 1
            self.names[name.lower()] = cid
            self.skeletons.add(name_skeleton(name))
            if self.con is not None:
                self.index[cid] = account
            c = dict(id=cid, name=name, **fields)
            self.data["accounts"].setdefault(account, []).append(c)
            self.lookup(None)
            self.ids[cid] = (account, c)
            self.mark_dirty(cid)
            self.save_now()
            return cid

    def lookup(self, cid):
        """(account, character) for a character id, or (None, None). Loads the account if needed."""
        with self.lock:
            if self.indexed is not self.data:
                self.ids = {c["id"]: (a, c) for a, chars in self.data["accounts"].items() for c in chars}
                self.indexed = self.data
                if self.con is not None:
                    self.used = collections.OrderedDict.fromkeys(self.data["accounts"])
            found = self.ids.get(cid)
            if found is None and cid in self.index:
                self.load(self.index[cid])
                found = self.ids.get(cid)
            elif found is not None and found[0] in self.used:
                self.used.move_to_end(found[0])
            return found or (None, None)

    def by_id(self, cid):
        return self.lookup(cid)[1]

    def account_of(self, cid):
        return self.lookup(cid)[0]

    def add_stats(self, cid, **deltas):
        """Add to a character's saved battle stats (kills, deaths, honor, crystal, battle_time, money)."""
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return
            st = c.setdefault("stats", {})
            touched = set(deltas)
            before = mission_states(st) if DAILY_MISSIONS else None
            for k, v in deltas.items():
                st[k] = st.get(k, START_MONEY if k == "money" else START_POINTS if k == "points" else 0) + v
            counted = [k for k, v in deltas.items() if v and by_period(k)]
            for p in PERIODS.values() if counted else ():
                now = period_now(p)
                if st.get(f"at_{p}") != now:  # a new day, week or month: start again
                    st[f"at_{p}"] = now
                    touched.add(f"at_{p}")
                    for k in list(st):  # zeroed, not removed: saving only writes the stats that are there
                        base, _, end = k.rpartition("_")
                        if end == p and by_period(base):
                            st[k] = 0
                            touched.add(k)
                for k in counted:
                    st[f"{k}_{p}"] = st.get(f"{k}_{p}", 0) + deltas[k]
                    touched.add(f"{k}_{p}")
            paid = self.pay_missions(cid, st, touched) if DAILY_MISSIONS and counted else []
            self.mark_dirty(cid, stats=touched)
            changed = DAILY_MISSIONS and counted and self.pays_missions
            after = mission_states(st) if changed else None
        if changed and after != before:
            tell_missions(self.account_of(cid), cid, before, after, paid)

    pays_missions = True  # not on a game server: the gate gets the same stats from it

    def pay_missions(self, cid, st, touched):
        """Pay the missions these stats just finished (call with the lock held): [(text, Crystal)]. The mark that one is
        paid is saved together with the Crystal and the stats that finished it."""
        paid = []
        for n, (_, stat, goal, unit, text, pay) in enumerate(missions() if self.pays_missions else ()):
            marks = int(today(st, "missions"))
            if today(st, stat) >= goal * unit and not marks >> n & 1:
                st["missions_day"] = marks | 1 << n
                st["money"] = st.get("money", START_MONEY) + pay
                touched |= {"missions_day", "money"}
                self.add_log(cid, f"Mission completed: {text} (+{pay} crystal)")
                paid.append((text, pay))
        return paid

    def buy(self, cid, item, field, price, to=None):
        """Charge price from stats[field] and add item (or a list of items) to the character's items, or to those of
        character `to` (a gift). False if not enough."""
        with self.lock:
            c = self.by_id(cid)
            owner = c if to is None else self.by_id(to)
            if not c or not owner:
                return False
            st = c.setdefault("stats", {})
            have = st.get(field, START_MONEY if field == "money" else START_POINTS)
            if price < 0 or have < price:
                return False
            st[field] = have - price
            owner.setdefault("items", []).extend(item if isinstance(item, list) else [item])
            self.mark_dirty(cid)
            if to is not None:
                self.mark_dirty(to)
            self.save_now()
            return True

    def activate(self, cid, n):
        """Activate the character's n-th item (1-based): its rental time starts now."""
        with self.lock:
            items = (self.by_id(cid) or {}).get("items", [])
            if not 1 <= n <= len(items) or items[n - 1].get("active"):
                return False
            it = items[n - 1]
            it["active"] = True
            days = it.get("days", 0)
            it["expires"] = 0 if days == 0 else int(time.time()) + days * 86400
            self.mark_dirty(cid)
            self.save_now()
            return True

    def expired(self, cid):
        """Item ids of the character's activated items whose time ran out."""
        now = int(time.time())
        return [it["item"] for it in self.items(cid) if it.get("active") and 0 < it.get("expires", 0) <= now]

    def set_in_use(self, cid, item_id, slot):
        """Put an active item with this item id into in-use slot (1-based), or take it out with slot 0. The client
        names items by item id, so with several of one item the one already in use moves, else a free one goes in."""
        with self.lock:
            now = int(time.time())
            mine = (self.by_id(cid) or {}).get("items", [])
            items = [it for it in mine if it["item"] == item_id
                     and it.get("active") and (it.get("expires", 0) == 0 or it["expires"] > now)]
            used = [it for it in items if it.get("equipped")]
            if slot == 0:
                if not used:
                    return False
                used[0].pop("equipped")
            else:
                if not 1 <= slot <= IN_USE_SLOTS or not items:
                    return False
                for it in mine:
                    if it.get("equipped") == slot:
                        it.pop("equipped")
                (used or items)[0]["equipped"] = slot
            self.mark_dirty(cid)  # in the next batch: a player can move items around as fast as they like
            return True

    def learn_talent(self, cid, tid, maxlvl):
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return False
            t = c.setdefault("talents", {})
            if t.get(str(tid), 0) >= maxlvl:
                return False
            t[str(tid)] = t.get(str(tid), 0) + 1
            c["robot"] = TALENTS[tid][0]  # fight in the robot just learned
            self.mark_dirty(cid)
            self.save_now()
            return True

    def top(self, stat, period=None):
        """[(character id, name, honor, value)], best first. Sorting reads every character from characters.db, so a
        list is kept a while. With a period ("day", "week", "month") only what was earned in the current one counts,
        and a character with nothing then is left out; so is one with no kills with a weapon ("weapon<id>")."""
        made, rows = self.tops.get((stat, period), (0.0, []))
        if time.time() - made < TOP_EVERY or self.con is None:
            return rows
        with self.top_lock:
            made, rows = self.tops.get((stat, period), (0.0, []))
            now = time.time()
            if now - made < TOP_EVERY:  # made while this one waited
                return rows
            self.flush()  # what is still waiting for the next batch counts too
            rows = db.ranking(self.reader, stat, START_MONEY if stat == "money" else 0,
                              counter=period and f"{stat}_{period}", current=period and period_now(period),
                              everyone=not period and not stat.startswith("weapon"))
            rows = [(cid, name, honor, int(value)) for cid, name, honor, value in rows]
            rows.sort(key=lambda r: (-r[3], r[0]))
            self.tops[(stat, period)] = (now, rows)
            return rows

    def pay(self, cid, amount):
        """Take amount Crystal from the character, saved at once. False if it has not that much."""
        with self.lock:
            c = self.by_id(cid)
            if not c or amount < 0:
                return False
            st = c.setdefault("stats", {})
            have = st.get("money", START_MONEY)
            if have < amount:
                return False
            st["money"] = have - amount
            self.mark_dirty(cid, stats={"money"})
            self.save_now()
            return True

    def reset_talents(self, cid):
        """Forget all talents for crystal. 0, or the client's error code. The client checks the price and the wait too,
        but it must not be trusted."""
        with self.lock:
            c = self.by_id(cid)
            st = c.setdefault("stats", {})
            if not c.get("talents"):
                return 14005  # "Do not have enough talent points."
            if time.time() < st.get("talent_reset", 0) + TALENT_RESET_WAIT:
                return 14003  # "Time interval too short to clear the talent points."
            if st.get("money", START_MONEY) < TALENT_RESET_CRYSTAL:
                return 24010  # "Crystal of your balance is insufficient to buy."
            st["money"] = st.get("money", START_MONEY) - TALENT_RESET_CRYSTAL
            st["talent_reset"] = int(time.time())
            c["talents"] = {}
            c.pop("robot", None)
            self.mark_dirty(cid)
            self.save_now()
            return 0

    def add_log(self, cid, text, kind=0):
        """Append a line to the character's event log (Info window, Event Log tab); keeps the newest LOG_KEEP."""
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return
            log_ = c.setdefault("log", [])
            line = [int(time.time()), kind, text]
            log_.append(line)
            del log_[:-LOG_KEEP]
            self.mark_dirty(cid, line)

    def event_log(self, cid):
        return list((self.by_id(cid) or {}).get("log", []))

    def talents(self, cid):
        return {int(k): v for k, v in (self.by_id(cid) or {}).get("talents", {}).items()}

    def items(self, cid):
        return list((self.by_id(cid) or {}).get("items", []))

    def stats(self, cid):
        st = dict((self.by_id(cid) or {}).get("stats", {}))
        st.setdefault("money", START_MONEY)
        st.setdefault("points", START_POINTS)
        return st

    def name_taken(self, name):
        """Taken, or looks like a taken name (name_skeleton)."""
        return name.lower() in self.names or name_skeleton(name) in self.skeletons

    def id_of_name(self, name):
        return self.names.get(name.lower())

    def muted_until(self, cid):
        """Time a character's chat mute ends, 0 if not muted (kept in its texts as "mute")."""
        until = float((self.by_id(cid) or {}).get("texts", {}).get("mute", 0) or 0)
        return until if until > time.time() else 0

    def set_mute(self, name, until):
        """Mute a character by name until a time (0 = unmute). Its id, or None if there is no such character."""
        with self.lock:
            cid = self.id_of_name(name)
            c = self.by_id(cid) if cid is not None else None
            if not c:
                return None
            texts = c.setdefault("texts", {})
            if until:
                texts["mute"] = str(int(until))
            else:
                texts.pop("mute", None)
            self.mark_dirty(cid)
            return cid

    def help_log(self, cid, seen=None):
        """The help events a character has seen ("10100|10101|"), kept in its texts as "help". With seen, that event
        is added first (once)."""
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return ""
            texts = c.setdefault("texts", {})
            log_ = texts.get("help", "")
            if seen is not None and str(seen) not in log_.split("|"):
                texts["help"] = log_ = log_ + f"{seen}|"
                self.mark_dirty(cid)
            return log_

    def save_help_log(self, cid, events):
        """Add events (id strings) to the help log; none empties it. Added, not replaced: the client's own copy can
        miss one, as it asks for the log again after each save and an older answer may come after a new event."""
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return False
            texts = c.setdefault("texts", {})
            old = texts.get("help", "")
            new = list(dict.fromkeys(old.split("|")[:-1] + events))[:MAX_HELP_EVENTS] if events else []
            new = "".join(e + "|" for e in new)
            if new != old:
                if new:
                    texts["help"] = new
                else:
                    texts.pop("help")
                self.mark_dirty(cid)
            return True

    def contacts(self, cid, kind):
        """Character ids on a friend ("friends") or block ("blocked") list."""
        return list((self.by_id(cid) or {}).get(kind, []))

    def suites(self, cid):
        """{preset id: text} of a character's saved loadout presets (Robot Roof, Quick Suite)."""
        texts = (self.by_id(cid) or {}).get("texts", {})
        return {int(k[6:]): v for k, v in texts.items() if k.startswith("suite:")}

    def save_suite(self, cid, sid, text):
        """Keep a loadout preset. False if the character already has MAX_SUITES others."""
        with self.lock:
            c = self.by_id(cid)
            if not c:
                return False
            texts = c.setdefault("texts", {})
            key = f"suite:{sid}"
            if key not in texts and sum(k.startswith("suite:") for k in texts) >= MAX_SUITES:
                return False
            texts[key] = text
            self.mark_dirty(cid)  # in the next batch, like set_in_use
            return True

    def set_contact(self, cid, kind, other, on):
        """Add or remove a list entry. False if the list is full."""
        with self.lock:
            ids = self.by_id(cid).setdefault(kind, [])
            if on and other not in ids:
                if len(ids) >= MAX_CONTACTS:
                    return False
                ids.append(other)
            elif not on and other in ids:
                ids.remove(other)
            self.mark_dirty(cid)
            self.save_now()
            return True

    def find(self, account, cid):
        return next((c for c in self.characters(account) if c["id"] == cid), None)


STORE = Store()
import atexit  # noqa: E402
atexit.register(STORE.flush)

# Divisions: the client's Team (GroupManager), named "Division" in Language/ENG.xml. A player makes one in the hall's
# Division window, others of the same nation apply from its list and the leader agrees or refuses. "Troop" in the
# client's texts is the Corp, a bigger group not made yet. Error codes are the client's (Language/ErrorInfoENG.xml).
DIVISION_LIMIT = min(max(int(os.environ.get("MW_DIVISION_LIMIT", "30") or 30), 2), 200)  # members a new one may have
DIVISION_NAME_RE = re.compile(r"[^\W]+(?: [^\W]+)*")  # letters, digits and _, single spaces between words
DIVISION_NAME_LEN, DIVISION_SHORT_LEN = (6, 16), (2, 4)  # the English client asks for 6-16 and exactly 4
DIVISION_PRICE = 100  # Crystal to make one ("Need to pay 100 Crystals." in the client's window)
D_APPLIED, D_ACCEPTED, D_REFUSED, D_MEMBER = 0, 1, 2, 3  # a character's row: an application in its states, or member
ERR_DIVISION_TAKEN, ERR_NO_DIVISION, ERR_NO_APPLICATION = 15001, 15003, 15014
ERR_DIVISION_FULL, ERR_NOT_YOUR_DIVISION, ERR_IN_DIVISION = 15020, 15027, 15061
ERR_DIVISION_NATION, ERR_ALREADY_APPLIED, ERR_LEADER_STAYS = 15039, 15040, 15047
ERR_DIVISION_NAME_LEN, ERR_DIVISION_SHORT_LEN, ERR_NOT_LEADER = 15056, 15057, 15060
ERR_DIVISION_NAME, ERR_DIVISION_NAME_WORD, ERR_DIVISION_SHORT_WORD = 15065, 15068, 15069
ERR_NO_CHARACTER, ERR_THEY_ARE_IN_DIVISION, ERR_ALREADY_INVITED, ERR_NO_INVITE = 15004, 15032, 15050, 15051
# Invites the leader sends are kept in memory only (a restart forgets them), each for INVITE_TTL seconds; a player
# holds at most INVITES_KEPT of them, the oldest dropped first.
INVITE_TTL, INVITES_KEPT = 24 * 3600, 20
# Division chat: the hall's Division Channel sends (21,21004) channel 2, and lines of type 21201 show in it, labelled
# CHATMESSAGEUI_TEAM, "[Team]" in English (real client 2026-11-17; 21202 is "[Division]" = the battle squad, not this).
DIVISION_CHAT = 21201
# Members give the division Crystal (at least DONATE_MIN at a time); the leader spends it on DIVISION_STEP more member
# places for DIVISION_STEP_CRYSTAL, up to DIVISION_MAX (the client's own limit).
DONATE_MIN, DIVISION_STEP, DIVISION_MAX = 100, 20, 500
DIVISION_STEP_CRYSTAL = min(max(int(os.environ.get("MW_DIVISION_STEP_CRYSTAL", "10000") or 10000), 0), 10 ** 9)
ERR_DIVISION_POOR, ERR_DONATION, ERR_NO_PRICE, ERR_CRYSTAL = 15062, 15063, 15064, 24010
CRYSTAL_MAX = 2 ** 31 - 1  # the client shows Crystal as a signed 32-bit number
# Titles (13,13015 / 13017 / 13018), the DUTYTYPE_<n> texts: kind 3 is a division. The leader is C.O. (2); it
# appoints members as D.C.O. (6), Personnel Officer (4) or Staff Officer (7), at most TITLE_LIMITS of each (sent in
# the division info, they turn the appoint window's buttons off when full). The friend list offers "Invite" to 2, 4, 6.
DIVISION_KIND, TITLE_CO = 3, 2
TITLE_LIMITS = {6: 1, 4: 2, 7: 3}
INVITE_TITLES = {TITLE_CO, 4, 6}
ERR_HAS_TITLE, ERR_NO_TITLE, ERR_NO_TITLE_ROW, ERR_TITLES_FULL = 13006, 13007, 13008, 15020


def division_name_error(name, short):
    """0 when a division may take this name and short name (the "[tag]" before members' names), else an error code."""
    for text, (lo, hi), length_error, word_error in ((name, DIVISION_NAME_LEN, ERR_DIVISION_NAME_LEN, ERR_DIVISION_NAME_WORD),
                                                    (short, DIVISION_SHORT_LEN, ERR_DIVISION_SHORT_LEN, ERR_DIVISION_SHORT_WORD)):
        if not lo <= len(text) <= hi:
            return length_error
        if (not DIVISION_NAME_RE.fullmatch(text) or unicodedata.normalize("NFKC", text) != text
                or (not text.isascii() and any(c.isascii() and c.isalpha() for c in text))
                or any(c in BLANK_LETTERS for c in text) or not any(c.isalnum() for c in text)):
            return ERR_DIVISION_NAME
        if any(w in RESERVED_NAMES for n in (text.casefold(), name_skeleton(text)) for w in re.split(r"[\d_ ]+", n)):
            return word_error
    return 0


class Divisions:
    """Every division and member or application row, in memory on the gate (they are few) and written to
    characters.db at once when one changes (rarely). Uses STORE.lock."""

    def __init__(self, con):
        self.con = con
        self.by_id, self.rows = db.load_divisions(con) if con is not None else ({}, {})
        self.taken = {name_skeleton(d[k]) for d in self.by_id.values() for k in ("name", "short")}
        self.invites = {}  # invited character id -> {division id: (inviter id, time sent)}
        self.late = set()  # ("division" | "member", id) whose row could not be written yet

    def write(self, *changes):
        """Save (fn, args...) changes in one transaction (call with the lock held)."""
        if self.con is None:
            return
        try:
            if self.late:  # those first: a new division can have the number or name of one that is gone
                self.note_late(changes)
                return self.catch_up()
            with self.con:
                for fn, *args in changes:
                    fn(self.con, *args)
        except db.Error as e:
            log(f"divisions: save failed, trying again later: {e!r}")
            self.note_late(changes)

    def note_late(self, changes):
        for fn, x, *_ in changes:
            self.late.add(("member", x) if fn is db.write_division_member else
                          ("division", x["id"] if fn is db.write_division else x))

    def catch_up(self):
        """Write the rows that could not be written, as they are now (call with the lock held; raises if it can not
        be done). A division that is gone goes first: a newer one may have
        its name or its number."""
        with self.con:
            for did in sorted(n for kind, n in self.late if kind == "division"):
                if did not in self.by_id or db.division_name(self.con, did) != self.by_id[did]["name"]:
                    db.delete_division(self.con, did)
            for did in sorted(n for kind, n in self.late if kind == "division" and n in self.by_id):
                db.write_division(self.con, self.by_id[did])
            for cid in sorted(n for kind, n in self.late if kind == "member"):
                db.write_division_member(self.con, cid, self.rows.get(cid))
        log(f"divisions: {len(self.late)} late rows saved")
        self.late.clear()

    def of(self, cid):
        """The id of the character's division, 0 for none."""
        row = self.rows.get(cid)
        return row[0] if row and row[1] == D_MEMBER and row[0] in self.by_id else 0

    def get(self, did):
        return self.by_id.get(did)

    def members(self, did):
        """Member ids, the leader first, then by time joined."""
        d = self.by_id.get(did)
        ids = sorted((r[2], cid) for cid, r in self.rows.items() if r[0] == did and r[1] == D_MEMBER)
        return sorted((cid for _, cid in ids), key=lambda cid: cid != d["leader"]) if d else []

    def applicants(self, did):
        """[(character id, time applied)] still waiting for the leader, oldest first."""
        return sorted(((cid, r[2]) for cid, r in self.rows.items() if r[0] == did and r[1] == D_APPLIED),
                      key=lambda x: x[1])

    def create(self, cid, name, short, nation, now):
        """(new division id, 0) or (None, error code). The creator becomes its leader and first member."""
        with STORE.lock:
            if self.of(cid):
                return None, ERR_IN_DIVISION
            error = division_name_error(name, short)
            if error:
                return None, error
            if name_skeleton(name) in self.taken or name_skeleton(short) in self.taken:
                return None, ERR_DIVISION_TAKEN
            if not STORE.pay(cid, DIVISION_PRICE):
                return None, ERR_CRYSTAL
            did = max(self.by_id, default=0) + 1
            d = dict(id=did, name=name, short=short, leader=cid, nation=nation, created=int(now), money=0, points=0,
                     limit=DIVISION_LIMIT)
            self.by_id[did] = d
            self.rows[cid] = [did, D_MEMBER, int(now), 0, 0]
            self.taken |= {name_skeleton(name), name_skeleton(short)}
            self.write((db.write_division, d), (db.write_division_member, cid, self.rows[cid]))
            return did, 0

    def apply(self, cid, did, nation, now):
        with STORE.lock:
            d = self.by_id.get(did)
            row = self.rows.get(cid)
            if not d:
                return ERR_NO_DIVISION
            if self.of(cid):
                return ERR_IN_DIVISION
            if d["nation"] != nation:
                return ERR_DIVISION_NATION
            if row and row[1] in (D_APPLIED, D_ACCEPTED):
                return ERR_ALREADY_APPLIED
            self.rows[cid] = [did, D_APPLIED, int(now), 0, 0]
            self.write((db.write_division_member, cid, self.rows[cid]))
            return 0

    def application(self, cid):
        """The character's [division id, state, time] if it has applied somewhere, else None."""
        row = self.rows.get(cid)
        return row if row and row[1] != D_MEMBER and row[0] in self.by_id else None

    def withdraw(self, cid):
        """Forget the character's application, whatever its state."""
        with STORE.lock:
            row = self.rows.get(cid)
            if row and row[1] != D_MEMBER:
                del self.rows[cid]
                self.write((db.write_division_member, cid, None))

    def join(self, cid, did, now):
        """Make an applicant a member (call with the lock held). 0 or an error code."""
        d = self.by_id[did]
        if len(self.members(did)) >= d["limit"]:
            return ERR_DIVISION_FULL
        self.rows[cid] = [did, D_MEMBER, int(now), 0, 0]
        self.write((db.write_division_member, cid, self.rows[cid]))
        return 0

    def answer(self, leader, applicant, agree, now):
        """The leader takes (joins at once) or refuses an application. 0 or an error code."""
        with STORE.lock:
            did = self.of(leader)
            row = self.rows.get(applicant)
            if not did or self.by_id[did]["leader"] != leader:
                return ERR_NOT_LEADER
            if not row or row[0] != did or row[1] != D_APPLIED:
                return ERR_NO_APPLICATION
            if agree:
                return self.join(applicant, did, now)
            row[1] = D_REFUSED
            self.write((db.write_division_member, applicant, row))
            return 0

    def confirm(self, cid, now):
        """An accepted applicant joins. (division id, 0) or (None, error code)."""
        with STORE.lock:
            row = self.application(cid)
            if not row or row[1] != D_ACCEPTED:
                return None, ERR_NO_APPLICATION
            error = self.join(cid, row[0], now)
            return (None, error) if error else (row[0], 0)

    def donate(self, cid, amount):
        """A member gives the division Crystal from its own. 0 or an error code."""
        with STORE.lock:
            did = self.of(cid)
            if not did:
                return ERR_NOT_YOUR_DIVISION
            d = self.by_id[did]
            if amount < DONATE_MIN or d["money"] + amount > CRYSTAL_MAX:
                return ERR_DONATION
            if not STORE.pay(cid, amount):
                return ERR_CRYSTAL
            d["money"] += amount
            row = self.rows[cid]
            row[3] += amount
            self.write((db.write_division, d), (db.write_division_member, cid, row))
            return 0

    def donated(self, cid):
        """Crystal the character gave its division since it joined."""
        row = self.rows.get(cid)
        return row[3] if row and row[1] == D_MEMBER else 0

    def title(self, cid):
        """The character's title in its division: TITLE_CO for the leader, 0 (Recruit) for none."""
        did = self.of(cid)
        return 0 if not did else TITLE_CO if self.by_id[did]["leader"] == cid else self.rows[cid][4]

    def titles(self, did):
        """[(character id, title)] of a division's members who have one, the leader first."""
        return [(cid, t) for cid in self.members(did) for t in [self.title(cid)] if t]

    def set_title(self, leader, cid, title):
        """The leader appoints a member who has no title yet. 0 or an error code."""
        with STORE.lock:
            did = self.of(leader)
            if not did or self.by_id[did]["leader"] != leader:
                return ERR_NOT_LEADER
            if self.of(cid) != did or cid == leader:
                return ERR_NOT_YOUR_DIVISION
            if title not in TITLE_LIMITS:
                return ERR_NO_TITLE
            if self.rows[cid][4]:
                return ERR_HAS_TITLE
            if sum(t == title for _, t in self.titles(did)) >= TITLE_LIMITS[title]:
                return ERR_TITLES_FULL
            self.rows[cid][4] = title
            self.write((db.write_division_member, cid, self.rows[cid]))
            return 0

    def give_title(self, cid, title):
        """Admin: set a member's title (0 takes it away), whoever leads. 0 or an error code."""
        with STORE.lock:
            did = self.of(cid)
            if not did:
                return ERR_NOT_YOUR_DIVISION
            if self.by_id[did]["leader"] == cid or (title and title not in TITLE_LIMITS):
                return ERR_NO_TITLE
            if title and title != self.rows[cid][4] and (
                    sum(t == title for _, t in self.titles(did)) >= TITLE_LIMITS[title]):
                return ERR_TITLES_FULL
            self.rows[cid][4] = title
            self.write((db.write_division_member, cid, self.rows[cid]))
            return 0

    def remove_title(self, me, cid):
        """The leader takes a member's title away, or a member gives up its own. 0 or an error code."""
        with STORE.lock:
            did = self.of(me)
            if not did or (me != cid and self.by_id[did]["leader"] != me):
                return ERR_NOT_LEADER
            if self.of(cid) != did or self.by_id[did]["leader"] == cid or not self.rows[cid][4]:
                return ERR_NO_TITLE_ROW
            self.rows[cid][4] = 0
            self.write((db.write_division_member, cid, self.rows[cid]))
            return 0

    def upgrade(self, leader, add):
        """The leader buys DIVISION_STEP more member places with the division's Crystal. 0 or an error code."""
        with STORE.lock:
            did = self.of(leader)
            d = self.by_id.get(did)
            if not d or d["leader"] != leader:
                return ERR_NOT_LEADER
            if add != DIVISION_STEP or d["limit"] + add > DIVISION_MAX:
                return ERR_NO_PRICE
            if d["money"] < DIVISION_STEP_CRYSTAL:
                return ERR_DIVISION_POOR
            d["money"] -= DIVISION_STEP_CRYSTAL
            d["limit"] += add
            self.write((db.write_division, d))
            return 0

    def invite(self, leader, cid, nation, now):
        """The leader (or a D.C.O. or Personnel Officer) invites a character of its nation who is in no division. 0 or
        an error code."""
        with STORE.lock:
            did = self.of(leader)
            d = self.by_id.get(did)
            if not d or self.title(leader) not in INVITE_TITLES:
                return ERR_NOT_LEADER
            if not STORE.by_id(cid):
                return ERR_NO_CHARACTER
            if self.of(cid):
                return ERR_THEY_ARE_IN_DIVISION
            if d["nation"] != nation:
                return ERR_DIVISION_NATION
            if len(self.members(did)) >= d["limit"]:
                return ERR_DIVISION_FULL
            held = self.invites.setdefault(cid, {})
            if did in held and held[did][1] + INVITE_TTL > now:
                return ERR_ALREADY_INVITED
            held[did] = (leader, int(now))
            for old in sorted(held, key=lambda k: held[k][1])[:-INVITES_KEPT]:
                del held[old]
            return 0

    def invites_for(self, cid, now):
        """[(division id, inviter id)] a character may still take, oldest first; old ones are forgotten."""
        with STORE.lock:
            held = self.invites.get(cid, {})
            for did in [k for k, (_, t) in held.items() if t + INVITE_TTL <= now or k not in self.by_id]:
                del held[did]
            if not held:
                self.invites.pop(cid, None)
            return [(did, who) for did, (who, t) in sorted(held.items(), key=lambda x: x[1][1])]

    def answer_invite(self, cid, did, agree, now):
        """The invited character joins or says no. (inviter id, 0) or (None, error code). Joining forgets its other
        invites, and replaces any application of its own."""
        if not any(k == did for k, _ in self.invites_for(cid, now)):
            return None, ERR_NO_INVITE
        with STORE.lock:
            held = self.invites.get(cid, {})
            if did not in held:  # taken by another answer meanwhile
                return None, ERR_NO_INVITE
            inviter = held[did][0]
            if not agree:
                del held[did]
                return inviter, 0
            if self.of(cid):
                return None, ERR_IN_DIVISION
            error = self.join(cid, did, now)
            if error:
                return None, error
            self.invites.pop(cid, None)
            return inviter, 0

    def leave(self, cid):
        with STORE.lock:
            did = self.of(cid)
            if not did:
                return ERR_NOT_YOUR_DIVISION
            if self.by_id[did]["leader"] == cid:
                return ERR_LEADER_STAYS  # the leader dismisses it instead
            del self.rows[cid]
            self.write((db.write_division_member, cid, None))
            return 0

    def kick(self, leader, cid):
        with STORE.lock:
            did = self.of(leader)
            if not did or self.by_id[did]["leader"] != leader or cid == leader:
                return ERR_NOT_LEADER
            if self.of(cid) != did:
                return ERR_NOT_YOUR_DIVISION
            del self.rows[cid]
            self.write((db.write_division_member, cid, None))
            return 0

    def dismiss(self, leader):
        """(the members it had, 0) or (None, error code). Applications to it go too."""
        with STORE.lock:
            did = self.of(leader)
            d = self.by_id.get(did)
            if not d or d["leader"] != leader:
                return None, ERR_NOT_LEADER
            members = self.members(did)
            for cid in [cid for cid, r in self.rows.items() if r[0] == did]:
                del self.rows[cid]
            for held in self.invites.values():  # a new division could get the same id
                held.pop(did, None)
            del self.by_id[did]
            self.taken -= {name_skeleton(d["name"]), name_skeleton(d["short"])}
            self.write((db.delete_division, did))
            return members, 0

    def listed(self, nation):
        """Divisions of a nation, the biggest first."""
        with STORE.lock:
            found = [d for d in self.by_id.values() if d["nation"] == nation]
            return sorted(found, key=lambda d: (-len(self.members(d["id"])), d["id"]))


DIVISIONS = Divisions(STORE.con)


class Questions:
    """Players' messages to the staff and the answers (gate only), in characters.db. Uses STORE.lock."""
    KINDS = {1: "Help", 2: "Bug", 3: "Report", 4: "About a GM"}  # the client's GMAskUI_AskType_<n>
    ABOUT_GM = 4  # only admins see these
    KEEP, OPEN, PAGE, TEXT_MAX = 30, 5, 10, 500  # kept per character, unanswered at once, rows in a list, characters

    def __init__(self, con):
        self.con = con

    def ask(self, cid, kind, text, parent=0):
        """The question's number, 0 when the character has too many without an answer, None if it was not saved."""
        with STORE.lock:
            try:
                mine = db.questions_of(self.con, cid, 0, self.KEEP)
                if sum(not row[7] for row in mine) >= self.OPEN:
                    return 0
                if parent not in [row[0] for row in mine]:
                    parent = 0
                STORE.save()  # a new character's row has to be there first
                with self.con:
                    return db.add_question(self.con, cid, parent, kind, int(time.time()), text, self.KEEP)
            except db.Error as e:
                log(f"question not saved: {e!r}")
                return None

    def of(self, cid, skip, most):
        with STORE.lock:
            return db.questions_of(self.con, cid, min(skip, self.KEEP), min(most, self.PAGE))

    def rows(self, admin):
        """What `asks` shows: the questions without an answer, oldest first."""
        with STORE.lock:
            found = db.open_questions(self.con, 50, 0 if admin else self.ABOUT_GM)
            return [self.line(row) for row in found]

    def line(self, row):
        n, cid, _, kind, at, text = row[:6]
        name = (STORE.by_id(cid) or {}).get("name", "?")
        return f"#{n} {time.strftime('%m-%d %H:%M', time.localtime(at))} {name} [{self.KINDS.get(kind, '?')}]: {text}"

    def show(self, n, admin):
        """One question in pieces short enough for chat lines."""
        with STORE.lock:
            row = db.question(self.con, n)
            if not row or (row[3] == self.ABOUT_GM and not admin):
                return None
            text = self.line(row) + (f" | Answer: {row[6]}" if row[7] else "")
        return [text[i:i + CHAT_MAX] for i in range(0, len(text), CHAT_MAX)]

    def answer(self, n, text, admin):
        """The character id the answer is for, or None."""
        with STORE.lock:
            row = db.question(self.con, n)
            if not row or (row[3] == self.ABOUT_GM and not admin):
                return None
            with self.con:
                db.answer_question(self.con, n, text, int(time.time()))
            return row[1]


class GiftCards:
    """Codes that give Crystal, Credit or a package, made with the `card` command (gate only), in characters.db. Only
    a code's hash is kept, so nobody can use the codes from a copy of the database. Uses STORE.lock."""
    LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I, O, 0, 1: 32 letters, so 16 of them are 80 random bits
    LENGTH, AMOUNT_MAX, USES_MAX = 16, 1_000_000, 100_000
    MISSING, USED_UP, DELETED, ONCE, UNKNOWN = 54001, 54002, 54003, 54005, 59999  # the client's texts

    def __init__(self, con):
        self.con = con

    @staticmethod
    def hash(code):
        return hashlib.sha256(code.encode()).hexdigest()

    @staticmethod
    def what(kind, amount):
        if kind == "package":
            pkg = package(amount)
            return pkg[1] if pkg else "a package that is no longer there"
        return f"{amount} {kind.capitalize()}"

    def make(self, what, amount, uses, by):
        code = "".join(secrets.choice(self.LETTERS) for _ in range(self.LENGTH))
        with STORE.lock, self.con:
            return db.add_gift_card(self.con, self.hash(code), what, amount, uses, int(time.time()), by), code

    def rows(self):
        with STORE.lock:
            return [f"#{n} {self.what(kind, amount)}, used {used} of {uses}, made {time.strftime('%Y-%m-%d', time.localtime(at))} by {by}"
                    + (" (deleted)" if deleted else "") for n, kind, amount, uses, used, at, by, deleted in db.gift_cards(self.con, 50)]

    def delete(self, n):
        with STORE.lock, self.con:
            return db.delete_gift_card(self.con, n)

    def redeem(self, account, cid, typed):
        """(what the card gave, 0) or (None, error code). The use is saved before anything is given, so a crash in
        between never gives it twice."""
        code = re.sub(r"[\s-]", "", typed).upper()
        if len(code) != self.LENGTH or not set(code) <= set(self.LETTERS):
            return None, self.MISSING
        with STORE.lock:
            try:
                STORE.settle()
                card = db.gift_card(self.con, self.hash(code))
                if not card:
                    return None, self.MISSING
                n, kind, amount, uses, used, _, _, deleted = card
                if deleted:
                    return None, self.DELETED
                if db.gift_card_used(self.con, n, account):
                    return None, self.ONCE
                if used >= uses:
                    return None, self.USED_UP
                pkg = package(amount) if kind == "package" else None
                if kind == "package" and not pkg:
                    return None, 54007  # "No merchandise gift cards."
                if pkg and len(STORE.items(cid)) >= GIFT_ITEMS:
                    return None, 24009
                STORE.save()  # a new character's row has to be there first
            except db.Error as e:
                log(f"gift card: {e!r}")
                return None, self.UNKNOWN
            text = self.what(kind, amount)

            def give(used):
                if not used:
                    return
                try:
                    if pkg:
                        STORE.buy(cid, package_items(pkg), "money", 0)
                    else:
                        STORE.add_stats(cid, **{"money" if kind == "crystal" else "points": amount})
                        STORE.save()
                except db.Error as e:  # still in memory: the save thread tries again
                    log(f"store: save failed: {e!r}")
                STORE.add_log(cid, f"Gift card #{n}: {text}")

            try:
                with self.con:
                    db.use_gift_card(self.con, n, account, cid, int(time.time()))
            except db.Error as e:
                log(f"gift card: {e!r}")
                if STORE.find_out(cid, lambda: db.gift_card_used(STORE.con, n, account), give):
                    return text, 0
                return None, self.UNKNOWN
            give(True)
            return text, 0


class Market:
    """The currency exchange: players sell credits (points) to each other for Crystal (gate only), in characters.db.
    An order holds what the player put in, and what trades bring, until the player closes it: the client then shows
    "You sold out N credits" and loads both balances. So a trade only moves numbers between two orders, and a balance
    changes only with its own player's order, both in one transaction. Uses STORE.lock."""
    AMOUNT, PRICE_MAX, TRADES_MAX = (10, 10000), 10000, 1000  # credits in an order, Crystal per credit, trades at once
    KEEP, PAGE, TOP, CURVE_EVERY = 31 * 86400, 50, 5, 10.0
    NO_ORDER = {db.SELL: 36004, db.BUY: 36005}  # the client's error texts
    BAD_AMOUNT, HAVE_ONE, NO_POINTS, NO_CRYSTAL, NO_RANK = 36001, 36003, 55001, 24010, 24012

    def __init__(self, con):
        self.con, self.curves = con, {}

    def balances(self, cid):
        st = STORE.by_id(cid).setdefault("stats", {})
        return st, st.get("points", START_POINTS), st.get("money", START_MONEY)

    @staticmethod
    def add(cid, points=0, money=0):
        st = STORE.by_id(cid)["stats"]
        st["points"], st["money"] = st.get("points", START_POINTS) + points, st.get("money", START_MONEY) + money

    def place(self, account, cid, side, amount, price):
        """(error code or 0, {(character id, side) of other players' orders it traded with})"""
        if side not in self.NO_ORDER or not self.AMOUNT[0] <= amount <= self.AMOUNT[1] or not 1 <= price <= self.PRICE_MAX:
            return self.BAD_AMOUNT, set()
        with STORE.lock:
            try:
                STORE.settle()
            except db.Error as e:
                log(f"market: {e!r}")
                return ERR_UNKNOWN, set()
            st, points, money = self.balances(cid)
            if rank_for(st.get("honor", 0)) < GIFT_RANK:  # as for gifts: no new accounts made for their first Crystal
                return self.NO_RANK, set()
            try:
                if db.market_order(self.con, cid, side):
                    return self.HAVE_ONE, set()
                if points < amount if side == db.SELL else money < amount * price:
                    return self.NO_POINTS if side == db.SELL else self.NO_CRYSTAL, set()
                left = {"points": points - amount} if side == db.SELL else {"money": money - amount * price}
                STORE.save()  # a new character's row has to be there first
            except db.Error as e:
                log(f"market: order not saved: {e!r}")
                return ERR_UNKNOWN, set()
            met = set()
            try:
                with self.con:
                    db.write_stats(self.con, cid, left)
                    n = db.add_market_order(self.con, cid, side, amount, price, int(time.time()))
                    met = self.trade(account, cid, n, side, amount, price)
            except db.Error as e:
                log(f"market: order not saved: {e!r}")
                st.update(left)  # paid until it is known that there is no order
                paid = {"points": amount} if side == db.SELL else {"money": amount * price}
                if not STORE.find_out(cid, lambda: db.market_order(STORE.con, cid, side) is not None,
                                      lambda there: there or self.add(cid, **paid)):
                    return ERR_UNKNOWN, set()
            st.update(left)
            return 0, met

    def trade(self, account, cid, n, side, amount, price):
        """Trade a new order with the best ones of the other side, at their price (inside place's transaction)."""
        now, want, met = int(time.time()), amount, set()
        points, money = (amount, 0) if side == db.SELL else (0, amount * price)
        sign = -1 if side == db.SELL else 1  # what a trade does to this order's credits
        for o, other, oside, oamount, oprice, opoints, omoney, _ in db.best_market_orders(
                self.con, db.SELL + db.BUY - side, self.TRADES_MAX, price, account):
            size = min(want, opoints if oside == db.SELL else oamount - opoints)
            want -= size
            points, money = points + sign * size, money - sign * size * oprice
            db.set_market_order(self.con, o, opoints - sign * size, omoney + sign * size * oprice)
            db.add_market_trade(self.con, now, size, oprice, *((cid, other) if side == db.SELL else (other, cid)))
            met.add((other, oside))
            if not want:
                break
        if met:
            db.set_market_order(self.con, n, points, money)
            db.drop_market_trades(self.con, now - self.KEEP)
        return met

    def close(self, cid, side, n):
        """Take an order out, traded or not: what it holds goes to the player. Returns an error code or 0."""
        with STORE.lock:
            try:
                STORE.settle()
                order = db.market_order(self.con, cid, side)
                if not order or order[0] != n:
                    return self.NO_ORDER.get(side, 36000)
                st, points, money = self.balances(cid)
                back = {"points": points + order[5], "money": money + order[6]}
                STORE.save()
            except db.Error as e:
                log(f"market: order not closed: {e!r}")
                return ERR_UNKNOWN
            try:
                with self.con:
                    db.write_stats(self.con, cid, back)
                    db.delete_market_order(self.con, n)
            except db.Error as e:
                log(f"market: order not closed: {e!r}")
                gone = STORE.find_out(cid, lambda: (db.market_order(STORE.con, cid, side) or (0,))[0] != n,
                                      lambda gone: gone and self.add(cid, order[5], order[6]))
                return 0 if gone else ERR_UNKNOWN
            st.update(back)
            return 0

    def curve(self, size, count):
        """[(trades, credits, Crystal, average price, time)] for the last count periods of size seconds, the oldest
        first. A period without trades keeps the price before it; no trades at all: no rows."""
        with STORE.lock:
            when, rows = self.curves.get(size, (0, None))
            if time.monotonic() - when < self.CURVE_EVERY and rows is not None:
                return rows
            now = time.time()
            offset = time.localtime(now).tm_gmtoff
            last = int(now) + offset - (int(now) + offset) % size
            first = last - (count - 1) * size
            found, rows = db.market_history(self.con, first - offset, size, offset), []
            price = next((money // points for _, (_, points, money) in sorted(found.items())), 0)
            for t in range(first, last + 1, size) if found else ():
                n, points, money = found.get(t, (0, 0, 0))
                price = money // points if points else price
                rows.append((n, points, money, price, time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))))
            self.curves[size] = time.monotonic(), rows
            return rows


QUESTIONS, GIFT_CARDS, MARKET = Questions(STORE.con), GiftCards(STORE.con), Market(STORE.con)


def valid_name(name):
    """A character name a player may take. Besides NAME_RE: no other forms of a plain character (fullwidth letters,
    superscript digits: NFKC changes them), no ASCII letters mixed with other scripts (a Cyrillic A, U+0410, in "Admin"),
    and none of RESERVED_NAMES."""
    return (bool(NAME_RE.fullmatch(name)) and unicodedata.normalize("NFKC", name) == name
            and (name.isascii() or not any(c.isascii() for c in name))
            and not any(c in BLANK_LETTERS for c in name)
            and any(c.isalnum() for c in name)
            and not any(w in RESERVED_NAMES for n in (name.casefold(), name_skeleton(name))
                        for w in re.split(r"[\d_]+", n)))


def clean_line(text, most=None):
    """Text that is safe to show or log on one line: no control characters, not too long."""
    return " ".join("".join(c for c in text if c.isprintable()).split())[:most or CHAT_MAX]


class Accounts:
    """Account names and salted password hashes, kept apart from game data (accounts.db, login server only)."""
    path = os.environ.get("MW_ACCOUNTS_DB") or os.path.join(STATE_DIR, "accounts.db")  # or mariadb:// (db.py)
    lock = threading.Lock()
    ROLES = ("player", "gm", "admin")

    def __init__(self):
        self.con = db.open_accounts(self.path) if ROLE in ("all", "login") else None

    def get(self, account):
        """(salt, hash, role) or None (call with the lock held)."""
        return self.con.execute("SELECT salt, hash, role FROM accounts WHERE name = ?", (account,)).fetchone()

    @staticmethod
    def hash(password, salt):
        return hashlib.scrypt(password, salt=salt, n=2 ** 14, r=8, p=1, dklen=32)

    def check(self, account, password, may_create=None):
        """'ok', 'created', 'bad', or 'limit' (a new account, but may_create() said no). password is the raw bytes the
        client sent. The slow hash runs outside the lock, so one login does not hold up the others."""
        with self.lock:
            rec = self.get(account)
        if rec is None:
            if not AUTO_REGISTER:
                return "bad"
            if may_create and not may_create():
                return "limit"
            salt = os.urandom(16)
            digest = self.hash(password, salt).hex()
            with self.lock:
                rec = self.get(account)
                if rec is None:
                    with self.con:
                        self.con.execute("INSERT INTO accounts (name, salt, hash, created) VALUES (?, ?, ?, ?)",
                                         (account, salt.hex(), digest, int(time.time())))
                    return "created"
            # made by another login meanwhile: check against that one
        good = hmac.compare_digest(self.hash(password, bytes.fromhex(rec[0])), bytes.fromhex(rec[1]))
        return "ok" if good else "bad"

    def exists(self, account):
        with self.lock:
            return self.get(account) is not None

    def role(self, account):
        with self.lock:
            rec = self.get(account)
        return rec[2] if rec else "player"

    def set_role(self, account, role):
        with self.lock, self.con:
            return self.con.execute("UPDATE accounts SET role = ? WHERE name = ?", (role, account)).rowcount > 0


class Bans:
    """Account and IP bans (in memory, saved to accounts.db): key -> {until (0 = permanent), reason, by, at}. IP keys
    are networks (1.2.3.4/32 for one address). Expired bans are ignored and stay saved until unbanned."""
    path = os.environ.get("MW_ACCOUNTS_DB") or os.path.join(STATE_DIR, "accounts.db")  # or mariadb:// (db.py)
    lock = threading.Lock()

    def __init__(self):
        self.con = db.open_accounts(self.path) if ROLE in ("all", "login") else None
        self.data = db.load_bans(self.con) if self.con else {"accounts": {}, "ips": {}}

    def add(self, kind, key, until, reason, by):
        with self.lock, self.con:
            now = int(time.time())
            self.con.execute("INSERT OR REPLACE INTO bans VALUES (?, ?, ?, ?, ?, ?)", (kind, key, int(until), reason, by, now))
            self.data[kind][key] = {"until": int(until), "reason": reason, "by": by, "at": now}

    def remove(self, kind, key):
        with self.lock, self.con:
            self.con.execute("DELETE FROM bans WHERE kind = ? AND target = ?", (kind, key))
            return self.data[kind].pop(key, None) is not None

    def active(self, kind):
        now = time.time()
        with self.lock:
            return {k: r for k, r in self.data[kind].items() if not r["until"] or r["until"] > now}

    def account(self, name):
        return self.active("accounts").get(name)

    def ip(self, ip):
        """The ban covering this address, or None."""
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        return next((r for net, r in self.active("ips").items() if addr in ipaddress.ip_network(net)), None)


ACCOUNTS = Accounts()
BANS = Bans()
ONLINE = {}  # account -> its gate Session; one per account, a second login closes the first
MAX_CONTACTS = 100  # entries on a friend or block list
GIFT_RANK, GIFT_ITEMS = 1, 200  # the rank it takes to give, and items past which a character gets no more gifts
# in-use slots sent with 24006: the hall Warehouse (dialog 109) has 10 "Equipped PlugIn" cells, controls 17..26;
# CWareHouseUI::RefreshItemInUse puts slot i on control 16 + i, so a higher slot would land on other controls
IN_USE_SLOTS = 10
MAX_SUITES = 10  # loadout presets per character
MAX_SUITE_TEXT = 400  # characters in one preset (a name and a few dozen part ids)
KICK_NOTICE = 1.5  # seconds a kicked player has to see why, before the connection closes
CHAT_MAX, CHAT_EVERY, CHAT_QUEUE = 200, 0.5, 100  # characters in a line, seconds between a player's lines, lines waiting
SERVICE_EVERY, CARD_EVERY, ORDER_EVERY = 10.0, 2.0, 1.0  # seconds between a player's messages to the staff, gift card tries, market orders
NEARBY_MAX = 256  # robots a local chat line may list (on_chat_battle)
GROUP_CHAT = 21202  # shown as CHATMESSAGEUI_GROUP, "[Division]": the battle group (on_chat_group)
SQUAD_CHAT = 21203  # shown as CHATMESSAGEUI_DETACHMENT, "[Squadron Team]" (ReceiveChatMessageObserver 0x103884d0)
# (21,21004) channels for squad chat. Real client 2026-11-19: the battle box has no such tab (its Team tab sends group
# chat, 21063, see on_chat_group); ChatManager::SendMessage's third 21004 channel is 3, kept here in case it is used
SQUAD_CHANNELS = (3, 4)
GM_COMMANDS = {"who", "matches", "aim", "kick", "ban", "unban", "bans", "goto", "tell", "mute", "unmute", "unbattle", "asks", "answer"}
GOTO_LIMIT = 100000.0  # goto refuses positions farther out than this
GM_LEVEL = {"player": 0, "gm": 101, "admin": 110}  # sent in CharacterOnline; 101..110 makes the client a GM
ROLE_COMMANDS = {"player": set(), "gm": GM_COMMANDS, "admin": GM_COMMANDS | {"ipban", "unipban", "role", "backup", "notice", "title", "card", "cards", "uncard"}}
ONLINE_LOCK = threading.Lock()
LOGIN_FAILS = {}  # ip -> [failure times]
LOGIN_FAILS_LOCK = threading.Lock()


def login_throttled(ip, failed=False):
    """True if this IP has used up its failed logins; failed=True records one more."""
    now = time.time()
    with LOGIN_FAILS_LOCK:
        fails = [t for t in LOGIN_FAILS.get(ip, []) if t > now - LOGIN_FAILS_WINDOW]
        if failed:
            fails.append(now)
        if fails:
            LOGIN_FAILS[ip] = fails
        else:
            LOGIN_FAILS.pop(ip, None)
        return len(fails) >= LOGIN_FAILS_MAX


REGISTERS = {}  # ip -> [times it made an account]


def register_allowed(ip):
    """True (and counted) if ip may make one more account: REGISTER_MAX per REGISTER_WINDOW. Each new account costs a
    slow password hash and a database row. Loopback (tools/loadtest.py) is not limited."""
    if ip.startswith("127."):
        return True
    now = time.time()
    with LOGIN_FAILS_LOCK:
        made = [t for t in REGISTERS.get(ip, []) if t > now - REGISTER_WINDOW]
        for old in [k for k, v in REGISTERS.items() if not v or v[-1] <= now - REGISTER_WINDOW]:
            del REGISTERS[old]  # keep the table small
        if len(made) >= REGISTER_MAX:
            REGISTERS[ip] = made
            return False
        REGISTERS[ip] = made + [now]
        return True


def character_name(cid):
    """Name of a stored character by id (any account), as the client knows it from the hall."""
    c = STORE.by_id(cid)
    return c["name"] if c else ""


# Characters a log line must not carry as they are: control characters (a newline would start a forged line, an
# escape code would reach the server console) and the marks that turn text around (U+202E shows "evil" as "live").
LOG_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def log_safe(m):
    c = m.group()
    return "\n  " if c == "\n" else f"\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\u{ord(c):04x}"


def log(msg):
    """One log line. A newline in msg (a hex dump, or text from a player) only ever starts an indented line, so a
    line that starts with a time was written by the server."""
    line = f"{time.strftime('%H:%M:%S')} {LOG_UNSAFE.sub(log_safe, str(msg))}"
    print(line + "\n", end="", flush=True)  # one write: threads can not join their lines
    LOG.write(line + "\n")


DEBUG = os.environ.get("MW_DEBUG", "0") == "1"  # packet traces and hex dumps (reverse-engineering work)


def debug(msg):
    if DEBUG:
        log(msg)


def hexdump(b):
    return "\n".join(
        f"  {i:04x}  {b[i:i + 16].hex(' '):<48}  {''.join(chr(c) if 32 <= c < 127 else '.' for c in b[i:i + 16])}"
        for i in range(0, len(b), 16))


def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return buf


def recv_frame(conn):
    head = recv_exact(conn, 8)
    if head[:4] != MAGIC:
        raise ValueError(f"bad magic {head!r}")
    (n,) = struct.unpack("<I", head[4:])
    if n > MAX_FRAME:
        raise ValueError(f"frame too large ({n} bytes)")
    return recv_exact(conn, n)


def send_frame(conn, body):
    conn.sendall(MAGIC + struct.pack("<I", len(body)) + body)


MSG_HAS_TYPE, MSG_TRANS, MSG_REQUEST, MSG_ACK, MSG_MULTI1, MSG_MULTI2 = 0x80, 0x02, 0x04, 0x08, 0x20, 0x40


class Message:
    def __init__(self, catalog, type_=None, token=None, result=None, multi=None, flags=0, body=b""):
        self.catalog, self.type, self.token, self.result, self.multi = catalog, type_, token, result, multi
        self.flags, self.body = flags, body

    @classmethod
    def parse(cls, data):
        flags, catalog = data[0], data[1]
        off = 2
        m = cls(catalog, flags=flags)
        if flags & MSG_HAS_TYPE:
            (m.type,) = struct.unpack_from("<H", data, off); off += 2
        if flags & MSG_REQUEST:
            (m.token,) = struct.unpack_from("<I", data, off); off += 4
        elif flags & MSG_ACK:
            m.token, m.result = struct.unpack_from("<IH", data, off); off += 6
        if flags & (MSG_MULTI1 | MSG_MULTI2):
            (m.multi,) = struct.unpack_from("<I", data, off); off += 4
        m.body = data[off:]
        return m

    def pack(self):
        flags = self.flags & ~(MSG_HAS_TYPE | MSG_REQUEST | MSG_ACK)
        out = b""
        if self.type is not None:
            flags |= MSG_HAS_TYPE; out += struct.pack("<H", self.type)
        if self.result is not None:
            flags |= MSG_ACK; out += struct.pack("<IH", self.token, self.result)
        elif self.token is not None:
            flags |= MSG_REQUEST; out += struct.pack("<I", self.token)
        if flags & (MSG_MULTI1 | MSG_MULTI2):
            out += struct.pack("<I", self.multi or 0)
        return bytes([flags, self.catalog]) + out + self.body

    def __repr__(self):
        return (f"Message(flags={self.flags:#04x} catalog={self.catalog} type={self.type} token={self.token} "
                f"result={self.result} multi={self.multi} body={len(self.body)}B)")


class Session:
    def __init__(self, conn, addr, port=None):
        self.conn, self.addr, self.port = conn, addr, port
        self.aes_key = os.urandom(16)
        self.key_index = 7  # server picks rand()%32+1; client only checks the range
        self.rbuf = b""
        self.account = None
        self.gm_level = 0  # GM_LEVEL of the account's role when it logged in; the client opens its / commands with it
        self.character, self.next_chat, self.next_contact, self.next_division = None, 0.0, 0.0, 0.0
        self.next_service, self.next_card, self.next_order = 0.0, 0.0, 0.0
        self.missions_day = None  # the day whose daily missions this client has
        self.match = None  # (game server, match id) while in a battle: only the game server knows who shares a match
        self.squad = None  # (game server, match id, side, number) while in a battle squad, for squad chat
        self.send_lock = threading.Lock()
        self.outbox = collections.deque(maxlen=CHAT_QUEUE)  # lines from other players' threads wait here
        self.outbox_ready = threading.Event()
        self.gone = False
        self.tokens, self.tokens_at, self.dropped = REQ_BURST, time.monotonic(), 0

    def close(self):
        """Drop the connection (kick): the session's own thread sees it close and cleans up. A client that ignores the
        shutdown must not stay on: on Windows only closing the socket wakes a thread blocked in recv."""
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()

    # --- transport ---------------------------------------------------------------------------
    def aes(self, decrypt, data):
        c = Cipher(algorithms.AES(self.aes_key), modes.ECB())
        x = c.decryptor() if decrypt else c.encryptor()
        return x.update(data) + x.finalize()

    def checksum(self, head, payload):
        return (sum(head) + sum(payload[::self.key_index])) & 0xFF

    def recv_packet(self):
        while True:
            if len(self.rbuf) >= 2:
                flags = self.rbuf[0]
                width = {0x40: 1, 0x80: 2, 0xC0: 4}[flags & 0xC0]
                if len(self.rbuf) >= 1 + width:
                    n = int.from_bytes(self.rbuf[1:1 + width], "little")
                    if n > MAX_PACKET:
                        raise ValueError(f"packet too large ({n} bytes)")
                    total = 1 + width + n
                    if len(self.rbuf) >= total:
                        pkt, self.rbuf = self.rbuf[:total], self.rbuf[total:]
                        return self.decode_packet(pkt, width)
            chunk = self.conn.recv(65536)
            if not chunk:
                raise ConnectionError("peer closed")
            self.rbuf += chunk

    def decode_packet(self, pkt, width):
        flags, head, payload, csum = pkt[0], pkt[:1 + width], pkt[1 + width:-1], pkt[-1]
        if self.checksum(head, payload) != csum:
            log(f"{self.addr} checksum mismatch (got {csum:#x}, want {self.checksum(head, payload):#x})")
        # Every client packet seen so far is AES-encrypted regardless of flags bit1 (its meaning is still unknown).
        if payload and len(payload) % 16 == 0:
            plain = self.aes(True, payload)
            if 1 <= plain[-1] <= 16:
                return flags, plain[:len(plain) - plain[-1]]
            log(f"{self.addr} bad padding (flags={flags:#04x}), passing payload through raw")
        return flags, payload

    def send_packet(self, payload, flags=0x1E):
        pad = 16 - len(payload) % 16
        body = self.aes(False, payload + os.urandom(pad - 1) + bytes([pad]))
        n = len(body) + 1
        if n < 0x100:
            head = bytes([0x40 | flags]) + struct.pack("<B", n)
        elif n < 0x10000:
            head = bytes([0x80 | flags]) + struct.pack("<H", n)
        else:
            head = bytes([0xC0 | flags]) + struct.pack("<I", n)
        with self.send_lock:
            self.conn.sendall(head + body + bytes([self.checksum(head, body)]))

    def send_message(self, msg):
        debug(f"{self.addr} -> {msg}")
        self.send_packet(msg.pack())

    def allow_request(self):
        """Token bucket: False when the client sends faster than REQ_RATE for longer than REQ_BURST allows."""
        now = time.monotonic()
        self.tokens = min(REQ_BURST, self.tokens + (now - self.tokens_at) * REQ_RATE)
        self.tokens_at = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        self.dropped += 1
        if self.dropped in (1, REQ_DROP_CLOSE):
            log(f"{self.addr} {self.account}: too many requests" + (", closing" if self.dropped >= REQ_DROP_CLOSE else ""))
        if self.dropped >= REQ_DROP_CLOSE:
            self.close()
        return False

    # --- handlers ----------------------------------------------------------------------------
    def handle(self, msg):
        if not self.allow_request():
            return
        if self.account is None and (msg.catalog, msg.type) not in PRE_AUTH:
            log(f"{self.addr} ignored {msg} before login")
            return
        if self.port == LOGIN_PORT and msg.catalog != 10:
            # the login port only logs in. Hall requests on it would get past kicks and bans, which close only the
            # account's gate connection (ROLE "all" shares one handler table between the ports)
            log(f"{self.addr} ignored {msg} on the login port")
            return
        handler = HANDLERS.get((msg.catalog, msg.type))
        if handler:
            try:
                handler(self, msg)
            except db.Error as e:  # the database is away for a moment: no reason to throw the player out
                log(f"{self.addr} {self.account}: {msg.catalog},{msg.type} not done: {e!r}")
                if msg.flags & MSG_REQUEST:
                    self.reply(msg, result=ERR_TIMEOUT)
        else:
            debug(f"{self.addr} unhandled {EVENT_NAMES.get((msg.catalog, msg.type), '?')} {msg}\n{hexdump(msg.body)}")
            if msg.flags & MSG_REQUEST and DEFAULT_REPLY and (msg.catalog, msg.type) not in DEFAULT_REPLY_SKIP:
                # Generic success with a zeroed body: list replies read "count 0", scalars read 0, strings read "".
                # Too short a reply makes the client's stream reader throw (DataError), so pad generously.
                self.reply(msg, bytes(DEFAULT_REPLY_SIZE))

    def reply(self, req, body=b"", result=0):
        self.send_message(Message(req.catalog, req.type, token=req.token, result=result, body=body,
                                  flags=req.flags & (MSG_MULTI1 | MSG_MULTI2), multi=req.multi))

    def on_get_character_list(self, msg):
        # CS_GetCharacterList (13,13000); reply read by CS_GetCharacterList_LoginWorld_Observer (Game.dll 0x10401930):
        #   u32 count | count x (u32 id | str name | u8 gender? | u32 | u8 | u8 state)
        # count 0 opens Choose Nation / Create Character. With one character, state 2/4/8 reopens Choose Nation,
        # anything else makes the client send CS_CharacterOnline.
        chars = STORE.characters(self.account)
        body = struct.pack("<I", len(chars))
        for c in chars:
            body += struct.pack("<I", c["id"]) + wstr(c["name"]) + struct.pack("<BIBB", c["gender"], c["model"], 0, c["state"])
        log(f"{self.addr} character list for {self.account!r}: {[c['name'] for c in chars]}")
        self.reply(msg, body)

    def on_active_character(self, msg):
        # CS_Active_Character (13,13006) = create character. Request (CCreateCharacterUI::ClickConfirm): str name | str
        # (empty) | u8 nation (Choose Nation screen: FEDERAL / ALLIANCE) | 8 bytes 0 | u32 gender (1 or 2). The nation
        # and three of the zeros are read here as one u32. The
        # empty string's length byte is kept as "gender" and the nation as "model" (names from before this was known).
        # Reply read by CS_Active_Character_Observer (0x10401000): u32 new character id; client then re-requests the list.
        if self.account is None or len(STORE.characters(self.account)) >= MAX_CHARACTERS:
            log(f"{self.addr} character create refused (not logged in or character limit)")
            self.reply(msg, result=ERR_UNKNOWN)
            return
        try:
            name, off = read_wstr(msg.body, 0)
        except ValueError:
            name, off = "", len(msg.body)
        rest = msg.body[off:]
        # never trust the client's own checks: validate the name here before storing or showing it to anyone
        if not valid_name(name) or STORE.name_taken(name):
            log(f"{self.addr} rejected character name {name[:32]!r}")
            # 13002 "Character already exist." (a reserved name looks taken)
            self.reply(msg, result=13002 if NAME_RE.fullmatch(name) else ERR_PROTOCOL)
            return
        gender = rest[0] if rest else 0
        model = struct.unpack_from("<I", rest, 1)[0] if len(rest) >= 5 else 0
        cid = STORE.create(self.account, name, gender=gender, model=model, state=1, raw=rest.hex())
        if cid is None:  # someone else took the name just now
            self.reply(msg, result=13002)
            return
        log(f"{self.addr} created character {name!r} id={cid} for {self.account!r} extra={rest.hex()}")
        self.reply(msg, struct.pack("<I", cid))

    def on_character_online(self, msg):
        # CS_CharacterOnline (13,13004). Reply read by CS_CharacterOnline_LoginWorld_Observer (0x10402510), which builds
        # CNewHallUI. Body = character descriptor (deserializer Game.dll 0x1031a010):
        #   u32 id | u8 nation (character +0x30: the hall's emblem and the My Ranking colour) | u32 | u32 | u8 GM level
        #   (101..110 sets the GM byte, local character +0xb8, which opens the client's own GM / commands) | str name | str | u8 rank level (character +0x44, "Lv." in the hall) | u8 | u32
        #   The second u32 is the division id (character +0x40, 0 = none): the hall's Division button opens the
        #   division's window (dialog 0x7c) when it is set, else the list to join or make one (0x79)
        #   | str | str | str | u32 n | n x (u32 | u16 | u8 | u8)
        debug(f"{self.addr} character online request body={msg.body.hex()}")
        chars = STORE.characters(self.account)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else None
        c = STORE.find(self.account, cid) or (chars[0] if chars else None)
        if not c:
            self.reply(msg, result=13000)  # "This character does not exist"
            return
        if not self.character:
            threading.Thread(target=self.outbox_loop, daemon=True).start()
        self.character = c
        self.missions_day = None
        body = (struct.pack("<IBIIB", c["id"], nation_of(c["id"]) or c["state"], 0, DIVISIONS.of(c["id"]), self.gm_level) + wstr(c["name"]) + wstr("")
                + struct.pack("<BBI", rank_for(STORE.stats(c["id"]).get("honor", 0)), c["gender"], c["model"])
                + wstr("") + wstr("") + wstr("")
                + struct.pack("<I", 0))
        self.reply(msg, body)

    def on_get_shoot_rooms(self, msg):
        # GetShootRoomIDByCountryID (18,18029), request: u8 country. Polled every 10s by the hall's Training Ground tab.
        # Reply read by GetShootRoomIDByCountryIDObserver (Game.dll 0x1041b850):
        #   u32 count | count x (u32 battlefield id | u32 | str name)
        # For each id the client calls GetBattleFieldIntro, RequestMapStatus (18021) and RequestMapInfo (17008).
        body = struct.pack("<I", len(TRAINING_ROOMS))
        for rid, name in TRAINING_ROOMS:
            body += struct.pack("<II", rid, 0) + wstr(name)
        self.reply(msg, body)

    def on_map_info(self, msg):
        # MapInfo (17,17008), request: u32 battlefield id. Reply read by MapInfoObserver (Game.dll 0x1041c910) into a
        # BATTLE_FIELD_INFO passed to BattleFieldManager::AddBattleFieldIntro:
        #   u32 id | str name | str desc | u8 x4 | u8 type | u32 x4 | astr world file | f32 x3 | astr
        # The first two u32 are the big map's picture size (BATTLE_FIELD_INFO +0x64/+0x68, CRadarMapUI::ChangeMap).
        bfid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        bf = BATTLEFIELDS.get(bfid)
        if not bf:
            self.reply(msg, result=17000)  # "This battlefield does not exist."
            return
        body = (struct.pack("<I", bfid) + wstr(bf["name"]) + wstr(bf.get("desc", ""))
                + bytes(bf.get("b4", (0, 0, 0, 0))) + struct.pack("<B", bf.get("type", 0))
                + struct.pack("<IIII", *bf.get("u4", (0, 0, 0, 0))) + wstr(bf["world"])
                + struct.pack("<fff", *bf.get("pos", (0.0, 0.0, 0.0))) + wstr(bf.get("extra", "")))
        self.reply(msg, body)

    def on_map_status(self, msg):
        # MapStatus (18,18021), request: u32 battlefield id. Reply read by MapStatusObserver (Game.dll 0x1041d410):
        #   u32 room | u32 count | count x (u8 nation | u32 players)  -> BattleFieldManager::SetMapStatus
        # The client divides all players by the room (integers, so 0 crashes it): 1 and up is a full battlefield, which
        # Quick Enter passes over. A full match opens another, so the room is always more than the players. The page
        # of a battlefield shows both sides' share and the honor bonus of the player's side (honor_bonus), which the
        # client works out itself. With one side empty that bonus would read -125%, so nothing is sent then.
        bfid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        federal, alliance, matches, _ = battle_state(bfid)
        body = struct.pack("<I", max(MAX_MATCH_PLAYERS * matches, federal + alliance + 1))
        if federal and alliance:
            body += struct.pack("<IBIBI", 2, FEDERAL, federal, ALLIANCE, alliance)
        else:
            body += struct.pack("<I", 0)
        self.reply(msg, body)

    def on_front_info(self, msg):
        # GetBattleFrontDetailedInfo (17,17111), request: u32 battlefront id, for each front the character has
        # contribution on. Reply read by its observer (Game.dll 0x1041ae20): str name | str | u8, the last two are
        # dropped. The name goes in the lobby's list of battles joined: "<name> - Ongoing", "Contribution <n>".
        # Result 17026 (0x4282) takes the front off that list.
        front = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        if front not in FRONT_NAMES:
            return self.reply(msg, result=ERR_FRONT_GONE)
        self.reply(msg, wstr(FRONT_NAMES[front]) + wstr("") + b"\0")

    def on_front_campaigns(self, msg):
        # GetAllCampaignByBattleFrontID (17,17112), request: u32 battlefront id, sent on a click on a battlefield in
        # the lobby. Reply read by its observer (Game.dll 0x1041b110), which then opens the battlefield's page:
        #   u32 seconds ("Battle Time") | u32 count | count x (u32 campaign id | str name | u8 nation)
        # CNewHallUI::DrawBattleLine draws the campaigns as a line of names, a Federal one green, an Alliance one red
        # and any other white, with a marker over the one looked at. No side holds a campaign here, so all are white.
        front = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        rows = [(cid, name, bfid) for cid, name, fid, _, bfid in CAMPAIGNS if fid == front]
        if not rows:
            return self.reply(msg, result=ERR_FRONT_GONE)
        body = struct.pack("<II", max(battle_state(bfid)[3] for _, _, bfid in rows), len(rows))
        for cid, name, _ in rows:
            body += struct.pack("<I", cid) + wstr(name) + b"\0"
        self.reply(msg, body)

    def on_campaigns(self, msg):
        # GetOpenedCampaignInfo (17,17110), polled by the Grand Battle Field tab. Reply read by
        # GetOpenedCampaignInfoObserver (Game.dll 0x1041bee0):
        #   u32 count | count x (u32 campaign id | str name | u32 battlefront id | str name | u32 battlefield id)
        # For each battlefield the client then requests MapStatus (18,18021) and MapInfo (17,17008).
        body = struct.pack("<I", len(CAMPAIGNS))
        for cid, cname, fid, fname, bfid in CAMPAIGNS:
            body += struct.pack("<I", cid) + wstr(cname) + struct.pack("<I", fid) + wstr(fname) + struct.pack("<I", bfid)
        self.reply(msg, body)

    def on_apply_enter(self, msg):
        # QS_ApplyEnter (18,18000), request: u32 character id | u32 battlefield id | u32 | u16 (seen: e8030000 01000000 07000000 0000)
        # Reply read by QS_ApplyEnter_UserEntry_Observer (Game.dll 0x1040bf50); success body:
        #   u32 ticket | u32 game server ip | u16 game server port | u32
        # The client then connects to that address as remote type 19 (game server).
        # The last u32 is echoed by the client as the first u32 of its game-server connect stream: a battle ticket
        # telling the game server which character and battlefield the connection is for.
        debug(f"{self.addr} apply enter body={msg.body.hex()}")
        if len(msg.body) < 8:
            return self.reply(msg, result=ERR_PROTOCOL)
        cid, bfid = struct.unpack_from("<II", msg.body)
        if FORCE_BF in BATTLEFIELDS:
            bfid = FORCE_BF  # dev: everyone into one battlefield
        if not self.own_character(cid):
            return self.reply(msg, result=13000)
        if bfid not in BATTLEFIELDS:
            return self.reply(msg, result=17000)
        if ROLE == "gate":
            place = place_in_game(self.account, cid, bfid, self.gm_level)
            if place is None:
                return self.reply(msg, result=1)  # no game server: "Request Timeout"
            return self.reply(msg, struct.pack("<IIHI", 1, *place))
        self.reply(msg, struct.pack("<IIHI", 1, GAME_IP, GAME_PORT, issue_ticket(cid, bfid, self.gm_level)))

    def on_announcements(self, msg):
        # UpdateAllAnnouncement (21,21047). Reply read by UpdateAllAnnouncementObserver (Game.dll 0x1051e040):
        #   u32 count | count x (u32 id | str text | u32) -> CHallMapUI::AddAnnouncement (the hall's scrolling bar)
        lines = announcements()
        body = struct.pack("<I", len(lines))
        for i, text in enumerate(lines, 1):
            body += struct.pack("<I", i) + wstr(text) + struct.pack("<I", 0)
        self.reply(msg, body)

    def on_hold_tasks(self, msg):
        # Task_GetHoldTask (20,20116), asked once in the hall with a u32 0 body. The client clears its held missions
        # first, then Task_GetHoldTask_Observer (Game.dll 0x106df7e0) reads u32 n | n x Mission snapshot into
        # MissionManager::AddHoldMission. There are no missions here, so the count is 0. The count must be sent: with
        # under 4 bytes the observer takes it from stack junk. Catalog 20 has no event envelope.
        # The daily missions are another list (TaskManager), pushed after this one: at the first visit of the hall and
        # on a new day. Each push opens the client's "My Mission" window, so not on every way back from a battle, and
        # not with everything done.
        self.reply(msg, struct.pack("<I", 0))
        day = period_now("day")
        if not DAILY_MISSIONS or not self.character or self.missions_day == day:
            return
        for mid, *_ in missions(self.missions_day) if self.missions_day else ():
            self.push(20, 20009, wstr(mid))  # TaskRemove, 0x103ee700
        self.missions_day = day
        st = STORE.stats(self.character["id"])
        if any(state != MISSION_DONE for state, _ in mission_states(st)):
            self.push(20, 20138, missions_body(st))

    def on_today_military(self, msg):
        # CGS_GetCharacterTodayMilitary (14,14057): reply = 10 x u32 (stTodayMilitary) -> CNewHallUI::SetTodayMilitary,
        # the hall's Battle Report panel: battlefield time (s) | kills | deaths | honor | crystal, then the same five
        # for arena (the panel adds the two honor and the two crystal values).
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        st = STORE.stats(cid) if self.own_character(cid) else {}  # only your own: it shows crystal won
        self.reply(msg, struct.pack("<10I", *(min(max(int(today(st, k)), 0), 0xFFFFFFFF) for k in (
            "battle_time", "kills", "deaths", "honor", "crystal")), 0, 0, 0, 0, 0))

    def on_exploit(self, msg):
        # CG_Character_Get_Exploit (14,14010), request: u32 character id. Reply: u32 exploit (shown as "exploit /
        # next rank" in the hall) | 4 x u32 (summed by the client) | u8 (+0xbc) | u32 (+0xc0)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        st = STORE.stats(cid)
        exploit, credits = st.get("honor", 0), int(st.get("command", 0))
        self.reply(msg, struct.pack("<IIIIIBI", exploit, exploit, 0, 0, 0, command_grade(credits), credits))

    def on_help_log(self, msg):
        # GetCharacterHelpLog (14,14059), request u32 character id. Reply read by GetCharacterHelpLogObserver
        # (Game.dll 0x106a3af0): str help events seen ("10100|10101|") -> CHelpSystemManager | u8 tips on (+0xa4).
        # With 1, AddFirstEventContent (0x106a3620) shows the tip of an event the first time it happens and sends the
        # log back with (14,14060); with 0 it does nothing.
        # At rank level 1 the client adds event 10100 if the log lacks it and then plays the tutorial video. Without
        # tips it does not send that back, so the server marks 10100 as seen when it answers a character at rank level 1
        # (the rank CharacterOnline sends, which the client checks at character +0x44): the video plays once there, not at
        # every login. Real client 2026-11-20: at hall login
        # Game +0x2c8 is 0x2776 when this answer arrives, and the client then skips the video branch altogether, so
        # it plays no video from here either way; the log is kept right in case another state reaches it.
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        if not self.own_character(cid):
            return self.reply(msg, wstr("") + struct.pack("<B", 0))
        self.reply(msg, wstr(help_log_for(cid)) + struct.pack("<B", HELP_TIPS))

    def on_save_help_log(self, msg):
        # UpdateCharacterHelpLog (14,14060), request u32 character id | str the whole log, after each new tip. Empty (the
        # help window's Test button, CHelpSystemUI::ClickTest) = start over. The ack has no body; on result 0 the
        # client asks for the log again (0x106a2ea0), anything else shows that error's text.
        try:
            cid = struct.unpack_from("<I", msg.body)[0]
            events = help_events(read_wstr(msg.body, 4)[0])
        except (struct.error, ValueError):
            events = None
        if events is None or not self.own_character(cid):
            return self.reply(msg, result=ERR_PROTOCOL)
        self.reply(msg, result=0 if STORE.save_help_log(cid, events) else ERR_UNKNOWN)

    def on_command_grades(self, msg):
        # CGS_CGSManager_CommandGradeTable (14,14054), asked once at hall login. Reply: u32 n | n x (u8 grade |
        # u32 Comm. Credits needed), kept at the client's manager +0x274 as 8-byte rows. The Info window
        # (CInfomationUI::UpdateBaseInfo) takes the Comm. Lvl L (character +0xbc) and Comm. Credit C (+0xc0) from
        # (14,14010): when L is below the table's length it fills the bar with (C - row[L-1]) / (row[L] - row[L-1])
        # and writes "To lvl up needed %d Comm. Credits." with row[L] - C. So row i is what grade i + 1 needs.
        body = struct.pack("<I", len(COMMAND_GRADES))
        for n, need in enumerate(COMMAND_GRADES, 1):
            body += struct.pack("<BI", n, need)
        self.reply(msg, body)

    def on_rank_table(self, msg):
        # CGS_GetAllMilitaryRank (14,14040). Reply read by CGS_GetAllMilitaryRankObserver (Game.dll 0x10357ad0):
        #   u32 count | count x (u8 level | str name | u32 exploit needed)
        # The client finds its own rank (character +0x44) and the next one: their thresholds go to +0x3bc / +0x3c0
        # and drive the rank progress bar.
        body = struct.pack("<I", len(RANK_THRESHOLDS))
        for n, t in enumerate(RANK_THRESHOLDS):
            body += struct.pack("<B", n) + wstr(f"CHARACTER_EXPLOIT{n}") + struct.pack("<I", t)
        self.reply(msg, body)

    def on_money(self, msg):
        # GS_UpdateCharacterMoney (24,24019), request: u32 character id. Reply: u32 money (character +0x1ac,
        # raises the client's money-changed event 12160).
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        money = STORE.stats(cid)["money"] if self.own_character(cid) else 0  # nobody reads another player's balance
        self.reply(msg, struct.pack("<I", int(money)))

    def on_item_flyweight(self, msg):
        # GS_UpdateItemFlyweight (24,24002), request: u32 item id. The shop asks for each item it shows. Reply read by
        # GS_UpdateItemFlyweightObserver (0x10359240), stored at manager +0x1cc as:
        #   str name (+0x24) | u8 | u8 (+0x10) | u8 price kind (+0x14) | str (+0x40) | u32 (+0x5c) | u32 (+0x8)
        # Price kind 2 = rented by days. Any other kind is "per use", and the English template for that
        # (GUITEXT_MARKET_*_TIMES_TEMPLATE "%dCrystal(%s)") has %s where the client passes a number: it crashes.
        iid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        pkg = package(iid)
        name = pkg[1] if pkg else PRODUCTS.get(iid, {}).get("name", f"Item {iid}")
        debug(f"{self.addr} item flyweight {iid} -> {name}")
        self.reply(msg, wstr(name) + struct.pack("<BBB", 1, 1, 2) + wstr("") + struct.pack("<II", iid, 0))

    @staticmethod
    def goods_record(gid):
        """Goods flyweight record (manager +0x200, built by 0x1032e620):
        str name | u32 item id (+0x20) | u8 | str | str | u8 | u32 | u32 | u32 picture id (+0x6c) | u32"""
        pid = SHOP[gid - 1][0] if 1 <= gid <= len(SHOP) else 0
        name = PRODUCTS.get(pid, {}).get("name", "")
        return wstr(name) + struct.pack("<IB", pid, 0) + wstr("") + wstr("") + struct.pack("<BIIII", 0, 0, 0, pid, 0)

    def on_goods_flyweights(self, msg):
        # GS_RequestAllGoodsFlyweight (24,24008). Reply read by GS_RequestAllGoodsFlyweightObserver (0x1035a380):
        #   u32 count | count x (u32 goods id | goods record)
        body = struct.pack("<I", len(SHOP))
        for gid in range(1, len(SHOP) + 1):
            body += struct.pack("<I", gid) + self.goods_record(gid)
        self.reply(msg, body)

    def on_goods_flyweight(self, msg):
        # GS_RequestGoodsFlyweight (24,24009), request: u32 goods id. Reply read by
        # GS_RequestGoodsFlyweightObserver (0x1035a030): one goods record (the id comes from the request).
        gid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        self.reply(msg, self.goods_record(gid))

    def on_talents(self, msg):
        # CGS_UpdateTalentInfo (14,14042), request: u8 nation (seen 1). Reply read by CGS_UpdateTalentInfoObserver
        # (0x1035fe20), 0x40-byte records for CTalentConfigUI::InitTalent:
        #   u32 count | count x (u32 talent id | str name | u8 (+0x24) | u8 (+0x25) | u8 order (+0x26)
        #   | u8 rank needed (+0x27) | u8 (+0x28) | u8 (+0x29, 1 = true) | u32 robot flyweight (+0x2c, FRobot))
        # +0x26 is the column (0 Battle, 1 Engineer, 2 Scout), +0x28 the row; locked talents show "need <rank>".
        body = struct.pack("<I", len(TALENTS))
        for tid, (fw, col, row, rank, maxlvl) in TALENTS.items():
            name = PRODUCTS.get(fw, {}).get("name", f"Robot {fw}")
            body += struct.pack("<I", tid) + wstr(name) + struct.pack("<BBBBBBI", maxlvl, 0, col, rank, row, 1, fw)
        self.reply(msg, body)

    def talent_points(self, cid):
        """(total, remaining): one point per rank level."""
        total = rank_for(STORE.stats(cid).get("honor", 0))
        spent = sum(STORE.talents(cid).values())
        return total, max(0, total - spent)

    def on_talent_remain(self, msg):
        # CGS_UpdateCharacterRemainTalentPoint (14,14043), request: u32 character id. Reply read by
        # CGS_UpdateCharacterRemainTalentPointObserver (0x10358fe0):
        #   u32 total (char +0x180) | u32 remaining (+0x17c; 0 disables upgrades) | str last reset "Y-M-D h:m:s" |
        #   u32 minutes before forgetting again | u32 forget price in crystal (CTalentConfigUI::RequestClearTalent; both
        #   seen in game: the price in the confirm box, the wait counted from the date in "you need to wait")
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        total, remaining = self.talent_points(cid) if self.own_character(cid) else (0, 0)
        last = STORE.stats(cid).get("talent_reset", 0) if self.own_character(cid) else 0
        # a date is needed even if it never happened: the client reads it with swscanf and adds the wait
        last = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "2000-01-01 00:00:00"
        self.reply(msg, struct.pack("<II", total, remaining) + wstr(last)
                   + struct.pack("<II", TALENT_RESET_WAIT // 60, TALENT_RESET_CRYSTAL))

    # The Ranking window (seen in game). Lists (15,15098 Honor / 15100 Shooting / 15106 Crystal), read by
    # CS_CharacterExpRank_Observer 0x1035cf50: u32 total | u32 n | n x (u32 character id (your own row is highlighted) |
    # str name | u8 camp (0x10 green, 0x20 red, else the name is drawn almost black) | u32 team (not 0: the client asks
    # UpdateTeamInfo (15,15023) for it) | str (not read) | u8 rank level | u32 score). The client numbers the rows itself.
    # Request: u8 period (1 Total, 2 Monthly, 3 Weekly, 4 Daily) | [u8 1 for Shooting] | u32 first row | u32 rows (20);
    # the window has no paging. My place (15,15099 / 15101 / 15107), request u32 character id | u8 period | [u8 1 for
    # Shooting]: reply u32 place counted from 0 | u32 score; shown under the list only past place 18. All seen in game
    # 2026-11-03, every tab and period.
    @staticmethod
    def rank_source(type_, period):
        """(stat, period name) for a Ranking tab: totals for Total, else what was earned in that period."""
        total, earned = RANK_TABS[type_]
        return (earned, PERIODS[period]) if period in PERIODS else (total, None)

    def on_rank_list(self, msg):
        first, count = struct.unpack_from("<II", msg.body, len(msg.body) - 8) if len(msg.body) >= 9 else (0, TOP_ROWS)
        period = msg.body[0] if len(msg.body) >= 9 else 1
        self.send_rank_rows(msg, STORE.top(*self.rank_source(msg.type, period)), first, count)

    # Weapon tab. Its buttons come from CS_RankedWeaponFlyweight (15,15108), observer 0x1035e0e0: u32 n | n x (u32
    # kind (1 Weapon tab, else Vehicle tab) | u32 weapon id | str name); real client 2026-11-03, the ten shop weapons
    # show. A list (15,15102), observer 0x1035d810, has the Honor layout. Its request, seen in game 2026-11-03:
    # u8 period | u32 kind | u32 weapon | u32 first row | u32 rows (20). My place (15,15103): u32 character id | u8
    # period | u32 kind | u32 weapon, reply u32 place | u32 score. The score is kills with that weapon.
    # The Vehicle tab is the same with kind 2 and a vehicle (ranked_vehicles); its kills are those made from a seat.
    def on_ranked_weapons(self, msg):
        self.reply(msg, ranked_weapons_body())

    @staticmethod
    def ranked(wid):
        return wid in RANKED_WEAPONS or wid in ranked_vehicles()

    def on_weapon_rank_list(self, msg):
        period, _, wid, first, count = struct.unpack_from("<BIIII", msg.body) if len(msg.body) >= 17 else (1, 1, 0, 0, 0)
        rows = STORE.top(f"weapon{wid}", PERIODS.get(period)) if self.ranked(wid) else []
        self.send_rank_rows(msg, rows, first, count)

    def on_my_weapon_rank(self, msg):
        cid, period, _, wid = struct.unpack_from("<IBII", msg.body) if len(msg.body) >= 13 else (0, 1, 1, 0)
        rows = STORE.top(f"weapon{wid}", PERIODS.get(period)) if self.ranked(wid) else []
        self.send_my_rank(msg, cid, rows)

    def send_rank_rows(self, msg, rows, first, count):
        page = rows[first:first + min(count, TOP_ROWS)]
        body = struct.pack("<II", len(rows), len(page))
        for cid, name, honor, value in page:
            body += (struct.pack("<I", cid) + wstr(name) + struct.pack("<BI", nation_of(cid), DIVISIONS.of(cid)) + wstr("")
                     + struct.pack("<BI", rank_for(honor), value))
        self.reply(msg, body)

    def send_my_rank(self, msg, cid, rows):
        place, value = next(((n, r[3]) for n, r in enumerate(rows) if r[0] == cid), (len(rows), 0))
        self.reply(msg, struct.pack("<II", place, value) if self.own_character(cid) else struct.pack("<II", len(rows), 0))

    def on_my_rank(self, msg):
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        self.send_my_rank(msg, cid, STORE.top(*self.rank_source(msg.type - 1, msg.body[4] if len(msg.body) >= 5 else 1)))

    # Contribution on a battlefront: the honor earned there. One front (14,14051): request u32 character id | u32 front,
    # reply u32, polled while the hall is open (Grand Battle Field list, Total Contribution). All fronts (14,14050):
    # u32 n | n x (u32 front | u32 contribution). From Game.dll 0x10356410 / 0x1035c190, not yet tried in game.
    def contribution(self, cid, front):
        return int(STORE.stats(cid).get(f"front{front}", 0)) if self.own_character(cid) else 0

    def on_front_contribution(self, msg):
        cid, front = struct.unpack_from("<II", msg.body) if len(msg.body) >= 8 else (0, 0)
        self.reply(msg, struct.pack("<I", self.contribution(cid, front)))

    def on_all_contribution(self, msg):
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        fronts = sorted(set(FRONT_OF.values()))
        self.reply(msg, struct.pack("<I", len(fronts))
                   + b"".join(struct.pack("<II", f, self.contribution(cid, f)) for f in fronts))

    def on_reset_talents(self, msg):
        # CGS_ResetCharacterTalent (14,14045), request: u32 character id. Empty reply; the observer (0x10355680) then
        # clears the talents on the client. Any other result shows that error text.
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        result = STORE.reset_talents(cid) if self.own_character(cid) else ERR_UNKNOWN
        log(f"{self.addr} forget talents cid={cid} -> {result}")
        if not result:
            STORE.add_log(cid, "Forgot all talents")
        self.reply(msg, b"", result=result)

    def on_all_medals(self, msg):
        # CGS_UpdateAllMedalInfo (14,14019). Reply read by CGS_UpdateAllMedalInfoObserver (0x1035e740):
        #   u32 count | count x (u16 medal id | str name | str description); icon = icon_medal_<id>.dds
        medals = medal_list()
        body = struct.pack("<I", len(medals))
        for mid, name, text in medals:
            body += struct.pack("<H", mid) + wstr(name) + wstr(text)
        self.reply(msg, body)

    def on_my_medals(self, msg):
        # CGS_UpdateMyMedal (14,14007), request: u32 character id. Reply read by CGS_UpdateMyMedalObserver
        # (0x1035b570): u32 count | count x u16 medal id
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        mine = medals_earned(STORE.stats(cid)) if STORE.by_id(cid) else []
        self.reply(msg, struct.pack("<I", len(mine)) + b"".join(struct.pack("<H", m) for m in mine))

    def on_all_badges(self, msg):
        # CGS_UpdateAllBadgeInfo (14,14027). Reply read by CGS_UpdateAllBadgeInfoObserver (0x1035b050), one entry
        # per badge grade: u32 count | count x (u16 badge id | str name | str grade text | u8 grade)
        rows = []
        for bid, stat, name, text, steps in BADGE_KINDS if BADGES_ENABLED else []:
            for g, need in enumerate(steps, 1):
                shown = need // 3600 if stat == "battle_time" else need
                rows.append(struct.pack("<H", bid) + wstr(name) + wstr(text.format(shown)) + struct.pack("<B", g))
        self.reply(msg, struct.pack("<I", len(rows)) + b"".join(rows))

    def on_my_badges(self, msg):
        # CGS_UpdateMyBadge (14,14028), request: u32 character id. Reply read by CGS_UpdateMyBadgeObserver
        # (0x1035b350): u32 count | count x (u16 badge id | u8 grade)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        mine = badges_earned(cid) if STORE.by_id(cid) and BADGES_ENABLED else []
        self.reply(msg, struct.pack("<I", len(mine)) + b"".join(struct.pack("<HB", b, g) for b, g in mine))

    def on_badge_progress(self, msg):
        # CGS_UpdateMyBadge (14,14028) as sent by the Info window, whose reply observer is CGS_GetCharacterAllBadge
        # (0x1035c780) -- not CGS_UpdateMyBadgeObserver's (u16 | u8) layout:
        #   u32 count | count x (u16 badge id | u8 grade | u32 progress (MyBadgeInfo +0x40))
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        mine = badges_earned(cid) if STORE.by_id(cid) and BADGES_ENABLED else []
        st = badge_counts(cid) if mine else {}
        stat_of = {bid: stat for bid, stat, _n, _t, _s in BADGE_KINDS}
        body = struct.pack("<I", len(mine))
        for bid, grade in mine:
            body += struct.pack("<HBI", bid, grade, int(st.get(stat_of[bid], 0)))
        self.reply(msg, body)

    def on_military(self, msg):
        # CGS_GetCharacterMilitarySuccesses (14,14056), request: u32 character id | u8 kind (1 battlefield, 2 arena).
        # Reply read by CGS_GetCharacterMilitarySuccesses (0x10356a50), Info window Battle tab:
        #   u32 battle time (s) | u32 victories | u32 kills | u32 deaths | u32 vehicles destroyed
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        kind = msg.body[4] if len(msg.body) >= 5 else 1
        st = STORE.stats(cid) if STORE.by_id(cid) else {}
        if kind == 1:
            vals = (int(st.get("battle_time", 0)), st.get("wins", 0), st.get("kills", 0), st.get("deaths", 0),
                    st.get("vehicles", 0))
        else:
            vals = (0, 0, 0, 0, 0)  # no arena yet
        self.reply(msg, struct.pack("<5I", *(int(v) for v in vals)))

    def on_event_log(self, msg):
        # CGS_GetCharacterLog (14,14003), request: u32 character id | u8 | u32 page (1-based) | u32 per page (50).
        # Reply read by CGS_GetCharacterLog (Game.dll 0x1035cb40) into CInfomationUI::SetLogInfo, newest first:
        #   u32 total | u32 count | count x (u32 id | u8 kind | str text (shown as " - text") | str time | 6 x u32)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        page, per = struct.unpack_from("<II", msg.body, 5) if len(msg.body) >= 13 else (1, 50)
        per = min(max(per, 1), 100)
        allines = STORE.event_log(cid)[::-1] if self.own_character(cid) else []
        lines = allines[(max(page, 1) - 1) * per:][:per]
        body = struct.pack("<II", len(allines), len(lines))
        for n, (when, kind, text) in enumerate(lines, 1):
            stamp = time.strftime("%m-%d %H:%M", time.localtime(when))
            body += struct.pack("<IB", n, kind) + wstr(text) + wstr(stamp) + bytes(24)
        self.reply(msg, body)

    def on_talent_costs(self, msg):
        # CGS_CharacterLearnTalentCost (14,14058). Reply read by CGS_CharacterLearnTalentCostObserver (0x1035b750):
        #   u32 count | count x (u32 talent id | u32 levels | levels x u32 points for that level)
        body = struct.pack("<I", len(TALENTS))
        for tid, (_fw, _col, _row, _rank, maxlvl) in TALENTS.items():
            body += struct.pack("<II", tid, maxlvl) + struct.pack(f"<{maxlvl}I", *([TALENT_COST] * maxlvl))
        self.reply(msg, body)

    def on_learn_talent(self, msg):
        # CGS_CharacterLearnTalent (14,14047), request: u32 character id | u32 talent id. The upgrade button.
        # Reply read by CGS_CharacterLearnTalentObserver (0x10355790).
        if len(msg.body) < 8:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, tid = struct.unpack_from("<II", msg.body)
        ok, err = False, 14004  # "This type does not exist."
        if self.own_character(cid) and tid in TALENTS:
            _fw, _col, _row, rank, maxlvl = TALENTS[tid]
            _total, remaining = self.talent_points(cid)
            honor = STORE.stats(cid).get("honor", 0)
            if rank_for(honor) < rank:
                err = 14007  # "Military rank is not enough to learn the robot."
            elif remaining < TALENT_COST:
                err = 14005  # "Do not have enough talent points."
            elif STORE.talents(cid).get(tid, 0) >= maxlvl:
                err = 14008  # "The robot has reached the highest level."
            else:
                ok = STORE.learn_talent(cid, tid, maxlvl)
        log(f"{self.addr} learn talent cid={cid} talent={tid} -> {'ok' if ok else 'refused'}")
        if ok:
            fw = TALENTS[tid][0]
            STORE.add_log(cid, f"Learned {PRODUCTS.get(fw, {}).get('name', fw)} level {STORE.talents(cid).get(tid, 0)}")
        # Reply: u32 remaining points (the client adds the level itself, then sets remaining)
        if not ok:
            return self.reply(msg, b"", result=err)
        self.reply(msg, struct.pack("<I", self.talent_points(cid)[1]))

    def on_talent_levels(self, msg):
        # CGS_UpdateCharacterTalentPoint (14,14044), request: u32 character id. Reply read by
        # CGS_UpdateCharacterTalentPointObserver (0x1035bfc0): u32 count | count x (u32 talent id | u8 level)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        levels = STORE.talents(cid) if self.own_character(cid) else {}
        body = struct.pack("<I", len(levels))
        for tid, lvl in levels.items():
            body += struct.pack("<IB", int(tid), lvl)
        self.reply(msg, body)

    def on_goods_in_sell(self, msg):
        # GS_UpdateGoodsInSell (24,24010), request: u32 | u32 | u32 (seen 2, 1, 0x7fffffff). Reply read by
        # GS_UpdateGoodsInSellObserver (0x103599d0), one 0x80-byte record per goods at manager +0x234:
        #   u32 | u32 count | count x (u32 goods id | str | str | str | u8 | u32 picture id (GoodsPic_<n>.dds)
        #   | u32 item id (looked up with 24002) | u32 credit price | u32 | u32 crystal price (-1 = not for
        #   crystal) | u32 | u32 uses | u32 minutes (> 1000000 = forever) | u8 filter (1 Crystal, 2 Credit))
        # CMarketUI::SelectSort (0x10550460) lists the goods whose filter byte matches the clicked filter.
        body = struct.pack("<II", 0, len(SHOP))
        for gid, (pid, crystal, credit, days) in enumerate(SHOP, 1):
            minutes = 2000000 if days == 0 else days * 1440
            body += struct.pack("<I", gid) + wstr("") + wstr("") + wstr("")
            body += struct.pack("<B8IB", 0, pid, pid, credit, 0, crystal & 0xFFFFFFFF, 0, 0, minutes, 1 if crystal >= 0 else 2)
        self.reply(msg, body)

    def on_points(self, msg):
        # GS_UpdateCharacterPoint (24,24020), request: u32 character id. Reply: u32 points (Credit).
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        points = STORE.stats(cid)["points"] if self.own_character(cid) else 0  # nobody reads another player's balance
        self.reply(msg, struct.pack("<I", int(points)))

    # Chat, tried with the real client. Hall: the Lobby tab sends (21,21513) str text, shown from (21,21514); whispers are
    # (21,21051) str name | str text, shown from (21,21200), and the client also has (21,21032) with that layout. Battle: see
    # on_chat_channel. (21,21052), shown from (21,21211), is from Game.dll only. All shown lines are u32 character id |
    # str name | str text. The client shows its own whispers. A line starting with ! is a GM command: / is taken by the
    # client's own commands.
    def chat_text(self, msg, off=0):
        """The cleaned line and the offset after it, or None when it can not be sent now."""
        if msg.flags & MSG_REQUEST:
            self.reply(msg, bytes(DEFAULT_REPLY_SIZE))
        now = time.time()
        if not self.character or now < self.next_chat:
            return None
        self.next_chat = now + CHAT_EVERY
        try:
            text, off = read_wstr(msg.body, off)
        except ValueError:
            return None
        text = clean_line(text)
        muted = STORE.muted_until(self.character["id"]) if text and not text.startswith("!") else 0
        if muted:
            self.chat_line(21200, "Server", f"You can not chat {fmt_until(muted)}")
            return None
        return (text, off) if text else None

    def push(self, catalog, type_, body):
        self.outbox.append(Message(catalog, type_, flags=MSG_MULTI1, multi=0, body=body))
        self.outbox_ready.set()

    def chat_line(self, type_, name, text, cid=0):
        self.outbox.append(Message(21, type_, flags=MSG_MULTI1, multi=0,
                                   body=struct.pack("<I", cid) + wstr(name) + wstr(text)))
        self.outbox_ready.set()

    def outbox_loop(self):
        """A player who stops reading blocks only this thread, and loses old lines when the queue is full."""
        while not self.gone:
            self.outbox_ready.wait()
            self.outbox_ready.clear()
            try:
                while self.outbox:
                    self.send_message(self.outbox.popleft())
            except OSError:
                return

    def chat_to_all(self, msg, type_, include_self, same_match=False, off=0, same_side=False):
        line = self.chat_text(msg, off)
        if not line:
            return
        if line[0].startswith("!"):
            return self.gm_chat(line[0][1:])
        if same_match and self.match is None:
            return
        name = self.character["name"]
        log(f"[chat] {name}: {line[0]}")
        side = nation_of(self.character["id"])
        with ONLINE_LOCK:
            sessions = list(ONLINE.values())
        for s in sessions:
            if (s.character and (include_self or s is not self) and not s.blocks(self)
                    and (not same_match or s.match == self.match)
                    and (not same_side or nation_of(s.character["id"]) == side)):
                s.chat_line(type_, name, line[0], self.character["id"])

    def on_chat_broadcast(self, msg):
        self.chat_to_all(msg, 21514, True)

    def on_chat_battle(self, msg):
        """Local chat (21,21052), ChatManager::SendMessage (0x1038816b), channel 3: u32 n | n x u32 robot owner | u32 own
        id | str text. The client lists the players of its side within 300 of its robot; that list is not trusted, the
        line goes to the match. The battle box has no tab for this channel."""
        n = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else None
        if n is None or n > NEARBY_MAX or len(msg.body) < 8 + 4 * n:
            if msg.flags & MSG_REQUEST:
                self.reply(msg, bytes(DEFAULT_REPLY_SIZE))
            return
        self.chat_to_all(msg, 21211, False, same_match=True, off=8 + 4 * n, same_side=True)

    def on_chat_service(self, msg):
        """A message to the staff typed in the battle chat box (21,21003), ChatManager::SendMessage (0x10388043), channel
        7: str text. A keyboard shortcut picks that channel; the box's GM button opens the question window instead
        (on_question). Both end up in the same list."""
        line = self.chat_text(msg)
        if not line:
            return
        if line[0].startswith("!"):
            return self.gm_chat(line[0][1:])
        if self.ask_staff(self.character["id"], 1, line[0]):
            # the same answer with or without staff online: a cheater could ask to see if anyone watches
            self.chat_line(21200, "Server", "Your message was sent to the staff")

    def ask_staff(self, cid, kind, text, parent=0):
        """Save a question and show it to the GMs online, as a whisper from the player. False when it is refused; the
        player is told why."""
        wait = math.ceil(self.next_service - time.time())
        if wait > 0:
            self.chat_line(21200, "Server", f"Wait {wait} s before you write to the staff again")
            return False
        n = QUESTIONS.ask(cid, kind, text, parent)
        if not n:
            self.chat_line(21200, "Server", "Your message was not saved, try again later" if n is None else
                           "Wait until the staff has answered your earlier messages")
            return False
        self.next_service = time.time() + SERVICE_EVERY
        name = STORE.by_id(cid)["name"]
        log(f"[service] #{n} {name}: {text}")
        level = GM_LEVEL["admin" if kind == QUESTIONS.ABOUT_GM else "gm"]
        with ONLINE_LOCK:
            staff = [s for s in ONLINE.values() if s.character and s.gm_level >= level and s is not self]
        for s in staff:
            s.chat_line(21200, name, f"[Service #{n}] {text}"[:CHAT_MAX], cid)
        return True

    # The Market window (dialog 0x6a, CMarketUI): credits for Crystal between players. Read from Game.dll 2026-12-23, not
    # tried in game. side: 1 sells credits, 2 buys them. All replies without fields make the client ask for its lists.
    def on_market_order(self, msg):
        """(36,36001): u32 character id | u8 side | u32 credits | u32 Crystal per credit. The reply has no body."""
        if len(msg.body) < 13:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, side, amount, price = struct.unpack_from("<IBII", msg.body)
        now = time.time()
        if not self.own_character(cid) or now < self.next_order:
            return self.reply(msg, b"", result=ERR_UNKNOWN)
        self.next_order = now + ORDER_EVERY
        error, met = MARKET.place(self.account, cid, side, amount, price)
        log(f"{self.addr} market order cid={cid} side={side} {amount} at {price} -> {error or f'{len(met)} trades'}")
        self.reply(msg, b"", result=error)
        if met:
            with ONLINE_LOCK:
                online = {s.character["id"]: s for s in ONLINE.values() if s.character}
            for other, their_side in met:
                if other in online:  # ReportOrderBargain (36,36007): u8 side of the order that traded
                    online[other].outbox.append(Message(36, 36007, flags=MSG_MULTI1, multi=0, body=bytes([their_side])))
                    online[other].outbox_ready.set()

    def on_market_close(self, msg):
        """(36,36002): u32 character id | u8 side | u32 order number. The reply has no body; the client then tells how
        much was traded, from the order it had on screen, and loads both balances."""
        if len(msg.body) < 9:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, side, n = struct.unpack_from("<IBI", msg.body)
        error = MARKET.close(cid, side, n) if self.own_character(cid) else ERR_UNKNOWN
        log(f"{self.addr} market close cid={cid} side={side} order={n} -> {error}")
        self.reply(msg, b"", result=error)

    def on_market_mine(self, msg):
        """(36,36003): u32 character id | u8 side. Reply (0x1054d4c0): u32 n (0 or 1) | n x (u32 number | u32 credits |
        u32 price | u32 credits in the order | u32 Crystal in the order | str | str). A sell order shows the credits
        left in it, a buy order the credits asked for less those in it."""
        if len(msg.body) < 5:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, side = struct.unpack_from("<IB", msg.body)
        if not self.own_character(cid):
            return self.reply(msg, b"", result=ERR_UNKNOWN)
        with STORE.lock:
            o = db.market_order(MARKET.con, cid, side)
        self.reply(msg, struct.pack("<6I", 1, o[0], *o[3:7]) + wstr("") + wstr("") if o else struct.pack("<I", 0))

    def on_market_top(self, msg):
        """(36,36006): u8 side. Reply (0x1054fda0): u32 n | n x (u32 number | u32 credits | u32 price | str | str), five at
        most. The strings are not shown, so the names of the players are not in them."""
        if not msg.body:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        side = msg.body[0]
        with STORE.lock:
            rows = db.best_market_orders(MARKET.con, side, MARKET.TOP) if side in MARKET.NO_ORDER else []
        self.reply(msg, struct.pack("<I", len(rows)) + b"".join(
            struct.pack("<3I", o[0], o[5] if side == db.SELL else o[3] - o[5], o[4]) + wstr("") + wstr("") for o in rows))

    def on_market_trades(self, msg):
        """(36,36005): u32 character id | u32 first row (from 1) | u32 rows (50). Reply (0x10552a70): u32 of all rows | u32
        n | n x (u32 number | u32 credits | u32 price | u32 total | u8 side | str date)."""
        if len(msg.body) < 12:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, first, most = struct.unpack_from("<III", msg.body)
        if not self.own_character(cid):
            return self.reply(msg, b"", result=ERR_UNKNOWN)
        with STORE.lock:
            total, rows = db.market_trades_of(MARKET.con, cid, int(time.time()) - MARKET.KEEP, max(first, 1) - 1,
                                              min(most, MARKET.PAGE))
        self.reply(msg, struct.pack("<II", total, len(rows)) + b"".join(
            struct.pack("<4IB", n, points, price, points * price, db.SELL if seller == cid else db.BUY)
            + wstr(time.strftime("%Y-%m-%d", time.localtime(at))) for n, at, points, price, seller, _ in rows))

    def on_market_curve(self, msg):
        """(36,36008) the last day by hour, (36,36009) the last month by day. Reply (0x10551ad0): u32 n | n x (u32 | u32 | u32
        | u32 | str time). The window draws the 2nd as bars ("Dealing Amount", left) and the 4th as a line ("Price",
        right). It writes the day at "00:00:00", the month at day 01."""
        rows = MARKET.curve(3600, 24) if msg.type == 36008 else MARKET.curve(86400, 30)
        self.reply(msg, struct.pack("<I", len(rows)) + b"".join(
            struct.pack("<4I", *(min(v, 0x7FFFFFFF) for v in row[:4])) + wstr(row[4]) for row in rows))

    def on_market_price(self, msg):
        """(36,36010): no fields. Reply (0x1054be90): u32 the last trade's price."""
        with STORE.lock:
            price = db.last_market_price(MARKET.con)
        self.reply(msg, struct.pack("<I", price))

    # The question window (dialog 0x81, CGMAskUI), opened with the lobby's Service button and the battle chat box's GM
    # button; read from Game.dll 2026-12-23, not tried in game.
    def on_question(self, msg):
        """request_AddPlayerAsk (21,21529): u32 character id | u32 number of the question it goes on from, else 0 | u8
        kind (1 Seek Help, 2 BUG Submit, 3 Report, 4 Complaint GM) | str text. The reply has no body; on result 0 the
        client asks for the list, else it shows the result's error text. It lets a player have five unanswered."""
        try:
            cid, parent, kind = struct.unpack_from("<IIB", msg.body)
            kind = kind or 1  # none picked
            text = clean_line(read_wstr(msg.body, 9)[0], QUESTIONS.TEXT_MAX)
        except (struct.error, ValueError):
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        ok = self.own_character(cid) and kind in QUESTIONS.KINDS and text and self.ask_staff(cid, kind, text, parent)
        self.reply(msg, b"", result=0 if ok else ERR_UNKNOWN)

    def on_questions(self, msg):
        """request_GetLastMonthPlayerAskByCharacterID (21,21533): u32 character id | u32 rows to skip (0) | u32 rows (10).
        Reply (0x103893f0): u32 n | n x (u32 number | u32 | u8 kind | u32 | str | u32 | str GM's name | str question | str
        answer | u8 1 waiting, 2 answered | str time asked | str time answered). The staff's names are not told."""
        if len(msg.body) < 12:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, skip, most = struct.unpack_from("<III", msg.body)
        if not self.own_character(cid):
            return self.reply(msg, b"", result=ERR_UNKNOWN)
        rows, body = QUESTIONS.of(cid, skip, most), b""
        for n, _, parent, kind, at, text, answer, answered in rows:
            when = [time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "" for t in (at, answered)]
            body += (struct.pack("<IIBI", n, parent, kind, cid) + wstr("") + struct.pack("<I", 0) + wstr("Staff")
                     + wstr(text) + wstr(answer) + struct.pack("<B", 2 if answered else 1) + wstr(when[0]) + wstr(when[1]))
        self.reply(msg, struct.pack("<I", len(rows)) + body)

    def on_gift_card(self, msg):
        """GS_ActivePresentCard (24,24023), "Please enter the gift card." in the shop, warehouse and lobby: u32 character id |
        str code. Reply on result 0: str, shown under "Gift card exchange success."; else the result's error text."""
        try:
            cid = struct.unpack_from("<I", msg.body)[0]
            code, _ = read_wstr(msg.body, 4)
        except (struct.error, ValueError):
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        now = time.time()
        if not self.own_character(cid) or now < self.next_card:
            return self.reply(msg, b"", result=GIFT_CARDS.UNKNOWN)
        self.next_card = now + CARD_EVERY
        text, error = GIFT_CARDS.redeem(self.account, cid, code)
        log(f"{self.addr} gift card cid={cid} -> {text or error}")  # never the code
        self.reply(msg, b"" if error else wstr(text), result=error)

    def on_chat_channel(self, msg):
        """The battle chat box (21,21004): u16 channel | str text. Channel 5 is its Country tab, seen in game. The client
        does not show its own line. Country reaches the players of the sender's side in its match (real client
        2026-11-17: an Alliance player got a Federal player's line before this)."""
        channel = struct.unpack_from("<H", msg.body)[0] if len(msg.body) >= 2 else 0
        if channel == 5:
            self.chat_to_all(msg, 21204, True, same_match=True, off=2, same_side=True)
        elif channel == 2:
            self.chat_division(msg, off=2)
        elif channel in SQUAD_CHANNELS:
            self.chat_squad(msg, off=2)
        elif self.character:
            log(f"[chat] {self.character['name']}: unknown channel {channel}")

    def on_chat_group(self, msg):
        """Group chat (21,21063), ChatManager::SendMessage (0x10387d91): u32 n | n x u32 character id | str text. The
        client lists the members of its group (GroupManager::GetGroup of the local character's +0xe8); the server
        sends the line to the sender's squad instead, shown from (21,21202), CHATMESSAGEUI_GROUP ("[Division]" in
        English, a mistranslation of the battle group)."""
        n = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else None
        if n is None or n > SQUAD_MAX * 4 or len(msg.body) < 4 + 4 * n:
            if msg.flags & MSG_REQUEST:
                self.reply(msg, bytes(DEFAULT_REPLY_SIZE))
            return
        self.chat_squad(msg, 4 + 4 * n, GROUP_CHAT)

    def chat_squad(self, msg, off, shown=None):
        """Squad channel: the line goes to the sender's battle squad, the sender too, shown from (21,21203), which the
        client labels CHATMESSAGEUI_DETACHMENT, "[Squadron Team]" (or as shown)."""
        shown = shown or SQUAD_CHAT
        line = self.chat_text(msg, off)
        if not line:
            return
        if line[0].startswith("!"):
            return self.gm_chat(line[0][1:])
        squad, name = self.squad, self.character["name"]
        if not squad:
            return self.chat_line(21200, "Server", "You are not in a squad: /a N makes squad N, /e N joins it")
        log(f"[squad] {name}: {line[0]}")
        with ONLINE_LOCK:
            sessions = [s for s in ONLINE.values() if s.character and s.squad == squad and not s.blocks(self)]
        for s in sessions:
            s.chat_line(shown, name, line[0], self.character["id"])

    def chat_division(self, msg, off):
        """Division channel: the line goes to the online members of the sender's division."""
        line = self.chat_text(msg, off)
        did = DIVISIONS.of(self.character["id"]) if line else 0
        if not did:
            return
        if line[0].startswith("!"):
            return self.gm_chat(line[0][1:])
        name, members = self.character["name"], set(DIVISIONS.members(did))
        log(f"[division {did}] {name}: {line[0]}")
        with ONLINE_LOCK:
            sessions = [s for s in ONLINE.values() if s.character and s.character["id"] in members and not s.blocks(self)]
        for s in sessions:
            s.chat_line(DIVISION_CHAT, name, line[0], self.character["id"])

    def on_chat_private(self, msg):
        try:
            target = read_wstr(msg.body, 0)
        except ValueError:
            target = None
        line = self.chat_text(msg, target[1]) if target else None
        if not line:
            return
        if line[0].startswith("!"):
            return self.gm_chat(line[0][1:])
        with ONLINE_LOCK:
            other = next((s for s in ONLINE.values() if s.character and s.character["name"].lower() == target[0].lower()), None)
        if other and not other.blocks(self):  # someone who blocked you looks the same as someone offline
            other.chat_line(21200, self.character["name"], line[0], self.character["id"])
        else:
            self.chat_line(21200, "Server", f"{target[0][:32]} is not online")

    def blocks(self, other):
        return other.character["id"] in self.character.get("blocked", [])

    # Friend and block lists, tried with the real client. Get (21,21522 / 21523): u32 character id ->
    # u32 n | n x (u32 id | str name | u32 state), read by CHAT_GetFriendListFormDBObserver 0x1035edb0. Add (21,21524 /
    # 21526): u32 character id | str | str -> str name | u32 id. Remove (21,21525 / 21527): u32 character id | u32 id,
    # empty reply. One add string is the target and the other is our own name.
    def contact_owner(self, msg):
        """The character id at the start of the request, if it is ours. Otherwise answers with an error."""
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else None
        if cid is None or not self.own_character(cid):
            self.reply(msg, result=ERR_UNKNOWN)
            return None
        return cid

    def contact_list(self, msg, kind):
        cid = self.contact_owner(msg)
        if cid is None:
            return
        with ONLINE_LOCK:
            online = {s.character["id"] for s in ONLINE.values() if s.character}
        rows = [(i, STORE.by_id(i)) for i in STORE.contacts(cid, kind)]
        rows = [(i, c) for i, c in rows if c]
        body = struct.pack("<I", len(rows))
        for i, c in rows:
            body += struct.pack("<I", i) + wstr(c["name"]) + struct.pack("<I", int(i in online))
        self.reply(msg, body)

    def contact_add(self, msg, kind):
        cid = self.contact_owner(msg)
        if cid is None:
            return
        now = time.time()
        try:
            first, off = read_wstr(msg.body, 4)
            second = read_wstr(msg.body, off)[0]
        except ValueError:
            return self.reply(msg, result=ERR_UNKNOWN)
        me = STORE.by_id(cid)["name"].lower()
        other = STORE.id_of_name(second if first.lower() == me else first)
        if now < self.next_contact or other is None or other == cid or not STORE.set_contact(cid, kind, other, True):
            return self.reply(msg, result=ERR_UNKNOWN)
        self.next_contact = now + CHAT_EVERY
        self.reply(msg, wstr(STORE.by_id(other)["name"]) + struct.pack("<I", other))

    def contact_remove(self, msg, kind):
        cid = self.contact_owner(msg)
        if cid is None:
            return
        if len(msg.body) < 8 or time.time() < self.next_contact:
            return self.reply(msg, result=ERR_UNKNOWN)
        self.next_contact = time.time() + CHAT_EVERY
        STORE.set_contact(cid, kind, struct.unpack_from("<I", msg.body, 4)[0], False)
        self.reply(msg, b"")

    def on_friends(self, msg):
        self.contact_list(msg, "friends")

    def on_blocked(self, msg):
        self.contact_list(msg, "blocked")

    def on_add_friend(self, msg):
        self.contact_add(msg, "friends")

    def on_add_blocked(self, msg):
        self.contact_add(msg, "blocked")

    def on_remove_friend(self, msg):
        self.contact_remove(msg, "friends")

    def on_remove_blocked(self, msg):
        self.contact_remove(msg, "blocked")

    def gm_chat(self, line):
        word, _, rest = line.partition(" ")
        if word.lower() == "order":  # any player: only a side's commander gets through (give_order)
            return self.order(rest)
        if ROLE != "gate":
            self.gm_reply(gm_command(self.account, line))
        elif UPLINK:
            UPLINK.send("gm", account=self.account, line=line)
        else:
            self.gm_reply("the login server does not answer")

    def order(self, text):
        muted = STORE.muted_until(self.character["id"])
        where = self.match
        if muted:
            reply = f"You can not chat {fmt_until(muted)}"
        elif not where:
            reply = "You are not in a battle"
        elif where[0] == "here":
            reply = give_order(self.account, text)
        else:
            link = next((g for g in list(LINKS) if id(g) == where[0]), None)
            reply = ask(link, "order", "The battle server does not answer", account=self.account, text=text)                 if link else "You are not in a battle"
        if reply:
            self.gm_reply(reply)

    def gm_reply(self, text):
        for row in text.splitlines()[:10]:
            self.chat_line(21200, "Server", row[:CHAT_MAX])

    def on_quick_suites(self, msg):
        # CGS_CharacterQuickSuite (14,14004), request: u32 character id | u8. Loadout presets of the Robot Roof.
        # Reply read by CGS_CharacterQuickSuite_Observer (0x10401eb0): u32 n | n x (u32 preset id | str text), the text
        # as the client saved it with 14005. The client parses it itself (name and numbers, space separated).
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else None
        self.reply(msg, quick_suites_body(cid if self.own_character(cid) else None))

    def on_save_quick_suite(self, msg):
        # CGS_SaveCharacterQuickSuite (14,14005), request (sent from Game.dll 0x106afdb0): u32 preset id | str text,
        # "name a b c d k <k numbers> m <m numbers>". The ack has no body; a refusal shows "save failed".
        # The text is only ever sent back to the same character, but is still kept short and to plain characters.
        try:
            sid = struct.unpack_from("<I", msg.body)[0]
            text, _ = read_wstr(msg.body, 4)
        except (struct.error, ValueError):
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        ok = (self.character is not None and len(text) <= MAX_SUITE_TEXT and text.isprintable()
              and STORE.save_suite(self.character["id"], sid, text))
        log(f"{self.addr} save quick suite {sid} -> {'ok' if ok else 'refused'}")
        self.reply(msg, b"", result=0 if ok else ERR_UNKNOWN)

    # The client's own GM commands, read from Game.dll 2026-11-05 (ChatManager::SendMessage, 0x10386600): a chat line
    # starting with / from a character whose GM byte is set (GM level 101..110 in CharacterOnline). Each one becomes
    # the same command as typed with !, so the role is checked again where the roles are, and logged. /tell <name>
    # <text> is the normal whisper (21,21032).
    def on_gm_kick(self, msg):
        # /kick <name> <number>: (13,13041) u32 character id | str name | u32 number (not known; logged). The ack has
        # no body; GMKickResObserver shows "Kick %s Success!" for result 0, else "Kick %s Failed!".
        try:
            name, off = read_wstr(msg.body, 4)
            number = struct.unpack_from("<I", msg.body, off)[0]
        except (ValueError, struct.error):
            return self.reply(msg, result=ERR_PROTOCOL)
        with ONLINE_LOCK:
            target = next((s for s in ONLINE.values()
                           if s.character and s.character["name"].lower() == name.lower()), None)
        if not self.gm_level or not self.own_character(struct.unpack_from("<I", msg.body)[0]) or not target:
            return self.reply(msg, result=ERR_UNKNOWN)
        log(f"[gm] {self.account!r} /kick {name[:32]!r} {number}")
        self.reply(msg)
        self.gm_chat(f"kick {target.account}")

    def gm_text(self, msg, off):
        """The text of a GM / line at off (after the request's numbers), or None."""
        line = self.chat_text(msg, off) if len(msg.body) >= off else None
        return line[0] if line and self.gm_level else None

    def on_gm_announce(self, msg):
        # /announce <kind> [<number> when kind is 1] <text>: (21,21030) u16 kind | u32 | str text
        text = self.gm_text(msg, 6)
        if text:
            self.gm_chat(f"notice {text}")

    def on_gm_say(self, msg):
        # /say <kind> <number> [<number> when kind is 2] <text>: (21,21031) u16 kind | u32 | u32 | str text
        text = self.gm_text(msg, 10)
        if text:
            self.gm_chat(f"notice {text}")

    def on_gm_banchat(self, msg):
        # /banchat <id> [<name> when the id is 0] <minutes>: (21,21008) u32 character id | str name (only when the id
        # is 0) | u32 seconds (the client sends minutes x 60). 0 minutes unmutes.
        try:
            cid = struct.unpack_from("<I", msg.body)[0]
            name, off = read_wstr(msg.body, 4) if cid == 0 else ((STORE.by_id(cid) or {}).get("name", ""), 4)
            secs = struct.unpack_from("<I", msg.body, off)[0]
        except (ValueError, struct.error):
            return self.reply(msg, result=ERR_PROTOCOL)
        if msg.flags & MSG_REQUEST:
            self.reply(msg)
        name = clean_line(name).split(" ")[0]
        if self.gm_level and name:
            self.gm_chat(f"mute {name} {max(1, secs // 60)}m" if secs else f"unmute {name}")

    def own_character(self, cid):
        """True when cid is one of this session's account characters (never trust ids from the client)."""
        return self.account is not None and STORE.find(self.account, cid) is not None

    def on_buy(self, msg):
        # GS_RequestBuyGoods (24,24021), request (sender 0x106adb10): u32 character id | str receiver (empty: for
        # yourself; else the name typed in the buy window, a gift) | u8 1 Crystal, 2 Credit | u32 goods id. The reply
        # has no body: result 0 = bought (the client then re-reads money 24019 and items 24006), otherwise the client
        # shows the error text for that result code.
        try:
            cid = struct.unpack_from("<I", msg.body)[0]
            receiver, off = read_wstr(msg.body, 4)
            currency, gid = struct.unpack_from("<BI", msg.body, off)
        except (struct.error, ValueError):
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        if not self.own_character(cid) or not 1 <= gid <= len(SHOP):
            log(f"{self.addr} buy refused: cid={cid} goods={gid}")
            return self.reply(msg, b"", result=24004)  # "Such items do not exist."
        pid, crystal, credit, days = SHOP[gid - 1]
        field, price = ("money", crystal) if crystal >= 0 else ("points", credit)
        to = None
        if receiver:
            to = STORE.id_of_name(receiver)
            error = gift_error(cid, to, field)
            if error:
                log(f"{self.addr} gift refused: cid={cid} to={receiver[:32]!r} goods={gid} ({error})")
                return self.reply(msg, b"", result=error)
            to = None if to == cid else to
        ok = STORE.buy(cid, {"goods": gid, "item": pid, "days": days, "expires": 0, "active": False}, field, price, to)
        log(f"{self.addr} buy cid={cid} goods={gid} item={pid} {field}-{price} currency={currency}"
            f"{'' if to is None else f' for cid={to}'} -> {'ok' if ok else 'refused'}")
        if ok:
            unit = "Crystal" if field == "money" else "Credit"
            what = PRODUCTS.get(pid, {}).get("name", pid)
            if to is None:
                STORE.add_log(cid, f"Bought {what} for {price} {unit}")
            else:
                me, them = STORE.by_id(cid)["name"], STORE.by_id(to)["name"]
                STORE.add_log(cid, f"Gave {them} {what} for {price} {unit}")
                STORE.add_log(to, f"{me} gave you {what}")
                tell_here(them, f"{me} gave you {what}. It is in your Warehouse.")
        # 24010 "Crystal of your balance is insufficient", 24011 "Your credit is not enough"
        self.reply(msg, b"", result=0 if ok else (24010 if field == "money" else 24011))

    def on_packages(self, msg):
        # GS_RequestSuiteInSelling (24,24028), request: u32 0xffff | u32 1 (not read). Reply read by
        # GS_RequestSuiteInSellingObserver (0x1035a6f0), one 0x80-byte record per package at manager +0x244:
        #   u32 | u32 count | count x (u32 package id | str (+4) | str (+0x3c) | u32 picture id (GoodsPic_<n>.dds, +0x64;
        #   the cell's title is the 24002 name of this id too) | u32 item id (+0x68, must be one the client knows, else
        #   the cell is left out) | u32 credit price (+0x6c) | u32 (+0x70) | u32 crystal price (+0x74, -1 = not for
        #   crystal) | u32 (+0x78))
        # CMarketUI::OnSuiteUpdated (0x10550110) shows "%d Crystal" when there is a crystal price, else "%d Credits".
        # Real client 2026-11-05: the tab only shows the packages from the second time it is opened; the first time it
        # still shows the License tab's goods.
        body = struct.pack("<II", 0, len(PACKAGES))
        for pkg_id, name, items, crystal, credit, _days in PACKAGES:
            contents = ", ".join(PRODUCTS.get(i, {}).get("name", str(i)) for i in items)
            body += struct.pack("<I", pkg_id) + wstr(name) + wstr(contents)
            body += struct.pack("<6I", pkg_id, pkg_id, credit, 0, crystal & 0xFFFFFFFF, 0)
        self.reply(msg, body)

    def on_buy_package(self, msg):
        # (24,24029) buy a package, request: u32 character id | u8 currency (1 = Crystal, else Credit) | u32 package
        # id. The reply has no body: on result 0 the client asks for money (24019) or points (24020), then the in-use
        # list (24006); otherwise it shows the error text for the result code.
        if len(msg.body) < 9:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, currency, pkg_id = struct.unpack_from("<IBI", msg.body)
        pkg = package(pkg_id)
        if not self.own_character(cid) or not pkg:
            log(f"{self.addr} package buy refused: cid={cid} package={pkg_id}")
            return self.reply(msg, b"", result=24004)  # "Such items do not exist."
        _, name, _, crystal, credit, _ = pkg
        field, price = ("money", crystal) if currency == 1 else ("points", credit)
        if price < 0:
            return self.reply(msg, b"", result=24004)
        ok = STORE.buy(cid, package_items(pkg), field, price)
        log(f"{self.addr} package buy cid={cid} package={pkg_id} {field}-{price} -> {'ok' if ok else 'refused'}")
        if ok:
            STORE.add_log(cid, f"Bought {name} for {price} {'Crystal' if field == 'money' else 'Credit'}")
        self.reply(msg, b"", result=0 if ok else (24010 if field == "money" else 24011))

    def on_my_goods(self, msg):
        # GS_RequestMyGoods (24,24011), request: u32 character id | u8 | u32 | u32 (seen 2, 1, 10000).
        # Reply read by GS_RequestMyGoodsObserver (0x10355f90): u32 | u32 count | count x (u32 instance id
        # | u32 goods id). These are bought, not yet activated goods (Warehouse "Not Activated").
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        items = STORE.items(cid) if self.own_character(cid) else []
        mine = [(n, it) for n, it in enumerate(items, 1) if not it.get("active") and "goods" in it]
        body = struct.pack("<II", len(mine), len(mine))
        for n, it in mine:
            body += struct.pack("<II", n, it["goods"])
        self.reply(msg, body)

    def on_my_active_goods(self, msg):
        # GS_RequestMyActivedGoods (24,24003), same request as 24011. Reply read by
        # GS_RequestMyActivedGoodsObserver (0x10359dd0): u32 | u32 count | count x (u32 | u32 | str | u8)
        #   (u32 item id (+0xc, picture) | u32 instance id (+0x10) | str expiry date (the client cuts it at the
        #   first ':') | u8 1; 0 = expired)
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        items = STORE.items(cid) if self.own_character(cid) else []
        now = int(time.time())
        act = [(n, it) for n, it in enumerate(items, 1)
               if it.get("active") and "goods" in it and (it["expires"] == 0 or it["expires"] > now)]
        body = struct.pack("<II", len(act), len(act))
        for n, it in act:
            when = "" if it["expires"] == 0 else time.strftime("%Y-%m-%d ", time.localtime(it["expires"]))
            body += struct.pack("<II", it["item"], n) + wstr(when) + b"\1"
        self.reply(msg, body)

    def on_activate_goods(self, msg):
        # GS_RequestActiveGoods (24,24015), request: u32 character id | u32 instance id. No reply body; on result 0
        # the client calls CWareHouseUI::OnActiveGoods and re-reads the warehouse lists.
        if len(msg.body) < 8:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, n = struct.unpack_from("<II", msg.body)
        ok = self.own_character(cid) and STORE.activate(cid, n)
        log(f"{self.addr} activate cid={cid} instance={n} -> {'ok' if ok else 'refused'}")
        if ok:
            it = STORE.items(cid)[n - 1]
            STORE.add_log(cid, f"Activated {PRODUCTS.get(it['item'], {}).get('name', it['item'])}")
        self.reply(msg, b"", result=0 if ok else 24005)  # "This activated item does not exist."

    def on_items_in_use(self, msg):
        # GS_UpdateItemInUse (24,24006), request: u32 character id. Reply read by GS_UpdateItemInUseObserver
        # (0x10359550): u32 slots | u32 count | count x (u32 slot (1-based) | u32 item id | u8 | u32 minutes left
        # | str). Slots is how many in-use slots the character has (vector at character +0x3e4, 0x58 each).
        # Items listed here count as equipped: the warehouse hides them.
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        items = [it for it in STORE.items(cid) if in_use_slot(it)] if self.own_character(cid) else []
        now = int(time.time())
        items = [it for it in items if it.get("active") and (it["expires"] == 0 or it["expires"] > now)]
        body = struct.pack("<II", IN_USE_SLOTS, len(items))
        for it in sorted(items, key=lambda it: it["equipped"]):
            left = 2000000 if it["expires"] == 0 else (it["expires"] - now) // 60
            body += struct.pack("<IIBI", it["equipped"], it["item"], 0, left) + wstr("")
        self.reply(msg, body)

    def on_expired_items(self, msg):
        # GS_RequestExpiredItem (24,24025), sent by CWareHouseUI::ShowExpired: u32 character id | u8. Reply read by
        # GS_RequestExpiredItemObserver (0x103566f0): u32 n | n x (u32 item id | u8 (not known, 0 sent)). The client
        # empties its expired list (+0x264 of the item manager) and adds each item id.
        cid = struct.unpack_from("<I", msg.body)[0] if len(msg.body) >= 4 else 0
        gone = STORE.expired(cid) if self.own_character(cid) else []
        self.reply(msg, struct.pack("<I", len(gone)) + b"".join(struct.pack("<IB", i, 0) for i in gone))

    def on_set_in_use(self, msg):
        # GS_SetItemInUse (24,24007), sent when an item is dropped in the hall Warehouse (CWareHouseUI drop,
        # 0x10691440; sender 0x106ad960): u32 character id | u32 item id | u32 slot. Slot is 1-based for a slot
        # control, 0 when an in-use item is dropped back on the list. No reply body: on result 0 the client puts
        # the item in that slot itself (character +0x3e4), or takes it out.
        if len(msg.body) < 12:
            return self.reply(msg, b"", result=ERR_PROTOCOL)
        cid, item, slot = struct.unpack_from("<III", msg.body)
        ok = self.own_character(cid) and STORE.set_in_use(cid, item, slot)
        log(f"{self.addr} set in use cid={cid} item={item} slot={slot} -> {'ok' if ok else 'refused'}")
        self.reply(msg, b"", result=0 if ok else 24005)  # "This activated item does not exist."

    # Divisions (the client's Team), read from Game.dll 2026-11-17, not tried in game yet. Who acts is always this
    # session's character: the ids at the start of requests are not trusted. Layouts (requests -> replies):
    #   (15,15003) create: u32 character | str name | str short name | str -> u32 division id
    #   (15,15023) info: u32 division -> str name | u32 id | u8 level | u8 | u8 | str | str created | u32 leader id
    #     | str leader name | u32 members | u32 online | str | str short name | u32 record | u32 member limit
    #     | u32 crystal | u32 | u32 | u32  (UpdateTeamInfoObserver 0x103b9580, CTeamListUI::UpdateMyTeamInfo)
    #   (13,13031) members: u32 division | u32 first | u32 count -> u32 total | u32 n | n x (u32 id | str name
    #     | u8 rank level | str joined | u8 online)
    #   (15,15021) list: u32 | u32 first | u32 count -> u32 total | u32 n | n x (u32 id | str name | str short
    #     | u32 leader id | str leader name | u32 members | u32 limit | u32 record)
    #   (15,15011) apply: u32 character | u32 division | u8 -> u32 division | str name
    #   (15,15012) my application: u32 character -> u32 n | n x (u32 division | u32 character | str division name
    #     | u32 (skipped) | 5 x str | u8 state | u8) (MyJoinTeamApplyObserver 0x103b9b60). State 0 waiting, 1 taken
    #     (the client then sends 15016), 2 refused (it sends 15014)
    #   (15,15013) applications to my division: u32 division | u32 first | u32 count -> u32 total | u32 n | n x
    #     (u32 character | u32 division | str name | str | str applied | u8 rank level)
    #   (15,15014) withdraw / (15,15016) confirm: u32 character | u32 -> empty / u32 division id
    #   (15,15015) answer: u32 character | u32 applicant | u32 1 agree, 2 refuse | str (empty) -> empty (the Approve /
    #     Reject buttons of the application list, CWaitingJoinControl; sender 0x106aab90)
    #   (15,15018) leave: u32 character -> empty (the client sets its division to 0 itself)
    #   (15,15005) dismiss: u32 character | u32 division -> empty; (15,15076) kick: u32 | u32 | u32 member -> empty
    #   (15,15062) online / (15,15066) waiting applications: u32 division -> u32 count
    #   (15,15079) invite: u32 character | u32 invited character | u8 -> empty ("Invitation has been sent!")
    #   (15,15080) my invites: u32 character -> u32 n | n x (u32 division | u32 inviter | str division name | u32
    #     | str inviter name | str | str)  (FetchTeamInviteObserver 0x1039c2e0)
    #   (15,15083) answer an invite: u32 character | u32 division | u8 1 join, 0 no -> u32 division when joined
    #   (15,15092) donate: u32 character | u32 Crystal -> empty (the client then asks for its balance, the division
    #     info and 15096); (15,15096) what I gave: u32 character | u32 division -> u32 Crystal
    #   (15,15093) prices: empty -> u32 n | n x (u32 places added | u32 Crystal); the upgrade button looks up 20
    #   (15,15094) upgrade: u32 character | u32 places added (20) -> empty (the client asks for the info again)
    # Pushed: (15,15085) an invite: u32 inviter | str division name | u32 division | u32 | str inviter name (the
    # client pops up "<inviter> invites you to join <division>" and answers with 15083); (15,15086) to the inviter:
    # u32 character | str its name | u8 1 joined, 0 said no.
    # (21,21074) TeamChange, pushed: u32 character | u32 | u32 division id (0: back to the "no division" window).
    def division_me(self, msg, write=False, size=0):
        """This session's character id, or None (answered with an error) when there is none, the request is shorter
        than `size` bytes, or, for a change, the player is going too fast."""
        if not self.character or len(msg.body) < size:
            self.reply(msg, result=ERR_UNKNOWN if not self.character else ERR_PROTOCOL)
            return None
        if write:
            now = time.time()
            if now < self.next_division:
                self.reply(msg, result=ERR_UNKNOWN)
                return None
            self.next_division = now + CHAT_EVERY
        return self.character["id"]

    @staticmethod
    def u32s(msg, n, off=0):
        return struct.unpack_from(f"<{n}I", msg.body, off) if len(msg.body) >= off + 4 * n else None

    @staticmethod
    def online_ids():
        with ONLINE_LOCK:
            return {s.character["id"] for s in ONLINE.values() if s.character}

    @staticmethod
    def push_to(cid, catalog, type_, body):
        """Send a message to a character if it is online on this server."""
        with ONLINE_LOCK:
            s = next((s for s in ONLINE.values() if s.character and s.character["id"] == cid), None)
        if s:
            s.push(catalog, type_, body)

    def push_division(self, cid, did):
        """Tell an online character its division changed (TeamChange)."""
        self.push_to(cid, 21, 21074, struct.pack("<III", cid, 0, did))

    def on_division_info(self, msg):
        ids = self.u32s(msg, 1)
        d = DIVISIONS.get(ids[0]) if ids else None
        if not d:
            return self.reply(msg, result=ERR_NO_DIVISION)
        members = DIVISIONS.members(d["id"])
        leader = STORE.by_id(d["leader"]) or {}
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["created"]))
        body = (wstr(d["name"]) + struct.pack("<IBBB", d["id"], 1, 0, 0) + wstr("") + wstr(created)
                + struct.pack("<I", d["leader"]) + wstr(leader.get("name", ""))
                + struct.pack("<II", len(members), len(self.online_ids() & set(members))) + wstr("") + wstr(d["short"])
                + struct.pack("<IIIIII", d["points"], d["limit"], d["money"], *TITLE_LIMITS.values()))
        self.reply(msg, body)

    def page(self, msg, rows, first, count, row):
        """Reply u32 total | u32 n | n rows, rows[first:first + count] made by row()."""
        part = rows[first:first + min(count, 200)]
        self.reply(msg, struct.pack("<II", len(rows), len(part)) + b"".join(row(x) for x in part))

    def on_division_members(self, msg):
        me = self.division_me(msg)
        ids = self.u32s(msg, 3)
        if me is None or not ids:
            return
        if ids[0] != DIVISIONS.of(me):  # only your own division's members
            return self.reply(msg, result=ERR_NOT_YOUR_DIVISION)
        online = self.online_ids()

        def row(cid):
            c = STORE.by_id(cid) or {}
            since = (DIVISIONS.rows.get(cid) or [0, 0, 0])[2]
            return (struct.pack("<I", cid) + wstr(c.get("name", "")) + struct.pack("<B", rank_for(STORE.stats(cid).get("honor", 0)))
                    + wstr(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))) + struct.pack("<B", cid in online))
        self.page(msg, DIVISIONS.members(ids[0]), ids[1], ids[2], row)

    def on_division_titles(self, msg):
        """(13,13018) GetTitleByOrganiseType, asked right after the members list: u8 kind (3 = division) | u32 id ->
        u32 n | n x (u32 title id | u32 character | u16 title | u8). The title id is what (13,13017) sends to take it
        away; here it is the character id. A member with no row is a Recruit. Only for your own division."""
        me = self.division_me(msg, size=5)
        if me is None:
            return
        kind, did = struct.unpack_from("<BI", msg.body)
        rows = DIVISIONS.titles(did) if kind == DIVISION_KIND and did == DIVISIONS.of(me) else []
        self.reply(msg, struct.pack("<I", len(rows)) + b"".join(struct.pack("<IIHB", c, c, t, 0) for c, t in rows))

    def on_set_title(self, msg):
        """(13,13015) SetTeamTitle, the appoint window: u32 character | u32 member | u16 title | u8 kind | u32
        division -> empty (the client then asks 13018 again)."""
        me = self.division_me(msg, write=True, size=15)
        if me is None:
            return
        cid, title, kind, did = struct.unpack_from("<IHBI", msg.body, 4)
        if kind != DIVISION_KIND or did != DIVISIONS.of(me):
            return self.reply(msg, result=ERR_NOT_YOUR_DIVISION)
        error = DIVISIONS.set_title(me, cid, title)
        if error:
            return self.reply(msg, result=error)
        log(f"{self.account}: {self.character['name']} gave title {title} to {cid}")
        self.reply(msg)

    def on_remove_title(self, msg):
        """(13,13017) DeleteTeamTitle, "Remove Position": u32 character | u32 title id (13018's, the character id
        here) -> empty."""
        me = self.division_me(msg, write=True, size=8)
        if me is None:
            return
        error = DIVISIONS.remove_title(me, struct.unpack_from("<I", msg.body, 4)[0])
        if error:
            return self.reply(msg, result=error)
        self.reply(msg)

    def on_create_division(self, msg):
        me = self.division_me(msg, write=True)
        if me is None:
            return
        try:
            name, off = read_wstr(msg.body, 4)
            short, _ = read_wstr(msg.body, off)
        except ValueError:
            return self.reply(msg, result=ERR_DIVISION_NAME)
        did, error = DIVISIONS.create(me, name, short, nation_of(me), time.time())
        if error:
            return self.reply(msg, result=error)
        # an application to another division was replaced by the new member row
        log(f"{self.account}: {self.character['name']} made division {did} {name!r} [{short}]")
        self.reply(msg, struct.pack("<I", did))

    def on_division_list(self, msg):
        me = self.division_me(msg)
        ids = self.u32s(msg, 3)
        if me is None or not ids:
            return

        def row(d):
            leader = STORE.by_id(d["leader"]) or {}
            return (struct.pack("<I", d["id"]) + wstr(d["name"]) + wstr(d["short"]) + struct.pack("<I", d["leader"])
                    + wstr(leader.get("name", "")) + struct.pack("<III", len(DIVISIONS.members(d["id"])), d["limit"], d["points"]))
        self.page(msg, DIVISIONS.listed(nation_of(me)), ids[1], ids[2], row)

    def on_apply_division(self, msg):
        me = self.division_me(msg, write=True)
        ids = self.u32s(msg, 2)
        if me is None or not ids:
            return
        error = DIVISIONS.apply(me, ids[1], nation_of(me), time.time())
        if error:
            return self.reply(msg, result=error)
        self.reply(msg, struct.pack("<I", ids[1]) + wstr(DIVISIONS.get(ids[1])["name"]))

    def on_my_division_application(self, msg):
        me = self.division_me(msg)
        if me is None:
            return
        row = DIVISIONS.application(me)
        if not row:
            return self.reply(msg, struct.pack("<I", 0))
        state = {D_APPLIED: 0, D_ACCEPTED: 1, D_REFUSED: 2}[row[1]]
        self.reply(msg, struct.pack("<III", 1, row[0], me) + wstr(DIVISIONS.get(row[0])["name"]) + struct.pack("<I", 0)
                   + wstr("") * 5
                   + struct.pack("<BB", state, 0))

    def on_division_applicants(self, msg):
        me = self.division_me(msg)
        ids = self.u32s(msg, 3)
        if me is None or not ids:
            return
        did = DIVISIONS.of(me)
        if not did or ids[0] != did:
            return self.reply(msg, result=ERR_NOT_YOUR_DIVISION)

        def row(x):
            cid, since = x
            return (struct.pack("<II", cid, did) + wstr((STORE.by_id(cid) or {}).get("name", "")) + wstr("")
                    + wstr(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)))
                    + struct.pack("<B", rank_for(STORE.stats(cid).get("honor", 0))))
        self.page(msg, DIVISIONS.applicants(did), ids[1], ids[2], row)

    def on_withdraw_application(self, msg):
        me = self.division_me(msg, write=True, size=4)
        if me is None:
            return
        DIVISIONS.withdraw(me)
        self.reply(msg, b"")

    def on_answer_application(self, msg):
        me = self.division_me(msg, write=True)
        ids = self.u32s(msg, 3)
        if me is None:
            return
        if not ids or ids[2] not in (1, 2):
            return self.reply(msg, result=ERR_PROTOCOL)
        applicant, agree = ids[1], ids[2] == 1
        did = DIVISIONS.of(me)
        error = DIVISIONS.answer(me, applicant, agree, time.time())
        if error:
            return self.reply(msg, result=error)
        if agree:
            self.push_division(applicant, did)
        self.reply(msg, b"")

    def on_confirm_application(self, msg):
        me = self.division_me(msg, write=True, size=4)
        if me is None:
            return
        did, error = DIVISIONS.confirm(me, time.time())
        self.reply(msg, result=error) if error else self.reply(msg, struct.pack("<I", did))

    def on_leave_division(self, msg):
        me = self.division_me(msg, write=True, size=4)
        if me is None:
            return
        error = DIVISIONS.leave(me)
        self.reply(msg, result=error) if error else self.reply(msg, b"")

    def on_dismiss_division(self, msg):
        me = self.division_me(msg, write=True, size=8)
        if me is None:
            return
        if self.u32s(msg, 1, 4)[0] != DIVISIONS.of(me):  # the request names the division: it must be yours
            return self.reply(msg, result=ERR_NOT_LEADER)
        name = (DIVISIONS.get(DIVISIONS.of(me)) or {}).get("name")
        members, error = DIVISIONS.dismiss(me)
        if error:
            return self.reply(msg, result=error)
        log(f"{self.account}: {self.character['name']} dismissed division {name!r}")
        self.reply(msg, b"")
        for cid in members:  # the client keeps its division id after a dismiss: every member hears it is gone
            self.push_division(cid, 0)

    def on_kick_division(self, msg):
        me = self.division_me(msg, write=True)
        ids = self.u32s(msg, 3)
        if me is None or not ids:
            return
        error = DIVISIONS.kick(me, ids[2])
        if error:
            return self.reply(msg, result=error)
        self.reply(msg, b"")
        self.push_division(ids[2], 0)

    def on_division_online(self, msg):
        ids = self.u32s(msg, 1)
        if not ids:
            return
        self.reply(msg, struct.pack("<I", len(self.online_ids() & set(DIVISIONS.members(ids[0])))))

    def on_division_waiting(self, msg):
        me = self.division_me(msg)
        ids = self.u32s(msg, 1)
        if me is None or not ids:
            return
        d = DIVISIONS.get(ids[0])
        mine = d and d["leader"] == me
        self.reply(msg, struct.pack("<I", len(DIVISIONS.applicants(ids[0])) if mine else 0))

    def on_donate_division(self, msg):
        me = self.division_me(msg, write=True, size=8)
        if me is None:
            return
        amount = self.u32s(msg, 1, 4)[0]
        error = DIVISIONS.donate(me, amount)
        if error:
            return self.reply(msg, result=error)
        log(f"{self.account}: {self.character['name']} gave division {DIVISIONS.of(me)} {amount} Crystal")
        self.reply(msg, b"")

    def on_my_donations(self, msg):
        me = self.division_me(msg)
        if me is not None:
            self.reply(msg, struct.pack("<I", DIVISIONS.donated(me)))

    def on_division_prices(self, msg):
        self.reply(msg, struct.pack("<III", 1, DIVISION_STEP, DIVISION_STEP_CRYSTAL))

    def on_upgrade_division(self, msg):
        me = self.division_me(msg, write=True, size=8)
        if me is None:
            return
        error = DIVISIONS.upgrade(me, self.u32s(msg, 1, 4)[0])
        self.reply(msg, result=error) if error else self.reply(msg, b"")

    def on_send_division_invite(self, msg):
        me = self.division_me(msg, write=True, size=8)
        if me is None:
            return
        cid = self.u32s(msg, 1, 4)[0]
        error = DIVISIONS.invite(me, cid, nation_of(cid), time.time())
        if error:
            return self.reply(msg, result=error)
        self.reply(msg, b"")
        did = DIVISIONS.of(me)
        self.push_to(cid, 15, 15085, struct.pack("<I", me) + wstr(DIVISIONS.get(did)["name"])
                     + struct.pack("<II", did, 0) + wstr(self.character["name"]))

    def on_division_invites(self, msg):
        me = self.division_me(msg)
        if me is None:
            return
        rows = DIVISIONS.invites_for(me, time.time())
        body = b"".join(struct.pack("<II", did, who) + wstr((DIVISIONS.get(did) or {}).get("name", ""))
                        + struct.pack("<I", 0) + wstr((STORE.by_id(who) or {}).get("name", "")) + wstr("") * 2
                        for did, who in rows)
        self.reply(msg, struct.pack("<I", len(rows)) + body)

    def on_answer_division_invite(self, msg):
        me = self.division_me(msg, write=True, size=9)
        if me is None:
            return
        did, agree = self.u32s(msg, 1, 4)[0], msg.body[8] == 1
        inviter, error = DIVISIONS.answer_invite(me, did, agree, time.time())
        if error:
            return self.reply(msg, result=error)
        self.reply(msg, struct.pack("<I", did) if agree else b"")
        self.push_to(inviter, 15, 15086, struct.pack("<I", me) + wstr(self.character["name"]) + struct.pack("<B", agree))

    def on_login(self, msg):
        # body: u32 version | str8 account | str8 password | u32 region(10102) | u32 1 | str8 machine hash
        b = msg.body
        try:
            off = 0
            (version,) = struct.unpack_from("<I", b, off); off += 4
            strs = []
            for _ in range(2):
                n = b[off]
                if off + 1 + n > len(b):
                    raise IndexError("string past end")
                strs.append(b[off + 1:off + 1 + n]); off += 1 + n
            account, password = strs[0].decode("latin-1"), strs[1]
            region, unk = struct.unpack_from("<II", b, off); off += 8
            n = b[off]; machine = b[off + 1:off + 1 + n].decode("latin-1")
        except (IndexError, struct.error):
            log(f"{self.addr} malformed login")
            return self.reply(msg, result=LOGIN_FAILED)
        ip = self.addr[0]
        if BANS.ip(ip):
            log(f"{self.addr} login refused: IP banned")
            return self.reply(msg, result=IP_BANNED)
        if login_throttled(ip):
            log(f"{self.addr} login refused: too many failures")
            return self.reply(msg, result=LOGIN_LOCKED)
        if not ACCOUNT_RE.fullmatch(account) or not password:
            login_throttled(ip, failed=True)
            log(f"{self.addr} login refused: bad account name {account[:40]!r}")
            return self.reply(msg, result=LOGIN_FAILED)
        status = ACCOUNTS.check(account, password, may_create=lambda: register_allowed(ip))
        if status == "limit":
            log(f"{self.addr} login refused: too many new accounts from this address")
            return self.reply(msg, result=LOGIN_LOCKED)
        if status == "bad":
            login_throttled(ip, failed=True)
            log(f"{self.addr} login refused: wrong password for {account!r}")
            return self.reply(msg, result=LOGIN_FAILED)
        ban = BANS.account(account)  # checked after the password, so a ban never tells strangers an account exists
        if ban:
            log(f"{self.addr} login refused: {account!r} is banned")
            return self.reply(msg, result=ACCOUNT_SUSPENDED if ban["until"] else ACCOUNT_BANNED)
        log(f"{self.addr} LOGIN account={account!r} ({status}) version={version} region={region} unk={unk} "
            f"machine={machine[:64]!r}")
        # success body as read by the (10,10000) observer in Game.dll (0x103fe961):
        #   u32 user id | u32 next-server ip | u16 next-server port | str session key | 8 bytes | 4 bytes | u32 ip2 | u8 flag
        self.account = account
        gate_ip, gate_port = GATE_IP, GATE_PORT
        if ROLE == "login":
            gate = min(LINKS, key=lambda g: g.load, default=None)
            if gate is None:
                log(f"{self.addr} login refused: no gate server connected")
                return self.reply(msg, result=1)  # "Request Timeout"
            gate_ip, gate_port = gate.ip, gate.port
            key = signed_session(account, gm_level(account))
        else:
            key = secrets.token_hex(16)
            with SESSION_LOCK:
                now = time.time()
                for k in [k for k, (_, exp) in SESSIONS.items() if exp < now]:
                    del SESSIONS[k]
                SESSIONS[key] = (account, now + SESSION_TTL)
        body = (struct.pack("<IIH", 1, gate_ip, gate_port) + wstr(key)
                + b"\0" * 8 + b"\0" * 4 + struct.pack("<IB", gate_ip, 1))  # last u8: ID verified (LocalUser +0x7d); 0 shows the anti-addiction banner
        self.reply(msg, body)

    def key_exchange(self):
        body = recv_frame(self.conn)
        status, a, b, keylen = struct.unpack_from("<IIII", body)
        der = body[16:16 + keylen]
        first_msg = body[16 + keylen:]
        debug(f"{self.addr} kx: status={status} a={a} b={b} keylen={keylen} first_msg={len(first_msg)}B")
        # gate connections send "<session key> <hash>" as the first message; recover the account from it
        if len(first_msg) > 4:
            key, _ = read_wstr(first_msg, 0)
            if ROLE == "gate":
                account, expiry, level = redeem_signed_session(key.split(" ")[0])
            else:
                with SESSION_LOCK:
                    account, expiry = SESSIONS.pop(key.split(" ")[0], (None, 0))
                level = gm_level(account) if account else 0
            if account and expiry >= time.time():
                self.account, self.gm_level = account, level
                log(f"{self.addr} gate session for account {self.account!r}")
                go_online(self)
        pub = serialization.load_der_public_key(der)
        plain = struct.pack("<iH", self.key_index, 0) + self.aes_key
        ct = pub.encrypt(plain, padding.OAEP(mgf=padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None))
        send_frame(self.conn, struct.pack("<I", 1) + ct)
        debug(f"{self.addr} kx reply sent")

    def run(self):
        # settimeout only limits each recv: a client sending a byte now and then would never time out. So a
        # connection that has not logged in by AUTH_TIMEOUT is closed whatever it sends.
        deadline = threading.Timer(AUTH_TIMEOUT, lambda: self.account is None and self.close())
        deadline.daemon = True
        deadline.start()
        try:
            self.conn.settimeout(AUTH_TIMEOUT)
            self.key_exchange()
            while True:
                if self.account is not None:
                    # the gate connection idles for the whole battle; a timeout makes the client quit
                    self.conn.settimeout(None)
                flags, payload = self.recv_packet()
                msg = Message.parse(payload)
                debug(f"{self.addr} <- pkt flags={flags:#04x} {msg}")
                self.handle(msg)
        except Exception as e:
            log(f"{self.addr} error {e!r}")
        finally:
            deadline.cancel()
            log(f"{self.addr} closed")
            self.conn.close()
            CONNECTIONS.release()
            release_ip(self.addr[0])
            go_offline(self)


def go_online(session):
    """Make a gate connection its account's session. An older one is closed: logged in again elsewhere."""
    with ONLINE_LOCK:
        old, ONLINE[session.account] = ONLINE.get(session.account), session
    if old:
        log(f"{old.addr} closing: account {session.account!r} logged in again from {session.addr}")
        old.close()
        leave_game(session.account, "logged in again")
    report_load()


def go_offline(session):
    """A connection closed. If it was its account's gate session the player quit: take them out of the game."""
    session.gone = True
    session.outbox_ready.set()
    with ONLINE_LOCK:
        gone = session.account is not None and ONLINE.get(session.account) is session
        if gone:
            del ONLINE[session.account]
    if gone:
        leave_game(session.account, "logged out")
        report_load()


def leave_game_local(account, reason):
    if GAME_SERVER is None:
        return
    with GAME_LOCK:
        for peer in list(GAME_SERVER.peers.values()):
            if STORE.account_of(getattr(peer, "cid", None)) == account:
                GAME_SERVER.close(peer, reason)


def leave_game(account, reason):
    """Close the account's game-server sessions (quit, kicked, banned, logged in again)."""
    if ROLE == "gate":
        for g in list(LINKS):
            g.send("leave", account=account, reason=reason)
        return
    leave_game_local(account, reason)


def teleport_local(account, spot):
    """Move the account's robot in battle to spot: GS_GMSetLocation (19,33000), vec3 (Game.dll 0x10354260), sets the
    local character's own robot there; the others see it move. True if the player was in a battle here."""
    if GAME_SERVER is None:
        return False
    hit = False
    with GAME_LOCK:
        for peer in list(GAME_SERVER.peers.values()):
            m = getattr(peer, "match", None)
            if m and peer.player_rid and STORE.account_of(getattr(peer, "cid", None)) == account:
                pos = put_height(m, spot)
                send_game_event(GAME_SERVER, peer, 19, 33000, struct.pack("<3f", *pos))
                peer.pos = pos
                placed(peer)
                m.move(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, 0, *pos, *peer.facing), pos,
                       peer.fire_range, skip=peer)
                hit = True
    return hit


UNBATTLED = []  # game: (time, peer) of players taken out of a battle, closed then if their client has not left


def unbattle_local(account, reason):
    """Take the account's player out of their battle on this game server, keeping them in the hall. DisconnectByServer
    (19,30150, f32 seconds) shows the Record window with a countdown, then the client goes back to the lobby (seen in
    game 2026-10-30). The robot leaves the match at once, so nothing the player sends during the countdown counts.
    True if they were in a battle here."""
    if GAME_SERVER is None:
        return False
    hit = False
    with GAME_LOCK:
        for peer in list(GAME_SERVER.peers.values()):
            if getattr(peer, "match", None) and STORE.account_of(getattr(peer, "cid", None)) == account:
                tell_player(peer, "You were taken out of the battle" + (f": {reason}" if reason else ""))
                send_game_event(GAME_SERVER, peer, 19, 30150, struct.pack("<f", RECORD_SECONDS))
                leave_match(peer)
                UNBATTLED.append((time.time() + RECORD_SECONDS + RECORD_GRACE, peer))
                hit = True
    return hit


def unbattle(account, reason):
    if ROLE in ("login", "gate"):
        return any([ask(g, "unbattle", False, account=account, reason=reason) for g in list(LINKS)])
    return unbattle_local(account, reason)


def teleport(account, pos):
    if ROLE == "login":
        return any([ask(g, "goto", False, account=account, pos=list(pos)) for g in list(LINKS)])
    if ROLE == "gate":
        return any([ask(g, "goto", False, account=account, pos=list(pos)) for g in list(LINKS)])
    return teleport_local(account, pos)


def kick(account, reason, notice=""):
    """Disconnect an account from the hall and any battle. True if it was online. notice is shown to the player first,
    as a Broadcast line from Server (the hall holds whispers back for a minute, so one would never show); closing the
    session then takes them out of the battle too."""
    if ROLE == "login":
        return any([ask(g, "kick", False, account=account, reason=reason, notice=notice) for g in list(LINKS)])
    with ONLINE_LOCK:
        session = ONLINE.get(account)
    if session and notice and session.character:
        session.next_chat = float("inf")
        session.chat_line(21514, "Server", clean_line(notice))
        threading.Timer(KICK_NOTICE, session.close).start()
        return True
    if session:
        session.close()
    leave_game(account, reason)
    return session is not None


# Ranking tab -> (stat for Total, stat for a period). Crystal's Total is the balance; a period counts crystal earned.
RANK_TABS = {15098: ("honor", "honor"), 15100: ("kills", "kills"), 15106: ("money", "crystal")}

# (event catalog, event type) -> handler. Names come from the client's observer class names (RTTI).
HANDLERS = {
    (10, 10000): Session.on_login,               # LS_ValidatePassword
    (13, 13000): Session.on_get_character_list,  # CS_GetCharacterList
    (13, 13004): Session.on_character_online,    # CS_CharacterOnline
    (13, 13006): Session.on_active_character,    # CS_Active_Character (create)
    (18, 18029): Session.on_get_shoot_rooms,     # GetShootRoomIDByCountryID (Training Ground list)
    (17, 17008): Session.on_map_info,            # MapInfo
    (18, 18021): Session.on_map_status,          # MapStatus
    (18, 18000): Session.on_apply_enter,         # QS_ApplyEnter (enter a battlefield / training ground)
    (21, 21047): Session.on_announcements,       # UpdateAllAnnouncement (hall scrolling bar)
    (20, 20116): Session.on_hold_tasks,          # Task_GetHoldTask (held missions: none)
    (21, 21513): Session.on_chat_broadcast,      # Chat_BigBugleSendMessage (hall Broadcast channel)
    (21, 21052): Session.on_chat_battle,         # chat in battle
    (21, 21003): Session.on_chat_service,        # battle chat box, a message to the staff
    (21, 21529): Session.on_question,            # question window: ask the staff
    (21, 21533): Session.on_questions,           # question window: my questions and the answers
    (36, 36001): Session.on_market_order,        # Market window: sell or buy credits
    (36, 36002): Session.on_market_close,        # Market window: close my order
    (36, 36003): Session.on_market_mine,         # Market window: my order
    (36, 36005): Session.on_market_trades,       # Market window: my trades
    (36, 36006): Session.on_market_top,          # Market window: the five best orders
    (36, 36008): Session.on_market_curve,        # Market window: price curve, a day
    (36, 36009): Session.on_market_curve,        # Market window: price curve, a month
    (36, 36010): Session.on_market_price,        # Market window: the last price
    (24, 24023): Session.on_gift_card,           # GS_ActivePresentCard: a gift card's code
    (21, 21004): Session.on_chat_channel,        # battle chat box
    (21, 21063): Session.on_chat_group,          # battle group chat (a squad here)
    (13, 13041): Session.on_gm_kick,             # GM /kick (GMKickRes)
    (21, 21030): Session.on_gm_announce,         # GM /announce
    (21, 21031): Session.on_gm_say,              # GM /say
    (21, 21008): Session.on_gm_banchat,          # GM /banchat
    (21, 21051): Session.on_chat_private,        # private message, as the hall sends it (seen in game)
    (21, 21032): Session.on_chat_private,        # private message
    (21, 21522): Session.on_friends,             # CHAT_GetFriendListFormDB
    (21, 21523): Session.on_blocked,             # CHAT_GetBlackListFormDB
    (21, 21524): Session.on_add_friend,          # CHAT_AddFriendListFormDB
    (21, 21525): Session.on_remove_friend,       # CHAT_DelFriendListFormDB
    (21, 21526): Session.on_add_blocked,         # CHAT_AddBlackListFormDB
    (21, 21527): Session.on_remove_blocked,      # CHAT_DelBlackListFormDB
    (14, 14057): Session.on_today_military,      # CGS_GetCharacterTodayMilitary (Battle Report panel)
    (14, 14010): Session.on_exploit,             # CG_Character_Get_Exploit (rank / experience)
    (14, 14040): Session.on_rank_table,          # CGS_GetAllMilitaryRank
    (14, 14054): Session.on_command_grades,      # CGS_CGSManager_CommandGradeTable (Comm. Lvl)
    (14, 14059): Session.on_help_log,            # GetCharacterHelpLog (tutorial video once, new player tips)
    (14, 14060): Session.on_save_help_log,       # UpdateCharacterHelpLog
    (24, 24019): Session.on_money,               # GS_UpdateCharacterMoney
    (24, 24008): Session.on_goods_flyweights,    # GS_RequestAllGoodsFlyweight
    (14, 14042): Session.on_talents,             # CGS_UpdateTalentInfo (Robot tab)
    (14, 14043): Session.on_talent_remain,       # CGS_UpdateCharacterRemainTalentPoint
    (14, 14044): Session.on_talent_levels,       # CGS_UpdateCharacterTalentPoint
    (14, 14058): Session.on_talent_costs,        # CGS_CharacterLearnTalentCost
    (14, 14019): Session.on_all_medals,          # CGS_UpdateAllMedalInfo
    (14, 14007): Session.on_my_medals,           # CGS_UpdateMyMedal
    (14, 14027): Session.on_all_badges,          # CGS_UpdateAllBadgeInfo
    (14, 14028): Session.on_badge_progress,      # CGS_UpdateMyBadge (Info window reads it with CGS_GetCharacterAllBadge)
    (14, 14003): Session.on_event_log,           # CGS_GetCharacterLog (Info window, Event Log tab)
    (14, 14056): Session.on_military,            # CGS_GetCharacterMilitarySuccesses (Info window, Battle tab)
    (14, 14045): Session.on_reset_talents,       # CGS_ResetCharacterTalent
    (14, 14050): Session.on_all_contribution,    # CGS_GetCharacterAllBattleFrontContribution
    (14, 14051): Session.on_front_contribution,  # CGS_GetCharacterbattleFrontContributionByID
    (15, 15003): Session.on_create_division,     # AddTeam
    (15, 15005): Session.on_dismiss_division,    # DismissTeam
    (15, 15011): Session.on_apply_division,      # SendJoinTeamRequest
    (15, 15012): Session.on_my_division_application,  # MyJoinTeamApply
    (15, 15013): Session.on_division_applicants,  # GetMyManageJoinTeamApply
    (15, 15014): Session.on_withdraw_application,  # RemoveMyJoinTeamApply
    (15, 15015): Session.on_answer_application,  # AgreeOrRefuseJoinTeamApply
    (15, 15016): Session.on_confirm_application,  # ConfirmMyJoinTeamApply
    (15, 15018): Session.on_leave_division,      # CORPS_QUITTEAM
    (15, 15021): Session.on_division_list,       # UpdateTeamList
    (15, 15023): Session.on_division_info,       # UpdateTeamInfo
    (15, 15062): Session.on_division_online,     # UpdateTeamOnline
    (15, 15066): Session.on_division_waiting,    # CheckHasUnhandledApply
    (15, 15076): Session.on_kick_division,       # KickOffTeamMember
    (15, 15079): Session.on_send_division_invite,  # SendTeamInvite
    (15, 15092): Session.on_donate_division,     # CharacterContributeMoneyToTeam
    (15, 15093): Session.on_division_prices,     # GetAllUpGradeTeamMemberLimitPrice
    (15, 15094): Session.on_upgrade_division,    # UpGradeTeamMemberLimit
    (15, 15096): Session.on_my_donations,        # GetTeamContributeMoneyStatByCharacterID
    (15, 15080): Session.on_division_invites,    # FetchTeamInvite
    (15, 15083): Session.on_answer_division_invite,  # TeamInviteAnswer
    (13, 13031): Session.on_division_members,    # GetCharacterByTeamID
    (13, 13015): Session.on_set_title,           # SetTeamTitle
    (13, 13017): Session.on_remove_title,        # DeleteTeamTitle
    (13, 13018): Session.on_division_titles,     # GetTitleByOrganiseType
    (15, 15098): Session.on_rank_list,           # CS_CharacterExpRank (Ranking, Honor tab)
    (15, 15099): Session.on_my_rank,             # CS_OneCharacterExpRank
    (15, 15100): Session.on_rank_list,           # CS_CharacterKillRank (Shooting tab)
    (15, 15101): Session.on_my_rank,             # CS_OneCharacterKillRank
    (15, 15106): Session.on_rank_list,           # CS_CharacterMoneyRank (Crystal tab)
    (15, 15107): Session.on_my_rank,             # CS_OneCharacterMoneyRank
    (15, 15108): Session.on_ranked_weapons,      # CS_RankedWeaponFlyweight (Weapon tab buttons)
    (15, 15102): Session.on_weapon_rank_list,    # CS_CharacterWeaponRank
    (15, 15103): Session.on_my_weapon_rank,      # CS_OneCharacterWeaponRank
    (14, 14047): Session.on_learn_talent,        # CGS_CharacterLearnTalent
    (14, 14004): Session.on_quick_suites,        # CGS_CharacterQuickSuite (Robot Roof presets)
    (14, 14005): Session.on_save_quick_suite,    # CGS_SaveCharacterQuickSuite
    (24, 24009): Session.on_goods_flyweight,     # GS_RequestGoodsFlyweight
    (24, 24002): Session.on_item_flyweight,      # GS_UpdateItemFlyweight
    (24, 24021): Session.on_buy,                 # GS_RequestBuyGoods
    (24, 24028): Session.on_packages,            # GS_RequestSuiteInSelling (shop Package tab)
    (24, 24029): Session.on_buy_package,         # buy a package
    (24, 24006): Session.on_items_in_use,        # GS_UpdateItemInUse
    (24, 24007): Session.on_set_in_use,          # GS_SetItemInUse (Warehouse drag and drop)
    (24, 24025): Session.on_expired_items,       # GS_RequestExpiredItem (Warehouse expired list)
    (24, 24011): Session.on_my_goods,            # GS_RequestMyGoods (warehouse)
    (24, 24003): Session.on_my_active_goods,     # GS_RequestMyActivedGoods (warehouse)
    (24, 24015): Session.on_activate_goods,      # GS_RequestActiveGoods (warehouse Apply)
    (24, 24010): Session.on_goods_in_sell,       # GS_UpdateGoodsInSell
    (17, 17110): Session.on_campaigns,           # GetOpenedCampaignInfo (Grand Battle Field list)
    (17, 17111): Session.on_front_info,          # GetBattleFrontDetailedInfo (lobby: battles joined)
    (17, 17112): Session.on_front_campaigns,     # GetAllCampaignByBattleFrontID (lobby: a battlefield's page)
    (24, 24020): Session.on_points,              # GS_UpdateCharacterPoint
}


CONNECTIONS = threading.BoundedSemaphore(MAX_CONNECTIONS)


# --- split servers: login <- gate <- game (cluster.py) ---------------------------------------------------------------
# The client only gives the game server a u32 ticket, too small to sign, so the gate announces each ticket to the game
# server over the private link, with the character. The session key is a string: login signs it, and a gate needs only
# the public key, so a gate never holds what makes logins.
LINKS = []            # login: its gates; gate: its game servers
UPLINK = None         # gate: link to login; game: link to its gate
IP_BANS = []          # gate, game: [network, until] from login (bans are saved only there)
TICKET_KEY_FILE, TICKET_PUB_FILE = "ticket.key", "ticket.pub"
TICKET_SIGNER, TICKET_VERIFIER = None, None
SIGNED_PAYLOAD = struct.Struct("<I8sB")  # u32 expiry | 8 random bytes | u8 GM level; then the account name, then the signature
SPENT_SESSIONS = {}   # gate: random part of used session keys -> expiry
STARTED = int(time.time())  # gate: older keys are refused, they may have been used before a restart
LINK_LOCK = threading.Lock()
LOAD_EVERY = 2.0      # seconds between a game server's load reports
LOST_GRACE = 6.0      # gate: seconds a game server has to come back before its players are sent to the login screen
BOOT = secrets.token_hex(8)  # game: differs after a restart, so the gate can tell a dropped link from a dead server
REPORTS = threading.Event()  # game: there are reports to send


def link_key():
    return cluster.load_key(os.path.join(STATE_DIR, "internal.key"))


def ask(link, kind, default, **fields):
    """A request that treats a lost server as no answer: admin commands report what the others could say."""
    try:
        return link.request(kind, **fields)
    except ConnectionError as e:
        log(f"[link] {kind}: {e}")
        return default


def ticket_private_key():
    """login: the signing key, made on first start. Copy ticket.pub next to each gate's data."""
    path = os.path.join(STATE_DIR, TICKET_KEY_FILE)
    try:
        return ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(open(path, encoding="ascii").read()))
    except (OSError, ValueError):
        pass
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                            serialization.NoEncryption())
    with open(path, "w", encoding="ascii") as f:
        f.write(raw.hex())
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    with open(os.path.join(STATE_DIR, TICKET_PUB_FILE), "w", encoding="ascii") as f:
        f.write(pub.hex())
    return key


def signed_session(account, gm_level=0):
    """A session key the gate can check by itself: hex of payload | account | Ed25519 signature."""
    data = (SIGNED_PAYLOAD.pack(int(time.time() + SESSION_TTL), secrets.token_bytes(8), gm_level)
            + account.encode("latin-1"))
    return (data + TICKET_SIGNER.sign(data)).hex()


def redeem_signed_session(key):
    """(account, expiry, GM level) for a good unused key, else (None, 0, 0). Each key works once."""
    try:
        raw = bytes.fromhex(key)
        data, signature = raw[:-64], raw[-64:]
        TICKET_VERIFIER.verify(signature, data)
        expiry, nonce, gm_level = SIGNED_PAYLOAD.unpack_from(data)
        account = data[SIGNED_PAYLOAD.size:].decode("latin-1")
    except (ValueError, struct.error, InvalidSignature):
        return None, 0, 0
    if expiry - SESSION_TTL < STARTED:
        return None, 0, 0
    now = time.time()
    with SESSION_LOCK:
        for k in [k for k, exp in SPENT_SESSIONS.items() if exp < now]:
            del SPENT_SESSIONS[k]
        if nonce in SPENT_SESSIONS:
            return None, 0, 0
        SPENT_SESSIONS[nonce] = expiry
    return account, expiry, gm_level


def report_load():
    if ROLE == "gate" and UPLINK:
        with ONLINE_LOCK:
            n = len(ONLINE)
        UPLINK.send("load", players=n)


def placement_order(bfid):
    """gate: the game servers to try for a player entering battlefield bfid. First those with an open match there,
    fullest match first, so players of one battlefield play together instead of in half-empty matches on several
    servers; then the rest, emptiest first."""
    room = [g for g in LINKS if getattr(g, "open", {}).get(bfid, 0) > 0]
    return (sorted(room, key=lambda g: (g.open[bfid], g.load))
            + sorted((g for g in LINKS if g not in room), key=lambda g: g.load))


def place_in_game(account, cid, bfid, gm_level=0):
    """gate: announce a player to a game server (placement_order): (ip, port, ticket), or None if none answers."""
    for g in placement_order(bfid):
        ticket = secrets.randbits(32) or 1
        character = dict(STORE.by_id(cid) or {}, division=DIVISIONS.of(cid))  # the game server has no divisions
        if ask(g, "expect", False, ticket=ticket, account=account, cid=cid, bfid=bfid, character=character,
               gm=gm_level):
            g.load += 1  # until its next report
            if getattr(g, "open", {}).get(bfid, 0) > 0:
                g.open[bfid] -= 1
            g.accounts.append(account)
            return g.ip, g.port, ticket
    log(f"no game server for {account!r}")
    return None


class RemoteStore(Store):
    """game: the characters of players the gate announced. Changes are made here and reported to the gate, which
    owns characters.db. Each report is kept until the gate says it is on disk, and sent again after a lost link."""
    pays_missions = False
    KEEP = 50000  # reports kept while the gate is away; past that the oldest go
    lost = 0

    def __init__(self):
        self.data = {"next_id": 0, "accounts": {}}
        self.seq = 0
        self.unsent, self.unsaved = collections.deque(), collections.deque()  # (seq, kind, fields)
        self.report_lock = threading.Lock()

    def mark_dirty(self, cid, line=None, stats=None):
        pass

    def flush(self):
        pass

    def announce(self, account, character):
        with self.lock:
            chars = self.data["accounts"].setdefault(account, [])
            chars[:] = [c for c in chars if c["id"] != character["id"]] + [character]
            self.indexed = None

    def add_stats(self, cid, **deltas):
        super().add_stats(cid, **deltas)
        self.report("stats", cid=cid, deltas=deltas)

    def add_log(self, cid, text, kind=0):
        super().add_log(cid, text, kind)
        self.report("log", cid=cid, text=text, level=kind)

    def report(self, what, **fields):
        """Never sends from here: the game loop calls this and must not wait for the gate."""
        with self.report_lock:
            if len(self.unsent) + len(self.unsaved) >= self.KEEP:
                (self.unsaved or self.unsent).popleft()
                self.lost += 1
            self.seq += 1
            self.unsent.append((self.seq, what, fields))
        REPORTS.set()

    def next_report(self):
        with self.report_lock:
            return self.unsent.popleft() if self.unsent else None

    def sent(self, report, ok):
        with self.report_lock:
            if ok:
                self.unsaved.append(report)
            else:
                self.unsent.appendleft(report)

    def resend(self):
        """A new link: the gate may not have what went over the old one."""
        with self.report_lock:
            self.unsent.extendleft(reversed(self.unsaved))
            self.unsaved.clear()

    def saved(self, seq):
        with self.report_lock:
            while self.unsaved and self.unsaved[0][0] <= seq:
                self.unsaved.popleft()


def report_loop():
    """game: send reports as they come."""
    while True:
        REPORTS.wait()
        REPORTS.clear()
        drain_reports()


def drain_reports():
    with LINK_LOCK:
        if UPLINK and STORE.lost:
            log(f"[link] the gate was away too long: {STORE.lost} reports were lost")
            STORE.lost = 0
        while UPLINK:
            report = STORE.next_report()
            if not report:
                return
            seq, what, fields = report
            ok = UPLINK.send(what, boot=BOOT, seq=seq, **fields)
            STORE.sent(report, ok)
            if not ok:
                return


def open_room():
    """game: {battlefield id: places left in the match a player entering it would join} (find_match's choice)."""
    with GAME_LOCK:
        room = {}
        for m in MATCHES.values():
            if m.is_open() and m.bfid not in room:
                room[m.bfid] = MAX_MATCH_PLAYERS - len(m.peers)
        return {str(bfid): n for bfid, n in room.items()}


def parse_open_room(raw):
    """gate: a game server's open_room() report, checked: {battlefield id: places}, at most one per battlefield."""
    out = {}
    if isinstance(raw, dict):
        for k, v in list(raw.items())[:len(BATTLEFIELDS)]:
            try:
                bfid, n = int(k), int(v)
            except (TypeError, ValueError):
                continue
            if bfid in BATTLEFIELDS and 0 < n <= MAX_MATCH_PLAYERS:
                out[bfid] = n
    return out


def battles_here():
    """game: {battlefield id: [Federal players, Alliance players, matches, seconds the oldest match has run]}."""
    with GAME_LOCK:
        out = {}
        for m in MATCHES.values():
            sides = side_counts(m)
            row = out.setdefault(str(m.bfid), [0, 0, 0, 0])
            row[0] += sides[FEDERAL]
            row[1] += sides[ALLIANCE]
            row[2] += 1
            row[3] = max(row[3], int(time.time() - m.born))
        return out


def parse_battles(raw):
    """gate: a game server's battles_here() report, checked: {battlefield id: (Federal, Alliance, matches, seconds)}."""
    out = {}
    if isinstance(raw, dict):
        for k, v in list(raw.items())[:len(BATTLEFIELDS)]:
            try:
                bfid, row = int(k), tuple(int(n) for n in v)
            except (TypeError, ValueError, OverflowError):
                continue
            if bfid in BATTLEFIELDS and len(row) == 4 and all(0 <= n < 1 << 24 for n in row):
                out[bfid] = row
    return out


def battle_state(bfid):
    """hall: (Federal players, Alliance players, matches, seconds of the oldest) on a battlefield, on every game
    server."""
    reports = [getattr(g, "battles", {}) for g in list(LINKS)] if ROLE == "gate" else [parse_battles(battles_here())]
    rows = [r[bfid] for r in reports if bfid in r]
    return (*(sum(r[i] for r in rows) for i in range(3)), max((r[3] for r in rows), default=0))


def players_here():
    """game: the accounts in this server's matches."""
    with GAME_LOCK:
        return [STORE.account_of(p.cid) for m in MATCHES.values() for p in m.peers or []]


def active_ip_bans():
    return [[net, r["until"]] for net, r in BANS.active("ips").items()]


def push_bans():
    nets = active_ip_bans() if ROLE == "login" else IP_BANS
    for g in list(LINKS):
        g.send("bans", nets=nets)


def lower_server_opened(link):
    """login: a gate connected; gate: a game server connected. Ask where clients find it."""
    link.load, link.port, link.accounts, link.boot = 0, 0, [], None
    spawn(register_lower_server, link)  # not on the reader thread: it has to read the answer


def register_lower_server(link):
    info = ask(link, "hello", None)
    if not info:
        return link.close()
    link.ip, link.port, link.boot = info["ip"], info["port"], info.get("boot")
    with LINK_LOCK:
        # every gate keeps its own characters.db, so a second gate would show players different characters
        other = ROLE == "login" and next((g for g in LINKS if (g.ip, g.port) != (link.ip, link.port)), None)
        if not other:
            LINKS.append(link)
    if other:
        log(f"[link] refused a second gate (port {link.port}): only one gate per login server for now")
        return link.close()
    link.send("bans", nets=active_ip_bans() if ROLE == "login" else IP_BANS)
    log(f"[link] server on port {link.port} connected")


def lower_server_closed(link):
    with LINK_LOCK:
        if link in LINKS:
            LINKS.remove(link)
            log(f"[link] server on port {link.port} left")
            if link.accounts:
                spawn(game_server_lost, link)


def game_server_lost(link):
    """gate: a game server's link went. A battle on a dead server never ends for the client, so unless the server
    comes back, close its players' gate sessions: that sends the client to the login screen."""
    time.sleep(LOST_GRACE)
    if any(g.boot == link.boot for g in list(LINKS)):
        return
    elsewhere = {a for g in list(LINKS) for a in g.accounts}
    for account in set(link.accounts) - elsewhere:
        log(f"{account!r} was on a game server that is gone (port {link.port})")
        kick(account, "game server lost")


def on_gate_message(link, msg):
    """login: messages from a gate."""
    if msg["t"] == "load":
        link.load = msg["players"]
    elif msg["t"] == "gm":  # not on this thread: commands ask the gate things, and answers arrive on this thread
        threading.Thread(target=gm_from_gate, args=(link, msg["account"], msg["line"]), daemon=True).start()
    return None


def gm_from_gate(link, account, line):
    link.send("gm_reply", account=account, text=gm_command(account, line))


def on_login_message(link, msg):
    """gate: requests from login."""
    global IP_BANS
    kind = msg["t"]
    if kind == "hello":
        return {"ip": GATE_IP, "port": GATE_PORT}
    if kind == "bans":
        IP_BANS = msg["nets"]
        return push_bans()
    if kind == "kick":
        return kick(msg["account"], msg["reason"], msg["notice"])
    if kind == "ipkick":
        return ip_kick(msg["net"], msg["notice"])
    if kind == "who":
        return who_rows()
    if kind == "matches":
        return match_rows()
    if kind == "aim":
        return aim_rows()
    if kind == "asks":
        return asks_here(int(msg["n"]), bool(msg["admin"]))
    if kind == "answer":
        return answer_here(int(msg["n"]), str(msg["text"]), bool(msg["admin"]))
    if kind == "card":
        return list(GIFT_CARDS.make(str(msg["what"]), int(msg["amount"]), int(msg["uses"]), str(msg["by"])))
    if kind == "cards":
        return GIFT_CARDS.rows()
    if kind == "uncard":
        return GIFT_CARDS.delete(int(msg["n"]))
    if kind == "backup":
        return backup_here()
    if kind == "notice":
        return notice_here(msg["text"])
    if kind == "tell":
        return tell_here(msg["name"], msg["text"])
    if kind == "mute":
        return mute_here(msg["name"], msg["until"])
    if kind == "goto":
        return teleport(msg["account"], tuple(msg["pos"]))
    if kind == "unbattle":
        return unbattle(str(msg["account"]), str(msg["reason"]))
    if kind == "title":
        return title_here(str(msg["name"]), int(msg["title"]))
    if kind == "gm_reply":
        with ONLINE_LOCK:
            session = ONLINE.get(msg["account"])
        if session:
            session.gm_reply(msg["text"])
    return None


def on_game_server_message(link, msg):
    """gate: messages from a game server."""
    kind = msg["t"]
    if kind == "load":
        link.load, link.accounts = len(msg["accounts"]), msg["accounts"]
        link.open, link.battles = parse_open_room(msg.get("open")), parse_battles(msg.get("battles"))
        return
    with STORE.report_lock:
        if kind in ("stats", "log"):
            STORE.by_id(msg["cid"])  # if it can not be loaded now, the report must not count as taken
        if not STORE.new_report(str(msg["boot"]), int(msg["seq"])):
            return
        if kind == "stats":
            STORE.add_stats(msg["cid"], **msg["deltas"])
        elif kind == "log":
            STORE.add_log(msg["cid"], msg["text"], msg["level"])
        elif kind == "tell":
            tell_session(str(msg["account"]), str(msg["text"]))
        elif kind == "match":
            note_match(msg["account"], (id(link), msg["match"]) if msg["match"] else None)
        elif kind == "squad":
            squad = msg["squad"]
            note_squad(msg["account"], (id(link), *squad) if squad else None)


def on_gate_request(link, msg):
    """game: requests from the gate."""
    global IP_BANS
    kind = msg["t"]
    if kind == "hello":
        return {"ip": GAME_IP, "port": GAME_PORT, "boot": BOOT}
    if kind == "expect":
        STORE.announce(msg["account"], msg["character"])
        with GAME_LOCK:
            TICKETS[msg["ticket"]] = (msg["cid"], msg["bfid"], time.time() + TICKET_TTL, msg.get("gm", 0))
        return True
    if kind == "leave":
        leave_game_local(msg["account"], msg["reason"])
    elif kind == "goto":
        return teleport_local(msg["account"], tuple(msg["pos"]))
    elif kind == "unbattle":
        return unbattle_local(str(msg["account"]), str(msg["reason"]))
    elif kind == "order":
        return give_order(str(msg["account"]), str(msg["text"]))
    elif kind == "ipkick":
        ip_kick_game(msg["net"])
    elif kind == "bans":
        IP_BANS = msg["nets"]
    elif kind == "saved":
        STORE.saved(msg["seq"])
    elif kind == "where":
        return local_where()
    elif kind == "matches":
        return local_match_rows()
    elif kind == "aim":
        return local_aim_rows()
    return None


def uplink_opened(link):
    global UPLINK
    if ROLE == "gate":
        UPLINK = link
        report_load()
    else:
        with LINK_LOCK:  # the gate skips numbers it has seen, so what it may not have goes first, in order
            STORE.resend()
            UPLINK = link
        REPORTS.set()


def uplink_closed(link):
    global UPLINK
    if UPLINK is link:
        UPLINK = None


def load_loop():
    """game: tell the gate how full this server is, for placing players."""
    while True:
        time.sleep(LOAD_EVERY)
        if UPLINK:
            UPLINK.send("load", accounts=players_here(), open=open_room(), battles=battles_here())


def banned_ip(ip):
    """Does an IP ban cover this address? The saved bans on login; the list login sent on gate and game servers."""
    if ROLE in ("all", "login"):
        return BANS.ip(ip)
    now = time.time()
    try:
        addr = ipaddress.ip_address(ip)
        return any((not until or until > now) and addr in ipaddress.ip_network(net) for net, until in IP_BANS)
    except ValueError:
        return False


IP_CONNECTIONS = collections.Counter()  # open TCP connections per address
IP_CONNECTIONS_LOCK = threading.Lock()


def take_ip(ip):
    """Count a new connection from ip; False if it already has MAX_CONNECTIONS_PER_IP open (so one address can not
    take every slot). Loopback is this machine (tools/loadtest.py) and is not capped."""
    with IP_CONNECTIONS_LOCK:
        if IP_CONNECTIONS[ip] >= MAX_CONNECTIONS_PER_IP and not ip.startswith("127."):
            return False
        IP_CONNECTIONS[ip] += 1
        return True


def release_ip(ip):
    with IP_CONNECTIONS_LOCK:
        IP_CONNECTIONS[ip] -= 1
        if IP_CONNECTIONS[ip] <= 0:
            del IP_CONNECTIONS[ip]


def serve(port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(16)
    log(f"listening on {port}")
    while True:
        c, a = s.accept()
        if port != LOGIN_PORT and banned_ip(a[0]):  # the login port answers with the client's "IP is locked" text
            log(f"[{port}] connect from {a} refused: IP banned")
            c.close()
            continue
        if not take_ip(a[0]):
            log(f"[{port}] connect from {a} refused: {MAX_CONNECTIONS_PER_IP} connections open from there")
            c.close()
            continue
        if not CONNECTIONS.acquire(blocking=False):
            log(f"[{port}] connect from {a} refused: {MAX_CONNECTIONS} connections open")
            release_ip(a[0])
            c.close()
            continue
        log(f"[{port}] connect from {a}")
        threading.Thread(target=Session(c, a, port).run, daemon=True).start()


GAME_LOCK = threading.RLock()  # FDP peer state is shared by the UDP loop and the damage timers


def send_game_event(server, peer, catalog, type_, body, reliable=True):
    """Push a game-server event. The client's GameDefaultMessageHandler (Game.dll 0x106c43d0) only turns catalog 9
    and 19 messages without multicast flags into Events, and expects the body to start with an envelope:
        f32 event time (passed to EventAttemper::AddEvent; 0 = now) | u32 unique key (duplicates dropped) | payload
    Other catalogs reach their observers without it: real client 2026-11-05, a (20,20130) with the envelope read the
    f32 time as its row count and the key as its countdown, so those go out as the bare body.
    """
    with GAME_LOCK:
        if catalog not in (9, 19):
            server.queue(peer, struct.pack("<BBH", MSG_HAS_TYPE, catalog, type_) + body, reliable)
            return
        peer.event_key = getattr(peer, "event_key", 0) + 1
        # message header (flags: has type) + envelope; the float is handed to EventAttemper::AddEvent as the event
        # time, 0 = dispatch immediately. Queued: the game loop sends each player's events once per tick, batched.
        server.queue(peer, EVENT_HEAD.pack(MSG_HAS_TYPE, catalog, type_, 0.0, peer.event_key) + body, reliable)


EVENT_HEAD = struct.Struct("<BBHfI")  # u8 flags | u8 catalog | u16 type | f32 event time | u32 unique key
MOVE_FRAME = struct.Struct("<HBBHfI")  # fdp's u16 message length, then EVENT_HEAD (Match.tick)


def ray_hits_robot(origin, target, pos, reach=math.inf):
    """Does the ray from origin through target pass within HIT_RADIUS of the robot standing at pos (its capsule),
    within reach?"""
    return ray_robot_distance(origin, target, pos, reach) <= HIT_RADIUS


def ray_robot_distance(origin, target, pos, reach=math.inf):
    """How close the ray from origin through target (up to reach) passes to the vertical line from HIT_LOW to
    HIT_HIGH above pos. The distance from a ray to a segment is convex along the ray, so its minimum is at one of
    three points: closest to the infinite line through the segment, or closest to either end."""
    d = [t - o for t, o in zip(target, origin)]
    n = sum(x * x for x in d) ** 0.5 or 1.0
    d = [x / n for x in d]
    low, high = pos[1] + HIT_LOW, pos[1] + HIT_HIGH
    rx, rz = pos[0] - origin[0], pos[2] - origin[2]

    def dist2(s):
        s = min(max(s, 0.0), reach)
        p = [o + s * x for o, x in zip(origin, d)]
        y = min(max(p[1], low), high)
        return (p[0] - pos[0]) ** 2 + (p[1] - y) ** 2 + (p[2] - pos[2]) ** 2
    flat = d[0] * d[0] + d[2] * d[2]
    tries = [(rx * d[0] + rz * d[2]) / flat] if flat > 1e-9 else []  # closest to the vertical line
    for y in (low, high):
        tries.append(rx * d[0] + (y - origin[1]) * d[1] + rz * d[2])  # closest to an end
    return math.sqrt(min(dist2(s) for s in tries))


MAX_GAME_PER_IP = 16  # game sessions from one address (players behind one router share it); not for 127.x
TICKETS = {}          # battle ticket -> (character id, battlefield id, expiry); issued by QS_ApplyEnter
TICKET_TTL = 120.0    # seconds between Quick Enter and the game server connection
MATCHES = {}          # match id -> Match
PLAYER_RID_STEP = 1_000_000  # player robot ids: slot * step + 1; part ids follow the robot id (+20 per rebuild)
DUMMY_CID_BASE = 900_000     # character ids for the target dummies (real characters start at 1000)
STALE_PEER = 15.0     # seconds without any packet before a player is taken out of the match
PASSIVE_DUMMIES = os.environ.get("MW_PASSIVE_DUMMIES") == "1"  # dev: dummies don't shoot (PvP tests)
FORCE_BF = int(os.environ.get("MW_FORCE_BF", "0") or 0)  # dev: every Quick Enter goes to this battlefield
MOVE_SPEED, JUMP_SPEED = 8.0, 5.0  # Walker body flyweight NormalSpeed / JumpSpeed
# Speed check (MW_MOVE_CHECK=0 turns it off). A player's position reports may cover MOVE_LIMIT units a second
# (twice the body speed); up to MOVE_BURST units can be banked, so reports that arrive bunched after a lag spike
# still pass. Falling does not count. A report past that is not passed on, and the robot is put back where it last
# was (GS_GMSetLocation, at most every SNAP_EVERY seconds). For MOVE_GRACE seconds after the server places a robot
# (spawn, respawn, goto), reports still on their way from the old place are dropped without a warning.
MOVE_CHECK = os.environ.get("MW_MOVE_CHECK", "1") != "0"
MOVE_LIMIT, MOVE_BURST, MOVE_GRACE, SNAP_EVERY = 2 * MOVE_SPEED, 40.0, 1.5, 0.5
SPAWN_DROP = 3.0      # spawn this far above the battlefield's spawn height
SLOT_OFFSET = 5.0     # players spawn this far apart along x (slot 1 on the battlefield's spawn point)
MAX_MATCH_PLAYERS = int(os.environ.get("MW_MATCH_PLAYERS", "32") or 32)  # players per match; a full one opens another
ROUND_SECONDS = int(os.environ.get("MW_ROUND_SECONDS", "900") or 0)  # a battlefield round ends after this long, 0 = never
ROUND_KILLS = int(os.environ.get("MW_ROUND_KILLS", "25") or 0)       # or when a player destroys this many players, 0 = no limit
ROUND_WARNING = 60    # seconds before the end of a round that players are told
# Kill mode (MW_KILL_MODE=1, battlefields with rounds): the client's own team arena, logic 5. The two nations play
# against each other; each side's kills show as "Our Force" / "Enemy Force", and the side with more wins the round.
# Read from Game.dll (CArenaLogicKill), not tried in game yet.
KILL_MODE = os.environ.get("MW_KILL_MODE") == "1"
ARENA_KILL = 5
RECORD_SECONDS = 20.0 # the Record window's countdown; after it the client goes back to the lobby
RECORD_GRACE = 10.0   # a client still here this long after that countdown is closed
# A Kill mode round ends with the score table (20,20130) in place of DisconnectByServer (19,30150). Both fill the same
# Record window (dialog 0x68, CArenaScoreUI) with the player's own rows and the countdown; 20130 also adds rows of its
# own under "Campaign". Only the arena logics register a 20130 observer, so other battles keep 30150. Real client
# 2026-11-05: the rows show and the client goes back to the lobby after the countdown.
SCORE_COLOR = 0xFF22CF00  # the green the client uses for its own rows
MAX_SLOTS = 4000      # joins per match before it takes nobody new (robot ids are slot * 1,000,000 + 1, a u32)
TICK_HZ = 30          # game loop rate: timers, AI, and each player's queued events go out once per tick
NEAR_DISTANCE = 100.0  # a viewer gets every move of robots this close, or within its own or the robot's weapon
                       # range (fire_range: up to 1250 for a ThunderStrike), so nobody aims at a jerky robot;
MID_EVERY = 6          # one every MID_EVERY ticks (5 a second) up to MID_BAND past that,
MID_BAND = 150.0
FAR_EVERY = 15         # and one every FAR_EVERY ticks (2 a second) farther away
STILL_EVERY = 30       # a robot that has not changed is sent again only after this many ticks (moves can be lost)
REPORT_GAP = 1.0       # seconds between one player's enemy reports (9,40137)
REPORT_RANGE = 1500.0  # an enemy farther than this, or behind a hill or a building, can not be reported
REPORT_SECONDS = 10.0  # how long a reported enemy stays on the radar
JUMP_GAP = 0.4         # seconds: jumps closer together than this are not shown to others (a robot can not jump in
                       # the air, so only a cheating client sends them that fast)
REMOVE_LEFT_PLAYERS = True  # delete a leaving player's robot and character on the other clients (not yet tried in
                            # game: if a client crashes when someone leaves, set False to only show the robot destroyed)
STATS_EVERY = float(os.environ.get("MW_STATS_EVERY", "60") or 0)  # seconds between [stats] log lines, 0 = off
GAME_SERVER = None    # the fdp.Server once serve_udp runs
MATCH_IDS = itertools.count(1)
TIMER_IDS = itertools.count()
BACK_SPEED = 6.0  # MOVE_SPEED x BackCoefficient 0.75 (StrafeCoefficient is 1)
TURN_RESEND = math.cos(math.radians(25))  # a walking player's reports bending more than this resend its velocity
STOP_AFTER = 0.5  # seconds: a walking player whose robot stays in one place this long is shown standing (lost_stop)
STILL_DISTANCE = 0.3  # moving less than this (x and z) counts as staying in one place
SWITCH_GAP = 0.25  # seconds between one player's weapon switches (shown to everyone reliably: a flood guard)
VEL_GAP = 0.1  # seconds between one player's velocity messages (sent reliably to everyone: a flood guard)


def walk_velocity(steer, facing):
    """The velocity a client gives a robot for its steer flags (Robot::doMove; measured on a real client 2026-11-12):
    1 forward, 2 back (x 0.75), 4 left, 8 right, where right is (fz, 0, -fx); several at once are added and brought
    back to one speed, the back speed if 2 is among them. Running (a faster speed after a while) is not covered."""
    fx, fz = facing[0], facing[2]
    n = math.hypot(fx, fz)
    side = (1 if steer & 8 else 0) - (1 if steer & 4 else 0)
    ahead = (1 if steer & 1 else 0) - (1 if steer & 2 else 0)
    if not n or not (side or ahead):
        return (0.0, 0.0, 0.0)
    fx, fz = fx / n, fz / n
    x, z = side * fz + ahead * fx, -side * fx + ahead * fz
    k = (BACK_SPEED if steer & 2 else MOVE_SPEED) / math.hypot(x, z)
    return (x * k, 0.0, z * k)


def player_velocity(m, peer, vel):
    """Tell the other clients a player's robot walks with vel now (see send_speed), if that is new. It goes to everyone
    reliably, so one player's are sent at most every VEL_GAP; a newer one waits for the tick (Match.tick)."""
    peer.want_vel = vel
    if getattr(peer, "sent_vel", None) == vel or m.now - getattr(peer, "vel_at", -VEL_GAP) < VEL_GAP:
        return
    peer.sent_vel, peer.vel_at = vel, m.now
    m.broadcast(19, 50132, speed_body(peer.player_rid, vel), skip=peer)


def relay_steer(m, peer):
    """Show the other clients a player's steer flags, position and facing now, and send its new velocity."""
    m.move(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, peer.steer, *peer.pos, *peer.facing), peer.pos,
           peer.fire_range, skip=peer)
    player_velocity(m, peer, walk_velocity(peer.steer, peer.facing))


def moved_to(m, peer, pos):
    """A player's position report was taken. Notes when the robot last moved (for lost_stop); a robot shown standing
    by lost_stop that walks on gets its steer flags back."""
    still = getattr(peer, "still", None)
    if still and math.hypot(pos[0] - still[1][0], pos[2] - still[1][2]) <= STILL_DISTANCE:
        return
    peer.still = (m.now, pos)
    if getattr(peer, "lost_steer", 0) and not peer.steer:
        peer.steer, peer.lost_steer = peer.lost_steer, 0
        relay_steer(m, peer)


def lost_stop(m, peer):
    """The client sends its steer flags (9,40100) unreliably, the stop too (Robot::Move, Game.dll 0x10241de9). When a
    stop is lost the other clients would show the robot walking on and on. So a walking player whose robot has not
    moved for STOP_AFTER is shown standing, until it moves again (moved_to) or new steer flags come."""
    peer.lost_steer, peer.steer = peer.steer, 0
    relay_steer(m, peer)


def report_heading(m, peer, pos):
    """A player turning with the mouse while walking sends no new steer flags or facing, only positions. The other
    clients would keep walking the robot the old way (and turn it back at each landing, which recomputes the
    velocity from the facing in the moves). When the reports bend away from the velocity last sent, the server
    works out the facing that makes the held steer flags go that way, relays that, and sends the new velocity."""
    last, peer.last_report = getattr(peer, "last_report", None), (m.now, pos)
    vel = getattr(peer, "sent_vel", None)
    if last and m.now - last[0] < 0.15:
        peer.last_report = last  # measure over a longer stretch
        return
    if not last or not vel or not any(vel):
        return
    dx, dz = pos[0] - last[1][0], pos[2] - last[1][2]
    d, speed = math.hypot(dx, dz), math.hypot(vel[0], vel[2])
    if d < 1.0 or (dx * vel[0] + dz * vel[2]) / (d * speed) > TURN_RESEND:
        return
    # walk_velocity turns the facing f into the way v = (a fx + s fz, -s fx + a fz); undo that for the way gone
    steer, hx, hz = peer.steer, dx / d, dz / d
    s = (1 if steer & 8 else 0) - (1 if steer & 4 else 0)
    a = (1 if steer & 1 else 0) - (1 if steer & 2 else 0)
    if not (s or a):
        return
    fx, fz = a * hx - s * hz, s * hx + a * hz
    n = math.hypot(fx, fz)
    peer.facing = (fx / n, 0.0, fz / n)
    player_velocity(m, peer, walk_velocity(steer, peer.facing))


def issue_ticket(cid, bfid, gm_level=0):
    """A random single-use battle ticket. The client sends it back as the first u32 of its FDP connect stream."""
    with GAME_LOCK:
        now = time.time()
        for t in [t for t, v in TICKETS.items() if v[2] < now]:
            del TICKETS[t]
        ticket = secrets.randbits(32) or 1
        TICKETS[ticket] = (cid, bfid, now + TICKET_TTL, gm_level)
        return ticket


def admit_game_session(addr, stream, peers):
    """A new FDP session only with a live battle ticket in its connect stream, from an address not banned and with
    fewer than MAX_GAME_PER_IP sessions open. Without this, anyone could fill every session slot with made-up SYNs.
    The ticket is only looked at here; the first game message (9,40851) uses it up."""
    if banned_ip(addr[0]) or len(stream) < 4:
        return False
    if not addr[0].startswith("127.") and sum(1 for a in peers if a[0] == addr[0]) >= MAX_GAME_PER_IP:
        return False  # loopback is this machine (tools/loadtest.py); it cannot come from outside
    (ticket,) = struct.unpack_from("<I", stream)
    with GAME_LOCK:
        live = TICKETS.get(ticket)
    return bool(live and live[2] >= time.time())


def redeem_ticket(peer):
    """Match the game connection to the character that applied: (cid, bfid, GM level) or None."""
    if len(peer.connect_stream) < 4:
        return None
    (ticket,) = struct.unpack_from("<I", peer.connect_stream)
    with GAME_LOCK:
        cid, bfid, exp, level = TICKETS.pop(ticket, (None, None, 0, 0))
    return (cid, bfid, level) if cid is not None and exp >= time.time() else None


class Match:
    """Everyone in one match shares one world: the players' robots and the target dummies. A battlefield can have
    several matches at once (MAX_MATCH_PLAYERS each). The game loop calls tick() TICK_HZ times a second."""

    def __init__(self, server, bfid):
        self.server, self.bfid, self.bf = server, bfid, BATTLEFIELDS[bfid]
        self.id, self.born = next(MATCH_IDS), time.time()
        self.peers = []
        self.next_slot = 1
        self.timers = []  # heap of (time, sequence, function, args)
        self.tick_no, self.next_ai, self.now = 0, 0.0, 0.0
        self.over = False  # the round ended: the Record window is showing
        self.kill_mode = KILL_MODE and bool(self.bf.get("rounds"))
        self.side_kills = dict.fromkeys(NATIONS, 0)
        self.orders = {}  # side -> its commander's last order (give_order)
        self.squads = {}  # (side, number) -> its players, leader first (squad_join)
        self.squad_targets = {}  # (side, number) -> target zone set with /t (squad_target)
        self.round_ends = 0.0
        self.targets = {}
        self.trails = {}  # robot id -> deque of (time, position), the last TRAIL_SECONDS of its moves
        self.terrain = terrain(self.bf["world"])
        self.walls = map_sight(self.bf["world"], "walls")
        # copies: who holds a platform changes during the match ("base": whose it is on the map)
        self.stations = [dict(st, base=st["nation"]) for st in map_stations(self.bf["world"])] if MAP_STATIONS else []
        self.vehicles = {}  # vehicle id -> vehicle (add_test_vehicle)
        if VEHICLE_TEST:
            add_test_vehicle(self)
        for i, dpos in enumerate(self.bf["dummies"]):
            self.targets[100_000 * (i + 1) + 1] = {
                "home": dpos, "pos": dpos, "name": f"Target {i + 1}", "cid": DUMMY_CID_BASE + i + 1,
                "detachment": 2 + i, "hp": float(DUMMY_HP), "dead": False, "phase": 0.0, "cooldown": AI_PAUSE,
                "burst": 0}
        if self.bf.get("rounds") and ROUND_SECONDS:
            start_round(self)

    def broadcast(self, catalog, type_, body_for, reliable=True, skip=None):
        """Send an event to every player; body_for(viewer) builds the body (object ids can differ per viewer)."""
        for p in list(self.peers):
            if p is not skip:
                send_game_event(self.server, p, catalog, type_, body_for(p) if callable(body_for) else body_for,
                                reliable=reliable)

    def later(self, delay, fn, *args):
        """Run fn(*args) on the game loop after delay seconds (respawns, automatic fire)."""
        heapq.heappush(self.timers, (time.time() + delay, next(TIMER_IDS), fn, args))

    def move(self, rid, body, pos, reach, skip=None):
        """A robot moved (GS_Robot_Action 19,50100 body); reach is its weapon range. Each viewer keeps only the
        newest move per robot until the next tick sends it."""
        for p in self.peers:
            if p is not skip:
                p.moves[rid] = (body, pos, reach)
        self.track(rid, pos)

    def jump(self, rid, body, pos, reach, skip=None):
        """A robot jumped (GS_Robot_Action 19,50102, same body as a move): sent at once to the players who get its
        moves every tick or every few ticks; farther away the next move shows where it went."""
        for v in self.peers:
            if v is skip:
                continue
            d2 = (pos[0] - v.pos[0]) ** 2 + (pos[1] - v.pos[1]) ** 2 + (pos[2] - v.pos[2]) ** 2
            if d2 <= (max(NEAR_DISTANCE, v.fire_range, reach) + MID_BAND) ** 2:
                v.moves.pop(rid, None)
                v.sent[rid] = (body, self.tick_no)
                send_game_event(self.server, v, 19, 50102, body, reliable=False)
        self.track(rid, pos)

    def track(self, rid, pos):
        """Keep where a robot was over the last TRAIL_SECONDS (see recent)."""
        trail = self.trails.setdefault(rid, collections.deque())
        if not trail or trail[-1][1] != pos:
            trail.append((self.now, pos))
        while trail and trail[0][0] < self.now - TRAIL_SECONDS:
            trail.popleft()

    def sees(self, a, b):
        """Is nothing in the way from a to b: no hill, no building? Parts that were not set up are not checked."""
        return ((self.terrain is None or self.terrain.clear(a, b))
                and (self.walls is None or self.walls.clear(a, b)))

    def recent(self, rid, pos):
        """Where a robot is now and where it was over the last TRAIL_SECONDS."""
        return [pos] + [p for t, p in self.trails.get(rid, ()) if t >= self.now - TRAIL_SECONDS]

    def is_open(self):
        return (self.peers is not None and not self.over and len(self.peers) < MAX_MATCH_PLAYERS
                and self.next_slot <= MAX_SLOTS)

    def tick(self, now):
        """Due timers, players who stopped sending, the dummies' AI, then everyone's pending moves."""
        self.tick_no += 1
        self.now = now
        while self.timers and self.timers[0][0] <= now and self.peers is not None:
            _, _, fn, args = heapq.heappop(self.timers)
            fn(*args)
        if self.peers is None:
            return
        for p in [p for p in self.peers if now - getattr(p, "last_seen", now) > STALE_PEER]:
            self.server.close(p, "stopped sending")
        if self.peers is None:
            return
        for p in self.peers:
            if p.steer and not p.player_dead and now - getattr(p, "still", (now,))[0] >= STOP_AFTER:
                lost_stop(self, p)
            want = getattr(p, "want_vel", None)
            if want is not None and want != getattr(p, "sent_vel", None):
                player_velocity(self, p, want)  # held back by VEL_GAP
        if now >= self.next_ai and not self.over:
            self.next_ai = now + AI_TICK
            ai_step(self, now)
        if self.vehicles and now >= getattr(self, "next_park", 0.0):
            self.next_park = now + PARK_EVERY
            hold_parked(self)
        tick_no = self.tick_no
        for v in self.peers:
            moves = v.moves
            if not moves:
                continue
            vx, vy, vz = v.pos
            sent, near_v = v.sent, max(NEAR_DISTANCE, v.fire_range)
            out = []
            for rid, (body, pos, reach) in list(moves.items()):
                last = sent.get(rid)  # (body, tick) this viewer last got for the robot
                if last:
                    if last[0] == body:
                        every = STILL_EVERY
                    else:
                        d2 = (pos[0] - vx) ** 2 + (pos[1] - vy) ** 2 + (pos[2] - vz) ** 2
                        near = near_v if near_v >= reach else reach
                        every = 1 if d2 <= near * near else MID_EVERY if d2 <= (near + MID_BAND) ** 2 else FAR_EVERY
                    if tick_no - last[1] < every:
                        if every == STILL_EVERY:
                            del moves[rid]
                        continue
                del moves[rid]
                sent[rid] = (body, tick_no)
                if last and last[0] == body and body[4:8] == b"\0\0\0\0":  # standing a second: see SNAP_RISE
                    x, y, z = struct.unpack_from("<3f", body, 8)
                    out.append(body[:8] + struct.pack("<3f", x, y + SNAP_RISE, z) + body[20:])
                out.append(body)
            # as send_game_event(..., 19, 50100, body, reliable=False) for each, without taking the lock again, and
            # framed here as fdp.Server.queue would (u16 length | message), straight into the unreliable queue
            key = getattr(v, "event_key", 0)
            append = v.out_unreliable.append
            for body in out:
                key += 1
                append(MOVE_FRAME.pack(EVENT_HEAD.size + len(body), MSG_HAS_TYPE, 19, 50100, 0.0, key) + body)
            v.event_key = key


def show_message(m, text):
    """GS_Character_Show_Message (19,30250): u32 kind (0 or 1) | str text (handler Game.dll 0x10357910). Kind 0 is big
    red text in the middle of the screen (seen in game)."""
    m.broadcast(19, 30250, struct.pack("<I", 0) + wstr(text))


def start_round(m):
    m.round_ends = time.time() + ROUND_SECONDS
    if m.kill_mode:
        m.broadcast(19, 49000, lambda p: countdown_body(m))
    if ROUND_SECONDS > ROUND_WARNING:
        m.later(ROUND_SECONDS - ROUND_WARNING, warn_round, m)
    m.later(ROUND_SECONDS, round_timer, m)


def warn_round(m):
    if len(m.peers) > 1 and not m.over:
        show_message(m, "The round ends in one minute")


def round_timer(m):
    """A player alone keeps playing: there is nobody to win against."""
    if len(m.peers) > 1:
        end_round(m)
    else:
        start_round(m)


def countdown_body(m):
    """Arena_KILL_Waiting_Begin (19,49000): f32 seconds | u8 keep shown | f32 flash seconds ->
    CArenaMessageUI::SetCountDown (Game.dll 0x106a0800). The arena window's timer counts the seconds down from when
    this arrives and stops at 00:00; the last f32 makes it flash red for that long. Sent as time left, 0, 0."""
    return struct.pack("<fBf", max(0.0, m.round_ends - time.time()), 0, 0.0)


def side_score_body(nation, score):
    """Arena_KILL_SetScore (19,52001): u8 nation | i32 score -> CArenaLogicKill::OnSetScore (Our or Enemy Force)."""
    return struct.pack("<Bi", nation, score)


def team_kill(killer, victim):
    """Both players are on the same side (characters with no side never are)."""
    side = nation_of(killer.cid)
    return side in NATIONS and side == nation_of(victim.cid)


def count_side_kill(m, killer, victim):
    """Kill mode: a kill on the other nation scores for the killer's side. True if that side reached ROUND_KILLS."""
    side, other = nation_of(killer.cid), nation_of(victim.cid)
    if not m.kill_mode or side not in NATIONS or other not in NATIONS or side == other:
        return False
    m.side_kills[side] += 1
    m.broadcast(19, 52001, side_score_body(side, m.side_kills[side]))
    return bool(ROUND_KILLS) and m.side_kills[side] >= ROUND_KILLS


def score_table_body(rows, seconds):
    """(20,20130), read by the arena's ScoreTable observer (Kill arena: 0x106a0920): u32 n | n x 6 str | u32 seconds.
    Each row goes to CArenaScoreUI::AddWarData as icon (.dds) | label | flag (the client's own rows use 1) | value |
    font size | color as hex text; the seconds start the "back to lobby" countdown. Rows are (icon, label, value)."""
    out = struct.pack("<I", len(rows))
    for icon, label, value in rows:
        for s in (icon, label, "1", str(value), "14", f"{SCORE_COLOR:08x}"):
            out += wstr(s)
    return out + struct.pack("<I", int(seconds))


def round_rows(m, names):
    """The score table's rows for a Kill mode round: the winner, then each side's kills."""
    return [("BattleRecord_105.dds", "Winner", names or "Nobody")] + [
        ("BattleRecord_104.dds", f"{NATION_NAMES[n]} kills", m.side_kills[n]) for n in (FEDERAL, ALLIANCE)]


def end_round(m):
    """Most player kills wins (in Kill mode: the side with more kills, everyone on it). DisconnectByServer (19,30150, f32 seconds): the Record window shows the player's kills,
    deaths and honor with a countdown, then the client goes back to the lobby (seen in game 2026-10-30)."""
    if m.over:
        return
    m.over = True
    if m.kill_mode:
        fed, all_ = m.side_kills[FEDERAL], m.side_kills[ALLIANCE]
        side = FEDERAL if fed > all_ else ALLIANCE if all_ > fed else 0
        winners = [p for p in m.peers if side and nation_of(p.cid) == side]
        names, best = NATION_NAMES.get(side, ""), max(fed, all_)
    else:
        best = max(p.player_kills for p in m.peers)
        winners = [p for p in m.peers if p.player_kills == best] if best else []
        names = ", ".join(p.name for p in winners)
    for p in winners:
        record_stats(p, wins=1)
        STORE.add_log(p.cid, f"Won a round of {m.bf['name']}")
    log(f"[game] round over in {m.bf['name']} (match {m.id}): {names or 'nobody'} won with {best} kills")
    show_message(m, f"{names} won the round" if names else "The round is over")
    if m.kill_mode:
        m.broadcast(20, 20130, score_table_body(round_rows(m, names), RECORD_SECONDS))
    else:
        m.broadcast(19, 30150, struct.pack("<f", RECORD_SECONDS))
    m.later(RECORD_SECONDS + RECORD_GRACE, close_round, m)


def close_round(m):
    for p in list(m.peers):
        m.server.close(p, "round over")


def tell_session(account, text):
    """A line from Server to a player in the hall or a battle (gate): the battle chat box shows whispers. Called with
    GAME_LOCK held, so like note_match it takes no lock: reading ONLINE and queueing a line are each a single step."""
    session = ONLINE.get(account)
    if session:
        session.chat_line(21200, "Server", clean_line(text))


def tell_player(peer, text):
    """The game server can not chat: its lines go through the gate."""
    account = STORE.account_of(peer.cid)
    if ROLE == "game":
        STORE.report("tell", account=account, text=text)
    else:
        tell_session(account, text)


def note_match(account, match):
    """gate: which match a player's session is in, for battle chat. Called from the game loop in a one-program server,
    so it takes no lock: reading ONLINE and setting one field are each a single step."""
    session = ONLINE.get(account)
    if session:
        session.match = match
        if not match:
            session.squad = None


def note_squad(account, squad):
    """gate: which battle squad a player is in, for squad chat (no lock, like note_match)."""
    session = ONLINE.get(account)
    if session:
        session.squad = squad


def tell_gate_squad(peer, m, key):
    """A player joined squad key = (side, number) of match m, or left it (key None)."""
    account = STORE.account_of(peer.cid)
    where = [m.id, *key] if key else None
    if ROLE == "game":
        STORE.report("squad", account=account, squad=where)
    else:
        note_squad(account, ("here", *where) if where else None)


def tell_gate_match(peer, match_id):
    account = STORE.account_of(peer.cid)
    if ROLE == "game":
        STORE.report("match", account=account, match=match_id)
    else:
        note_match(account, ("here", match_id) if match_id else None)


def is_player(cid):
    return STORE.by_id(cid) is not None


def speed_body(rid, velocity=(0.0, 0.0, 0.0)):
    return struct.pack("<Iff3f", rid, MOVE_SPEED, JUMP_SPEED, *velocity)


def send_speed(server, viewer, rid, velocity=(0.0, 0.0, 0.0)):
    """GS_Robot_Skill (19,50132): u32 robot | f32 basic speed | f32 up speed | vec3 velocity -> Robot::SetBasicSpeed,
    SetUpSpeed, SetVelocity (observer Game.dll 0x10266b20). Without it a robot's speed stays 0 and it can't walk
    (Walker body flyweight: NormalSpeed 8, JumpSpeed 5).
    Real client 2026-11-12 (Frida on Robot::doMove): another client's robot walks with the velocity at robot +0x35c,
    and takes a new one from its steer flags and facing only when it lands (RobotCallback::OnEnterLand, every few
    seconds on flat ground). So after a turn it kept walking the old way for up to 3 s, snapped forward at each move
    and walked back between them; from a stop it crept at 0.2 x speed until it landed. SetVelocity changes +0x35c at
    once, so the server sends the new velocity whenever a robot starts, stops or turns (ai_step, player_velocity)."""
    send_game_event(server, viewer, 19, 50132, speed_body(rid, velocity))


def relive_on(server, viewer, rid, cid, pos, facing, hp, max_hp):
    """Make robot rid alive at pos on one client: GS_Robot_Survival 50108 u32 robot | vec3 pos | vec3 facing
    (normalized; 0 = NaN matrix, invisible robot) -> Relive, 50109 -> Revived (first-person view for the local
    robot), then rebuild its parts (Relive and Dead clear the equipment), armor (50005) and current weapon (50105)."""
    send_game_event(server, viewer, 19, 50108, struct.pack("<I3f3f", rid, *pos, *facing))
    send_game_event(server, viewer, 19, 50109, struct.pack("<I", rid))
    rebuild_robot(server, viewer, cid, rid, pos, max_hp)
    send_game_event(server, viewer, 19, 50005, struct.pack("<I", rid) + snapshots.armor_info(max_hp, hp)
                    + struct.pack("<I", 0))
    send_game_event(server, viewer, 19, 50105, struct.pack("<Iii", rid, 1, -1))
    if getattr(viewer, "player_rid", None) == rid:
        viewer.equip_slot = 1
    send_speed(server, viewer, rid)


def show_dummy(server, viewer, rid, t):
    spawn_robot(server, viewer, t["cid"], rid, t["pos"], t["detachment"], t["name"], local=False)
    send_base_info(server, viewer, t["cid"], t["name"], rid, nation=DUMMY_NATION)
    if t["dead"]:
        send_game_event(server, viewer, 19, 50107, struct.pack("<Iff", rid, 0.0, 0.0))
    else:
        relive_on(server, viewer, rid, t["cid"], t["pos"], (0.0, 0.0, 1.0), t["hp"], DUMMY_HP)
        if any(t.get("vel") or ()):
            send_speed(server, viewer, rid, t["vel"])


def show_player(server, viewer, other):
    """Create another player's robot on viewer's client (as a remote robot)."""
    spawn_robot(server, viewer, other.cid, other.player_rid, other.pos, other.detachment, other.name, local=False)
    send_base_info(server, viewer, other.cid, other.name, other.player_rid, other.kills, other.deaths,
                   rank_for(STORE.stats(other.cid).get("honor", 0)), nation_of(other.cid), getattr(other, "gm_level", 0) > 0,
                   division_of(other.cid) or NO_TEAM)
    if other.player_dead:
        send_game_event(server, viewer, 19, 50107, struct.pack("<Iff", other.player_rid, 0.0, 0.0))
    else:
        relive_on(server, viewer, other.player_rid, other.cid, other.pos, other.facing, other.player_hp, PLAYER_HP)
        if any(getattr(other, "sent_vel", None) or ()):
            send_speed(server, viewer, other.player_rid, other.sent_vel)


def spawn_point(m, slot, nation=0):
    """Where a player starts: their side's first map platform (MW_MAP_STATIONS), else the battlefield's spawn."""
    home = next((st["respawn"] for st in m.stations if nation and st["base"] == nation), None)
    x, y, z = home or m.bf["spawn"]
    # drop in a little above the ground: a robot placed exactly at ground height starts inside the terrain, never
    # touches ground (pose stays "falling") and can't jump or stop cleanly
    return (x + SLOT_OFFSET * ((slot - 1) % 8), y + SPAWN_DROP, z)


def find_match(server, bfid):
    """A match of this battlefield with room, or a new one."""
    m = next((m for m in MATCHES.values() if m.bfid == bfid and m.is_open()), None)
    if m is None:
        m = Match(server, bfid)
        MATCHES[m.id] = m
    return m


def join_match(server, peer):
    """Client finished loading the world (9,30050): create its robot, show it the dummies and the other players,
    and show it to them."""
    for old in [p for m in MATCHES.values() for p in (m.peers or []) if p.cid == peer.cid and p is not peer]:
        server.close(old, "joined again")  # same character on a new connection (client restarted)
    m = find_match(server, peer.bfid)
    slot, m.next_slot = m.next_slot, m.next_slot + 1
    peer.match, peer.slot = m, slot
    BATTLE_CHOICE.pop(peer.cid, None)  # a new battle starts with the character's own robot and weapon
    peer.player_rid = PLAYER_RID_STEP * slot + 1
    peer.name = character_name(peer.cid)
    peer.detachment = 10 + slot  # every player on their own side: free for all
    peer.pos, peer.facing = spawn_point(m, slot, nation_of(peer.cid)), SPAWN_FACING
    placed(peer)
    peer.player_hp, peer.player_dead = float(PLAYER_HP), False
    peer.sent_vel = peer.want_vel = None  # relive_on sends everyone 0
    peer.trigger, peer.kills, peer.deaths, peer.fire, peer.steer = 0, 0, 0, None, 0
    peer.equip_slot = 1  # the weapon slot in hand (0 = put away)
    peer.player_kills = 0  # target robots do not count towards a round
    peer.aim_shots, peer.aim_hits, peer.aim_warned = 0, 0, False
    peer.stats_clock = time.time()
    peer.moves = {}  # robot id -> newest move not yet sent to this player
    peer.sent = {}   # robot id -> the last move sent to this player, and its tick
    peer.protected_until = time.time() + SPAWN_PROTECTION
    weapon = loadout_weapon(peer.cid)
    peer.fire_interval = weapon_stats(weapon)[1][0]
    peer.fire_range = fire_range(weapon)
    peer.next_shot = 0.0
    rid = peer.player_rid
    spawn_robot(server, peer, peer.cid, rid, peer.pos, peer.detachment, peer.name, local=True)
    # No GS_Character_Set_BaseInfo (19,30040) for the player's own character: it already exists from the hall, and
    # the observer (0x1035fab0) copies a fresh character over an existing one, which empties the loadout presets
    # (+0xd8, filled only by the hall's 14004) and the GM byte. Real client 2026-11-06: without it the battle Robot
    # Roof lists the presets. Other players' characters are new on each client, so they still get it. So the seat
    # keys (F1-F3, they need bit 0x200 of +0x108, which only 30040 writes) stay off: see docs/TODO.md, Vehicles.
    # take up the weapon (the client ignores the hotkeys for the first seconds after spawning), then Revived:
    # first-person view (robot +0x308), the only view the weapons fire in
    send_game_event(server, peer, 19, 50105, struct.pack("<Iii", rid, 1, -1))
    send_game_event(server, peer, 19, 50109, struct.pack("<I", rid))
    send_speed(server, peer, rid)
    for drid, t in m.targets.items():
        show_dummy(server, peer, drid, t)
    if PLATFORM:
        show_platform(server, peer)
    for st in m.stations:
        show_station(server, peer, st)
    for v in m.vehicles.values():
        if not v["dead"]:  # a wreck is gone from sight; its new one comes later
            show_vehicle(server, peer, v)
    for other in m.peers:
        show_player(server, peer, other)
        show_player(server, other, peer)
    if m.kill_mode:  # the scores and the time left so far
        for side in NATIONS:
            send_game_event(server, peer, 19, 52001, side_score_body(side, m.side_kills[side]))
        send_game_event(server, peer, 19, 49000, countdown_body(m))
    m.peers.append(peer)
    side = nation_of(peer.cid)
    if side:  # who commands the player's side (the player, if first there), and its last order
        send_game_event(server, peer, 19, 30020, commander_body(side_commander(m, side)))
        if side in m.orders:
            send_game_event(server, peer, 19, 30030, order_body(m.orders[side]))
    tell_gate_match(peer, m.id)
    log(f"[game] {peer.name} (cid {peer.cid}) joined {m.bf['name']} (match {m.id}) as slot {slot}; "
        f"{len(m.peers)} player(s)")


PLATFORM = os.environ.get("MW_PLATFORM") == "1"  # test: a Respawn Platform next to each player's spawn
PLATFORM_ID = 4_200_000_001  # object ids past the robots' (slot * 1,000,000 + 1, slots < 4000)


def show_platform(server, peer):
    """A Respawn Platform (Esb_Base_RobotPlatform 403002 with Func_RobotPlatform_Receive 505002) of the player's
    nation, on the spawn point. Using it (E) opens the Robot Roof in armor mode with the loadout presets."""
    x, y, z = peer.pos  # on the spawn point, like a base's platform, but on the ground: its use area is a physics
    pos = (x, y - SPAWN_DROP, z)  # trigger (Interactable::CreateTriger) the dropped-in robot would fall out of
    peer.platform = pos
    func = (505002, PLATFORM_ID + 1, snapshots.func_robot_receive())
    send_game_event(server, peer, 19, 50001, struct.pack("<III", 0, 403002, PLATFORM_ID)
                    + snapshots.establishment([func], pos=pos, nation=nation_of(peer.cid)) + b"\x00")


PLATFORM_REACH = 15.0  # the platform's EffectRange is 10; position reports lag a little


def show_station(server, peer, st):
    """One of the map's Respawn Platforms (MW_MAP_STATIONS), shown like the test platform, at the function's place
    with the map's use area size."""
    func = (505002, st["fid"], snapshots.func_robot_receive(effect_range=st["radius"], effect_height=st["height"]))
    send_game_event(server, peer, 19, 50001, struct.pack("<III", 0, 403002, st["esb"])
                    + snapshots.establishment([func], pos=st["use"], nation=st["nation"]) + b"\x00")
    if can_be_taken(st):
        c = st["control"]
        send_game_event(server, peer, 19, 50001, struct.pack("<III", 0, c["fw"], c["esb"])
                        + snapshots.establishment([], pos=c["pos"], nation=st["nation"]) + b"\x00")


# Taking a platform of no side, 2026-12-25, offline (Game.dll): stand at the camp's control computer and press B
# ("HackEsb"). Robot::DoOccupy (0x1023e660) starts the robot's Skill_Occupy, only on a walker, and sends (9,40011).
# The server answers with the skill in use (19,50011) and the progress bar, and at the end with the new owner
# (19,50213). Jumping or diving ends the skill on the client (Skill::CanBeBreak), which then sends (9,40012).
CRACK_SKILL = 909101  # Skill_Occupy
CRACK_SECONDS = 10.0  # for each step; the original's time is not known
CRACK_EVERY = 0.5  # seconds between looks whether the player is still at it
NO_SIDE = 1


def can_be_taken(st):
    """Only the camps in between: a side's own base stays its own, so there is always a place to start."""
    return "control" in st and st["base"] not in NATIONS


def crack_skill(cid, rid):
    """(flyweight, object id) of the skill for a player's own robot, or None: heavies can not crack."""
    return (CRACK_SKILL, rid + 11) if ROBOT_BODY.get(player_robot(cid), (1, ""))[0] == 1 else None


def crack_event(server, peer, type_, state, pos=None, facing=(0.0, 0.0, 1.0)):
    """GS_Object_Skill (19,50010 charging / 50011 in use / 50012 ended, 0x1022d250): u32 skill id | vec3 position |
    vec3 direction | skill snapshot. In use moves a local robot more than 2 units off that position."""
    send_game_event(server, peer, 19, type_, struct.pack("<I6f", peer.player_rid + 11, *(pos or peer.pos), *facing)
                    + snapshots.skill(peer.player_rid, state))


def start_crack(server, peer, body):
    """(9,40011): u32 skill id | vec3 position | vec3 direction | u32 | f32. It names no target: the server looks which
    control computer the player stands at."""
    if len(body) < 28:
        return
    sid, *pos = struct.unpack_from("<I3f", body)
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or not m.stations or sid != peer.player_rid + 11 or getattr(peer, "crack", None):
            return
        side = nation_of(peer.cid)
        st = next((s for s in m.stations if can_be_taken(s) and at_control(peer, s)), None)
        near = all(map(math.isfinite, pos)) and math.dist(pos, peer.pos) <= 5.0
        if (not st or not near or side not in NATIONS or st["nation"] == side or peer.player_dead or m.over
                or getattr(peer, "vehicle", None) or st.get("cracker") or not crack_skill(peer.cid, peer.player_rid)):
            return crack_event(server, peer, 50012, snapshots.SKILL_READY)  # else B does nothing the next time
        peer.crack = st["cracker"] = {"peer": peer, "st": st, "rid": peer.player_rid}
        crack_event(server, peer, 50011, snapshots.SKILL_ACTIVE, pos)
        crack_step(server, m, peer.crack)


def at_control(peer, st):
    return math.dist(st["control"]["crack"], peer.pos) <= st["control"]["reach"]


def crack_step(server, m, crack):
    """The bar for the next step: OccupyStart (19,50210, "Crack": the other side's hold goes) or WritingStart (19,50211,
    the platform becomes ours), both f32 whole | f32 done | f32 per second (CBuffProgressUI::SetOccupy 0x104c74e0)."""
    crack["ends"] = time.time() + CRACK_SECONDS
    send_game_event(server, crack["peer"], 19, 50210 if crack["st"]["nation"] in NATIONS else 50211,
                    struct.pack("<3f", CRACK_SECONDS, 0.0, 1.0))
    m.later(CRACK_EVERY, crack_check, server, m, crack)


def crack_check(server, m, crack):
    with GAME_LOCK:
        peer, st = crack["peer"], crack["st"]
        if getattr(peer, "crack", None) is not crack:
            return
        if (peer not in m.peers or m.over or peer.player_dead or getattr(peer, "vehicle", None)
                or peer.player_rid != crack["rid"] or not at_control(peer, st)):
            return end_crack(server, peer)
        if time.time() < crack["ends"]:
            return m.later(min(CRACK_EVERY, max(0.05, crack["ends"] - time.time())), crack_check, server, m, crack)
        if st["nation"] in NATIONS:
            set_owner(m, st, NO_SIDE)
            return crack_step(server, m, crack)
        set_owner(m, st, nation_of(peer.cid))
        name = f"Outpost {m.stations.index(st) + 1}"  # its zone's name (map_zones)
        m.broadcast(19, 50324, wstr(name))  # EstabOccupy: "%s has been cracked."
        STORE.add_log(peer.cid, f"Took {name}")
        log(f"[game] {peer.name} took {name} (match {m.id})")
        end_crack(server, peer)


def set_owner(m, st, nation):
    """SyncNation (19,50213, 0x102e37e0): u32 object | u32 nation, for the control computer and its platform. A client
    using the platform is sent away from it (Establishment::SetCurrentNation)."""
    st["nation"] = nation
    for esb in (st["control"]["esb"], st["esb"]):
        m.broadcast(19, 50213, struct.pack("<II", esb, nation))


def end_crack(server, peer):
    """The player stopped, finished, died or left (also (9,40012) from the client): OccupyEnd (19,50212, three f32 that
    are not used) takes the bar away."""
    with GAME_LOCK:
        crack = getattr(peer, "crack", None)
        if not crack:
            return
        peer.crack = crack["st"]["cracker"] = None
        if getattr(peer, "match", None):
            send_game_event(server, peer, 19, 50212, struct.pack("<3f", 0.0, 0.0, 0.0))
            crack_event(server, peer, 50012, snapshots.SKILL_READY)


VEHICLE_ID = 4_250_000_000  # vehicle object ids (past the platforms', under 2**32); its seats are its id + 1, + 2 ...
# Test vehicles, one of each kind: name -> (kind (snapshots.VEHICLE_TAILS), flyweight, its seats' flyweights in the
# order of its SeatPoint list, driver first). The client data does not pair seats with seat points; these follow
# the seat flyweights' ids (vehicle id, then 101 driver, 102 gunner).
TEST_VEHICLES = {
    "cavy": ("wheel", 4001, (4001101, 4001102)),     # C_Logic_Cavy_DriverSeat, _GunnerSeat
    "wolf": ("tracked", 4011, (4011101, 4011102)),   # C_Logic_Wolf_DriverSeat, _GunnerSeat
    "lancer": ("hover", 4012, (4012101, 4012102)),   # C_Logic_Lancer_DriverSeat, _GunnerSeat
    "falcon": ("air", 4008, (4008101,)),             # C_Logic_Falcon_DriverSeat
}
# Each seat's guns (data/flyweights/Vehicle/VehicleWeapon, by the vehicle's id: 4011 -> Logic_Wolf_Gun 401131). The
# seat flyweights name only the gun points (WeaponControlPoint), not the guns; a seat with no points has none.
SEAT_WEAPONS = {
    4001102: (400131,),          # Cavy gunner: Logic_Cavy_Gun
    4011102: (401131,),          # Wolf gunner: Logic_Wolf_Gun
    4012101: (401231,),          # Lancer driver: Logic_Lancer_Gun
    4012102: (401232,),          # Lancer gunner: Logic_Lancer_MachineGun
    4008101: (400832, 400831),   # Falcon pilot: Logic_Falcon_Gun, Logic_Falcon_Rocket
}


def test_vehicle_names(raw):
    """MW_TEST_VEHICLE: "1" for a Cavy, or names from TEST_VEHICLES ("cavy,wolf"); unknown names are skipped."""
    names = ["cavy"] if raw.strip() == "1" else [n.strip().lower() for n in raw.split(",")]
    return [n for n in names if n in TEST_VEHICLES]


TEST_VEHICLE_NAMES = test_vehicle_names(os.environ.get("MW_TEST_VEHICLE", ""))  # test: parked by each spawn
VEHICLE_TEST = bool(TEST_VEHICLE_NAMES)


def ranked_vehicles():
    """The Ranking window's Vehicle tab buttons: the vehicles there are (the test ones), by flyweight id, which is
    also their product id (its name: Cavy, Dark Wolf, Lancer, Falcon). Kills from any seat count."""
    return [TEST_VEHICLES[n][1] for n in TEST_VEHICLE_NAMES] if VEHICLE_TEST else []


def ranked_weapons_body():
    """CS_RankedWeaponFlyweight (15,15108): the Weapon tab's buttons (kind 1), then the Vehicle tab's (kind 2)."""
    tabs = [(1, wid) for wid in RANKED_WEAPONS] + [(2, fw) for fw in ranked_vehicles() if fw in PRODUCTS]
    body = struct.pack("<I", len(tabs))
    for kind, wid in tabs:
        body += struct.pack("<II", kind, wid) + wstr(PRODUCTS[wid]["name"])
    return body


def feed_weapon(peer):
    """The weapon flyweight a kill feed line shows: the seat's gun when the shot came from one."""
    m, gun = getattr(peer, "match", None), getattr(peer, "fire_gun", None)
    return (m and gun and seat_gun(m, peer, gun)) or loadout_weapon(peer.cid)


def kill_weapon(peer):
    """What a kill counts for in the Ranking window: the vehicle the player sits in, else the robot's weapon."""
    m, seated = getattr(peer, "match", None), getattr(peer, "vehicle", None)
    v = m and seated and m.vehicles.get(seated[0])
    return v["fw"] if v else loadout_weapon(peer.cid)
# where the first test vehicle stands from the spawn point; 2 up, since the spawn point is a robot's feet and the
# ground under the row climbs (Training Ground 1: -69.0 at the Wolf, -68.6 at the Lancer, -67.4 at the Falcon). A
# vehicle put lower starts inside the ground and sinks out of sight (real client 2026-12-10).
VEHICLE_OFFSET = (12.0, 2.0, 0.0)
VEHICLE_SPACING = 14.0  # and the next ones, further along z
# With the map's ground data each one stands this far above the ground under it instead (the .hmd reads 1 under where
# robots stand; Training Ground's row at 1.3 to 3 above it held still). Mars Front's spawn point is a drop height 3
# above the ground, so the row from it hung 5 up in the air (real client 2026-12-11).
VEHICLE_ABOVE_GROUND = 2.0
BOARD_REACH = 20.0  # how far from a vehicle a player may get in (its BoardLoc points are a few units out)
UNBOARD_OFFSET = (-4.0, 3.0, 0.0)  # where a player is put on getting out, from the vehicle: dropped from above


def load_vehicle_power():
    """Vehicle flyweight id -> (Mass, ImpluseForward, ImpluseBackward, MaxVelocity) from data/flyweights/Vehicle: the
    power block a wheel or tracked vehicle's snapshot carries (snapshots.VEHICLE_TAILS), and its top speed in units a
    second (real client 2026-12-07/08: Wolf 10 went about 10.7 a second, Lancer 20 about 17.7)."""
    import xml.etree.ElementTree as ET
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flyweights", "Vehicle")
    out = {}
    for f in os.listdir(root) if os.path.isdir(root) else []:
        try:
            d = ET.parse(os.path.join(root, f)).getroot()
            v, key = {}, None
            for el in d.find("FileData"):
                if el.tag == "DataInfo":
                    key = el.get("DataName")
                elif key and key not in v:
                    v[key] = el.get("data") or ""
            power = tuple(float(v[k]) for k in ("Mass", "ImpluseForward", "ImpluseBackward", "MaxVelocity"))
            if all(map(math.isfinite, power)):
                out[int(d.find("FileInfo/Info").get("ObjectID"))] = power
        except (ET.ParseError, ValueError, KeyError, AttributeError, TypeError, IsADirectoryError, PermissionError):
            continue
    return out


VEHICLE_POWER = load_vehicle_power()


def load_vehicle_armor():
    """Vehicle flyweight id -> its most armor (MaxArmor, a container: data1) from data/flyweights/Vehicle: Cavy and
    Falcon 650, Lancer 1850, Dark Wolf 3000."""
    import xml.etree.ElementTree as ET
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flyweights", "Vehicle")
    out = {}
    for f in os.listdir(root) if os.path.isdir(root) else []:
        try:
            d = ET.parse(os.path.join(root, f)).getroot()
            info = d.find("FileData/DataInfo[@DataName='MaxArmor']")
            items = list(d.find("FileData"))
            value = items[items.index(info) + 1]
            armor = float(value.get("data1") or value.get("data"))
            if math.isfinite(armor) and armor > 0:
                out[int(d.find("FileInfo/Info").get("ObjectID"))] = armor
        except (ET.ParseError, ValueError, KeyError, AttributeError, TypeError, IndexError, IsADirectoryError,
                PermissionError):
            continue
    return out


VEHICLE_ARMOR = load_vehicle_armor()
VEHICLE_HP = 2500.0  # for a vehicle whose flyweight gives no armor
VEHICLE_HIT_RADIUS = 7.0  # a shot landing this close to a vehicle's middle hit it. The client's shot stops on its
#                           side: real client 2026-12-09, a shot on a parked Falcon's side landed 5.8 from its middle
VEHICLE_DRIFT = 3.0  # how far a vehicle may move from where a burst lands and still take it
VEHICLE_RESPAWN = 20.0  # seconds a destroyed vehicle stays a wreck before it is back where it was put, repaired


def add_test_vehicle(m):
    """MW_TEST_VEHICLE: the test vehicles, parked in a row near the match's spawn point."""
    x, y, z = m.bf["spawn"]
    for k, name in enumerate(TEST_VEHICLE_NAMES or ["cavy"]):
        vx, vz = x + VEHICLE_OFFSET[0], z + VEHICLE_OFFSET[2] + VEHICLE_SPACING * k
        ground = m.terrain.height(vx, vz) if m.terrain else None
        vy = y + VEHICLE_OFFSET[1] if ground is None else ground + VEHICLE_ABOVE_GROUND
        new_vehicle(m, name, (vx, vy, vz))


def new_vehicle(m, name, pos):
    """A vehicle of TEST_VEHICLES[name] at pos, with ids not used before in this match: each match has 1000 ids
    (VEHICLE_ID + 1000 x match, under 2**32), 10 a vehicle (it, then its seats, then their guns; 9 at most). A vehicle
    that comes back after it was destroyed is a new one: the client would not board the old one again."""
    kind, fw, seat_fws = TEST_VEHICLES[name]
    m.vehicle_serial = getattr(m, "vehicle_serial", -1) + 1
    vid = VEHICLE_ID + 1000 * (m.id % 40_000) + 10 * (m.vehicle_serial % 100)
    gun_ids = iter(range(vid + 1 + len(seat_fws), vid + 10))  # the seats' guns take the ids after the seats
    guns = [{next(gun_ids): gun for gun in SEAT_WEAPONS.get(s, ())} for s in seat_fws]
    hp = VEHICLE_ARMOR.get(fw, VEHICLE_HP)
    m.vehicles[vid] = v = {"id": vid, "name": name, "kind": kind, "fw": fw, "seat_fws": seat_fws,
                           "seats": [None] * len(seat_fws), "guns": guns, "gun_in_hand": [0] * len(seat_fws),
                           "aims": [(0.0, 0.0, 0.0)] * len(seat_fws),
                           "pos": pos, "home": pos, "max_hp": hp, "hp": hp, "dead": False}
    return v


def gun_stats(gun):
    """(magazine, fire interval, range) of a vehicle gun (0 magazine: it never runs out)."""
    return VEHICLE_WEAPONS.get(gun, (0.0, WEAPON_TIMING[0], DEFAULT_RANGE))


def seat_gun(m, peer, wid):
    """The flyweight of gun object wid if it is on the seat the player sits in, else None."""
    seated = getattr(peer, "vehicle", None)
    v = seated and m.vehicles.get(seated[0])
    return v["guns"][seated[1]].get(wid) if v else None


def show_vehicle(server, peer, v):
    """A vehicle: GS_Object_Attach_Object (19,50001) with no owner, its flyweight and its kind's snapshot
    (snapshots.vehicle), whose seats show who is in them."""
    seats = []
    for i, (fw, occupant) in enumerate(zip(v["seat_fws"], v["seats"])):
        guns = []
        for wid, gun in v["guns"][i].items():
            ammo, interval = gun_stats(gun)[:2]
            guns.append((gun, wid, snapshots.weapon(estab_id=v["id"], pos=v["pos"], ammo=ammo,
                                                    timing=(interval,) + WEAPON_TIMING[1:])))
        seats.append((fw, v["id"] + 1 + i, snapshots.seat(i, occupant.player_rid if occupant else -1, guns,
                                                          v["gun_in_hand"][i], v["aims"][i])))
    send_game_event(server, peer, 19, 50001, struct.pack("<III", 0, v["fw"], v["id"])
                    + snapshots.vehicle(v["kind"], seats, pos=v["pos"], power=VEHICLE_POWER.get(v["fw"]),
                                        hp=v["max_hp"], cur=v["hp"], state=3 if v["dead"] else 1) + b"\x00")


def vehicle_seat(m, body):
    """The vehicle and seat number a board / unboard request names: u32 vehicle id | u32 seat (its object id, or
    its number), after the f32 envelope. (None, None) if there is no such seat."""
    if len(body) < 12:
        return None, None
    vid, seat = struct.unpack_from("<II", body, 4)
    v = m.vehicles.get(vid)
    if v is None:
        return None, None
    i = seat - vid - 1 if vid < seat <= vid + len(v["seats"]) else seat
    return (v, i) if 0 <= i < len(v["seats"]) else (None, None)


def board_vehicle(server, peer, body):
    """Seat::RequestBoard (9,40320): get in. Checked here: alive, not in a vehicle already, near it, the seat free.
    Confirmed to everyone with BoardRobot (19,50320): u32 robot | u32 vehicle | u32 seat number (handler Game.dll
    0x1028df00 -> the vehicle's ConfirmBoard)."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or peer.player_dead or getattr(peer, "vehicle", None):
            return
        v, i = vehicle_seat(m, body)
        if v is None or v["dead"] or v["seats"][i] is not None or math.dist(peer.pos, v["pos"]) > BOARD_REACH:
            return log(f"[game] {peer.name} could not board: {body[4:12].hex()}")
        v["seats"][i], peer.vehicle = peer, (v["id"], i)
        peer.robot_fire = (peer.fire_interval, peer.fire_range)  # the robot's gun, back on getting out
        m.broadcast(19, 50320, struct.pack("<III", peer.player_rid, v["id"], i))
    log(f"[game] {peer.name} boarded vehicle {v['id']} seat {i}")


def unboard_vehicle(server, peer, body=None):
    """Seat::RequestUnBoard (9,40321), or leaving the match: get out. UnBoardRobot (19,50321): u32 robot | u32 vehicle
    | u32 seat number | vec3 where the robot is put (handler 0x1028dfb0 -> the vehicle's ConfirmUnBoard)."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        seated = getattr(peer, "vehicle", None)
        if not m or not seated:
            return
        v = m.vehicles.get(seated[0])
        peer.vehicle, peer.fire_gun = None, None
        peer.trigger += 1  # a burst from the seat's gun stops
        peer.fire_interval, peer.fire_range = getattr(peer, "robot_fire", (peer.fire_interval, peer.fire_range))
        if v is None or v["seats"][seated[1]] is not peer:
            return
        v["seats"][seated[1]] = None
        pos = unboard_spot(v)
        if peer in (m.peers or ()):
            peer.pos = pos
            placed(peer)
        m.broadcast(19, 50321, struct.pack("<III3f", peer.player_rid, v["id"], seated[1], *pos))
        if seated[1] == 0 and not v["dead"]:
            settle_vehicle(m, v)
    log(f"[game] {peer.name} got out of vehicle {v['id']}")


SETTLE_ABOVE = 3.0  # an empty vehicle more than this above where it would stand on the ground is brought down


def settle_vehicle(m, v):
    """A vehicle whose driver got out in the air (a Falcon pilot) would hang there, held by hold_parked where the
    driver left it. It is put on the map's ground under it instead, as high above the ground as it was put at
    first, and leveled (its heading kept). Left as it is: a vehicle not that high, one off the map or on a map with
    no ground data, and one with a building, rock or bridge under it (it may stand on it)."""
    t = m.terrain
    x, y, z = v["pos"]
    ground, home_ground = (t.height(x, z), t.height(v["home"][0], v["home"][2])) if t else (None, None)
    if ground is None or home_ground is None:
        return
    low = ground + max(v["home"][1] - home_ground, 0.0)
    if y <= low + SETTLE_ABOVE or (m.walls is not None and not m.walls.clear((x, y, z), (x, low, z))):
        if DEBUG:
            log(f"[game] vehicle {v['id']} left at {x:.1f} {y:.1f} {z:.1f}, its ground height {low:.1f}: stays")
        return
    v["pos"] = (x, low, z)
    v["rot"] = level(v.get("rot", UPRIGHT))
    log(f"[game] vehicle {v['id']} left in the air at {y:.1f}, put on the ground at {low:.1f}")


def level(rot):
    """A rotation turned only about the up axis, with the heading of rot. Elements 0 and 2 are cos and sin of the
    heading in either row or column order, so this does not need to know which the client uses."""
    c, s = rot[0], rot[2]
    n = math.hypot(c, s)
    if not (n > 1e-3 and math.isfinite(n)):
        return UPRIGHT
    c, s = c / n, s / n
    return (c, 0.0, s, 0.0, 1.0, 0.0, -s, 0.0, c)


def unboard_spot(v):
    """Where a player getting out is put: beside the vehicle, dropped from above. Never lower than where it stood
    at first: a vehicle that sank into the ground on its driver's client would put the player under it (real
    client 2026-12-10: out of a Falcon 2.5 under the ground, the robot fell through the map)."""
    x, y, z = (a + b for a, b in zip(v["pos"], UNBOARD_OFFSET))
    return x, max(y, v["home"][1] + UNBOARD_OFFSET[1]), z


def change_gun(server, peer, body):
    """Q in a seat with more than one gun (the Falcon pilot's gun and rockets): RequestChangeEquip (9,40325) u32
    vehicle | u32 seat number | u32 gun index, after the f32 envelope. The client keeps firing the old gun until
    ConfirmChangeEquip (19,50325) u32 vehicle | u32 seat | u32 gun index (handler Game.dll 0x1028e890 ->
    Seat::ConfirmChangeEquip), sent to everyone."""
    if len(body) < 16:
        return
    vid, seat, index = struct.unpack_from("<III", body, 4)
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or getattr(peer, "vehicle", None) != (vid, seat) or peer.player_dead:
            return
        v = m.vehicles.get(vid)
        if v is None or not index < len(v["guns"][seat]) or index == v["gun_in_hand"][seat]:
            return
        if m.now - getattr(peer, "switched_at", -SWITCH_GAP) < SWITCH_GAP:
            return  # each change goes to everyone reliably: a client flipping guns can not flood them
        peer.switched_at = m.now
        v["gun_in_hand"][seat] = index
        peer.trigger += 1  # a burst from the other gun stops
        m.broadcast(19, 50325, struct.pack("<III", vid, seat, index))


def seat_rotation(server, peer, body):
    """Where a seat's gun points (the Falcon pilot's, a gunner's turret). Seat::Update sends (9,40380) when it has
    turned enough, or after a second: u32 vehicle | u32 seat number | vec3 aim (the seat's +0xb4), after the f32
    envelope. SyncSeatRotation (19,50380), the same 20 bytes, to the others (handler Game.dll 0x1028e7b0 ->
    establishment vtable +0x9c, which takes the seat by its place in the seat list -> Seat::SyncSeatRotation, which
    only sets the seat's aim). Only for the seat the player is in, with finite numbers in reason. The last one is
    kept for the seat snapshot (show_vehicle), so a player who sees the vehicle later has the gun where it is."""
    if len(body) < 24:
        return
    vid, seat = struct.unpack_from("<II", body, 4)
    aim = struct.unpack_from("<3f", body, 12)
    if not all(math.isfinite(f) and abs(f) < VEHICLE_FAR for f in aim):
        return
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or getattr(peer, "vehicle", None) != (vid, seat) or peer.player_dead or vid not in m.vehicles:
            return
        if m.now - getattr(peer, "seat_turn_at", -VEHICLE_MOVE_GAP) < VEHICLE_MOVE_GAP:
            return
        peer.seat_turn_at = m.now
        m.vehicles[vid]["aims"][seat] = aim
        m.broadcast(19, 50380, body[4:24], reliable=False, skip=peer)


def change_seat(server, peer, body):
    """Establishment::RequestChangeSeat (9,40323): u32 vehicle | u32 seat number wanted, after the f32 envelope.
    The seat must be free and in the vehicle the player is in. ChangeSeat (19,50323) to everyone: u32 robot | u32
    vehicle | u32 old seat | u32 new seat (handler Game.dll 0x1028e0f0 -> ConfirmChangeSeat: Seat::UnBoard of the
    old seat, then ConfirmBoard of the new one)."""
    if len(body) < 12:
        return
    vid, want = struct.unpack_from("<II", body, 4)
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        seated = getattr(peer, "vehicle", None)
        if not m or not seated or seated[0] != vid or peer.player_dead:
            return
        v = m.vehicles.get(vid)
        if v is None or not 0 <= want < len(v["seats"]) or v["seats"][want] is not None:
            return
        old = seated[1]
        v["seats"][old], v["seats"][want], peer.vehicle = None, peer, (vid, want)
        peer.trigger += 1  # a burst from the old seat's gun stops
        m.broadcast(19, 50323, struct.pack("<IIII", peer.player_rid, vid, old, want))
    log(f"[game] {peer.name} moved from seat {old} to seat {want} of vehicle {vid}")


# A driver's vehicle messages, passed on to the other players as the client's own reader takes them (the body after
# the f32 envelope, unchanged): request type -> (event to the others, body length after the envelope, reliable)
#   WheelVehicle::Move (9,40350), sent when the driver's input changes -> GS_Wheel_Move (19,50350), handler Game.dll
#     0x102bb330 -> WheelVehicle::OnUpdateMoveStatus: u32 vehicle | u32 | u32 | u8 | vec3 position | quat rotation
#     | 3 x vec3 (velocities)
#   ControlledEstab::LocalMove (9,40357), a heartbeat on a timer -> CtlEsabHeartMove (19,50363), handler 0x10285b20
#     -> SetCorrectPos / SetCorrectRotation: u32 vehicle | 48-byte orientation | 4 x vec3
#   PedrailVehicle::Move (9,40351) -> (19,50351), SuspendVehicle::Move (9,40352) -> (19,50352): as 40350;
#   AircraftVehicle::Move (9,40353) -> GS_Aircraft_Move (19,50353): u32 vehicle | 3 x u32 | vec3 position | quat
#     rotation | vec3
# request type -> (event, body size after the envelope, reliable, where the floats start, the vehicle kind or None)
VEHICLE_MOVES = {40350: (50350, 77, True, 13, "wheel"), 40351: (50351, 77, True, 13, "tracked"),
                 40352: (50352, 77, True, 13, "hover"), 40353: (50353, 56, True, 16, "air"),
                 40357: (50363, 100, False, 4, None)}
VEHICLE_MOVE_GAP = 1.0 / 30  # seconds between two of a driver's messages that are passed on
VEHICLE_FAR = 100_000.0  # no coordinate of a vehicle is past this
# Speed check for vehicles, like the robots' (MOVE_CHECK): a driver's reports may cover twice the vehicle's top speed
# (MaxVelocity) a second, with up to VEHICLE_BURST seconds of it banked; falling is free. Without it a driver's client
# could put the vehicle, and everyone riding in it, anywhere on the map.
VEHICLE_BURST = 2.0
VEHICLE_TOP_SPEED = 100.0  # for a vehicle whose flyweight gives none


def vehicle_move_allowed(server, peer, v, m, pos):
    """True if a driver's report may move the vehicle to pos. If not, the driver is told where the server has it
    (CtlEsabHeartMove, at most every SNAP_EVERY seconds; not yet seen in game whether a driving client takes it)."""
    if not MOVE_CHECK:
        return True
    limit = 2 * VEHICLE_POWER.get(v["fw"], (0, 0, 0, VEHICLE_TOP_SPEED))[3]
    last = v.get("move_at")
    budget = limit * VEHICLE_BURST if last is None else min(limit * VEHICLE_BURST, v["budget"] + limit * (m.now - last))
    v["move_at"] = m.now
    dx, dy, dz = (a - b for a, b in zip(pos, v["pos"]))
    dist = math.sqrt(dx * dx + max(dy, 0.0) ** 2 + dz * dz)  # y is up; falling is free
    if dist <= budget:
        v["budget"] = budget - dist
        return True
    v["budget"] = budget
    if m.now - v.get("snapped_at", -SNAP_EVERY) >= SNAP_EVERY:
        v["snapped_at"] = m.now
        send_game_event(server, peer, 19, 50363, struct.pack("<I9f3f12f", v["id"], *v.get("rot", UPRIGHT), *v["pos"],
                                                             *(0.0,) * 12))
        log(f"[game] {peer.name} drove vehicle {v['id']} {dist:.1f} with {budget:.1f} allowed: dropped")
    return False


def vehicle_move(server, peer, typ, body):
    """Pass a driver's move or heartbeat on to the others. Only from the player in the vehicle's driver seat (seat
    0), whole, with finite numbers in reason; each also sets where the server has the vehicle (and its riders)."""
    event, size, reliable, first, kind = VEHICLE_MOVES[typ]
    if len(body) < 4 + size:
        return
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        seated = getattr(peer, "vehicle", None)
        if not m or not seated or seated[1] != 0 or peer.player_dead:
            return
        payload = body[4:4 + size]
        v = m.vehicles.get(seated[0])
        if struct.unpack_from("<I", payload)[0] != seated[0] or v is None or kind not in (None, v["kind"]):
            return  # a move of another kind of vehicle would be read wrong by the others
        floats = struct.unpack_from(f"<{(size - first) // 4}f", payload, first)
        if not all(math.isfinite(f) and abs(f) < VEHICLE_FAR for f in floats):
            return
        if m.now - getattr(peer, "vehicle_move_at", -VEHICLE_MOVE_GAP) < VEHICLE_MOVE_GAP:
            return
        peer.vehicle_move_at = m.now
        # a move starts with the position; the heartbeat has a 3 x 3 rotation, then the position (hold_parked keeps
        # both for when the driver gets out). The vehicle and everyone in it are there.
        pos = floats[:3] if kind else floats[9:12]
        if not kind and not is_rotation(floats[:9]):
            if DEBUG:
                log(f"[game] {peer.name}'s heartbeat for vehicle {v['id']} has no rotation: dropped")
            return  # it goes to the others' physics as it is, and hold_parked would send it again and again
        if not vehicle_move_allowed(server, peer, v, m, pos):
            return
        v["pos"] = pos
        if not kind:
            v["rot"] = floats[:9]
        for rider in v["seats"]:
            if rider is not None:
                rider.pos = v["pos"]
                placed(rider)
        m.broadcast(19, event, payload, reliable=reliable, skip=peer)


def is_rotation(m, slack=0.05):
    """Is this 3 x 3 (9 floats) a rotation, within slack: rows of length 1 at right angles, not mirrored? A driver's
    heartbeat carries one; anything else (stretched, flattened, mirrored) is not passed on."""
    rows = (m[0:3], m[3:6], m[6:9])
    dot = lambda a, b: a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
    if any(abs(dot(r, r) - 1.0) > slack for r in rows) or any(abs(dot(a, b)) > slack for a, b in
                                                             ((rows[0], rows[1]), (rows[0], rows[2]), (rows[1], rows[2]))):
        return False
    a, b, c = rows
    return dot(a, (b[1] * c[2] - b[2] * c[1], b[2] * c[0] - b[0] * c[2], b[0] * c[1] - b[1] * c[0])) > 0.0


PARK_EVERY = 2.0  # seconds between the corrections that hold parked vehicles still
UPRIGHT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def hold_parked(m):
    """Every client simulates the vehicles nobody drives on its own: a parked hover vehicle drifted about 0.13 units a
    second (real client 2026-12-05) and an aircraft fell through the ground. So each one with no driver gets
    CtlEsabHeartMove (19,50363, handler Game.dll 0x10285b20), the driver's heartbeat: u32 vehicle | 3 x 3 rotation
    (NxMat33) | position (SetCorrectPos / SetCorrectRotation) | 4 x vec3 set on its physics actor (vtable +0xe4,
    +0xe0, +0x104, +0x100: velocities and momenta), all 0. Where the last driver left it, else where it was put."""
    for v in m.vehicles.values():
        if v["seats"][0] is None and not v["dead"]:
            m.broadcast(19, 50363, struct.pack("<I9f3f12f", v["id"], *v.get("rot", UPRIGHT), *v["pos"], *(0.0,) * 12),
                        reliable=False)


def stations_for(peer):
    """The stations this player may use: their test platform (MW_PLATFORM) and the map's platforms of their side.
    Platforms of no side (nation 1) are of no use until a side takes them (start_crack)."""
    out = []
    where = getattr(peer, "platform", None)
    if PLATFORM and where:
        out.append({"fid": PLATFORM_ID + 1, "use": where, "respawn": where, "reach": PLATFORM_REACH,
                    "name": "Respawn Platform"})
    m = getattr(peer, "match", None)
    if m and m.stations:
        nation = nation_of(peer.cid)
        out += [st for st in m.stations if st["nation"] == nation]
    return out


def station_for(peer, fid):
    """The station with this function id, if the player may use it, else None."""
    return next((st for st in stations_for(peer) if st["fid"] == fid), None)


def use_function(server, peer, fid):
    """E at a station (9,40301): u32 | u32 function id. Answered with FunctionUse (19,50301): u32 function id; the
    client then calls that function's Active (observer 0x102e3400; it needs the robot to stand at it, robot +0x3f8).
    For the Respawn Platform that opens the Robot Roof with the loadout presets."""
    with GAME_LOCK:
        st = station_for(peer, fid)
        near = st and math.dist(st["use"], peer.pos) <= st["reach"]
    if near and not peer.player_dead:
        peer.using = fid
        send_game_event(server, peer, 19, 50301, struct.pack("<I", fid))


def end_use_function(server, peer):
    """Leaving a station (9,40302): FunctionEndUse (19,50302) u32 function id -> the client calls DeActive."""
    fid = getattr(peer, "using", None)
    if fid is not None:
        peer.using = None
        send_game_event(server, peer, 19, 50302, struct.pack("<I", fid))


def reborn_locations(peer):
    """[(function id, name, pos)] the player may respawn at: the stations they may use."""
    return [(st["fid"], st["name"], st["respawn"]) for st in stations_for(peer)]


REBORN_EVERY = 2.0  # seconds between respawn point lists to a dead player


def reborn_while_dead(server, peer, death):
    """Keep sending the respawn points while the player is dead. The death map only takes them while it is open
    (Select on the death screen) and asks by itself (9,40332) just once a minute (BigMapState::Tick), which is
    usually after the respawn."""
    m = getattr(peer, "match", None)
    if not m or not peer.player_dead or peer.deaths != death or not reborn_locations(peer):
        return
    send_reborn_locations(server, peer)
    m.later(REBORN_EVERY, reborn_while_dead, server, peer, death)


def send_reborn_locations(server, peer):
    """The death map's respawn points, sent while dead (reborn_while_dead) and when the client asks (9,40332,
    empty; BigMapState::Tick 0x105be280, at most once a minute). (19,50331) to BigMapEventObserver::OnUpdateRebornLoc
    (0x105ba2b0): u32 n groups | n x (u32 | u32 m | m x (u32 id | str | u32 | f32 x | f32 z)) ->
    CRadarMapUI::AddRebornLoc, an icon at world x, z on the big map's picture (needs the picture size from MapInfo).
    The group's u32 and the u32 after the name are not used there (sent 0). Clicking the icon selects it ("Respawn
    Here"); the map's Respawn button (control 100) then sends (9,40331)."""
    locs = reborn_locations(peer)
    if not locs:
        return
    body = struct.pack("<III", 1, 0, len(locs))
    for fid, name, (x, _, z) in locs:
        body += struct.pack("<I", fid) + wstr(name) + struct.pack("<Iff", 0, x, z)
    send_game_event(server, peer, 19, 50331, body)


def select_reborn(server, peer, loc):
    """Clicking a respawn point on the death map (9,40331): u32 id (CRadarMapUI +0xf7c). Answered with
    SelectRebornLoc (19,50330): vec3 pos | quat x, y, z, w | u32 function id | u8 open the map; only for a dead
    local robot: it moves the robot there, sets the function the robot is at (+0x3f8) and turns the camera to the
    station (Robot::SetRebornFunction). The respawn then happens there instead of on the spawn point."""
    with GAME_LOCK:
        if not peer.player_dead:
            return
        for fid, name, pos in reborn_locations(peer):
            if fid == loc:
                peer.reborn = fid
                log(f"[game] {peer.name} will respawn at {name}")
                peer.pos = tuple(pos)  # the client moves its dead robot there: not a speed cheat
                placed(peer)
                send_game_event(server, peer, 19, 50330, struct.pack("<3f4fIB", *pos, 0.0, 0.0, 0.0, 1.0, fid, 0))
                return


RELIVE_MAX_IDS = 64  # a quick relive lists the player's side's revive locators


def quick_relive(server, peer, body):
    """The death dialog's Respawn button (control 6, CAvatarDeadUI::QuickRelive 0x104ae7f0), (9,40335):
    u32 | u32 n | n x u32 id. The client lists the Revive Locators of the player's nation (FuncManager::
    GetReviveLocators, filled by the ReviveLocator constructor; locator +0x6c == character +0x30), nearest first.
    They are their own object type (FReviveLocator), not stations. The server makes none, so the real client sends
    n = 0 (seen 2026-11-09) and the player respawns after the delay. A listed id that is one of the player's respawn
    points is still taken, as if clicked on the death map (select_reborn). Func_Transport::RequestTransport sends
    the same id with a single u32 (8 bytes); there is no transport here, so that is ignored."""
    if len(body) < 12:
        return
    n = struct.unpack_from("<I", body, 4)[0]
    if not 1 <= n <= RELIVE_MAX_IDS or len(body) < 8 + 4 * n:
        return
    wanted = struct.unpack_from(f"<{n}I", body, 8)
    with GAME_LOCK:
        mine = {fid for fid, _, _ in reborn_locations(peer)} if getattr(peer, "player_dead", False) else set()
    fid = next((f for f in wanted if f in mine), None)
    if fid is not None:
        select_reborn(server, peer, fid)
    elif mine:
        log(f"[game] {peer.name} quick relive: none of {list(wanted)[:8]} is a respawn point")


# ProduceRes (19,50312) codes, Func_Receive::OnProduceResult (0x102cad20); the client shows RECEIVER_ERROR_* texts
ORDER_OK, ORDER_NOT_SUIT, ORDER_TOO_FAR, ORDER_NO_RIGHT, ORDER_COOLDOWN = 19002, 19004, 19015, 19011, 19014
ORDER_MAX_IDS = 16   # robot + weapons; a robot has at most a handful of slots
ORDER_WAIT = 10.0    # seconds between two respawns at a platform: a free repair must not win fights


def order_robot(server, peer, body):
    """Respawn in the Robot Roof (CNewRobotRoofUI::SubmitProduce -> Func_Receive::SubmitOrder), (9,40310):
    u32 | u32 function id | u32 n | n x u32 (the robot, FRobot +0x30, then its primary and secondary weapons, -1 for
    an empty slot) | u8. Answered with ProduceRes (19,50312): u32 function id | u32 code | u32 product; the code
    picks the message, 19002 is OK. On OK the client leaves the station (9,40302) and the roof closes. Here the
    robot is rebuilt on the spot with the robot and the first weapon picked, at full armor. Nothing from the client
    is trusted: the robot must be one the character learned, the weapon one it owns (or the default) and fits."""
    if len(body) < 12:
        return
    fid, n = struct.unpack_from("<II", body, 4)
    if not 1 <= n <= ORDER_MAX_IDS or len(body) < 12 + 4 * n:
        return
    robot, *wanted = struct.unpack_from(f"<{n}I", body, 12)
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if fid != getattr(peer, "using", None) or not m or peer not in (m.peers or []) or peer.player_dead:
            return
        st = station_for(peer, fid)
        if not st:
            return
        if math.dist(st["use"], peer.pos) > st["reach"]:
            code = ORDER_TOO_FAR
        elif time.time() < getattr(peer, "ordered_at", 0.0) + ORDER_WAIT:
            code = ORDER_COOLDOWN
        elif robot not in owned_robots(peer.cid) or not usable_robot(robot):
            code = ORDER_NO_RIGHT
        else:
            mine = {it["item"] for it in owned_weapons(peer.cid, robot)} | {default_weapon(robot)}
            weapon = next((w for w in wanted if w not in (0, 0xFFFFFFFF)), default_weapon(robot))  # -1 = empty slot
            code = ORDER_OK if weapon in mine and fits(weapon, robot) else ORDER_NOT_SUIT
        send_game_event(server, peer, 19, 50312, struct.pack("<III", fid, code, 0))
        if code != ORDER_OK:
            return
        peer.ordered_at = time.time()
        BATTLE_CHOICE[peer.cid] = (robot, weapon)
        peer.fire_interval = weapon_stats(weapon)[1][0]
        peer.fire_range = fire_range(weapon)
        peer.player_hp = float(PLAYER_HP)
        peer.sent_vel = peer.want_vel = None  # relive_on sends everyone 0
        m.trails.pop(peer.player_rid, None)
        for p in list(m.peers):
            relive_on(server, p, peer.player_rid, peer.cid, peer.pos, peer.facing, PLAYER_HP, PLAYER_HP)
    log(f"[game] {peer.name} respawned at a platform in robot {robot} with weapon {weapon}")


STOCK_PARTS, STOCK_WEAPON = (1, 2, 4), 8  # product Types: 1 body, 2 armor, 4 core, 8 weapon, 16 equipment


def send_stock(server, peer, body):
    """The Robot Roof's warehouse lists (9,40312, Func_Receive::QueryStock, every few seconds while it is open):
    u32 | u32 function id | u32 product Type | i32 (-1). Answered with UpdateStock (19,50311,
    UpdateStockObserver 0x102de1e0): u32 function id | u32 n | n x (u32 product id | i32 count) into the station's
    stock map (Func_Receive +0x2c). CNewRobotRoofUI::UpdateStockData (0x105dff80) sorts the stock by product Type
    and lists a robot for each body x armor x core in stock that makes one (GetFRobot; the order then carries the
    FRobot id). So robots go out as their parts (ROBOTS: FIDRobotBody/Armor/Core, which are also the parts'
    product ids) for the robots the character may pick (owned_robots); weapons: the default ones and the weapon
    items it owns. order_robot checks the pick again, so a weapon that does not fit only gets "not suitable"."""
    if len(body) < 12:
        return
    fid, kind = struct.unpack_from("<II", body, 4)
    with GAME_LOCK:
        if fid != getattr(peer, "using", None) or not getattr(peer, "match", None):
            return
        robots = sorted(r for r in owned_robots(peer.cid) if usable_robot(r))
    if kind in STOCK_PARTS:
        ids = sorted({ROBOTS[r][STOCK_PARTS.index(kind)] for r in robots if r in ROBOTS})
    elif kind == STOCK_WEAPON:
        now = time.time()
        ids = sorted({default_weapon(r) for r in robots} | {
            it["item"] for it in STORE.items(peer.cid) if it.get("active") and it["item"] in WEAPONS
            and PRODUCTS.get(it["item"], {}).get("type") == 8 and (it["expires"] == 0 or it["expires"] > now)})
    else:
        ids = []
    send_game_event(server, peer, 19, 50311, struct.pack("<II", fid, len(ids))
                    + b"".join(struct.pack("<Ii", pid, 1) for pid in ids))


def leave_match(peer):
    """Take a player out of their match: save the time played and remove their robot from the other clients."""
    m = getattr(peer, "match", None)
    if not m or not m.peers or peer not in m.peers:
        return
    side = nation_of(peer.cid)
    commanded = side_commander(m, side) is peer
    squad_quit(m, peer, gone=True)
    unboard_vehicle(m.server, peer)
    m.peers.remove(peer)
    peer.match = None
    end_crack(m.server, peer)
    BATTLE_CHOICE.pop(peer.cid, None)
    tell_gate_match(peer, None)
    record_stats(peer)
    log(f"[game] {peer.name} left {m.bf['name']} (match {m.id}); {len(m.peers)} player(s)")
    rid = peer.player_rid
    for p in m.peers:
        p.moves.pop(rid, None)
        p.sent.pop(rid, None)
    # show the robot destroyed; then GS_Object_Detach_Object (19,50002): u32 object id -> drops a reference and
    # deletes the object at zero (observer Game.dll 0x1022ce40), and GS_Character_Delete_Character (19,30002):
    # u32 char id -> CharacterManager removes it (0x10353850), so the character can join again later
    m.broadcast(19, 50107, struct.pack("<Iff", rid, 0.0, 0.0))
    if REMOVE_LEFT_PLAYERS:
        m.broadcast(19, 50002, struct.pack("<I", rid))
        m.broadcast(19, 30002, struct.pack("<I", peer.cid))
    heir = side_commander(m, side) if commanded else None
    if heir:
        tell_side(m, side, 19, 30020, commander_body(heir))
        log(f"[game] {heir.name} now commands their side in match {m.id}")
    if not m.peers:
        m.peers = None  # stops its timers and AI
        MATCHES.pop(m.id, None)


def on_game_close(server, peer, reason):
    """FDP session ended: left the battle, timed out, kicked, or reconnected."""
    if getattr(peer, "cid", None) is not None:
        log(f"[game] {character_name(peer.cid) or peer.addr} disconnected ({reason})")
    with GAME_LOCK:
        leave_match(peer)


def kill_report(m, victim_name, killer_name, weapon, victim_nation=0, killer_nation=0):
    """GS_Robot_Malice (19,50151): wstr victim | u32 nation | wstr killer | u32 nation | u32 weapon flyweight
    (0 = no feed line). Each client compares the names with its own character: victim = me counts a death,
    killer = me a kill streak."""
    m.broadcast(19, 50151, wstr(victim_name) + struct.pack("<I", victim_nation) + wstr(killer_name)
                + struct.pack("<II", killer_nation, weapon))


def credit_kill(server, killer, victim_text, player=False):
    """K/D count (GS_UpdateKillInfo 19,30204: u32 kind | i32 | u32 total kills -> character +0xf8) and score.
    player: the victim was a player (team kills never get here), not a target robot."""
    killer.kills += 1
    send_game_event(server, killer, 19, 30204, struct.pack("<IiI", 0, 0, killer.kills))
    award_kill(server, killer, victim_text, player)


def hit_dummy(server, m, shooter, rid):
    t = m.targets[rid]
    t["hp"] = max(0.0, t["hp"] - WEAPON_DAMAGE)
    m.broadcast(19, 50005, struct.pack("<I", rid) + snapshots.armor_info(DUMMY_HP, t["hp"]) + struct.pack("<I", 1))
    if t["hp"] > 0:
        return False
    t["dead"] = True
    log(f"[game] {t['name']} destroyed by {shooter.name}")
    m.broadcast(19, 50107, struct.pack("<Iff", rid, 0.0, 0.0))
    kill_report(m, t["name"], shooter.name, feed_weapon(shooter), DUMMY_NATION, nation_of(shooter.cid))
    credit_kill(server, shooter, "a target robot")
    m.later(RESPAWN_DELAY, relive_target, m, rid)
    return True


def hit_player(server, m, victim, damage, killer_name, killer=None, suicide=False):
    """Damage a player's robot (armor update to everyone); at zero it dies, the kill is reported and it respawns.
    A suicide ignores spawn protection and reports no killer (see suicide)."""
    if victim.player_dead or (time.time() < victim.protected_until and not suicide):
        return False
    victim.player_hp = max(0.0, victim.player_hp - damage)
    m.broadcast(19, 50005, struct.pack("<I", victim.player_rid) + snapshots.armor_info(PLAYER_HP, victim.player_hp)
                + struct.pack("<I", 1))
    if victim.player_hp > 0:
        return False
    victim.player_dead = True
    end_crack(server, victim)
    unboard_vehicle(server, victim)
    victim.deaths += 1
    record_stats(victim, deaths=1)
    STORE.add_log(victim.cid, f"Destroyed by {killer_name}")
    log(f"[game] {victim.name} destroyed by {killer_name}")
    m.broadcast(19, 50107, struct.pack("<Iff", victim.player_rid, 0.0, 0.0))
    if suicide:  # no killer name: a client whose own name is the killer counts a kill streak; weapon 0 = no feed line
        kill_report(m, victim.name, "", 0, nation_of(victim.cid), nation_of(victim.cid))
    else:
        kill_report(m, victim.name, killer_name, feed_weapon(killer) if killer else DEFAULT_WEAPON,
                    nation_of(victim.cid), nation_of(killer.cid) if killer else DUMMY_NATION)
    if killer and team_kill(killer, victim):  # no score for it: no kill, honor, crystal or Comm. Credit
        STORE.add_log(killer.cid, f"Destroyed team mate {victim.name} (no reward)")
    elif killer:
        credit_kill(server, killer, victim.name, player=True)
        killer.player_kills += 1
        side_won = count_side_kill(m, killer, victim)
        if side_won or (m.bf.get("rounds") and ROUND_KILLS and not m.kill_mode and killer.player_kills >= ROUND_KILLS):
            end_round(m)
    if not m.over:
        reborn_while_dead(server, victim, victim.deaths)
        m.later(RESPAWN_DELAY, relive_player, server, victim)
    return True


def hit_vehicle(server, m, v, damage, shooter):
    """Damage a vehicle: UpdateEstabArmor (19,50308, handler Game.dll 0x10293410): u32 vehicle | u32 n | n x f32 armor
    -> Establishment::UpdateArmor (0x1028d6e0), which sets each armor entry's current value (at most its max;
    GS_Object_Armor 50005 is for robots only). At zero it is destroyed: EstabStateChanged (19,50221): u32 vehicle |
    u8 state (1 normal -> vtable +0xb0, 2 -> +0xac, 3 destroyed -> +0xa8, 0x1028fb80 on a vehicle, which looks
    at the robots in its seats). Real client 2026-12-09: state 3 blows it up and it is gone. Everyone in it dies with
    it; the shooter gets the kills and a vehicle destroyed. After VEHICLE_RESPAWN a new one stands where it was put
    (renew_vehicle)."""
    if v["dead"]:
        return False
    v["hp"] = max(0.0, v["hp"] - damage)
    m.broadcast(19, 50308, struct.pack("<II4f", v["id"], 4, *(v["hp"],) * 4))
    if v["hp"] > 0:
        return False
    v["dead"] = True
    log(f"[game] vehicle {v['id']} destroyed by {shooter.name}")
    m.broadcast(19, 50221, struct.pack("<IB", v["id"], 3))
    for crew in [p for p in v["seats"] if p]:
        if not hit_player(server, m, crew, crew.player_hp, shooter.name, shooter):
            unboard_vehicle(server, crew)  # spawn protection: out of the wreck, alive
    record_stats(shooter, vehicles=1)
    STORE.add_log(shooter.cid, f"Destroyed a {PRODUCTS.get(v['fw'], {}).get('name', 'vehicle')}")
    m.later(VEHICLE_RESPAWN, renew_vehicle, server, m, v["id"])
    return True


def renew_vehicle(server, m, vid):
    """A destroyed vehicle is taken away (GS_Object_Detach_Object 19,50002) and a new one of its kind, with new ids,
    is put where the first one was. Sending the wreck back to state 1 (50221) showed it again, but G no longer got
    in (real client 2026-12-09)."""
    with GAME_LOCK:
        v = m.vehicles.get(vid)
        if m.peers is None or v is None or not v["dead"]:
            return
        del m.vehicles[vid]
        m.broadcast(19, 50002, struct.pack("<I", vid))
        fresh = new_vehicle(m, v["name"], v["home"])
        for p in list(m.peers):
            show_vehicle(server, p, fresh)
        log(f"[game] vehicle {vid} replaced by {fresh['id']}")


def suicide(server, peer):
    """F12 in battle ("suicide" in InputConfig_Default.ini), Yes on "You sure to Suicide?" (Robot::Suicide
    0x1023d900, RobotSuicideConfirmCallback): (9,40110), empty. The player's robot is destroyed: a death, no kill
    for anyone, respawn as usual. In the original game it also banned the guns for a while unless the robot had the
    Suicide plugin; not done here."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or m.over or peer not in (m.peers or ()) or not peer.player_rid or peer.player_dead:
            return
        hit_player(server, m, peer, peer.player_hp, "self-destruct", suicide=True)


def fire_tick(server, peer, trig, n):
    """One shot of a burst: show it to the other players (GS_Robot_SystemPart 19,50122 remote branch: u32 robot
    | u32 weapon object | u32 mode | vec3 muzzle | vec3 target | u32 | f32 ammo | u32 -> Weapon::Shoot; the shooter
    itself gets nothing, its local branch would overwrite its ammo) and damage what the trigger-pull ray hit.
    Repeats every fire interval until the trigger is released (9,40125)."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if (not m or m.peers is None or m.over or peer not in m.peers or peer.trigger != trig or peer.player_dead
                or n > 600):
            return
        if m.now < peer.next_shot:  # pulling the trigger again must not beat the weapon's fire rate
            return m.later(peer.next_shot - m.now, fire_tick, server, peer, trig, n)
        peer.next_shot = m.now + peer.fire_interval
        origin, aim, victim = peer.fire
        if isinstance(victim, int):
            t = m.targets.get(victim)
            at = t and (t["pos"][0], t["pos"][1] + HIT_HEIGHT, t["pos"][2])
            if t and not t["dead"] and in_range(peer, t["pos"]) and m.sees(origin, at):
                aim = at
                if hit_dummy(server, m, peer, victim):
                    peer.fire = (origin, aim, None)
        elif isinstance(victim, dict):
            # the burst keeps landing where the trigger was pulled: the vehicle must still be there
            if (m.vehicles.get(victim["id"]) is victim and in_range(peer, victim["pos"])
                    and vehicle_gap(victim, aim) <= VEHICLE_HIT_RADIUS + VEHICLE_DRIFT):
                if hit_vehicle(server, m, victim, WEAPON_DAMAGE, peer):
                    peer.fire = (origin, aim, None)
        elif victim is not None:
            at = (victim.pos[0], victim.pos[1] + HIT_HEIGHT, victim.pos[2])
            if victim in m.peers and not victim.player_dead and in_range(peer, victim.pos) and m.sees(origin, at):
                aim = at
                if hit_player(server, m, victim, WEAPON_DAMAGE, peer.name, peer):
                    peer.fire = (origin, aim, None)
        rid, gun = peer.player_rid, getattr(peer, "fire_gun", None)
        # the remote shot names the gun by its object id alone (EquipManager::GetSystemPart), so a seat's gun is
        # shown firing just as the robot's own
        m.broadcast(19, 50122, lambda v: struct.pack("<III3f3fIfI", rid, gun or part_base(v, rid) + 4, 0, *origin,
                                                      *aim, 0, WEAPON_AMMO, 1), reliable=False, skip=peer)
        m.later(peer.fire_interval, fire_tick, server, peer, trig, n + 1)


def aim_check(m, shooter, origin, aim, victim):
    """Count far shots at players and how many hit (see AIM_FAR). Called once per trigger pull."""
    d = [b - a for a, b in zip(origin, aim)]
    length = math.hypot(*d)
    if length < 1e-3:
        return
    side, cone = nation_of(shooter.cid), math.cos(math.radians(AIM_CONE))
    for p in m.peers:
        if p is shooter or p.player_dead or (side and nation_of(p.cid) == side):
            continue
        to = [c - o for c, o in zip((p.pos[0], p.pos[1] + HIT_HEIGHT, p.pos[2]), origin)]
        far = math.hypot(*to)
        if far > AIM_FAR and sum(x * y for x, y in zip(d, to)) >= cone * length * far:
            break
    else:
        return
    shooter.aim_shots += 1
    shooter.aim_hits += victim is not None and not isinstance(victim, int)
    if (not shooter.aim_warned and shooter.aim_shots >= AIM_SHOTS
            and shooter.aim_hits >= AIM_WARN * shooter.aim_shots):
        shooter.aim_warned = True
        log(f"[aim] {shooter.name} hit {shooter.aim_hits} of {shooter.aim_shots} far shots in match {m.id}: "
            f"look at this player")


def local_aim_rows():
    """Far shot numbers of everyone in this process's matches, best aim first."""
    with GAME_LOCK:
        rows = [(p.aim_hits / p.aim_shots, p, m) for m in MATCHES.values() for p in m.peers or [] if p.aim_shots]
    rows.sort(key=lambda r: -r[0])
    return [f"{p.name}: {p.aim_hits} of {p.aim_shots} far shots hit ({rate:.0%}) in {m.bf['name']} (match {m.id})"
            + ("  <- too good" if p.aim_warned else "") for rate, p, m in rows]


def aim_rows():
    if ROLE == "gate":
        return [r for g in list(LINKS) for r in ask(g, "aim", [])]
    return local_aim_rows()


def fire_range(weapon):
    return max(WEAPONS.get(weapon, (0, 0, DEFAULT_RANGE))[2] * RANGE_MARGIN, MIN_RANGE)


def in_range(peer, pos):
    return sum((a - b) ** 2 for a, b in zip(peer.pos, pos)) <= peer.fire_range ** 2


def shot_reach(fire_range, origin, aim):
    """How far a shot can hit: up to where it landed (on the ground or a wall), or the whole range for a shot at
    open sky (it then lands at exactly WP1Range). Nothing past the landing point counts: real client 2026-11-12, a
    shot into the ground 3 units in front of a dummy's feet still hit while 3 more units past the landing were
    allowed (the line went on under the ground to its feet). A shot at the feet lands at them and still hits."""
    landed = math.dist(origin, aim)
    return min(fire_range, landed) if landed < fire_range / RANGE_MARGIN - 1.0 else fire_range


def vehicle_gap(v, point):
    """How far a point is from a vehicle's middle: the vertical line HIT_LOW..HIT_HIGH above where it stands."""
    x, y, z = v["pos"]
    return math.dist(point, (x, min(max(point[1], y + HIT_LOW), y + HIT_HIGH), z))


def landed_on_vehicle(m, shooter, origin, aim, fire_range):
    """The vehicle a shot landed on, or None: the one nearest the landing point, within VEHICLE_HIT_RADIUS. An empty
    vehicle can be hit by anyone; a crewed one only by the other side. A shot at open sky (it ends at the weapon's
    range) landed on nothing, and nothing may stand between the muzzle and the landing point."""
    landed = math.dist(origin, aim)
    if landed >= fire_range / RANGE_MARGIN - 1.0 or landed < 1e-3:
        return None
    side = nation_of(shooter.cid)
    near = [(vehicle_gap(v, aim), v) for v in m.vehicles.values() if not v["dead"]
            and not any(p is shooter or (side and nation_of(p.cid) == side) for p in v["seats"] if p)]
    gap, v = min(near, key=lambda h: h[0], default=(math.inf, None))
    short = [a + (o - a) / landed for o, a in zip(origin, aim)]  # a unit short of it: the vehicle's side is not a wall
    return v if gap <= VEHICLE_HIT_RADIUS and m.sees(origin, short) else None


def pick_victim(m, shooter, origin, aim):
    """What the trigger-pull ray hits: a dummy rid, another player, or None. The client's aim point is where its
    ray met the ground or a wall (remote robots do not stop it), so nothing past that point is hit. A shot at open
    sky ends at exactly the weapon's range (WP1Range), and then the whole range counts."""
    reach, landed = shot_reach(shooter.fire_range, origin, aim), math.dist(origin, aim)

    d = [b - a for a, b in zip(origin, aim)]
    n = math.hypot(*d) or 1.0

    def hit(rid, pos):
        """(how close the shot passes, how far along it) for this robot, or None if it is not hit. A hill between
        the muzzle and the robot stops the shot (aim bots, shots through hills). A robot whose middle is not in
        front of the muzzle is not hit: real client 2026-11-12, a dummy standing beside the shooter took a shot
        aimed at a player 12 units away."""
        best = None
        for p in m.recent(rid, pos):
            center = (p[0], p[1] + HIT_HEIGHT, p[2])
            along = sum((c - o) * x for c, o, x in zip(center, origin, d)) / n
            if along <= 0:
                continue
            miss = ray_robot_distance(origin, aim, p, reach)
            if miss <= HIT_RADIUS and m.sees(origin, center) and (best is None or miss < best[0]):
                best = (miss, along)
        return best
    if DEBUG:
        for name, pos in ([(t["name"], t["pos"]) for t in m.targets.values()] + [(p.name, p.pos) for p in m.peers
                                                                                 if p is not shooter]
                          + [(f"vehicle {v['id']}", v["pos"]) for v in m.vehicles.values()]):
            center = (pos[0], pos[1] + HIT_HEIGHT, pos[2])
            d = [b - a for a, b in zip(origin, aim)]
            along = sum((c - o) * x for c, o, x in zip(center, origin, d)) / (landed or 1.0)
            miss = math.dist(center, [o + along * x / (landed or 1.0) for o, x in zip(origin, d)])
            log(f"[game] shot vs {name} at {tuple(round(v, 1) for v in pos)}: from {tuple(round(v, 1) for v in origin)}"
                f" to {tuple(round(v, 1) for v in aim)}, passes {miss:.1f} from its center {along:.1f} along")
    hits = [(h, rid) for rid, t in m.targets.items() if not t["dead"] and (h := hit(rid, t["pos"])) is not None]
    side = nation_of(shooter.cid)
    for p in m.peers:
        # no damage to your own side; someone in a vehicle is inside it: shots hit the vehicle
        if p is shooter or p.player_dead or getattr(p, "vehicle", None) or (side and nation_of(p.cid) == side):
            continue
        if (h := hit(p.player_rid, p.pos)) is not None:
            hits.append((h, p))
    # A vehicle stops the client's ray (remote robots do not), so a shot that hits one lands on its side: the vehicle
    # hit is the one nearest the landing point. A robot the shot went through on the way still takes it first.
    vehicle = landed_on_vehicle(m, shooter, origin, aim, shooter.fire_range)
    if not hits:
        return vehicle
    # The shot goes through a robot's body (HIT_BODY): the nearest such robot stops it. Otherwise it only came near
    # some (HIT_RADIUS forgives aim): the one it passed closest to takes it. Real client 2026-11-12: a dummy 1.5
    # ahead and 1.3 to the side, out of view, took a shot that landed at the feet of the player being aimed at.
    body = [h for h in hits if h[0][0] <= HIT_BODY]
    if body:
        return min(body, key=lambda h: h[0][1])[1]
    return vehicle or min(hits, key=lambda h: h[0][0])[1]


def rebuild_robot(server, peer, cid, rid, pos, hp):
    """Robot::Dead clears the robot's equipment, so a respawn re-sends its parts: GS_Robot_SystemPart (19,50104)
    u32 robot | u8 full | u8 avatar | system part block (snapshots.system_parts) -> Robot::ClearRobot +
    WriteSystemPartSnapshot, then takes up the first weapon (19,50105)."""
    peer.part_gen = getattr(peer, "part_gen", {})
    peer.part_gen[rid] = peer.part_gen.get(rid, 0) + 1
    base = part_base(peer, rid)
    power = (512001, base + 10, snapshots.func_power())
    send_game_event(server, peer, 19, 50104, struct.pack("<IBB", rid, 1, 0)
                    + snapshots.system_parts(robot_parts(cid, rid, pos, base), pos=pos, power=power, hp=hp))
    send_game_event(server, peer, 19, 50105, struct.pack("<Iii", rid, 1, -1))


def relive_target(m, rid):
    with GAME_LOCK:
        if m.peers is None:
            return
        t = m.targets[rid]
        t.update(hp=float(DUMMY_HP), dead=False, pos=t["home"], phase=0.0, cooldown=AI_PAUSE, burst=0, vel=None)
        m.trails.pop(rid, None)
        for p in list(m.peers):
            relive_on(m.server, p, rid, t["cid"], t["pos"], (0.0, 0.0, 1.0), DUMMY_HP, DUMMY_HP)


def division_of(cid):
    """A character's division id, 0 for none. The gate keeps divisions; a game server has the id the gate sent with
    the character when the player came in (a change during the battle shows from the next one)."""
    if ROLE == "game":
        return (STORE.by_id(cid) or {}).get("division", 0)
    return DIVISIONS.of(cid)


def nation_of(cid):
    """A character's nation: FEDERAL or ALLIANCE, chosen in the client's Choose Nation screen before creating it."""
    nation = (STORE.by_id(cid) or {}).get("model")
    return nation if nation in NATIONS else 0


def gift_error(cid, to, field):
    """Why character cid may not give character `to` (None: no such name) something from the shop sold for field, or 0.
    The client offers gifts of Credit goods only (CGoodsListControl draws the gift icon when the Crystal price is -1),
    so a request for anything else is not from it. A character with no rank yet gives nothing: new ones start with
    Credit, so throwaway ones would feed a main one."""
    if to is None or STORE.by_id(to) is None:
        return 24501  # "Do not find the character."
    if to == cid:
        return 0
    if field != "points":
        return 24006  # "Such item can not be presented."
    if rank_for(STORE.stats(cid).get("honor", 0)) < GIFT_RANK:
        return 24012  # "Rank is not enough."
    if cid in STORE.contacts(to, "blocked"):
        return 24006  # "Such item can not be presented."
    if len(STORE.items(to)) >= GIFT_ITEMS:
        return 24009  # "This item reached limit number, unable to buy."
    return 0


def quick_suites_body(cid):
    """Loadout presets (Robot Roof) as CGS_CharacterQuickSuite (14,14004) answers them: u32 n | n x (u32 id | str)."""
    suites = STORE.suites(cid) if cid is not None else {}
    return struct.pack("<I", len(suites)) + b"".join(struct.pack("<I", k) + wstr(v) for k, v in sorted(suites.items()))


def send_base_info(server, peer, cid, name, rid, kills=0, deaths=0, rank=0, nation=0, gm=False, team=NO_TEAM, flags=0):
    """GS_Character_Set_BaseInfo (19,30040) creates or updates a character (handler Game.dll 0x1035fab0):
    u32 char id | wstr name (character +8, shown on nameplates and in the kill feed) | u32 nation (+0x30) | u32 (+0x38)
    | u32 team id (+0x40, -1 = none) | u32 rank (+0x44, 0 = Recruit) | u8 GM (+0xb8) | u32 (+0xe8) | u32 (+0x108)
    | u8 (+0x168) | u8 (+0x169) | u8 (+0x220) | u32 kills (+0xf8) | u32 deaths (+0xfc) | u32 n x (u16 | u8)
    | u32 controlled robot id (+0xec)
    Without it a remote character has no name and its nameplate shows only "[GM]". A character with no group
    (+0xe8 = 0) gets a "[Need Team]" tag over its robot unless the +0x220 byte is set (Robot::updateHeading).
    The nameplate puts "[" + GroupManager::GetTeamShortName(team id) + "]" before the name; team 0 has an empty
    short name, so 0 drew a bare "[]" (real client 2026-11-14), while -1 shows no tag. A division id makes the client
    ask the gate for its short name (15,15023).
    The GM byte puts "[GM]" before the name and, for the player's own character, opens the client's / GM commands
    in the battle chat box (real client 2026-11-05: sending 0 here took away the GM byte CharacterOnline had set)."""
    send_game_event(server, peer, 19, 30040, base_info_body(cid, name, rid, kills, deaths, rank, nation, gm, team, flags))


def base_info_body(cid, name, rid, kills=0, deaths=0, rank=0, nation=0, gm=False, team=NO_TEAM, flags=0):
    return (struct.pack("<I", cid) + wstr(name) + struct.pack("<IIiIB", nation, 0, team, rank, 1 if gm else 0)
            + struct.pack("<IIBBB", 0, flags, 0, 0, 1) + struct.pack("<III", kills, deaths, 0) + struct.pack("<I", rid))


def record_stats(peer, **deltas):
    """Save the player's battle stats, adding the time played since the last save."""
    now = time.time()
    played = now - getattr(peer, "stats_clock", now)
    peer.stats_clock = now
    STORE.add_stats(peer.cid, battle_time=played, **deltas)


def side_counts(m):
    """{nation: players of it} in a match."""
    sides = [nation_of(p.cid) for p in m.peers or []]
    return {n: sides.count(n) for n in NATIONS}


def honor_bonus(own, other):
    """Percent more (or less) honor for a player's side with `own` players against `other`: the number the client shows
    on a battlefield's page ("Reward/Honor"), (0.5 - share) x 2.5 (Game.dll 0x1041d7a5). 0 with a side empty."""
    return int((0.5 - own / (own + other)) * 250) if own and other else 0


def kill_honor(peer, player):
    """Honor for a kill: the smaller side earns more on enemy players, the bigger one less, at least 1."""
    m, side = getattr(peer, "match", None), nation_of(peer.cid)
    if not player or not m or side not in NATIONS:
        return KILL_HONOR
    sides = side_counts(m)
    return max(1, round(KILL_HONOR * (100 + honor_bonus(sides[side], sum(sides.values()) - sides[side])) / 100))


def award_kill(server, peer, victim_text="a target robot", player=False):
    """Score for a kill. Honor (CPlayerInfoUI shows robot +0x40c) comes from GS_Robot_Malice (19,50130):
    u32 honor | u32 reason (0..6, message text) | u32 | u32, applied to the event owner's robot. Bonus
    (CPlayerInfoUI::AddPay) comes from GS_Character_Wage (19,30201): u32 char id | u32 pay (character +0x3f4)
    | u32 reason (message text, 0 = none)."""
    honor = kill_honor(peer, player)
    send_game_event(server, peer, 19, 50130, struct.pack("<IIII", honor, 0, 0, 0))
    send_game_event(server, peer, 19, 30201, struct.pack("<III", peer.cid, KILL_PAY, 0))
    front = FRONT_OF.get(getattr(peer, "bfid", None))
    extra = {f"front{front}": honor} if front else {}  # contribution: honor earned on that battlefront
    extra[f"weapon{kill_weapon(peer)}"] = 1  # the Ranking window's Weapon and Vehicle tabs
    record_stats(peer, kills=1, honor=honor, crystal=KILL_PAY, money=KILL_PAY, **extra)
    STORE.add_log(peer.cid, f"Destroyed {victim_text} (+{honor} honor, +{KILL_PAY} crystal)")
    m = getattr(peer, "match", None)
    members = m.squads.get(getattr(peer, "squad", None) or ()) if m else None
    if player and members and members[0] is not peer:  # the leader commanded it: a Comm. Credit (COMMAND_GRADES).
        # Only enemy players count: target robots or team mates would let a squad farm credits for its leader
        STORE.add_stats(members[0].cid, command=1)


PUT_LIFT, PUT_OVER_GROUND, PUT_UNDER = 1.0, 2.0, 10.0


def put_height(m, pos):
    """Where to send a robot that should stand at pos (GS_GMSetLocation): a little higher, the client sets it down on
    the ground itself. At the very height of the ground it probably starts just inside it: two of five gotos
    on Training Ground fell out of the map (real client 2026-12-17). The map's ground height reads up to about 1 low, so
    at least PUT_OVER_GROUND above that; a place more than PUT_UNDER below it is taken as a tunnel and only lifted."""
    x, y, z = pos
    ground = m.terrain.height(x, z) if m.terrain else None
    if ground is not None and y > ground - PUT_UNDER:
        return (x, max(y + PUT_LIFT, ground + PUT_OVER_GROUND), z)
    return (x, y + PUT_LIFT, z)


def placed(peer):
    """The server just put the player's robot at peer.pos: the speed check starts again from there."""
    peer.placed_at = peer.move_at = time.time()
    peer.move_budget = MOVE_BURST


FALL_UNDER, FALL_DROP, FALL_AGAIN = 10.0, 20.0, 15.0


def out_of_map(m, pos):
    """Is pos well under the map's ground with no solid model (a tunnel's floor, a cellar) below it to stand on?"""
    x, y, z = pos
    ground = m.terrain.height(x, z) if m.terrain and m.walls else None
    return ground is not None and y < ground - FALL_UNDER and m.walls.clear((x, y + 6.0, z), (x, y - 1000.0, z))


def fell_out(server, peer, pos):
    """A robot that gets under the ground falls to about y -249 and stays there (real client 2026-12-17). One that
    dropped FALL_DROP within TRAIL_SECONDS and is out_of_map is put back on the ground right above, or, when that
    happens again within FALL_AGAIN seconds, on its spawn point. True if this report must not be used."""
    m, now = getattr(peer, "match", None), time.time()
    if m is None or m.over or peer.player_dead or not all(abs(v) < GOTO_LIMIT for v in pos):
        return False
    top = max((p[1] for _, p in m.trails.get(peer.player_rid, ())), default=pos[1])
    rescued = now - getattr(peer, "rescued_at", -1e9)
    if (rescued >= MOVE_GRACE and top - pos[1] < FALL_DROP) or getattr(peer, "vehicle", None) or not out_of_map(m, pos):
        return False
    if rescued < MOVE_GRACE:
        return True  # sent before the client heard it was put back
    with GAME_LOCK:
        ground = m.terrain.height(pos[0], pos[2])
        spot = (spawn_point(m, peer.slot, nation_of(peer.cid)) if rescued < FALL_AGAIN
                else put_height(m, (pos[0], ground, pos[2])))
        peer.rescued_at, peer.pos = now, spot
        send_game_event(server, peer, 19, 33000, struct.pack("<3f", *spot))
        placed(peer)
        m.trails.pop(peer.player_rid, None)
        m.move(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, 0, *spot, *peer.facing), spot,
               peer.fire_range, skip=peer)
    log(f"[game] {peer.name} fell out of the map at {pos[0]:.1f} {pos[1]:.1f} {pos[2]:.1f}: put at "
        f"{spot[0]:.1f} {spot[1]:.1f} {spot[2]:.1f}")
    return True


def move_allowed(server, peer, pos):
    """Speed check for a position report (see MOVE_LIMIT). True if it may be used."""
    if fell_out(server, peer, pos):
        return False
    now = time.time()
    if not MOVE_CHECK or getattr(peer, "move_at", None) is None:
        return True
    budget = min(MOVE_BURST, peer.move_budget + MOVE_LIMIT * (now - peer.move_at))
    peer.move_at = now
    dx, dy, dz = (a - b for a, b in zip(pos, peer.pos))
    dist = math.sqrt(dx * dx + max(dy, 0.0) ** 2 + dz * dz)  # y is up; falling is free
    if dist <= budget:
        peer.move_budget = budget - dist
        return True
    peer.move_budget = budget
    if now - peer.placed_at < MOVE_GRACE:
        return False
    peer.bad_moves = getattr(peer, "bad_moves", 0) + 1
    if now - getattr(peer, "snapped_at", 0.0) >= SNAP_EVERY:
        peer.snapped_at = now
        x, y, z = peer.pos  # only lifted (see put_height): the player stood there, perhaps in a tunnel
        send_game_event(server, peer, 19, 33000, struct.pack("<3f", x, y + PUT_LIFT, z))
        log(f"[game] {getattr(peer, 'name', '?')} moved {dist:.1f} with {budget:.1f} allowed: put back "
            f"({peer.bad_moves} so far)")
    return False


def relive_player(server, peer):
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in m.peers or m.over:
            return
        peer.player_hp, peer.player_dead = float(PLAYER_HP), False
        peer.sent_vel = peer.want_vel = None
        peer.protected_until = time.time() + SPAWN_PROTECTION
        at = {fid: pos for fid, _, pos in reborn_locations(peer)}.get(getattr(peer, "reborn", None))
        peer.reborn = None
        at = at and (at[0], at[1] + SPAWN_DROP, at[2])  # drop in above the station, like on the spawn point
        peer.pos, peer.facing, peer.steer = at or spawn_point(m, peer.slot, nation_of(peer.cid)), SPAWN_FACING, 0
        peer.lost_steer, peer.still = 0, None
        placed(peer)
        m.trails.pop(peer.player_rid, None)  # where it was before it died does not count
        for p in list(m.peers):
            relive_on(server, p, peer.player_rid, peer.cid, peer.pos, peer.facing, PLAYER_HP, PLAYER_HP)


def ai_step(m, now):
    """Drive one match's target dummies (every AI_TICK seconds): GS_Robot_Action (19,50100) u32 robot | u32 steer
    flags (1 = walking) | vec3 pos | vec3 facing moves a remote robot (Robot::Move + MoveTo); 50122 plays their
    shots. Each dummy fights the nearest player in range."""
    for rid, t in m.targets.items():
        if t["dead"]:
            continue
        hx, hy, hz = t["home"]
        best, dist, dx, dz = None, AI_RANGE, 0.0, 0.0
        for p in m.peers:
            if p.player_dead or now < p.protected_until:
                continue
            ddx, ddz = p.pos[0] - t["pos"][0], p.pos[2] - t["pos"][2]
            d = math.hypot(ddx, ddz)
            if d < dist and m.sees((t["pos"][0], t["pos"][1] + 4.0, t["pos"][2]),
                                   (p.pos[0], p.pos[1] + HIT_HEIGHT, p.pos[2])):
                best, dist, dx, dz = p, d, ddx, ddz
        if best:  # stand and face the player
            face, flags = ((dx / dist, 0.0, dz / dist) if dist else (0.0, 0.0, 1.0)), 0
        else:     # patrol along x around home
            t["phase"] += AI_TICK * AI_SPEED  # distance walked; at a steady speed, turning at each end
            u = (t["phase"] + AI_PATROL) % (4 * AI_PATROL)
            ahead = u < 2 * AI_PATROL
            t["pos"] = (hx + (u - AI_PATROL if ahead else 3 * AI_PATROL - u), hy, hz)
            face, flags = (1.0 if ahead else -1.0, 0.0, 0.0), 1
        m.move(rid, struct.pack("<II3f3f", rid, flags, *t["pos"], *face), t["pos"], fire_range(DEFAULT_WEAPON))
        vel = (face[0] * AI_SPEED, 0.0, face[2] * AI_SPEED) if flags else (0.0, 0.0, 0.0)
        if t.get("vel") != vel:  # started, stopped or turned: see send_speed
            t["vel"] = vel
            m.broadcast(19, 50132, speed_body(rid, vel))
        if not best or PASSIVE_DUMMIES:
            continue
        t["cooldown"] -= AI_TICK
        if t["cooldown"] > 0:
            continue
        t["burst"] += 1
        t["cooldown"] = WEAPON_TIMING[0] * 2 if t["burst"] < AI_BURST else AI_PAUSE
        if t["burst"] >= AI_BURST:
            t["burst"] = 0
        hit = random.random() < AI_HIT_CHANCE
        spread = 0.5 if hit else 4.0
        muzzle = (t["pos"][0] + face[0] * 2, t["pos"][1] + 4.0, t["pos"][2] + face[2] * 2)
        # hits aim at the robot's body; misses at the ground around it, so their tracers end in visible
        # impacts instead of passing next to the first-person camera (which looks like a shot into the sky)
        aim = (best.pos[0] + random.uniform(-spread, spread), best.pos[1] + (2.0 if hit else 0.3),
               best.pos[2] + random.uniform(-spread, spread))
        m.broadcast(19, 50122, lambda v: struct.pack("<III3f3fIfI", rid, part_base(v, rid) + 4, 0, *muzzle,
                                                      *aim, 0, WEAPON_AMMO, 1), reliable=False)
        if hit:
            hit_player(m.server, m, best, AI_DAMAGE, t["name"])


def part_base(peer, rid):
    """Object id base for a robot's parts on one client. Each rebuild needs fresh ids: the client keeps the old
    parts registered, and an existing id makes the new weapon fail to attach (the equip slot stays empty)."""
    return rid + 20 * getattr(peer, "part_gen", {}).get(rid, 0)


def robot_parts(cid, rid, pos, base=None):
    """Body, armor, core, then one entry per armor equipment slot with the weapon in the first.
    Part object ids are base+1..base+4 (weapon base+4), energy function base+10."""
    base = rid if base is None else base
    player = is_player(cid)
    wid = loadout_weapon(cid) if player else DEFAULT_WEAPON
    ammo, timing = weapon_stats(wid)
    robot = player_robot(cid) if player else DEFAULT_ROBOT
    body, armor, core, primary, secondary = ROBOTS.get(robot, (221010, 221020, 2101, 2, 2))
    # one entry per armor slot, primary slots first; the weapon takes the first slot (a scout armor has no
    # primary slots, so it lands in the first secondary slot)
    slots = [(wid, base + 4, snapshots.weapon(robot_id=rid, pos=pos, char=cid, ammo=ammo, timing=timing))]
    slots += [(-1, 0, b"")] * (primary + secondary - 1)
    slots = slots[:primary + secondary]  # heavy armors have no slots (their weapons are part of the armor)
    return [(body, base + 1, snapshots.robot_body(PART_STATS.get(body, snapshots.DEFAULT_BODY), pos=pos, char=cid)),
            (armor, base + 2, snapshots.robot_armor(PART_STATS.get(armor, snapshots.DEFAULT_ARMOR), pos=pos, char=cid)),
            (core, base + 3, snapshots.robot_core(PART_STATS.get(core, snapshots.DEFAULT_CORE), pos=pos, char=cid))] + slots


def detachment_body(detachment, cid, name, pos):
    """AddToDetachment (19,30500), handler GroupManager::AddToDetachment (Game.dll 0x10399070). The client keeps only
    its own detachment (GroupManager +0x26c): the first one naming its own character makes it; after that, one with
    the same detachment id adds that character to its members (0x3c bytes each, at +0x9c; count +0x78), and any
    other id is ignored."""
    return (struct.pack("<III", detachment, cid, cid) + wstr(name) + struct.pack("<3f", *pos)
            + struct.pack("<iii", -1, -1, -1))


def spawn_robot(server, peer, cid, rid, pos, detachment, name, local):
    """Create a character and its robot on the client:
      GS_Character_New_Character (19,30001): u32 char id
      AddToDetachment (19,30500): u32 detachment id | u32 char id | u32 | str name | vec3 | i32 | i32 | i32
        (GroupManager::AddToDetachment needs the character to exist; robot setup crashes without a detachment)
      GS_Object_Attach_Object (19,50001): u32 owner char id | u32 flyweight | u32 object id | snapshot | u8 avatar
      GS_Character_SetControl_Character (19,30100): u32 char id | u32 object id | u32  (local player only)
    """
    send_game_event(server, peer, 19, 30001, struct.pack("<I", cid))
    send_game_event(server, peer, 19, 30500, detachment_body(detachment, cid, name, pos))
    if local:
        # SetControl before creating the robot: the character remembers its object id, so the robot is already
        # local when it is created and its weapons load their HUD (otherwise Weapon::UpdateHUD hits a null HUD).
        send_game_event(server, peer, 19, 30100, struct.pack("<III", cid, rid, 0))
    power = (512001, rid + 10, snapshots.func_power())  # Func_BasicCore_Energy: energy for reloads
    robot = player_robot(cid) if is_player(cid) else DEFAULT_ROBOT
    stations = local and getattr(getattr(peer, "match", None), "stations", None)
    crack = crack_skill(cid, rid) if stations and any(map(can_be_taken, stations)) else None
    send_game_event(server, peer, 19, 50001, struct.pack("<III", cid, robot, rid)
                    + snapshots.robot(robot_parts(cid, rid, pos), pos=pos, char=cid, power=power, hp=DUMMY_HP,
                                      nation=nation_of(cid) if is_player(cid) else DUMMY_NATION, crack=crack)
                    + b"\x00")
    if local:
        # ...and again afterwards so the character actually attaches to (and the camera follows) the robot
        send_game_event(server, peer, 19, 30100, struct.pack("<III", cid, rid, 0))


def on_game_message(server, peer, raw):
    """Game-server message received over FDP (plaintext Outpop::Message)."""
    try:
        msg = Message.parse(raw)
    except (IndexError, struct.error):
        debug(f"[game] {peer.addr} unparsable message\n{hexdump(raw)}")
        return
    if DEBUG:
        debug(f"[game] {peer.addr} <- {EVENT_NAMES.get((msg.catalog, msg.type), '?')} {msg}\n{hexdump(msg.body)}")
    key, body = (msg.catalog, msg.type), msg.body
    if key == (9, 40851) and not getattr(peer, "battle_sent", False):
        # First message after the FDP session opens. The connect stream carries the battle ticket from
        # QS_ApplyEnter; without a valid one the connection gets nothing. Then GS_Battle_Initialize (19,40050),
        # handled by GS_Battle_Initialize_Observer (Game.dll 0x103faf30):
        #   u32 map id | astr world file | u8 | u32 n x zone (zones_body) | u32 m x ProductServerInfo (3 x u32)
        #   | u32 arena logic (0..5, extra logic data may follow) -> LogicWorld::Initialize
        who = redeem_ticket(peer)
        if not who:
            log(f"[game] {peer.addr} has no valid battle ticket")
            return
        peer.cid, peer.bfid, peer.gm_level = who
        peer.battle_sent = True
        bf = BATTLEFIELDS[peer.bfid]
        if KILL_MODE and bf.get("rounds"):  # logic data: u8 nation | u8 nation | f32 (CArenaLogicKill::SetInitData);
            # the client takes its own nation as "Our Force". The f32 is kept at +0x18, use not known
            logic = struct.pack("<IBBf", ARENA_KILL, FEDERAL, ALLIANCE, float(ROUND_SECONDS))
        else:
            logic = struct.pack("<I", 0)
        send_game_event(server, peer, 19, 40050, struct.pack("<I", 1) + wstr(bf["world"]) + struct.pack("<B", 0)
                        + zones_body(bf["world"]) + struct.pack("<I", 0) + logic)
        return
    if not getattr(peer, "battle_sent", False):
        return  # nothing before the ticket
    if key == (9, 30050) and not getattr(peer, "spawned", False):
        # Client finished loading the battle world (sent from GS_InitBattle_MU_Observer).
        peer.spawned = True
        with GAME_LOCK:
            join_match(server, peer)
        return
    m = getattr(peer, "match", None)
    if not m:
        return
    if key == (9, 40130) and len(body) >= 16:
        # the player's robot position report: u32 | vec3. Moves its robot on the other clients.
        pos = struct.unpack_from("<3f", body, 4)
        if all(math.isfinite(v) for v in pos) and move_allowed(server, peer, pos):
            peer.pos = pos
            m.move(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, peer.steer, *pos, *peer.facing), pos,
                   peer.fire_range, skip=peer)
            moved_to(m, peer, pos)
            report_heading(m, peer, pos)
    elif key == (9, 40100) and len(body) >= 32:
        # GC_Robot_Action, sent by Robot::Move when the steer flags change: f32 | u32 steer flags (ROBOT_STEER_FLAG,
        # 0 = standing) | vec3 pos | vec3 facing -- the same layout as GS_Robot_Action (19,50100), relayed as is.
        steer = struct.unpack_from("<I", body, 4)[0]
        pos, facing = struct.unpack_from("<3f", body, 8), struct.unpack_from("<3f", body, 20)
        if all(math.isfinite(v) for v in pos + facing):
            # the steer flags count even when the position fails the speed check: a stop dropped here would leave
            # the robot walking on the other screens
            if move_allowed(server, peer, pos):
                peer.pos = pos
            peer.steer, peer.lost_steer = steer, 0
            if any(abs(v) > 1e-3 for v in facing):
                peer.facing = facing
            relay_steer(m, peer)
            peer.last_report = peer.still = (m.now, peer.pos)
    elif key == (9, 40101) and len(body) >= 16:
        # Turn: f32 | vec3 facing (the robot's forward axis), sent unreliably from the robot update (Game.dll
        # 0x1024c784, 0x1024c8f5) after a turn of over 30 degrees, or of over 5 degrees at most once a second, and
        # once a second from 0x1023f63f. Without it the others see the robot look and walk the old way.
        facing = struct.unpack_from("<3f", body, 4)
        n = math.hypot(*facing) if all(math.isfinite(v) for v in facing) else 0.0
        if n > 1e-3 and math.hypot(facing[0], facing[2]) > 1e-3 * n and not peer.player_dead:
            peer.facing = tuple(v / n for v in facing)
            relay_steer(m, peer)
            peer.last_report = (m.now, peer.pos)
    elif key == (9, 40102) and len(body) >= 32:
        # Robot::Jump (0x10241e70): f32 | u32 steer flags | vec3 pos | vec3 facing, as (9,40100). The other clients
        # show it on GS_Robot_Action (19,50102): position, facing, Move(steer), then Robot::Jump.
        steer = struct.unpack_from("<I", body, 4)[0]
        pos, facing = struct.unpack_from("<3f", body, 8), struct.unpack_from("<3f", body, 20)
        with GAME_LOCK:
            if (peer.player_dead or not all(math.isfinite(v) for v in pos + facing)
                    or not move_allowed(server, peer, pos)):
                return
            peer.steer, peer.pos, peer.lost_steer = steer, pos, 0
            if any(abs(v) > 1e-3 for v in facing):
                peer.facing = facing
            player_velocity(m, peer, walk_velocity(steer, peer.facing))  # a jump can start or stop a walk too
            peer.still = (m.now, pos)
            if m.now - getattr(peer, "jumped_at", -JUMP_GAP) < JUMP_GAP:
                return
            peer.jumped_at = m.now
            m.jump(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, steer, *pos, *peer.facing), pos,
                   peer.fire_range, skip=peer)
    elif key == (9, 40137) and len(body) >= 8:
        report_enemy(server, peer, struct.unpack_from("<I", body, 4)[0])
    elif key == (9, 40105) and len(body) >= 8:
        # Weapon switch request (hotkey 1-9 / 0 / Q in Robot::UpdateInput): i32 | i32 equipment slot (1-based,
        # 0 = take off). The robot only gets a current equip (and Weapon::UpdateInput, i.e. firing) once the server
        # confirms with GS_Robot_SystemPart (19,50105): u32 robot id | i32 slot | i32 (-1) -> Robot::SetCurEquip.
        # The robots here hold one weapon, in slot 1, so only 1 and 0 are taken. The others get the same message
        # (the handler, Game.dll 0x102662c0, is for any robot), so they see the weapon put away or taken up.
        _, slot = struct.unpack_from("<ii", body)
        if slot not in (0, 1):
            return
        with GAME_LOCK:
            if peer.player_dead:
                return
            if slot != peer.equip_slot and m.now - getattr(peer, "switched_at", -SWITCH_GAP) < SWITCH_GAP:
                return  # each switch goes to everyone reliably: a client flipping slots can not flood them
            peer.switched_at = m.now
            changed, peer.equip_slot = slot != peer.equip_slot, slot
            body = struct.pack("<Iii", peer.player_rid, slot, -1)
            send_game_event(server, peer, 19, 50105, body)
            if changed:
                m.broadcast(19, 50105, body, skip=peer)
    elif key == (9, 11000) and len(body) >= 4:
        gm_game_command(server, peer, body)
    elif key == (9, 40301) and len(body) >= 8:
        use_function(server, peer, struct.unpack_from("<I", body, 4)[0])
    elif key == (9, 40302):
        end_use_function(server, peer)
    elif key == (9, 40011):
        start_crack(server, peer, body)
    elif key == (9, 40012):
        end_crack(server, peer)
    elif key == (9, 40310):
        order_robot(server, peer, body)
    elif key == (9, 40312):
        send_stock(server, peer, body)
    elif key == (9, 40332):
        send_reborn_locations(server, peer)
    elif key == (9, 40331) and len(body) >= 8:
        select_reborn(server, peer, struct.unpack_from("<I", body, 4)[0])
    elif key == (9, 40335):
        quick_relive(server, peer, body)
    elif key in ((9, 10401), (9, 10402)) and len(body) >= 5:
        squad_join(peer, body[4], create=msg.type == 10401)
    elif key == (9, 10403):
        squad_leave(peer)
    elif key == (9, 10404):
        squad_apply_leader(peer)
    elif key == (9, 10409):
        squad_resign(peer)
    elif key == (9, 10407) and len(body) >= 5:
        squad_target(peer, body[4])
    elif key == (9, 40502):
        squad_member_info(peer)
    elif key == (9, 40320):
        board_vehicle(server, peer, body)
    elif key == (9, 40321):
        unboard_vehicle(server, peer, body)
    elif key == (9, 40323):
        change_seat(server, peer, body)
    elif key == (9, 40325):
        change_gun(server, peer, body)
    elif key == (9, 40380):
        seat_rotation(server, peer, body)
    elif key[0] == 9 and key[1] in VEHICLE_MOVES:
        vehicle_move(server, peer, key[1], body)
    elif key == (9, 40110):
        suicide(server, peer)
    elif key in ((9, 40314), (9, 40333)):
        pass  # cancel an order (orders here are done at once) / big map status every 15 s (answer not known)
    elif key in ((9, 40122), (9, 40125)):
        # Trigger pulled (9,40122, Weapon::Use): u32 | u32 weapon id | u32 | vec3 muzzle | vec3 target | u32 | u32;
        # trigger released (9,40125). Automatic weapons keep firing client-side between the two (one shot per
        # fire-mode interval); the client tracks its own ammo and reloads. Hits are decided here from the
        # trigger-pull ray.
        with GAME_LOCK:
            peer.trigger += 1
            # a robot with its weapon put away can not fire: only a cheating client sends this
            # In a vehicle only the seat's own guns fire (each with its fire rate and range); the robot's is put away
            gun = seat_gun(m, peer, struct.unpack_from("<I", body, 4)[0]) if len(body) >= 8 else None
            if msg.type == 40122 and getattr(peer, "vehicle", None) and gun is None:
                return
            if msg.type == 40122 and len(body) >= 36 and not peer.player_dead and (peer.equip_slot or gun):
                peer.fire_gun = struct.unpack_from("<I", body, 4)[0] if gun else None
                if gun:
                    _, peer.fire_interval, rng = gun_stats(gun)
                    peer.fire_range = max(rng * RANGE_MARGIN, MIN_RANGE)
                origin, aim = struct.unpack_from("<3f", body, 12), struct.unpack_from("<3f", body, 24)
                if all(math.isfinite(v) for v in origin + aim):
                    # the muzzle must be at the robot: a client can not shoot from next to its target
                    if sum((a - b) ** 2 for a, b in zip(origin, peer.pos)) > MUZZLE_REACH ** 2:
                        log(f"[game] {peer.name} shot from {origin}, robot at {peer.pos}: ignored")
                        return
                    victim = pick_victim(m, peer, origin, aim)
                    peer.fire = (origin, aim, victim)
                    aim_check(m, peer, origin, aim, victim)
                    if DEBUG:
                        log(f"[game] {peer.name} aim distance {math.dist(origin, aim):.1f}, range {peer.fire_range}")
                    if victim is not None:
                        what = (m.targets[victim]["name"] if isinstance(victim, int)
                                else f"vehicle {victim['id']}" if isinstance(victim, dict) else victim.name)
                        log(f"[game] {peer.name} fires at {what}")
                    fire_tick(server, peer, peer.trigger, 0)


def report_enemy(server, peer, rid):
    """Robot::ReportPoint (0x10246b20) casts a ray from the camera and sends (9,40137) f32 | u32 object id when it hits
    an object of another side. The player and their side see it on the radar: GS_ReportPoint (19,50176) u32 object |
    vec3 position | f32 seconds | u32 flyweight (named on the radar by its product) -> CRadarMapUI::AddReportSpotLocate
    (handler Game.dll 0x10265c80). Only an enemy the player can see: in range, nothing in the way."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or m.over or peer not in (m.peers or ()) or peer.player_dead:
            return
        if m.now - getattr(peer, "reported_at", -REPORT_GAP) < REPORT_GAP:
            return
        side = nation_of(peer.cid)
        t = m.targets.get(rid)
        if t is not None:
            if t["dead"]:
                return
            pos, robot = t["pos"], DEFAULT_ROBOT
        else:
            other = next((p for p in m.peers if p.player_rid == rid), None)
            if other is None or other is peer or other.player_dead or (side and nation_of(other.cid) == side):
                return
            pos, robot = other.pos, player_robot(other.cid)
        eye = (peer.pos[0], peer.pos[1] + HIT_HEIGHT, peer.pos[2])
        if math.dist(peer.pos, pos) > REPORT_RANGE or not m.sees(eye, (pos[0], pos[1] + HIT_HEIGHT, pos[2])):
            return
        peer.reported_at = m.now
        body = struct.pack("<I3ffI", rid, *pos, REPORT_SECONDS, robot)
        for p in m.peers:
            if p is peer or (side and nation_of(p.cid) == side):
                send_game_event(server, p, 19, 50176, body)


ORDER_MAX, ORDER_EVERY = 100, 10.0  # characters in a commander's order; seconds between a commander's orders


def side_commander(m, side):
    """A side's commander in a match: the player of that side who has been in it longest. The client's own way to
    name one (the corps windows and the battle Commander tab) is never created in this client, so this is the rule."""
    return next((p for p in m.peers or () if nation_of(p.cid) == side), None) if side else None


def commander_body(peer):
    """GS_UpdateNationLeader (19,30020): u32 character id (-1 = none; then the client reads no more) | str name | u8.
    GroupManager keeps it (+0x9c/+0xa0/+0xbc) and Robot::updateHeading puts the commander icon over the robot of that
    character."""
    return struct.pack("<I", peer.cid) + wstr(peer.name) + b"\0" if peer else struct.pack("<i", -1)


def order_body(text):
    """GS_UpdateCorpCmd (19,30030): str order. The client puts "Country Command" straight in front of it in the middle
    of the screen (real client 2026-11-18: "Country Commandhold the bridge"), so the order starts with a space; the
    top-left panel then reads "Commander:  <order>"."""
    return wstr(" " + text)


def tell_side(m, side, catalog, type_, body):
    for p in m.peers or ():
        if nation_of(p.cid) == side:
            send_game_event(m.server, p, catalog, type_, body)


def give_order(account, text):
    """A commander's order, typed in battle chat as !order <text> (the client's own Commander tab is never created):
    GS_UpdateCorpCmd (19,30030) str order to the commander's side in their match. The client writes "Country Command"
    and the order in chat and keeps it in the central info panel. Returns what to tell the player ("" = nothing)."""
    text = clean_line(text)[:ORDER_MAX]
    if not text:
        return "Usage: !order <text>"
    if GAME_SERVER is None:
        return "You are not in a battle"
    with GAME_LOCK:
        peer = next((p for p in GAME_SERVER.peers.values() if getattr(p, "match", None)
                     and STORE.account_of(getattr(p, "cid", None)) == account), None)
        if peer is None:
            return "You are not in a battle"
        m, side, now = peer.match, nation_of(peer.cid), time.time()
        if side_commander(m, side) is not peer:
            return "Only your side's commander can give orders"
        if now - getattr(peer, "ordered_at", 0.0) < ORDER_EVERY:
            return f"One order every {ORDER_EVERY:.0f} seconds"
        peer.ordered_at = now
        m.orders[side] = text
        tell_side(m, side, 19, 30030, order_body(text))
    log(f"[game] {peer.name} orders: {text}")
    return ""


SQUAD_NUMBERS, SQUAD_MAX, SQUAD_EVERY = 20, 8, 1.0  # squads per side, players in one, seconds between changes


def squad_link(a, b, joined):
    """Show b on a's client as a member of a's own detachment, or take b off it. A player's own detachment never
    changes: Robot::UpdateHUD reads it every frame without a null check, so taking it away (QuitDetachment with the
    player's own character) would crash the client. QuitDetachment (19,30501): u32 detachment id | u32 character id
    (handler Game.dll 0x1039c930) removes that member."""
    if joined:
        send_game_event(a.match.server, a, 19, 30500, detachment_body(a.detachment, b.cid, b.name, b.pos))
    else:
        send_game_event(a.match.server, a, 19, 30501, struct.pack("<II", a.detachment, b.cid))


def group_id(key):
    """The client group (GroupManager's Group) a squad (side, number) is shown as: never 0, which means no group."""
    return key[0] * 100 + key[1]


def group_add(a, b, key, leader):
    """Put b in a's client group for the squad. AddToGroup (19,50400), handler 0x103b8240: u32 group id | u32
    character id | str name | u32 (to Group's constructor; the leader here) | u32 | u8 (leader here) | u32 | u8 ->
    GroupManager::AddToGroup makes the group if needed and Group::AddMember (0x10398650) sets that character's +0xe8
    to the group id. ChatManager::SendMessage finds the group from the local character's +0xe8 for group chat, and
    Robot::updateHeading shows a robot's heading when its character has the local one's +0xe8."""
    send_game_event(a.match.server, a, 19, 50400, struct.pack("<II", group_id(key), b.cid) + wstr(b.name)
                    + struct.pack("<IIBIB", leader.cid, 0, 1 if b is leader else 0, 0, 0))


def group_drop(a, b, key):
    """Take b out of a's client group: RemovedFromGroup (19,50401) u32 group id | u32 character id ->
    GroupManager::RemoveMember, and GS_OtherPlayerGroupStateChange (19,30057) u32 character id | u32 group id
    (handler 0x10356ee0) sets b's +0xe8 back to 0."""
    send_game_event(a.match.server, a, 19, 50401, struct.pack("<II", group_id(key), b.cid))
    send_game_event(a.match.server, a, 19, 30057, struct.pack("<II", b.cid, 0))


def group_dismiss(a, key, members):
    """a left the squad: DismissGroup (19,50404) u32 group id -> GroupManager::Dismiss, and every member's +0xe8 back
    to 0 on a's client."""
    send_game_event(a.match.server, a, 19, 50404, struct.pack("<I", group_id(key)))
    for b in members:
        send_game_event(a.match.server, a, 19, 30057, struct.pack("<II", b.cid, 0))


def squad_leader(a, leader, name=""):
    """Tell a's client who leads its own detachment. UpdateDetachmentLeader (19,30503): u32 detachment id | u32 leader
    character id | str name -> GroupManager::SetDetachmentLeader (Game.dll 0x10390730) keeps the id (+0x28; 0 becomes
    -1), raises (9,12101) and writes its own chat line: "%s become squadron commander!" (GUITEXT_NEW_DETACHMENTLEADER),
    or with id 0 "%s is no longer a squadron commander!" (GUITEXT_DETACHMENTLEADER_EXIT)."""
    body = struct.pack("<II", a.detachment, leader.cid if leader else 0) + wstr(leader.name if leader else name)
    send_game_event(a.match.server, a, 19, 30503, body)


def squad_apply_leader(peer):
    """/l in the battle chat box (9,10404, f32 only, GroupManager::RequestApplyLeader; also button 214 of the squad
    window): ask to lead the squad. A squad here is led by its maker, then the player in it longest (or the one a
    leader resigns to), so this only says who leads."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or m.now - getattr(peer, "squad_at", -SQUAD_EVERY) < SQUAD_EVERY:
            return
        peer.squad_at = m.now
        members = m.squads.get(getattr(peer, "squad", None) or ())
        if not members:
            return tell_player(peer, "You are not in a squad")
        if members[0] is peer:
            return tell_player(peer, f"You lead squad {peer.squad[1]}")
        tell_player(peer, f"{members[0].name} leads squad {peer.squad[1]}")


MEMBER_INFO_EVERY = 1.0  # seconds between member updates one player is sent


def squad_member_info(peer):
    """RequestUpdateGroupData (9,40502) f32, sent on a timer by the squad member list (CGroupMemberUI::Tick).
    Answer: UpdateGroupMemberInfo (19,50410), handler Game.dll 0x103b65f0 -> Group::UpdateMemberInfo (0x10391050):
    u32 group | u32 n | n x (u32 character | f32 | u32 | 3 x f32 position). Members the client does not have are
    skipped. The member list (distance) and the radar (CRadarMapUI::RefreshGroupmate) use the position only when the
    member's robot is not in the client's world, as while they are dead; otherwise they read the robot. The f32 and
    u32 (member +0x38 / +0x3c) are read by nothing found in this client; AddToGroup leaves them 0, so 0 is sent."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or m.now - getattr(peer, "member_info_at", -MEMBER_INFO_EVERY) <                 MEMBER_INFO_EVERY:
            return
        peer.member_info_at = m.now
        key = getattr(peer, "squad", None)
        members = m.squads.get(key) if key else None
        if not members:
            return
        body = struct.pack("<II", group_id(key), len(members))
        for o in members:
            body += struct.pack("<IfI3f", o.cid, 0.0, 0, *getattr(o, "pos", (0.0, 0.0, 0.0)))
        send_game_event(m.server, peer, 19, 50410, body)


def squad_resign(peer):
    """Resign in the squad window (CSelfCorpUI, dialog 0x10, button 215 -> (9,10409) f32,
    GroupManager::RequestResignLeader): the leader hands the squad to the member in it longest and goes last."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or m.now - getattr(peer, "squad_at", -SQUAD_EVERY) < SQUAD_EVERY:
            return
        peer.squad_at = m.now
        members = m.squads.get(getattr(peer, "squad", None) or ())
        if not members:
            return tell_player(peer, "You are not in a squad")
        if members[0] is not peer:
            return tell_player(peer, f"Only the squad leader ({members[0].name}) can resign")
        if len(members) == 1:
            return tell_player(peer, "Nobody else is in your squad to lead it")
        members.append(members.pop(0))
        for other in members:
            squad_leader(other, members[0])
            if other is not members[0]:
                tell_player(other, f"{peer.name} resigned; {members[0].name} leads squad {peer.squad[1]}")
        tell_player(members[0], f"{peer.name} resigned; you lead squad {peer.squad[1]}")


SQUAD_NO_TARGET = 255  # "/t -1": the client reads a number and sends it as one byte


def squad_show_target(a, zone):
    """Tell a's client its squad's target zone. UpdateDetachmentTargetZone (19,30505): u32 detachment id | i32 zone
    (handler Game.dll 0x1039ce60) -> GroupManager::SetDetachmentTargetZone (0x10390940), which only takes the player's
    own detachment: it keeps the zone (+0x4c), writes "Squadron team target battlefield change to %s!" with the
    zone's name from the client's own map data (or, for -1, "Squadron team target cancelled!"), and
    Robot::UpdateHUD then points at that zone. A zone the map does not have shows nothing."""
    send_game_event(a.match.server, a, 19, 30505,
                    struct.pack("<Ii", a.detachment, -1 if zone in (None, SQUAD_NO_TARGET) else zone))


def squad_target(peer, zone):
    """/t N in the battle chat box (9,10407, f32 | u8 N, GroupManager::RequestSetDetachmentTargetZone; /t -1 sends
    255): the squad leader sets the squad's target zone, shown to every member."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or m.now - getattr(peer, "squad_at", -SQUAD_EVERY) < SQUAD_EVERY:
            return
        peer.squad_at = m.now
        key = getattr(peer, "squad", None)
        members = m.squads.get(key) if key else None
        if not members:
            return tell_player(peer, "You are not in a squad")
        if members[0] is not peer:
            return tell_player(peer, f"Only the squad leader ({members[0].name}) sets the target")
        if zone == SQUAD_NO_TARGET:
            if m.squad_targets.pop(key, None) is None:
                return tell_player(peer, "Your squad has no target")
        elif not any(zid == zone for zid, _, _ in map_zones(m.bf["world"])):
            zones = map_zones(m.bf["world"])
            return tell_player(peer, f"Zones here are 1 to {len(zones)}" if zones else "This map has no zones")
        else:
            m.squad_targets[key] = zone
        for other in members:
            squad_show_target(other, zone)
    log(f"[game] {peer.name} set squad {key[1]}'s target zone to {zone if zone != SQUAD_NO_TARGET else 'none'}")


def squad_join(peer, number, create):
    """The battle chat box's squad commands (the client calls squads detachments), sent when the player has no GM
    byte: /a N (9,10401) and /e N (9,10402), each f32 | u8 N. /a makes squad N of the player's side, or joins it if
    it is there; /e joins it. A squad's members are shown on each other's clients as members of their own
    detachment."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()):
            return
        if m.now - getattr(peer, "squad_at", -SQUAD_EVERY) < SQUAD_EVERY:
            return
        peer.squad_at = m.now
        side = nation_of(peer.cid)
        if not side:
            return tell_player(peer, "Squads are for players of a side")
        if not 1 <= number <= SQUAD_NUMBERS:
            return tell_player(peer, f"Squads are numbered 1 to {SQUAD_NUMBERS}")
        key = (side, number)
        members = m.squads.get(key)
        if getattr(peer, "squad", None) == key:
            return tell_player(peer, f"You are in squad {number}")
        if members is None and not create:
            return tell_player(peer, f"There is no squad {number}: /a {number} makes it")
        if members and len(members) >= SQUAD_MAX:
            return tell_player(peer, f"Squad {number} is full ({SQUAD_MAX} players)")
        squad_quit(m, peer)
        members = m.squads.setdefault(key, [])
        for other in members:
            squad_link(other, peer, True)
            squad_link(peer, other, True)
            tell_player(other, f"{peer.name} joined squad {number}")
        members.append(peer)
        peer.squad = key
        for other in members:  # the client group: the new member on everyone's client, the others on theirs
            group_add(other, peer, key, members[0])
            if other is not peer:
                group_add(peer, other, key, members[0])
        tell_gate_squad(peer, m, key)
        squad_leader(peer, members[0])
        if key in m.squad_targets:
            squad_show_target(peer, m.squad_targets[key])
        if len(members) == 1:
            tell_player(peer, f"You made squad {number} and lead it. /L leaves it")
        else:
            tell_player(peer, f"You joined squad {number}, led by {members[0].name} ({len(members)} players). "
                              "/L leaves it")
    log(f"[game] {peer.name} joined squad {number} of side {side} in match {m.id}")


def squad_leave(peer):
    """/L in the battle chat box (9,10403): leave the squad."""
    with GAME_LOCK:
        m = getattr(peer, "match", None)
        if not m or peer not in (m.peers or ()) or m.now - getattr(peer, "squad_at", -SQUAD_EVERY) < SQUAD_EVERY:
            return
        peer.squad_at = m.now
        if getattr(peer, "squad", None) is None:
            return tell_player(peer, "You are not in a squad")
        number = peer.squad[1]
        squad_quit(m, peer)
        tell_player(peer, f"You left squad {number}")


def squad_quit(m, peer, gone=False):
    """Take a player out of their squad (call with GAME_LOCK held); gone = they are leaving the match."""
    key = getattr(peer, "squad", None)
    members = m.squads.get(key) if key else None
    peer.squad = None
    if not members or peer not in members:
        return
    tell_gate_squad(peer, m, None)
    led = members[0] is peer
    members.remove(peer)
    if not gone and key in m.squad_targets:
        squad_show_target(peer, None)  # "Squadron team target cancelled!"
    if not gone:
        group_dismiss(peer, key, members + [peer])
    for other in members:
        squad_link(other, peer, False)
        group_drop(other, peer, key)
        if not gone:
            squad_link(peer, other, False)
        tell_player(other, f"{peer.name} left squad {key[1]}" + (f"; {members[0].name} leads it now" if led else ""))
        if led:
            squad_leader(other, members[0])
    if led and not gone:
        squad_leader(peer, None, peer.name)  # "<name> is no longer a squadron commander!"
    if not members:
        del m.squads[key]
        m.squad_targets.pop(key, None)


def gm_game_command(server, peer, body):
    """The client's own GM commands that go to the game server, (9,11000) from ChatManager::SendMessage: u32 command
    (its number in the client's list) | its argument. Only for a player whose battle ticket carried a GM level (the
    gate puts it there from the signed login), and logged. 7 hideme <number> and 8 damage <number> are logged only:
    what the original server did with them is not known. 11 moveto <character>: the GM's robot goes to that player
    in the same match."""
    command, who = struct.unpack_from("<I", body)[0], getattr(peer, "name", peer.addr)
    if not getattr(peer, "gm_level", 0):
        return log(f"[game] {who} sent a GM command ({command}) without being a GM")
    if command == 11:
        try:
            name = clean_line(read_wstr(body, 4)[0])
        except ValueError:
            return
        m = getattr(peer, "match", None)
        with GAME_LOCK:
            other = next((p for p in (m.peers if m else []) if p.name.lower() == name.lower() and p is not peer), None)
            if other is None or not getattr(peer, "player_rid", 0):
                return log(f"[gm] {who} /moveto {name[:32]!r}: not in this match")
            pos = put_height(m, (other.pos[0] + SLOT_OFFSET, other.pos[1], other.pos[2]))
            send_game_event(server, peer, 19, 33000, struct.pack("<3f", *pos))
            peer.pos = pos
            placed(peer)
            m.move(peer.player_rid, struct.pack("<II3f3f", peer.player_rid, 0, *pos, *peer.facing), pos,
                   peer.fire_range, skip=peer)
        return log(f"[gm] {who} /moveto {other.name}")
    value = struct.unpack_from("<I", body, 4)[0] if len(body) >= 8 else None
    log(f"[gm] {who} GM command {command} {value} (not done by this server)")


def game_tick(server, now):
    """One game loop step: every match, then everyone's queued events go out."""
    while UNBATTLED and UNBATTLED[0][0] <= now:  # taken out of a battle: their countdown is over
        peer = UNBATTLED.pop(0)[1]
        if server.peers.get(peer.addr) is peer:
            server.close(peer, "taken out of the battle")
    for m in list(MATCHES.values()):
        try:
            m.tick(now)
        except Exception:  # noqa: BLE001 -- one broken match must not stop the others
            log(f"[game] match {m.id} tick error\n{traceback.format_exc()}")
    server.flush(now)


def game_loop(server):
    """Runs every match TICK_HZ times a second on one thread, and logs load figures every STATS_EVERY seconds."""
    period = 1.0 / TICK_HZ
    due = time.perf_counter()
    times, cpu0, wall0, net0 = [], time.process_time(), time.time(), dict(server.stats)
    while True:
        due += period
        wait = due - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        else:
            due = time.perf_counter()  # running late: carry on from now instead of rushing to catch up
        t0 = time.perf_counter()
        with GAME_LOCK:
            try:
                game_tick(server, time.time())
            except Exception:  # noqa: BLE001
                log(f"[game] tick error\n{traceback.format_exc()}")
        times.append(time.perf_counter() - t0)
        wall = time.time() - wall0
        if STATS_EVERY and wall >= STATS_EVERY:
            d = {k: (v - net0[k]) / wall for k, v in server.stats.items()}
            players = sum(len(m.peers or []) for m in MATCHES.values())
            log(f"[stats] {len(MATCHES)} matches, {players} players, {len(server.peers)} sessions | tick avg "
                f"{1000 * sum(times) / len(times):.2f} ms, max {1000 * max(times):.2f} ms ({len(times) / wall:.0f}/s)"
                f" | cpu {(time.process_time() - cpu0) / wall:.0%} | out {d['pkts_out']:.0f} pkt/s "
                f"{d['bytes_out'] / 1024:.0f} KB/s | in {d['pkts_in']:.0f} pkt/s {d['bytes_in'] / 1024:.0f} KB/s"
                f" | resent {d['resent'] * wall:.0f}")
            times, cpu0, wall0, net0 = [], time.process_time(), time.time(), dict(server.stats)


ADMIN_LOG = os.path.join(STATE_DIR, "admin.log")
ADMIN_KEY = os.path.join(STATE_DIR, "admin.key")
ADMIN_HELP = """commands:
  who                                    who is online, and in which battle
  matches                                running matches and their players
  aim                                    far shots at players and how many hit (aim bot check)
  kick <account>                         disconnect an account (hall and battle)
  goto <account> <x> <y> <z>             move a player's robot in battle (unstick someone)
  unbattle <account> [reason]            take a player out of their battle, back to the lobby (stays online)
  tell <character> <text>                a private line from Server to a player
  asks [number]                          players' questions without an answer, or all of one question
  answer <number> <text>                 answer a question; the player reads it in the question window
  mute <character> <time>                no chat for a while; time like 30m, 12h, 7d
  unmute <character>
  ban <account> [time] [reason]          ban and kick; time like 30m, 12h, 7d, 2w (default: permanent)
  unban <account>
  ipban <address or network> [time] [reason]   e.g. 1.2.3.4 or 1.2.3.0/24; kicks everyone on it
  unipban <address or network>
  bans                                   list bans
  role <account> [player|gm|admin]       show or set an account's role
  title <character> dco|personnel|staff|none   a division officer title (the game's appoint window can not send it)
  card <crystal|credit|package> <amount or package id> [uses]   make a gift card code (each account can use it once)
  cards                                  list gift cards
  uncard <number>                        stop a gift card from working
  backup                                 copy the databases into backups/ while the server runs
  help"""


def parse_duration(s):
    """'30m', '12h', '7d', '2w' -> seconds; 'perm' -> 0; None if s is not a duration."""
    if s.lower() in ("perm", "permanent"):
        return 0
    m = re.fullmatch(r"(\d{1,6})([mhdw])", s.lower())
    return int(m[1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m[2]] if m else None


def ban_args(args):
    """[time] [reason ...] -> (until, reason); until 0 = permanent."""
    secs = parse_duration(args[0]) if args else None
    if secs is not None:
        args = args[1:]
    return (time.time() + secs if secs else 0), " ".join(args)[:200]


def fmt_until(until):
    return "permanent" if not until else "until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until))


def local_where():
    """account -> where its player is, for this process's matches."""
    with GAME_LOCK:
        return {STORE.account_of(p.cid): f"{p.name} in {m.bf['name']} (match {m.id})"
                for m in MATCHES.values() for p in m.peers or []}


def who_rows():
    with ONLINE_LOCK:
        online = dict(ONLINE)
    where = {}
    if ROLE == "gate":
        for g in list(LINKS):
            where.update({a: f"{w}, game port {g.port}" for a, w in ask(g, "where", {}).items()})
    else:
        where = local_where()
    return [f"{a}  {s.addr[0]}  {where.get(a, 'in the hall')}" for a, s in sorted(online.items())]


def local_match_rows():
    with GAME_LOCK:
        return [f"match {m.id}: {m.bf['name']}, {len(m.peers)} player(s): {', '.join(p.name for p in m.peers)}"
                for m in MATCHES.values() if m.peers]


def match_rows():
    if ROLE == "gate":
        return [f"game port {g.port} {r}" for g in list(LINKS) for r in ask(g, "matches", [])]
    return local_match_rows()


ANNOUNCE_MAX = 20     # lines read from announcements.txt
_announce = (None, ANNOUNCEMENTS)  # (file time, lines)


def announcements():
    """The lines in announcements.txt, read again only when the file changes."""
    global _announce
    path = os.path.join(STATE_DIR, "announcements.txt")
    try:
        if not os.path.exists(path):
            with open(path, "w", encoding="utf8") as f:
                f.write("\n".join(ANNOUNCEMENTS) + "\n")
        stamp = os.path.getmtime(path)
        if stamp != _announce[0]:
            with open(path, encoding="utf8", errors="replace") as f:
                lines = [clean_line(line) for line in f.read(64 * 1024).splitlines()]
            _announce = (stamp, [line for line in lines if line][:ANNOUNCE_MAX])
    except OSError as e:
        log(f"announcements.txt: {e}")
    return _announce[1]


def notice_here(text):
    """A notice to everyone on this server: a Broadcast line from Server in the hall, big red text in battles."""
    with ONLINE_LOCK:
        sessions = [s for s in ONLINE.values() if s.character]
    for s in sessions:
        s.chat_line(21514, "Server", text)
    if ROLE == "gate":
        for g in list(LINKS):
            g.send("notice", text=text)
    else:
        notice_game(text)
    return len(sessions)


def notice_game(text):
    if GAME_SERVER:
        with GAME_LOCK:
            for m in list(MATCHES.values()):
                if m.peers:
                    show_message(m, text)


def cmd_notice(args, actor):
    text = clean_line(" ".join(args))
    if not text:
        return "usage: notice <text>"
    sent = sum(ask(g, "notice", 0, text=text) for g in list(LINKS)) if ROLE == "login" else notice_here(text)
    return f"notice sent to {sent} player(s)"


def gather(kind, local):
    """Rows from every gate when this is the login server, else from this process."""
    if ROLE == "login":
        return [r for g in list(LINKS) for r in ask(g, kind, [])]
    return local()


def cmd_who(args, actor):
    return "\n".join(gather("who", who_rows)) or "nobody online"


def cmd_matches(args, actor):
    return "\n".join(gather("matches", match_rows)) or "no matches"


def cmd_aim(args, actor):
    return "\n".join(gather("aim", aim_rows)) or "no far shots at players yet"


def on_gate(kind, local, default=None, **fields):
    """Run something where characters.db is: asks the gate when this is the login server."""
    if ROLE != "login":
        return local(**fields)
    gate = next(iter(LINKS), None)
    return ask(gate, kind, default, **fields) if gate else default


def sees_all(actor):
    """May this actor see complaints about GMs? The console and admin.py, and admins in chat."""
    return not actor.startswith("gm ") or ACCOUNTS.role(actor[3:]) == "admin"


def number(text):
    return int(text) if re.fullmatch(r"[0-9]{1,9}", text) else 0


def asks_here(n, admin):
    return QUESTIONS.show(n, admin) if n else QUESTIONS.rows(admin)


def answer_here(n, text, admin):
    """Save the answer and tell the player's client: it says so in chat and loads the list if the window is open."""
    cid = QUESTIONS.answer(n, text, admin)
    if cid is None:
        return False
    with ONLINE_LOCK:
        target = next((s for s in ONLINE.values() if s.character and s.character["id"] == cid), None)
    if target:  # ReportAskResponse (21,21535): it reads no fields
        target.outbox.append(Message(21, 21535, flags=MSG_MULTI1, multi=0))
        target.outbox_ready.set()
    return True


def cmd_asks(args, actor):
    n = number(args[0].lstrip("#")) if args else 0
    if args and not n:
        return "usage: asks [number]"
    rows = on_gate("asks", asks_here, n=n, admin=sees_all(actor))
    return "\n".join(rows) if rows else f"no question {n}" if n else "no questions without an answer"


def cmd_answer(args, actor):
    n, text = number(args[0].lstrip("#")) if args else 0, clean_line(" ".join(args[1:]), QUESTIONS.TEXT_MAX)
    if not n or not text:
        return "usage: answer <number> <text>"
    return f"answered question {n}" if on_gate("answer", answer_here, n=n, text=text, admin=sees_all(actor)) else f"no question {n}"


def cmd_card(args, actor):
    what, amount, uses = (args + ["", "", "1"][len(args):])[:3] if len(args) in (2, 3) else ("", "", "")
    what, amount, uses = what.lower(), number(amount), number(uses)
    if (what not in ("crystal", "credit", "package") or not 1 <= uses <= GiftCards.USES_MAX
            or not (package(amount) if what == "package" else 1 <= amount <= GiftCards.AMOUNT_MAX)):
        return ("usage: card <crystal|credit> <amount> [uses], or card package <id> [uses]\npackages: "
                + ", ".join(f"{p[0]} {p[1]}" for p in PACKAGES))
    made = on_gate("card", GIFT_CARDS.make, what=what, amount=amount, uses=uses, by=actor[:60])
    if not made:
        return "the hall server does not answer"
    return f"gift card #{made[0]}: {GiftCards.what(what, amount)}, {uses} use(s). The code is shown only now:\n{made[1]}"


def cmd_cards(args, actor):
    return "\n".join(on_gate("cards", GIFT_CARDS.rows, [])) or "no gift cards"


def cmd_uncard(args, actor):
    n = number(args[0].lstrip("#")) if len(args) == 1 else 0
    if not n:
        return "usage: uncard <number>"
    return f"gift card {n} no longer works" if on_gate("uncard", GIFT_CARDS.delete, n=n) else f"no gift card {n}"


def cmd_kick(args, actor):
    if not args:
        return "usage: kick <account> [reason]"
    reason = " ".join(args[1:])
    notice = "You were kicked" + (f": {reason}" if reason else "")
    return f"kicked {args[0]}" if kick(args[0], f"kicked by {actor}", notice) else f"{args[0]} is not online"


def tell_here(name, text):
    """A private line from Server to a character online on this server. True if they got it."""
    with ONLINE_LOCK:
        target = next((s for s in ONLINE.values() if s.character and s.character["name"].lower() == name.lower()), None)
    if target:
        target.chat_line(21200, "Server", text)
    return bool(target)


def cmd_tell(args, actor):
    text = clean_line(" ".join(args[1:]))
    if not text:
        return "usage: tell <character> <text>"
    told = any([ask(g, "tell", False, name=args[0], text=text) for g in list(LINKS)]) if ROLE == "login" else (
        tell_here(args[0], text))
    return f"told {args[0][:32]}" if told else f"{args[0][:32]} is not online"


def mute_here(name, until):
    """Mute a character this server keeps (the gate or one-program server, where characters.db is). Tells them."""
    if STORE.set_mute(name, until) is None:
        return False
    text = f"You can not chat {fmt_until(until)}" if until else "You can chat again"
    tell_here(name, text)
    return True


def cmd_mute(args, actor):
    secs = parse_duration(args[1]) if len(args) == 2 else None
    if not secs:  # a mute always ends: a permanent one is a ban
        return "usage: mute <character> <time>, time like 30m, 12h, 7d"
    until = time.time() + secs
    done = any([ask(g, "mute", False, name=args[0], until=until) for g in list(LINKS)]) if ROLE == "login" else (
        mute_here(args[0], until))
    return f"muted {args[0][:32]} {fmt_until(until)}" if done else f"no character {args[0][:32]!r}"


def cmd_unmute(args, actor):
    if len(args) != 1:
        return "usage: unmute <character>"
    done = any([ask(g, "mute", False, name=args[0], until=0) for g in list(LINKS)]) if ROLE == "login" else (
        mute_here(args[0], 0))
    return f"unmuted {args[0][:32]}" if done else f"no character {args[0][:32]!r}"


def cmd_unbattle(args, actor):
    if not args:
        return "usage: unbattle <account> [reason]"
    reason = clean_line(" ".join(args[1:]))[:100]
    if not unbattle(args[0], reason):
        return f"{args[0][:32]} is not in a battle"
    return f"took {args[0][:32]} out of the battle"


def cmd_goto(args, actor):
    usage = "usage: goto <account> <x> <y> <z>"
    if len(args) != 4:
        return usage
    try:
        pos = tuple(float(a) for a in args[1:])
    except ValueError:
        return usage
    if not all(math.isfinite(v) and abs(v) <= GOTO_LIMIT for v in pos):
        return f"each of x, y, z must be within {GOTO_LIMIT:g}"
    if not teleport(args[0], pos):
        return f"{args[0]} is not in a battle"
    return f"moved {args[0]} to {pos[0]:g} {pos[1]:g} {pos[2]:g}"


TITLE_WORDS = {"dco": 6, "personnel": 4, "staff": 7, "none": 0}


def title_here(name, title):
    """Set a character's division title on the server that keeps divisions. A reply line, None if there is no such
    character here."""
    cid = STORE.id_of_name(name)
    if cid is None:
        return None
    error = DIVISIONS.give_title(cid, title)
    return {0: f"{name} is now {next(w for w, t in TITLE_WORDS.items() if t == title)}",
            ERR_NOT_YOUR_DIVISION: f"{name} is in no division", ERR_NO_TITLE: f"{name} leads its division",
            ERR_TITLES_FULL: f"{name}'s division has as many of those as it may"}[error]


def cmd_title(args, actor):
    if len(args) != 2 or args[1].lower() not in TITLE_WORDS:
        return "usage: title <character> dco|personnel|staff|none"
    title = TITLE_WORDS[args[1].lower()]
    replies = [ask(g, "title", None, name=args[0], title=title) for g in list(LINKS)] if ROLE == "login" else [
        title_here(args[0], title)]
    return next((r for r in replies if r), f"no character {args[0][:32]!r}")


def cmd_ban(args, actor):
    if not args:
        return "usage: ban <account> [time] [reason]"
    if not ACCOUNTS.exists(args[0]):
        return f"no account {args[0]!r}"
    until, reason = ban_args(args[1:])
    BANS.add("accounts", args[0], until, reason, actor)
    kick(args[0], "banned", f"You were banned {fmt_until(until)}" + (f": {reason}" if reason else ""))
    return f"banned {args[0]} {fmt_until(until)}" + (f": {reason}" if reason else "")


def cmd_unban(args, actor):
    if len(args) != 1:
        return "usage: unban <account>"
    return f"unbanned {args[0]}" if BANS.remove("accounts", args[0]) else f"{args[0]} is not banned"


def ip_network(s):
    try:
        return ipaddress.ip_network(s, strict=False)
    except ValueError:
        return None


def cmd_ipban(args, actor):
    net = ip_network(args[0]) if args else None
    if net is None:
        return "usage: ipban <address or network> [time] [reason]"
    until, reason = ban_args(args[1:])
    BANS.add("ips", str(net), until, reason, actor)
    notice = f"Your address was banned {fmt_until(until)}" + (f": {reason}" if reason else "")
    if ROLE == "login":
        push_bans()
        hit = sum(ask(g, "ipkick", 0, net=str(net), notice=notice) for g in list(LINKS))
    else:
        hit = ip_kick(str(net), notice)
    return f"banned {net} {fmt_until(until)}" + (f": {reason}" if reason else "") + f"; kicked {hit}"


def ip_kick(net, notice=""):
    """Disconnect everyone on a network from this process, and a gate's game servers. Returns how many accounts."""
    network = ipaddress.ip_network(net)
    with ONLINE_LOCK:
        hit = [a for a, s in ONLINE.items() if ipaddress.ip_address(s.addr[0]) in network]
    for a in hit:
        kick(a, "IP banned", notice)
    if ROLE == "gate":
        for g in list(LINKS):
            g.send("ipkick", net=net)
    else:
        ip_kick_game(net)
    return len(hit)


def ip_kick_game(net):
    network = ipaddress.ip_network(net)
    if GAME_SERVER:
        with GAME_LOCK:
            for peer in [p for p in GAME_SERVER.peers.values() if ipaddress.ip_address(p.addr[0]) in network]:
                GAME_SERVER.close(peer, "IP banned")


def cmd_unipban(args, actor):
    net = ip_network(args[0]) if len(args) == 1 else None
    if net is None:
        return "usage: unipban <address or network>"
    found = BANS.remove("ips", str(net))
    if ROLE == "login":
        push_bans()
    return f"unbanned {net}" if found else f"{net} is not banned"


def cmd_bans(args, actor):
    rows = [f"account {k}  {fmt_until(r['until'])}  by {r['by']}  {r['reason']}".rstrip()
            for k, r in sorted(BANS.active("accounts").items())]
    rows += [f"ip {k}  {fmt_until(r['until'])}  by {r['by']}  {r['reason']}".rstrip()
             for k, r in sorted(BANS.active("ips").items())]
    return "\n".join(rows) or "no bans"


def backup_here():
    """Copy this server's databases into backups/ while it runs. One line per database."""
    folder = os.path.join(STATE_DIR, "backups")
    os.makedirs(folder, exist_ok=True)
    stamp, rows = time.strftime("%Y%m%d-%H%M%S"), []
    if ROLE in ("all", "gate"):
        STORE.flush()  # stats still waiting for the next batch go in the copy too
    for wanted, path in ((("all", "login"), Accounts.path), (("all", "gate"), Store.path)):
        if ROLE in wanted:
            name = os.path.basename(path)
            copy = os.path.join(folder, f"{stamp}-{name}")
            try:
                db.backup(path, copy)
                rows.append(f"{name} -> {copy}")
            except (OSError, *db.Error) as e:
                rows.append(f"{name}: backup failed: {e}")
    return rows


def cmd_backup(args, actor):
    rows = backup_here() + gather("backup", list) if ROLE == "login" else backup_here()
    return "\n".join(rows)


def cmd_role(args, actor):
    if not args or not ACCOUNTS.exists(args[0]):
        return "usage: role <account> [player|gm|admin]" if not args else f"no account {args[0]!r}"
    if len(args) == 1:
        return f"{args[0]}: {ACCOUNTS.role(args[0])}"
    if len(args) == 2 and args[1] in Accounts.ROLES and ACCOUNTS.set_role(args[0], args[1]):
        return f"{args[0]} is now {args[1]}"
    return "usage: role <account> [player|gm|admin]"


ADMIN_COMMANDS = {"who": cmd_who, "matches": cmd_matches, "aim": cmd_aim, "kick": cmd_kick, "ban": cmd_ban, "unban": cmd_unban,
                  "ipban": cmd_ipban, "unipban": cmd_unipban, "bans": cmd_bans, "role": cmd_role, "backup": cmd_backup, "notice": cmd_notice,
                  "goto": cmd_goto, "unbattle": cmd_unbattle, "tell": cmd_tell, "asks": cmd_asks, "answer": cmd_answer,
                  "card": cmd_card, "cards": cmd_cards, "uncard": cmd_uncard, "mute": cmd_mute, "title": cmd_title,
                  "unmute": cmd_unmute, "help": lambda args, actor: ADMIN_HELP}


def gm_level(account):
    """GM_LEVEL of an account's role (login or one-program server: where the roles are)."""
    return GM_LEVEL.get(ACCOUNTS.role(account), 0)


def gm_command(account, line):
    """A command typed in chat. Roles live with the accounts, so this always runs where they do."""
    words = line.split()
    if not words or words[0].lower() not in ROLE_COMMANDS[ACCOUNTS.role(account)]:
        return "not allowed"
    return admin_command(line, f"gm {account}")


def admin_command(line, actor):
    """Run one admin command (server console or tools/admin.py) and return the reply. Every command and its
    result go to admin.log."""
    words = line.split()
    if not words:
        return ""
    fn = ADMIN_COMMANDS.get(words[0].lower())
    try:
        reply = fn(words[1:], actor) if fn else f"unknown command {words[0]!r}\n{ADMIN_HELP}"
    except Exception as e:  # noqa: BLE001
        reply = f"error: {e!r}"
    first = reply.splitlines()[0] if reply else ""
    with open(ADMIN_LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                + LOG_UNSAFE.sub(log_safe, f"{actor}: {line[:300]} -> {first}") + "\n")
    log(f"[admin] {actor}: {line[:300]} -> {first}")
    return reply


def admin_key():
    """The secret tools/admin.py sends first (admin.key next to the server's data, made on first start)."""
    try:
        key = open(ADMIN_KEY, encoding="ascii").read().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(16)
    with open(ADMIN_KEY, "w", encoding="ascii") as f:
        f.write(key)
    return key


def serve_admin(port):
    """Admin commands over TCP from this machine only: line 1 = admin.key, line 2 = command; one reply."""
    key = admin_key().encode()
    s = socket.socket()
    # exclusive on Windows: no other program may bind the same port and read the key
    s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
    s.bind(("127.0.0.1", port))
    s.listen(4)
    log(f"admin commands on 127.0.0.1:{port}")
    while True:
        c, a = s.accept()
        threading.Thread(target=admin_connection, args=(c, a, key), daemon=True).start()


def admin_connection(c, addr, key):
    try:
        c.settimeout(10)
        f = c.makefile("rwb")
        given = f.readline(256).strip()
        if not hmac.compare_digest(given, key):
            log(f"[admin] {addr} wrong admin key")
            return
        line = f.readline(1024).decode("utf-8", "replace").strip()
        f.write((admin_command(line, "admin tool") + "\n").encode("utf-8"))
        f.flush()
    except OSError:
        pass
    finally:
        c.close()


def console_loop():
    """Admin commands typed into the server window."""
    print("type 'help' for admin commands", flush=True)
    for line in sys.stdin:
        reply = admin_command(line.strip(), "console")
        if reply:
            print(reply, flush=True)


def serve_udp(port):
    """UDP listener: FDP game-server sessions on GAME_PORT, capture-only for anything else (SAP NAT detection)."""
    global GAME_SERVER
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", port))
    log(f"listening on udp {port}")
    server = fdp.Server(s, log, hexdump, debug=debug, trace=DEBUG) if port == GAME_PORT else None
    if server:
        GAME_SERVER = server
        server.on_message = on_game_message
        server.on_close = on_game_close
        server.allow = admit_game_session
        threading.Thread(target=game_loop, args=(server,), daemon=True).start()
    while True:
        try:
            data, addr = s.recvfrom(65536)
        except ConnectionResetError:  # Windows reports ICMP port-unreachable from an earlier sendto here
            continue
        if server:
            # one bad packet must never stop the game server for every match
            try:
                with GAME_LOCK:
                    server.handle(data, addr)
            except Exception as e:  # noqa: BLE001
                log(f"[game] {addr} error handling packet: {e!r}\n{hexdump(data[:64])}")
        else:
            debug(f"[udp {port}] {addr} {len(data)} bytes\n{hexdump(data)}")


def spawn(target, *args):
    threading.Thread(target=target, args=args, daemon=True).start()


def start_all():
    spawn(STORE.flush_loop)
    for p in (GAME_PORT, NAT_PORT):
        spawn(serve_udp, p)
    for p in (LOGIN_PORT, GATE_PORT, GAME_PORT):
        spawn(serve, p)


def start_login():
    global TICKET_SIGNER
    TICKET_SIGNER = ticket_private_key()
    for key in [k for k in HANDLERS if k != (10, 10000)]:  # this server holds accounts and does nothing else
        del HANDLERS[key]
    spawn(cluster.listen, LINK_BIND, LOGIN_LINK_PORT, link_key(), on_gate_message, lower_server_opened,
          lower_server_closed, log)
    spawn(serve_udp, NAT_PORT)
    spawn(serve, LOGIN_PORT)


def start_gate():
    global TICKET_VERIFIER
    with open(os.path.join(STATE_DIR, TICKET_PUB_FILE), encoding="ascii") as f:
        TICKET_VERIFIER = ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(f.read().strip()))
    PRE_AUTH.clear()         # accounts are checked by the login server only
    del HANDLERS[(10, 10000)]
    secret = link_key()
    spawn(STORE.flush_loop)
    spawn(cluster.listen, LINK_BIND, GATE_LINK_PORT, secret, on_game_server_message, lower_server_opened,
          lower_server_closed, log)
    spawn(cluster.connect_forever, LOGIN_LINK, LOGIN_LINK_PORT, secret, on_login_message, uplink_opened, uplink_closed,
          log)
    spawn(serve, GATE_PORT)


def start_game():
    global STORE
    STORE = RemoteStore()
    spawn(cluster.connect_forever, GATE_LINK, GATE_LINK_PORT, link_key(), on_gate_request, uplink_opened,
          uplink_closed, log)
    spawn(load_loop)
    spawn(report_loop)
    spawn(serve_udp, GAME_PORT)


if __name__ == "__main__":
    if ROLE not in ("all", "login", "gate", "game"):
        sys.exit(f"MW_ROLE must be all, login, gate or game, not {ROLE!r}")
    if ROLE != "login" and (not PRODUCTS or not ROBOTS):
        log("WARNING: game data missing (data/flyweights). Run: python setup_data.py <your MarsWar install folder>")
    {"all": start_all, "login": start_login, "gate": start_gate, "game": start_game}[ROLE]()
    if ROLE in ("all", "login"):
        spawn(serve_admin, ADMIN_PORT)
        if sys.stdin and sys.stdin.isatty():
            spawn(console_loop)
    while True:
        time.sleep(1)
