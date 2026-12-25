# MarsWar server emulator. Copyright (C) 2026 the MarsWar emulator contributors.
# Licensed under the GNU Affero General Public License v3 or later; see LICENSE.
"""World-object snapshots as the client deserializes them (Game.dll "WriteSnapshot" virtuals, which *read* from the
BinStream when the server creates an object via GS_Object_Attach_Object (19,50001) -> FlyweightManager::NewWorldObject).

All readers are bounds-checked: fields past the end of the stream keep their defaults, but nested part snapshots
must be complete so later parts stay aligned.
"""
import struct

IDENTITY = (1.0, 0.0, 0.0, 0.0,
            0.0, 1.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0)


def world_object(pos=(0.0, 0.0, 0.0), rot=IDENTITY, char=0, b=0, c=0, d=0, e=0, f=0):
    """WorldObject::WriteSnapshot (0x1027f460):
    vec3 position | 4x4 rotation | u32 owning character id (+0x10) | u32 nation (+0x6c, WorldObject::GetCurrentNation)
    | u32 target type (+0x70) | u8 (+0x74)
    | u32 (+0x8c) | u32 (+0x88)
    The character id matters: a robot passes its own +0x10 to its parts, and Equip::IsLocal needs an owner
    (otherwise weapons never load FPV/HUD resources and Weapon::UpdateHUD crashes).
    Target type (WorldObject::GetTargetType, not set by any constructor): 1 robot, 2 establishment, 4/8/0x10 parts
    that belong to a robot (+0xb0), 0x20 plain world object, 0x40 booty. GS_Object_Armor (19,50005) only applies
    damage to a robot whose type is 1.
    | u32 aura count, n x (u32 fw | u32 id | aura snapshot) | u32 skill fw (-1 = none) [u32 id | skill snapshot]
    """
    return (struct.pack("<3f", *pos) + struct.pack("<16f", *rot) + struct.pack("<IIIBII", char, b, c, d, e, f)
            + struct.pack("<I", 0) + struct.pack("<i", -1))


def system_part(**kw):
    """SystemPart::WriteSnapshot (0x10271020): WorldObject | u32 | u32"""
    return world_object(**kw) + struct.pack("<II", 0, 0)


# The robot parts' own fields. Each part's OnCreate fills them from its flyweight, and the snapshot overwrites them, so
# they must carry the flyweight's values (body_stats etc. below). Zeros, sent until 2026-12-04, gave a body
# MaxAngleClimb 0: the physics controller's slope limit became cos 0 = 1, so almost no ground counted as ground, the
# robot's on-ground bit (robot +0x19c 0x80) was off nearly all the time and G (board a vehicle) did nothing. They
# also zeroed NormalSpeed / JumpSpeed (hence GS_Robot_Skill 50132 was needed to walk) and the armor's radar ranges.
DIVE_TIME = 30.0     # RobotBody +0xd8 GetDiveTime: not in the XML; the client's flyweight has 30 (real client 2026-12-04)
CORE_ARMOR = 100.0   # RobotCore +0xc4: not in the XML; BasicCore's flyweight has 100 (real client 2026-12-04)


def body_stats(v):
    """RobotBody::WriteSnapshot (0x10261ed0) after SystemPart, from the body flyweight's fields v (name -> text):
    u32 SecondarySlotCount (+0xc0) | f32 MaxArmor | f32 RecoverArmor | f32 NormalSpeed | f32 JumpSpeed
    | f32 MaxAngleClimb (+0xd4) | f32 DiveTime (+0xd8)."""
    return struct.pack("<I6f", int(v.get("SecondarySlotCount") or 0), float(v.get("MaxArmor") or 0),
                       float(v.get("RecoverArmor") or 0), float(v.get("NormalSpeed") or 0),
                       float(v.get("JumpSpeed") or 0), float(v.get("MaxAngleClimb") or 45), DIVE_TIME)


def armor_stats(v):
    """RobotArmor::WriteSnapshot (0x10261a10) after SystemPart: u32 SecondarySlotCount (+0xc0) | f32 MaxArmor
    | f32 RecoverArmor | u32 RadirRange (+0xcc) | u32 RadirEnermyRange (+0xd0)."""
    return struct.pack("<I2fII", int(v.get("SecondarySlotCount") or 0), float(v.get("MaxArmor") or 0),
                       float(v.get("RecoverArmor") or 0), int(v.get("RadirRange") or 0),
                       int(v.get("RadirEnermyRange") or 0))


