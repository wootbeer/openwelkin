# MarsWar server emulator. Copyright (C) 2026 the MarsWar emulator contributors.
# Licensed under the GNU Affero General Public License v3 or later; see LICENSE.
"""senders.py -- what the client sends: the fields of each request, in order, read from Game.dll.

A request is built as Message(catalog, type, ...) followed by one small writer per field. The writers name their own
size, so the layout can be listed without running the game.
Usage: python tools/senders.py <Game.dll> [<catalog>:]<type> ...   (no types: every request the server handles)

"loop" marks a jump back (a list of fields), "n x u32" a writer of a whole list. Branches are not followed: the fields
are listed in code order, so two ways to build one request show up one after the other, and a loop's fields once.
With "missing": every request the client can send that the server has no handler for."""
import os
import re
import sys

import capstone
import pefile

MAKER = 0x100096BF  # Message's maker: push flags.. | push type | push catalog | call


class Client:
    def __init__(self, path):
        pe = pefile.PE(path)
        self.base, self.img = pe.OPTIONAL_HEADER.ImageBase, pe.get_memory_mapped_image()
        self.imports = {i.address: i.name.decode() for e in pe.DIRECTORY_ENTRY_IMPORT for i in e.imports if i.name}
        self.md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_32)
        self.kinds = {}

    def code(self, addr, size):
        o = addr - self.base
        return self.md.disasm(self.img[o:o + size], addr)

    def target(self, addr):
        """Where a call goes, through the jump table."""
        for _ in range(3):
            o = addr - self.base
            if not 0 <= o < len(self.img) - 5 or self.img[o] != 0xE9:
                break
            addr += 5 + int.from_bytes(self.img[o + 1:o + 5], "little", signed=True)
        return addr

    def imported(self, ins):
        found = re.fullmatch(r"dword ptr \[(0x[0-9a-f]+)\]", ins.op_str)
        return self.imports.get(int(found[1], 16), "") if found else ""

    def kind(self, addr):
        """u8, u16, u32, 8 bytes or str for a field writer, else None."""
        if addr not in self.kinds:
            self.kinds[addr], space, names = None, False, ""
            size = None
            for i in self.code(addr, 0x260):
                if i.mnemonic == "int3":
                    break
                names += self.imported(i) + " " if i.mnemonic == "call" else ""
                if space and i.mnemonic == "cmp" and re.fullmatch(r"eax, (0x)?[0-9a-f]+", i.op_str):
                    size = int(i.op_str[5:], 0)
                space = i.mnemonic == "call" and "get_space@" in names.split(" ")[-2]
            if not space and not names.replace("_invalid_parameter_noinfo ", "").strip():
                calls = [i.op_str for i in self.code(addr, 0x90) if i.mnemonic == "call" and i.op_str.startswith("0x")]
                if len(calls) == 2 and all(self.kind(self.target(int(c, 16))) == "u32" for c in calls):
                    self.kinds[addr] = "n x u32"
            if "write_7bit_value@" in names:
                self.kinds[addr] = "str"
            elif size and "write@" in names:
                self.kinds[addr] = {1: "u8", 2: "u16", 4: "u32"}.get(size, f"{size} bytes")
        return self.kinds[addr]

    def catalog_before(self, at):
        """The catalog of the last set_protocol_catalog call before image offset at."""
        slot = next((a for a, n in self.imports.items() if "set_protocol_catalog@" in n), 0)
        call = self.img.rfind(b"\xff\x15" + slot.to_bytes(4, "little"), max(0, at - 0x600), at)
        pushed = re.search(rb"\x6a(.)(?:\x8b.{1,3})?$", self.img[call - 6:call], re.S) if call > 0 else None
        return pushed[1][0] if pushed else None

    def types(self):
        """Every type number a request may be built with: pushed before the maker or before set_protocol_type."""
        slot = next((a for a, n in self.imports.items() if "set_protocol_type@" in n), 0).to_bytes(4, "little")
        found = {int.from_bytes(m[1], "little") for m in re.finditer(rb"\x68(..\x00\x00)(?=.{0,8}\xff\x15" + re.escape(slot) + b")",
                                                                     self.img, re.S)}
        at = -1
        while (at := self.img.find(b"\xe8", at + 1)) >= 0:
            if self.base + at + 5 + int.from_bytes(self.img[at + 1:at + 5], "little", signed=True) == MAKER:
                pushed = re.findall(rb"\x68(..\x00\x00)", self.img[at - 40:at], re.S)
                found.update(int.from_bytes(p, "little") for p in pushed)
        return sorted(found - {0x200})  # a flag of the message, pushed next to the type

    def requests(self, type_, catalog=None):
        """(address, catalog, [fields]) for each place that builds a request of this type."""
        pat, at = b"\x68" + type_.to_bytes(4, "little"), -1
        while (at := self.img.find(pat, at + 1)) >= 0:
            found, fields, made, seen = None, [], False, set()
            for i in self.code(self.base + at, 0x900):
                if i.mnemonic == "int3":
                    break
                seen.add(i.address)
                if not made:
                    if i.mnemonic == "push" and re.fullmatch(r"(0x)?[0-9a-f]+", i.op_str) and i.address != self.base + at:
                        found = int(i.op_str, 0) if found is None else found
                    if i.mnemonic == "call":
                        if "set_protocol_type@" in self.imported(i):  # the message was made before, its catalog set
                            found = self.catalog_before(at)
                            if found is None or catalog not in (None, found):
                                break
                            made = True
                            continue
                        if i.op_str != hex(MAKER) or found is None or catalog not in (None, found):
                            break
                        made = True
                    elif i.address > self.base + at + 40:
                        break
                    continue
                if i.mnemonic == "push" and i.op_str.startswith("0x") and int(i.op_str, 16) == type_:
                    break
                if i.mnemonic.startswith("j") and i.op_str.startswith("0x") and int(i.op_str, 16) in seen:
                    fields.append("loop")
                if i.mnemonic != "call":
                    continue
                name = self.imported(i)
                if "set_protocol_type@" in name:  # the next request of a switch: they share one send call
                    yield self.base + at, found, fields
                    break
                if "write@Stream_Base" in name or "write_7bit" in name:
                    fields.append("raw:" + name[1:24])
                if not i.op_str.startswith("0x"):
                    continue
                to = self.target(int(i.op_str, 16))
                if to == self.target(MAKER):
                    break
                if to == SEND or to == self.target(SEND):
                    yield self.base + at, found, fields
                    break
                kind = self.kind(to)
                if kind:
                    fields.append(kind)


SEND = 0x1000AD67  # hands the finished message to the event it is sent with


def handled():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import loginserver
    return sorted(k for k in loginserver.HANDLERS)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    client = Client(sys.argv[1])
    if sys.argv[2:] == ["missing"]:
        have = set(handled())
        for typ in client.types():
            for addr, c, fields in client.requests(typ):
                if (c, typ) not in have:
                    print(f"({c},{typ}) {addr:#x}: {' | '.join(fields) or 'empty'}")
        sys.exit()
    wanted = [tuple(int(v) for v in a.split(":")) if ":" in a else (None, int(a)) for a in sys.argv[2:]] or handled()
    for cat, typ in wanted:
        rows = list(client.requests(typ, cat))
        for addr, c, fields in rows:
            print(f"({c},{typ}) {addr:#x}: {' | '.join(fields) or 'empty'}")
        if not rows:
            print(f"({cat},{typ}) no sender found")
