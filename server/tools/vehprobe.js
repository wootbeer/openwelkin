// Vehicle and ground probe (offline reading 2026-11-21, to check in the real client). Once a second it logs:
//   robot: flags +0x19c (0x80 on ground), mass +0x17c (ComputerTotalMass, given to the physics controller as its
//          gravity switch: NxPhysics::MoveController pulls the robot down only when it is > 0), controller gravity and
//          grounded byte, vertical speed +0x360 (GS_Robot_Skill 50132 ends with SetVelocity, so it sets this to 0)
//   character +0x108: IEstabController::UpdateInput (Game.dll 0x102bfa60..) answers the seat keys (F1 driver,
//          F2 / F3 previous / next seat) only when bit 0x200 is set; only GS_Character_Set_BaseInfo (19,30040) writes it
//   vehicle: the raycast vehicle (ControlledEstab +0x230) pushes (0x101579f0) only through wheels with contact
//          (wheel +0x90, from the wheel's contact report) and HasForce (wheel +0xc4, from the wheel flyweight);
//          impulse = min (+0x110) + (max (+0x10c) - min) x accel (+0xbc)
// and every OnEnterLand / OnLeaveLand, SetVelocity and SetUpSpeed of the robot as it happens.
// Edit RID / VID first. SEAT_FLAG = true also sets the character's 0x200 bit, to see whether F2 / F3 then send 40323.
var RID = 1000001;          // the local robot: slot x 1000000 + 1
var VID = 4250000100;       // the vehicle to watch (test Cavy of match 1)
var SEAT_FLAG = false;

var g = Process.getModuleByName('Game.dll').base;
function at(a) { return g.add(a - 0x10000000); }
var robots = new NativeFunction(at(0x100073a6), 'pointer', []);
var getRobot = new NativeFunction(at(0x1000b61d), 'pointer', ['pointer', 'int'], 'thiscall');
var estabs = new NativeFunction(at(0x10024f96), 'pointer', []);
var getEstab = new NativeFunction(at(0x10028439), 'pointer', ['pointer', 'uint32'], 'thiscall');
var getChar = new NativeFunction(at(0x100148e9), 'pointer', ['pointer', 'uint32'], 'thiscall');
var charMgr = at(0x109c95e4);

function f2(p) { return p.readFloat().toFixed(2); }
function robot() { return getRobot(robots(), RID); }

function dump() {
    var r = robot();
    if (r.isNull()) { send('no robot ' + RID); return; }
    var s = 'flags=0x' + r.add(0x19c).readU32().toString(16) + ' mass=' + r.add(0x17c).readS32() + ' vy=' + f2(r.add(0x360));
    var actor = r.add(0xd4).readPointer();
    if (!actor.isNull()) {
        var ctl = actor.add(4).readPointer().add(0xc).readPointer();
        s += ' ctlGravity=' + f2(ctl.add(4)) + ' ctlGrounded=' + ctl.add(0x18).readU8();
    }
    var c = getChar(charMgr.readPointer(), r.add(0x28).readU32());
    if (!c.isNull()) {
        if (SEAT_FLAG) c.add(0x108).writeU32(c.add(0x108).readU32() | 0x200);
        s += ' char108=0x' + c.add(0x108).readU32().toString(16);
    }
    var e = getEstab(estabs(), VID);
    if (!e.isNull()) {
        var nv = e.add(0x230).readPointer();
        if (!nv.isNull()) {
            s += ' | accel=' + f2(nv.add(0xbc)) + ' impulse=' + f2(nv.add(0x110)) + '..' + f2(nv.add(0x10c)) + ' wheels';
            var w = nv.add(0x9c).readPointer(), end = nv.add(0xa0).readPointer();
            for (; !w.isNull() && w.compare(end) < 0; w = w.add(4)) {
                var wh = w.readPointer();
                s += ' ' + wh.add(0x90).readU8() + '/' + wh.add(0xc4).readU8();  // contact / HasForce
            }
        }
    }
    send(s);
}

function mine(p) { var r = robot(); return !r.isNull() && p.equals(r); }
Interceptor.attach(at(0x10244680), function () { send('OnEnterLand'); });
Interceptor.attach(at(0x10240650), function () { send('OnLeaveLand'); });
Interceptor.attach(at(0x1023d5a0), function (a) {  // Robot::SetVelocity(const Vector &)
    if (mine(this.context.ecx)) send('SetVelocity y=' + f2(a[0].add(4)));
});
Interceptor.attach(at(0x10247f60), function () {   // Robot::SetUpSpeed(float): also writes +0x360
    if (mine(this.context.ecx)) send('SetUpSpeed ' + this.context.esp.add(4).readFloat().toFixed(2));
});
setInterval(dump, 1000);
send('hooked');
