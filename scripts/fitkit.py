"""Minimal, dependency-free FIT file reader/writer.

Reads every message (including developer fields) into a flat list and writes it
back out, regenerating definition messages as needed. Messages and fields we do
not touch are copied byte-for-byte, so device data such as running dynamics and
Connect IQ fields (e.g. Running Power IQ) survive a round trip.
"""
import struct

# FIT base types: id -> (size, struct code, invalid value)
BASE = {
    0x00: (1, "B", 0xFF), 0x01: (1, "b", 0x7F), 0x02: (1, "B", 0xFF),
    0x83: (2, "h", 0x7FFF), 0x84: (2, "H", 0xFFFF), 0x85: (4, "i", 0x7FFFFFFF),
    0x86: (4, "I", 0xFFFFFFFF), 0x88: (4, "f", None), 0x89: (8, "d", None),
    0x0A: (1, "B", 0x00), 0x8B: (2, "H", 0x0000), 0x8C: (4, "I", 0x00000000),
    0x0D: (1, "B", 0xFF), 0x8E: (8, "q", 0x7FFFFFFFFFFFFFFF),
    0x8F: (8, "Q", 0xFFFFFFFFFFFFFFFF), 0x90: (8, "Q", 0),
}
UINT8, SINT16, UINT16, UINT32 = 0x02, 0x83, 0x84, 0x86

# Global message numbers
FILE_ID, SESSION, LAP, RECORD, EVENT, ACTIVITY = 0, 18, 19, 20, 21, 34
TIMESTAMP = 253
FIT_EPOCH = 631065600  # 1989-12-31T00:00:00Z as a Unix time

_CRC_TABLE = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
              0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400]


def crc16(data, crc=0):
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc


class Message:
    """One data message. fields: list of [num, size, base_type, raw_bytes]."""

    def __init__(self, global_num, big_endian, fields, dev_fields):
        self.global_num = global_num
        self.big_endian = big_endian
        self.fields = fields          # [[num, size, base, bytes], ...]
        self.dev_fields = dev_fields  # [[num, size, dev_index, bytes], ...]

    # ---- field access -------------------------------------------------
    def _find(self, num):
        for f in self.fields:
            if f[0] == num:
                return f
        return None

    def has(self, num):
        f = self._find(num)
        if f is None:
            return False
        size, code, invalid = BASE.get(f[2], (None, None, None))
        if code is None or f[1] != size:
            return True
        val = struct.unpack((">" if self.big_endian else "<") + code, f[3])[0]
        return val != invalid

    def get(self, num, default=None):
        f = self._find(num)
        if f is None:
            return default
        size, code, invalid = BASE.get(f[2], (None, None, None))
        if code is None or f[1] != size:
            return default
        val = struct.unpack((">" if self.big_endian else "<") + code, f[3])[0]
        if invalid is not None and val == invalid:
            return default
        return val

    def set(self, num, value, base_type=None):
        """Set a single-value field, adding it if missing. value=None writes 'invalid'."""
        f = self._find(num)
        if f is None:
            if base_type is None:
                raise ValueError(f"field {num} missing and no base type given")
            size = BASE[base_type][0]
            f = [num, size, base_type, b"\x00" * size]
            self.fields.append(f)
        size, code, invalid = BASE[f[2]]
        if f[1] != size:
            raise ValueError(f"field {num} is an array; not supported")
        if value is None:
            value = invalid
        elif code in "fd":
            value = float(value)
        else:
            value = int(round(value))
            lo, hi = _range(code)
            value = max(lo, min(hi, value))
            if value == invalid:  # never write a real value that reads as 'invalid'
                value = value - 1 if value > 0 else value + 1
        f[3] = struct.pack((">" if self.big_endian else "<") + code, value)

    @property
    def timestamp(self):
        return self.get(TIMESTAMP)


def _range(code):
    bits = struct.calcsize(code) * 8
    if code.isupper():
        return 0, (1 << bits) - 1
    return -(1 << (bits - 1)), (1 << (bits - 1)) - 1