def core_stats(v):
    """RobotCore::WriteSnapshot (0x10262220) after SystemPart: f32 MaxPower (+0xc0) | f32 core armor (+0xc4)."""
    return struct.pack("<2f", float(v.get("MaxPower") or 0), CORE_ARMOR)


DEFAULT_BODY = body_stats({"MaxArmor": 100, "RecoverArmor": 4, "NormalSpeed": 8, "JumpSpeed": 5})  # Walker_Body
DEFAULT_ARMOR = armor_stats({"SecondarySlotCount": 2, "MaxArmor": 100, "RadirRange": 200, "RadirEnermyRange": 100})
DEFAULT_CORE = core_stats({"MaxPower": 800})  # BasicCore


def robot_body(stats=DEFAULT_BODY, **kw):
    """RobotBody::WriteSnapshot (0x10261ed0): SystemPart | body_stats"""
    return system_part(**kw) + stats


def robot_armor(stats=DEFAULT_ARMOR, **kw):
    """RobotArmor::WriteSnapshot (0x10261a10): SystemPart | armor_stats"""
    return system_part(**kw) + stats


def robot_core(stats=DEFAULT_CORE, **kw):
    """RobotCore::WriteSnapshot (0x10262220): SystemPart | core_stats"""
    return system_part(**kw) + stats


def func_power(energy=5000.0, hyper=100.0, change_rate=0.25, max_energy=5000.0, can_generate=False,
               can_generate_hyper=True):
    """Func_Power::WriteSnapshot (0x102c9f20), e.g. Func_BasicCore_Energy (512001), the robot's energy pool:
    u8 (Function +0x14) | f64 change rate (+0x90) | f64 energy (+0x20, Robot::GetEnergy) | f64 hyper energy (+0x28)
    | f64 max energy (+0x30, Update clamps to it) | 3 x f64 (+0x38..+0x48) | u8 can generate energy (+0x70) | u8 can generate hyper (+0x81)
    | u8 has output (+0xac) [3 x u32 | f32 | f32]
    A reload (Weapon::FastRecruit) needs energy >= the weapon's max ammo."""
    return (struct.pack("<B7d", 0, change_rate, energy, hyper, max_energy, 0.0, 0.0, 0.0)
            + struct.pack("<BBB", can_generate, can_generate_hyper, 0))


def func_robot_receive(loc=(0.0, 0.0, 0.0), effect_range=10.0, effect_height=4.0, can_respawn=True, available=True):
    """Func_RobotReceive::WriteSnapshot (0x102ce070), e.g. Func_RobotPlatform_Receive (505002, the Respawn
    Platform) or Func_WeaponCabin_Receive (505004): Function u8 (+0x14) | vec3 receive point (+0x7c) | f32 effect
    range | f32 effect height | u8 can respawn (+0x90, Func_RobotReceive::CanRespawn). Offsets are of the whole
    object; the reader runs on its DataObject part at +0x10. Using the station (Active) opens the Robot Roof with
    this function; CanRespawn 1 shows it in armor mode and loads the Shortcut tab's presets (LoadQuickSuite), 0 in
    change-weapon mode. Not used yet: it needs an establishment to carry it."""
    return struct.pack("<B3fffB", available, *loc, effect_range, effect_height, can_respawn)


def establishment(functions, pos=(0.0, 0.0, 0.0), rot=IDENTITY, nation=0, hp=2500, state=1):
    """NonControlledEstab::WriteSnapshot (0x102a4c10) = Establishment::WriteSnapshot (0x10293710) | u8 (+0x238)
    | u8 (+0x248). Establishment: WorldObject (target type 2) | DamageUnit armor info (+0xb0) | str (+0x1bc,
    varint length) | u8 (+0x16c) [vec3 | f32 | f32 when it is not 0] | u8 state (+0x19c: 1 normal, as the constructor sets; 2 worn, 3 damaged) | u32 (+0x218)
    | u32 n seats, n x (u32 fw | u32 id | seat snapshot) | u32 n functions, n x (u32 fw | u32 id | function
    snapshot), e.g. a Respawn Platform: Esb_Base_RobotPlatform 403002 with Func_RobotPlatform_Receive 505002.
    functions: list of (flyweight id, object id, snapshot bytes)"""
    out = world_object(pos=pos, rot=rot, b=nation, c=2) + armor_info(hp) + b"\x00" + struct.pack("<BBI", 0, state, 0)
    out += struct.pack("<I", 0) + struct.pack("<I", len(functions))
    for fw, oid, snap in functions:
        out += struct.pack("<II", fw, oid) + snap
    return out + b"\x00\x00"


