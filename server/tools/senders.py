# MarsWar server emulator. Copyright (C) 2026 the MarsWar emulator contributors.
# Licensed under the GNU Affero General Public License v3 or later; see LICENSE.
"""senders.py -- what the client sends: the fields of each request, in order, read from Game.dll.

A request is built as Message(catalog, type, ...) followed by one small writer per field. The writers name their own
size, so the layout can be listed without running the game.
Usage: python tools/senders.py <Game.dll> [<catalog>:]<type> ...   (no types: every request the server handles)

"loop" marks a jump back (a list of fields), "|?" a call that is not a known writer. Branches are not followed: the
fields are listed in code order, so two ways to build one request show up one after the other."""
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
            if "write_7bit_value@" in names:
                self.kinds[addr] = "str"
            elif size and "write@" in names:
                self.kinds[addr] = {1: "u8", 2: "u16", 4: "u32"}.get(size, f"{size} bytes")
        return self.kinds[addr]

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
    wanted = [tuple(int(v) for v in a.split(":")) if ":" in a else (None, int(a)) for a in sys.argv[2:]] or handled()
    for cat, typ in wanted:
        rows = list(client.requests(typ, cat))
        for addr, c, fields in rows:
            print(f"({c},{typ}) {addr:#x}: {' | '.join(fields) or 'empty'}")
        if not rows:
            print(f"({cat},{typ}) no sender found")