class FitFile:
    def __init__(self, messages, protocol_version=0x20, profile_version=2100):
        self.messages = messages
        self.protocol_version = protocol_version
        self.profile_version = profile_version

    def of(self, global_num):
        return [m for m in self.messages if m.global_num == global_num]

    def first(self, global_num):
        for m in self.messages:
            if m.global_num == global_num:
                return m
        return None

    # ---- reading ------------------------------------------------------
    @classmethod
    def parse(cls, data):
        header_size = data[0]
        protocol_version = data[1]
        profile_version = struct.unpack("<H", data[2:4])[0]
        data_size = struct.unpack("<I", data[4:8])[0]
        if data[8:12] != b".FIT":
            raise ValueError("not a FIT file")
        pos, end = header_size, header_size + data_size
        defs = {}
        messages = []
        last_ts = None
        while pos < end:
            hdr = data[pos]
            pos += 1
            compressed_offset = None
            if hdr & 0x80:  # compressed timestamp header
                local = (hdr >> 5) & 0x03
                compressed_offset = hdr & 0x1F
                is_def, has_dev = False, False
            else:
                local = hdr & 0x0F
                is_def = bool(hdr & 0x40)
                has_dev = bool(hdr & 0x20)
            if is_def:
                big = data[pos + 1] == 1
                gnum = struct.unpack(">H" if big else "<H", data[pos + 2:pos + 4])[0]
                nfields = data[pos + 4]
                pos += 5
                fields = []
                for _ in range(nfields):
                    fields.append((data[pos], data[pos + 1], data[pos + 2]))
                    pos += 3
                dev = []
                if has_dev:
                    ndev = data[pos]
                    pos += 1
                    for _ in range(ndev):
                        dev.append((data[pos], data[pos + 1], data[pos + 2]))
                        pos += 3
                defs[local] = (gnum, big, fields, dev)
                continue
            if local not in defs:
                raise ValueError(f"data message for undefined local type {local} at byte {pos - 1}")
            gnum, big, fdefs, ddefs = defs[local]
            fields = []
            for num, size, base in fdefs:
                fields.append([num, size, base, bytes(data[pos:pos + size])])
                pos += size
            dev_fields = []
            for num, size, idx in ddefs:
                dev_fields.append([num, size, idx, bytes(data[pos:pos + size])])
                pos += size
            msg = Message(gnum, big, fields, dev_fields)
            if compressed_offset is not None and last_ts is not None:
                ts = (last_ts & ~0x1F) + compressed_offset
                if compressed_offset < (last_ts & 0x1F):
                    ts += 0x20
                msg.set(TIMESTAMP, ts, UINT32)  # store explicitly; writer uses normal headers
            ts = msg.get(TIMESTAMP)
            if ts is not None:
                last_ts = ts
            messages.append(msg)
        return cls(messages, protocol_version, profile_version)

    @classmethod
    def load(cls, path):
        with open(path, "rb") as fh:
            return cls.parse(fh.read())

    # ---- writing ------------------------------------------------------
    def to_bytes(self):
        out = bytearray()
        emitted = {}   # local -> layout
        layout_local = {}
        next_local = 0
        for msg in self.messages:
            layout = (msg.global_num, msg.big_endian,
                      tuple((f[0], f[1], f[2]) for f in msg.fields),
                      tuple((d[0], d[1], d[2]) for d in msg.dev_fields))
            local = layout_local.get(layout)
            if local is None or emitted.get(local) != layout:
                local = next_local
                next_local = (next_local + 1) % 16
                layout_local = {k: v for k, v in layout_local.items() if v != local}
                layout_local[layout] = local
                emitted[local] = layout
                has_dev = bool(msg.dev_fields)
                out.append(0x40 | (0x20 if has_dev else 0) | local)
                out += bytes([0, 1 if msg.big_endian else 0])
                out += struct.pack(">H" if msg.big_endian else "<H", msg.global_num)
                out.append(len(msg.fields))
                for num, size, base, _ in msg.fields:
                    out += bytes([num, size, base])
                if has_dev:
                    out.append(len(msg.dev_fields))
                    for num, size, idx, _ in msg.dev_fields:
                        out += bytes([num, size, idx])
            out.append(local)
            for f in msg.fields:
                out += f[3]
            for d in msg.dev_fields:
                out += d[3]
        header = bytearray(struct.pack("<BBHI4s", 14, self.protocol_version,
                                       self.profile_version, len(out), b".FIT"))
        header += struct.pack("<H", crc16(header))
        body = bytes(header) + bytes(out)
        return body + struct.pack("<H", crc16(body))

    def save(self, path):
        with open(path, "wb") as fh:
            fh.write(self.to_bytes())