def seat(index, occupant=-1, weapons=(), in_hand=0, aim=(0.0, 0.0, 0.0)):
    """Seat::WriteSnapshot (0x102ac970), one seat of a vehicle (flyweight class FSeat, e.g. C_Logic_Cavy_DriverSeat
    4001101): i32 robot in it (+0x4c, -1 = empty: Seat::RequestBoard only asks for an empty seat) | 3 x f32 (+0x150)
    | u32 n weapons, n x (u32 fw | u32 id | weapon snapshot) | u32 gun in use (+0x14) | i32 skill fw (-1 = none)
    [u32 id | skill snapshot] | i32 linked establishment (+0x184, -1 = none) | u32 its seat (+0x188).
    index: the seat's place in the vehicle's list (the vehicle's SeatPoint order: driver first).
    weapons: the seat's guns, (flyweight id, object id, weapon snapshot) each.
    in_hand: which of them is in use (+0x14; Seat::SetRobotController shows that one's HUD).
    aim: where the seat's gun points, the same 3 floats (and the same place, +0x150) as SyncSeatRotation (19,50380)."""
    out = struct.pack("<i3fI", occupant, *aim, len(weapons))
    for fw, oid, snap in weapons:
        out += struct.pack("<II", fw, oid) + snap
    return out + struct.pack("<IiiI", in_hand, -1, -1, index)


def controlled_establishment(functions, seats, pos=(0.0, 0.0, 0.0), rot=IDENTITY, nation=0, hp=2500, state=1,
                             cur=None):
    """ControlledEstab::WriteSnapshot (0x10284e90), what vehicles are: Establishment (as in establishment(), with its
    seats) | u32 trans state (ControlledEstab::SetCurrentTransState) | f32 | u32 | 4 x vec3 (physics state: velocities
    and the like, applied to the vehicle's physics actor). seats: list of (flyweight id, object id, snapshot bytes).
    hp: its most armor; cur: what is left (None = all)."""
    out = world_object(pos=pos, rot=rot, b=nation, c=2) + armor_info(hp, cur) + b"\x00"
    out += struct.pack("<BBI", 0, state, 0)
    out += struct.pack("<I", len(seats))
    for fw, oid, snap in seats:
        out += struct.pack("<II", fw, oid) + snap
    out += struct.pack("<I", len(functions))
    for fw, oid, snap in functions:
        out += struct.pack("<II", fw, oid) + snap
    return out + struct.pack("<IfI", 0, 0.0, 0) + struct.pack("<12f", *([0.0] * 12))


# What each kind of vehicle adds after ControlledEstab (its WriteSnapshot, all bounds-checked). Each ends with a
# power block that goes to the physics vehicle: f32 mass (the actor's) then the most push forward / backward / ...
# Every kind's OnCreate fills it from the flyweight first, and the snapshot overwrites it only when the bytes are
# there. Zeros (sent until 2026-12-04) left the Cavy with no forward push: it never moved (real client).
#   wheel   WheelVehicle 0x102bac10:   u32 | u32 | u8 | f32 Mass | f32 ImpluseForward | f32 ImpluseBackward
#   tracked PedrailVehicle 0x10027b4c: the same
#   hover   SuspendVehicle 0x100198e4: u32 | u32 | u8 | 4 x f32 (its flyweight fields are not in XML order there)
#   air     AircraftVehicle 0x100197d6: 3 x u32 | 5 x f32
# Only wheel and tracked carry it (vehicle(power=...)); hover and air leave it out and keep the client's own.
VEHICLE_TAILS = {
    "wheel": struct.pack("<IIB", 0, 0, 0),
    "tracked": struct.pack("<IIB", 0, 0, 0),
    "hover": struct.pack("<IIB", 0, 0, 0),
    "air": struct.pack("<III", 0, 0, 0),
}
POWER_KINDS = ("wheel", "tracked")  # kinds whose power block is (Mass, ImpluseForward, ImpluseBackward)


