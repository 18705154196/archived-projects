# -*- coding: utf-8 -*-
"""极简 AXML 解析：只取 manifest 的 minSdkVersion / targetSdkVersion / versionName / package。"""
import struct, sys, zipfile

RES = {
    0x0101020c: 'minSdkVersion',
    0x01010270: 'targetSdkVersion',
    0x0101021b: 'versionCode',
    0x0101021c: 'versionName',
}


class RP:
    def __init__(self, b):
        self.b, self.p = b, 0

    def u8(self):
        v = self.b[self.p]; self.p += 1; return v

    def u16(self):
        v = struct.unpack('<H', self.b[self.p:self.p + 2])[0]; self.p += 2; return v

    def u32(self):
        v = struct.unpack('<I', self.b[self.p:self.p + 4])[0]; self.p += 4; return v


def parse_strings(data, off):
    r = RP(data[off:])
    _type, hsize, size = r.u16(), r.u16(), r.u32()
    count, _styles, flags, str_start = r.u32(), r.u32(), r.u32(), r.u32()
    utf8 = bool(flags & 0x100)
    offsets = [r.u32() for _ in range(count)]
    base = off + str_start
    out = []
    for o in offsets:
        if o == 0xFFFFFFFF:
            out.append('')
            continue
        p = base + o
        if utf8:
            # 两个长度字段（可能 1 或 2 字节）
            n = data[p]; p += 1
            if n & 0x80:
                p += 1
            n = data[p]; p += 1
            if n & 0x80:
                n = ((n & 0x7F) << 8) | data[p]; p += 1
            out.append(data[p:p + n].decode('utf-8', 'replace'))
        else:
            n = struct.unpack('<H', data[p:p + 2])[0]; p += 2
            if n & 0x8000:
                n2 = struct.unpack('<H', data[p:p + 2])[0]; p += 2
                n = ((n & 0x7FFF) << 16) | n2
            out.append(data[p:p + n * 2].decode('utf-16-le', 'replace'))
    return out


def parse(path):
    z = zipfile.ZipFile(path)
    data = z.read('AndroidManifest.xml')
    r = RP(data)
    r.u16(); r.u16(); r.u32()          # file header
    strings, resmap = [], []
    info = {}
    while r.p < len(data) - 8:
        start = r.p
        ctype = r.u16(); hsize = r.u16(); csize = r.u32()
        if csize <= 0:
            break
        if ctype == 0x0001:
            strings = parse_strings(data, start)
        elif ctype == 0x0180:
            n = (csize - hsize) // 4
            resmap = [struct.unpack('<I', data[start + hsize + 4 * i: start + hsize + 4 * i + 4])[0]
                      for i in range(n)]
        elif ctype == 0x0102:      # START_ELEMENT
            q = RP(data[start + hsize: start + csize])
            _ns, name_i = q.u32(), q.u32()
            attr_start, attr_size, attr_count = q.u16(), q.u16(), q.u16()
            ename = strings[name_i] if name_i < len(strings) else '?'
            abase = start + hsize + attr_start
            for i in range(attr_count):
                a = abase + i * attr_size
                ns_i, an_i, raw_i = struct.unpack('<III', data[a:a + 12])
                dtype = data[a + 15]
                dval = struct.unpack('<I', data[a + 16:a + 20])[0]
                resid = resmap[an_i] if an_i < len(resmap) else 0
                key = RES.get(resid)
                if not key:
                    continue
                if dtype == 0x03:
                    info[key] = strings[dval] if dval < len(strings) else str(dval)
                else:
                    info[key] = dval
            if ename == 'manifest':
                pass
        elif ctype == 0x0103:      # END_ELEMENT
            pass
        r.p = start + csize
    print('文件:', path.split('/')[-1].split('\\')[-1])
    print('  minSdkVersion    :', info.get('minSdkVersion'))
    print('  targetSdkVersion :', info.get('targetSdkVersion'))
    print('  versionCode      :', info.get('versionCode'))
    print('  versionName      :', info.get('versionName'))


if __name__ == '__main__':
    for p in sys.argv[1:]:
        parse(p)
