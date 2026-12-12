# -*- coding: utf-8 -*-
"""从 APK 的 v2/v3 签名块里取出签名证书，打印 SHA1 指纹。"""
import struct, subprocess, os, sys


def read_block(path):
    with open(path, 'rb') as f:
        data = f.read()
    i = data.rfind(b'PK\x05\x06')
    if i < 0:
        return None, None
    cd_size, cd_off = struct.unpack('<II', data[i + 12:i + 20])
    if cd_off < 32 or data[cd_off - 16:cd_off] != b'APK Sig Block 42':
        return None, data
    size2 = struct.unpack('<Q', data[cd_off - 24:cd_off - 16])[0]
    start = cd_off - size2 - 8
    pairs = data[start + 8: cd_off - 24]
    out, p = {}, 0
    while p + 12 <= len(pairs):
        ln = struct.unpack('<Q', pairs[p:p + 8])[0]
        sid = struct.unpack('<I', pairs[p + 8:p + 12])[0]
        out[sid] = pairs[p + 12:p + 8 + ln]
        if ln <= 0:
            break
        p += 8 + ln
    return out, data


class Cur(object):
    def __init__(self, b):
        self.b, self.p = b, 0

    def u32(self):
        v = struct.unpack('<I', self.b[self.p:self.p + 4])[0]
        self.p += 4
        return v

    def slice(self):
        n = self.u32()
        v = self.b[self.p:self.p + n]
        self.p += n
        return v


def main(path):
    pairs, data = read_block(path)
    print('文件:', os.path.basename(path), '大小:', os.path.getsize(path))
    if not pairs:
        print('  没有 v2/v3 签名块')
        return
    print('  签名方案块 ID:', [hex(k) for k in pairs])
    for sid in (0x7109871a, 0xf05368c0):  # v2, v3
        if sid not in pairs:
            continue
        c = Cur(pairs[sid])
        signers = Cur(c.slice())
        while signers.p < len(signers.b):
            signer = Cur(signers.slice())
            signed = Cur(signer.slice())
            _digests = signed.slice()
            certs = Cur(signed.slice())
            cnt = 0
            while certs.p < len(certs.b):
                der = certs.slice()
                cnt += 1
                if cnt == 1:
                    tmp = '_c.der'
                    open(tmp, 'wb').write(der)
                    fp = subprocess.run(['openssl', 'x509', '-inform', 'DER', '-in', tmp,
                                         '-noout', '-fingerprint', '-sha1'],
                                        capture_output=True, text=True).stdout.strip()
                    subj = subprocess.run(['openssl', 'x509', '-inform', 'DER', '-in', tmp,
                                           '-noout', '-subject', '-dates'],
                                          capture_output=True, text=True).stdout.strip()
                    os.remove(tmp)
                    print('  方案 %s 证书:' % ('v2' if sid == 0x7109871a else 'v3'))
                    print('   ', fp.replace(':', ''))
                    print('   ', subj.replace('\n', ' | '))
            break


if __name__ == '__main__':
    for p in sys.argv[1:]:
        main(p)