NO_NATION = 0xFFFFFFFF  # -1: an establishment anyone may use


def vehicle(kind, seats, pos=(0.0, 0.0, 0.0), rot=IDENTITY, nation=NO_NATION, hp=2500, power=None, cur=None, state=1):
    """A vehicle of a kind in VEHICLE_TAILS: ControlledEstab with its seats, then the kind's own fields.
    nation (+0x6c): Establishment::RequestBoard (0x1028f8f0) lets a character in only when it equals the
    character's nation (+0x30) or is -1 (real client 2026-11-20: 0 refused everyone).
    power: (mass, most push forward, most push backward, ...) for a wheel or tracked vehicle; None leaves it out."""
    tail = VEHICLE_TAILS[kind]
    if power is not None and kind in POWER_KINDS:
        tail += struct.pack("<3f", *power[:3])
    return controlled_establishment([], seats, pos=pos, rot=rot, nation=nation, hp=hp, state=state, cur=cur) + tail


def armor_info(hp=1000, cur=None):
    """DamageUnit armor list (DamageUnit::WriteArmorInfo 0x102102b0): u32 count | count x 32-byte ArmorInfo
    (i32 type (8 = skipped) | i32 max hp | f32 current hp | 4 x f32 | i32 -1). Robot::UpdateHUD shows
    entry 0 as cur/max, and DamageUnit::GetArmor(i) aborts if the list is empty. Also the body of
    GS_Object_Armor (19,50005) after the object id, which is how damage reaches the client."""
    cur = float(hp if cur is None else cur)
    armor = [(t, int(hp), cur, cur, 0.0, 0.0, 0.0, -1) for t in range(4)]
    return struct.pack("<I", len(armor)) + b"".join(struct.pack("<ii5fi", *a) for a in armor)


SKILL_ACTIVE, SKILL_READY = 2, 3  # Skill +0x10; also 0 charging, 1 asked the server


def skill(user=-1, state=SKILL_READY):
    """Skill::WriteSnapshot (0x102f3730): i32 object using it (-1 none) | u32 n, n x u32 target | u32 state (+0x10) |
    f32 time in use (+0x3c) | f32 wait (+0x40) | f32 (+0x48) | f32 (+0x4c)."""
    return struct.pack("<iII4f", user, 0, state, 0.0, 0.0, 0.0, 0.0)


def robot(parts, pos=(0.0, 0.0, 0.0), rot=IDENTITY, char=0, power=None, hp=1000, nation=0, crack=None):
    """Robot::WriteSnapshot (0x10250140) = WorldObject | Robot::WriteSystemPartSnapshot (0x1024dc90) | i32 skill fw
    (-1 none) [u32 object id | skill snapshot]: the skill B uses (robot +0x788, Robot::DoOccupy 0x1023e660).
    crack: (flyweight id, object id) of that skill."""
    return (world_object(pos=pos, rot=rot, char=char, b=nation, c=1)  # target type 1 = robot
            + system_parts(parts, pos=pos, power=power, hp=hp)
            + (struct.pack("<iI", *crack) + skill() if crack else struct.pack("<i", -1)))


def system_parts(parts, pos=(0.0, 0.0, 0.0), power=None, hp=1000, speed=8.0, jump=5.0):
    """Robot::WriteSystemPartSnapshot (0x1024dc90), also the body of GS_Robot_SystemPart (19,50104) after
    u32 robot id | u8 full (reads the function/skill/state fields below) | u8 avatar:
        u32 part count | count x (u32 fw | u32 object id | part snapshot)   -- index 0 body, 1 armor, 2 core,
            then one entry per equipment slot (body + armor PrimarySlotCount, then body + armor SecondarySlotCount, Robot::init 0x102425b0; u32 -1 = empty slot).
            Robot::AddSystemPart indexes parts[3 + slot] and aborts (CRT invalid parameter) if entries are missing.
        u32 function fw (-1 = none) [u32 object id | function snapshot, see func_power] | u32 skill fw (-1) | u32 skill fw (-1)
        u32 (+0xfc) | f32 speed (+0x174) | f32 jump (+0x168) | f32 (+0x178) | u32 pose (+0x18c) | 9 x u32 | vec3 (+0x30) | vec3 | i32 establishment id (+0x13c, -1 = none) | u32 (+0x140)
        | u32 n x u32 list | f32 (+0x1d8) | str (+0x76c) | DamageUnit armor info (armor_info)
    For a local robot it ends by raising SystemPartChange (9,40150), or EstabStateChange (9,40156) when +0x13c is
    not -1; the 40150 observer shows the status HUD if the robot is already registered.
    parts: list of (flyweight id, object id, snapshot bytes)
    power: optional (flyweight id, object id, snapshot bytes) for the energy function (robot +0xe4)
    """
    out = struct.pack("<I", len(parts))
    for fw, oid, snap in parts:
        if fw == -1:  # empty equipment slot: no object id or snapshot follows
            out += struct.pack("<i", -1)
        else:
            out += struct.pack("<II", fw, oid) + snap
    out += struct.pack("<II", power[0], power[1]) + power[2] if power else struct.pack("<i", -1)
    out += struct.pack("<ii", -1, -1)
    # u32 (+0xfc) | f32 move speed (+0x174, scaled by the body's Back/Strafe coefficients) | f32 jump speed
    # (+0x168, Robot::Jump) | f32 (+0x178) | u32 pose (+0x18c) | 9 x u32
    out += struct.pack("<I3f10I", 0, speed, jump, 0.0, *([0] * 10))
    out += struct.pack("<3f3fiI", *pos, 0.0, 0.0, 0.0, -1, 0)
    out += struct.pack("<I", 0)          # list count
    out += struct.pack("<f", 0.0) + b"\x00"  # f32, empty string (varint length 0)
    out += armor_info(hp)
    return out


def equip(robot_id=-1, estab_id=-1, ammo=0.0, max_ammo=None, **kw):
    """Equip::WriteSnapshot (0x10214db0): SystemPart | i32 owning robot id (-1) | i32 establishment id (-1)
    | u32 (+0x128) | i32 linked part (+0x12c, -1 = none) | u32 (+0x130) | f32 ammo (+0xe0) | f32 max ammo (+0x364) | f32 (+0x368)
    ammo: rounds/energy left. Weapon::CanBeUsed needs it >= the fire mode's cost (flyweight mode +0x9d8) when the
    flyweight has a magazine (+0x160); with 0 the weapon starts reloading instead of firing.
    max_ammo: Weapon::updateTimeCount clamps ammo to it and a reload (FastRecruit, key R) refills to it."""
    return system_part(**kw) + struct.pack("<IIIiIfff", robot_id & 0xFFFFFFFF, estab_id & 0xFFFFFFFF, 0, -1, 0, ammo, ammo if max_ammo is None else max_ammo, 0.0)


def weapon(robot_id=-1, mode=0, state=0, ammo=120.0, timing=(0.0,) * 6, **kw):
    """Weapon::WriteSnapshot (0x10277a60), instantiated by FWeapon: Equip | u32 fire mode (+0x370) | u32 state (+0x374)
    | 6 x f32 (+0x6e8..) | i32 skill fw (-1) [u32 id | skill] | i32 skill fw (-1) [u32 id | skill]
    +0x370 indexes the flyweight's fire-mode table (stride 0xb0, Weapon::UpdateHUD) - keep it small.
    timing: per fire mode (2 x 3 f32 at +0x6e8), copied from flyweight mode +0x9d4 (seconds between shots), +0xa34,
    +0xa38 by Weapon::OnCreate and then overwritten by this snapshot. Zero intervals fire a shot every frame.
    +0x374 is the weapon state: Weapon::CanBeTakeUp only allows 0 or 6, and UpdateInput sets 2 while firing."""
    return (equip(robot_id=robot_id, ammo=ammo, **kw) + struct.pack("<II", mode, state)
            + struct.pack("<6f", *timing) + struct.pack("<ii", -1, -1))
