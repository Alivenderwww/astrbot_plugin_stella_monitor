# -*- coding: utf-8 -*-
"""Nova 远端热更监控（C 线新实现）—— 在本机客户端更新之前侦测服务器资源热更。

一手来源（逆向 StellaSora_CN 1.13.0，详见 research/nova-hotupdate-findings-2026-07-23.md）：

  远端资源清单 = <serverURL>/meta/win.html      （ClientConfig.ServerResourceManifestURL）
  serverURL(CN) = https://nova-static.yostar.cn  （ClientConfig.VendorEnvData.serverURL）

  win.html 是【AES-128-CBC 加密的 protobuf】：
      key    = Encoding.Default.GetBytes(serverMetaKey)   # serverMetaKey：16B，从客户端 ClientConfig 提取，见下方外部读取
      IV     = 密文前 16 字节
      cipher = 密文第 16 字节起（PKCS7 padding）
      明文   = protobuf: repeated { 1:name, 2:md5, 3:代id(varint), 4:代令牌(32hex) }
  （算法从 HttpNetworkManager$$ParseServerInfo/AeadTool$$DecryptAesCBCInfo 反汇编还原。）

监控逻辑（无需鉴权/账号，纯只读）：
  1. HEAD win.html，比 ETag(=内容 MD5)。不变则跳过（连正文都不下）。
  2. 变了 → GET + 解密 + 解析 → 与【上一次 win.html 快照】按 (name,md5) diff。
  3. win.html 是"全代物理包总索引"，p_<补丁号>_<字母>. 是补丁变体（_u替换/_n纳入/_m该补丁清单），
     游戏自行解析基础↔变体；故正确基线是上次 win.html 快照，不是本机 ss_win.mani。

注意：win.html 不含真实字节大小（field3 是代 id 非大小），故本线只报"变了哪些包/多少个"，不报 GB。
bundle 下载 URL 尚未跑通（旧代已从 CDN 清除/疑签名），故本线只做检测+diff，不做自动下载。
"""
import hashlib
import io
import os
import re
import urllib.request

# key 只经 set_meta_key() 注入（插件配置字段 / /stella_novakey → 持久化）。
REGION_NOVA = {
    'cn': {'base': 'https://nova-static.yostar.cn', 'manifest': '/meta/win.html', 'key': None},
    'global': {'base': 'https://nova-static.stellasora.global', 'manifest': '/meta/win.html', 'key': None},
    'tw': {'base': 'https://nova-static.stargazer-games.com', 'manifest': '/meta/win.html', 'key': None},
    'jp': {'base': 'https://nova-static.stellasora.jp', 'manifest': '/meta/win.html', 'key': None},
    'kr': {'base': 'https://nova-static.stellasora.kr', 'manifest': '/meta/win.html', 'key': None},
}


def set_meta_key(region, key):
    """运行时注入某区服的 meta key（插件从 AstrBot 配置传入）。"""
    if isinstance(key, str):
        key = key.strip().encode('utf-8')
    if key and REGION_NOVA.get(region):
        REGION_NOVA[region]['key'] = key


def has_key(region):
    cfg = REGION_NOVA.get(region)
    return bool(cfg and cfg.get('key'))

_VARIANT = re.compile(r'^p_(\d+)_([a-z])\.(.+)$')   # p_<补丁号>_<字母>.<基础名>


# ───────────────────────── AES-128-CBC 解密（优先第三方库，否则纯 Python 兜底）─────────────────────────

def _aes_cbc_decrypt(key, iv, ct):
    try:
        from Crypto.Cipher import AES  # pycryptodome
        return AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return d.update(ct) + d.finalize()
    except ImportError:
        return _PurePyAES(key).cbc_decrypt(iv, ct)


def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xff
        if hi:
            a ^= 0x1b
        b >>= 1
    return p


def _build_sbox():
    p = q = 1
    sbox = [0] * 256
    while True:
        p = p ^ ((p << 1) & 0xff) ^ (0x1b if p & 0x80 else 0)
        q ^= q << 1; q ^= q << 2; q ^= q << 4; q &= 0xff
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x & 0xff) ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    inv = [0] * 256
    for i, v in enumerate(sbox):
        inv[v] = i
    return sbox, inv


def _build_aes_tables():
    """S-box、逆 S-box，以及解密用的 4 张 Td 大表（等价逆密码，按 32 位字查表）。"""
    sbox, inv = _build_sbox()
    td0 = [0] * 256
    td1 = [0] * 256
    td2 = [0] * 256
    td3 = [0] * 256
    for x in range(256):
        s = inv[x]
        t = (_gmul(s, 14) << 24) | (_gmul(s, 9) << 16) | (_gmul(s, 13) << 8) | _gmul(s, 11)
        td0[x] = t
        td1[x] = ((t >> 8) | (t << 24)) & 0xffffffff
        td2[x] = ((t >> 16) | (t << 16)) & 0xffffffff
        td3[x] = ((t >> 24) | (t << 8)) & 0xffffffff
    return sbox, inv, td0, td1, td2, td3


class _PurePyAES:
    """AES-128 纯 Python 解密（等价逆密码 + Td 表 + CBC），零依赖兜底。

    2MB 约数秒（有 pycryptodome/cryptography 时 nova 会优先用库，此实现仅无库时兜底）。
    """
    _SBOX, _INV_SBOX, _TD0, _TD1, _TD2, _TD3 = _build_aes_tables()
    _RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]

    def __init__(self, key):
        assert len(key) == 16, 'nova meta key 必须 16 字节 (AES-128)'
        self._dk = self._decrypt_key_schedule(key)

    def _decrypt_key_schedule(self, key):
        sbox = self._SBOX
        # 正向密钥扩展 → 44 个 32 位字
        w = [int.from_bytes(key[i:i + 4], 'big') for i in range(0, 16, 4)]
        for i in range(4, 44):
            t = w[i - 1]
            if i % 4 == 0:
                t = ((t << 8) | (t >> 24)) & 0xffffffff                     # RotWord
                t = ((sbox[(t >> 24) & 0xff] << 24) | (sbox[(t >> 16) & 0xff] << 16)
                     | (sbox[(t >> 8) & 0xff] << 8) | sbox[t & 0xff])       # SubWord
                t ^= self._RCON[i // 4 - 1] << 24
            w.append(w[i - 4] ^ t)
        # 逆序 round key（按 4 字一组）
        dk = list(w)
        i, j = 0, 40
        while i < j:
            dk[i], dk[j] = dk[j], dk[i]
            dk[i + 1], dk[j + 1] = dk[j + 1], dk[i + 1]
            dk[i + 2], dk[j + 2] = dk[j + 2], dk[i + 2]
            dk[i + 3], dk[j + 3] = dk[j + 3], dk[i + 3]
            i += 4
            j -= 4
        # 中间轮 round key 施加 InvMixColumns（Td0[sbox[b]] ... 的等价变换）
        td0, td1, td2, td3 = self._TD0, self._TD1, self._TD2, self._TD3
        for i in range(4, 40):
            x = dk[i]
            dk[i] = (td0[sbox[(x >> 24) & 0xff]] ^ td1[sbox[(x >> 16) & 0xff]]
                     ^ td2[sbox[(x >> 8) & 0xff]] ^ td3[sbox[x & 0xff]])
        return dk

    def _decrypt_block(self, blk):
        dk = self._dk
        td0, td1, td2, td3, isb = self._TD0, self._TD1, self._TD2, self._TD3, self._INV_SBOX
        s0 = int.from_bytes(blk[0:4], 'big') ^ dk[0]
        s1 = int.from_bytes(blk[4:8], 'big') ^ dk[1]
        s2 = int.from_bytes(blk[8:12], 'big') ^ dk[2]
        s3 = int.from_bytes(blk[12:16], 'big') ^ dk[3]
        for r in range(1, 10):
            k = r * 4
            t0 = td0[s0 >> 24] ^ td1[(s3 >> 16) & 0xff] ^ td2[(s2 >> 8) & 0xff] ^ td3[s1 & 0xff] ^ dk[k]
            t1 = td0[s1 >> 24] ^ td1[(s0 >> 16) & 0xff] ^ td2[(s3 >> 8) & 0xff] ^ td3[s2 & 0xff] ^ dk[k + 1]
            t2 = td0[s2 >> 24] ^ td1[(s1 >> 16) & 0xff] ^ td2[(s0 >> 8) & 0xff] ^ td3[s3 & 0xff] ^ dk[k + 2]
            t3 = td0[s3 >> 24] ^ td1[(s2 >> 16) & 0xff] ^ td2[(s1 >> 8) & 0xff] ^ td3[s0 & 0xff] ^ dk[k + 3]
            s0, s1, s2, s3 = t0, t1, t2, t3
        # 末轮：只有 InvSubBytes + InvShiftRows + AddRoundKey
        o0 = ((isb[s0 >> 24] << 24) | (isb[(s3 >> 16) & 0xff] << 16) | (isb[(s2 >> 8) & 0xff] << 8) | isb[s1 & 0xff]) ^ dk[40]
        o1 = ((isb[s1 >> 24] << 24) | (isb[(s0 >> 16) & 0xff] << 16) | (isb[(s3 >> 8) & 0xff] << 8) | isb[s2 & 0xff]) ^ dk[41]
        o2 = ((isb[s2 >> 24] << 24) | (isb[(s1 >> 16) & 0xff] << 16) | (isb[(s0 >> 8) & 0xff] << 8) | isb[s3 & 0xff]) ^ dk[42]
        o3 = ((isb[s3 >> 24] << 24) | (isb[(s2 >> 16) & 0xff] << 16) | (isb[(s1 >> 8) & 0xff] << 8) | isb[s0 & 0xff]) ^ dk[43]
        return (o0.to_bytes(4, 'big') + o1.to_bytes(4, 'big') + o2.to_bytes(4, 'big') + o3.to_bytes(4, 'big'))

    def cbc_decrypt(self, iv, ct):
        out = bytearray(len(ct))
        prev = iv
        for i in range(0, len(ct), 16):
            blk = ct[i:i + 16]
            dec = self._decrypt_block(blk)
            for j in range(16):
                out[i + j] = dec[j] ^ prev[j]
            prev = blk
        return bytes(out)


def decrypt_meta(blob, key):
    """把 win.html/serverlist.html 密文解成明文字节（去 PKCS7）。key 为 None 抛错。"""
    if not key:
        raise ValueError('未配置 nova meta key（用 /stella_novakey <服> <16字符key> 设置）')
    if len(blob) < 32 or (len(blob) - 16) % 16 != 0:
        raise ValueError('meta 密文长度异常：%d' % len(blob))
    iv, ct = blob[:16], blob[16:]
    pt = _aes_cbc_decrypt(key, iv, ct)
    pad = pt[-1] if pt else 0
    if 1 <= pad <= 16 and pt[-pad:] == bytes([pad]) * pad:
        pt = pt[:-pad]
    return pt


# ───────────────────────── protobuf 解析（自带极简 wire parser，零依赖）─────────────────────────

def _read_varint(b, i):
    shift = 0
    val = 0
    while True:
        c = b[i]
        i += 1
        val |= (c & 0x7f) << shift
        if not c & 0x80:
            return val, i
        shift += 7


def _iter_fields(b, i, end):
    while i < end:
        key, i = _read_varint(b, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _read_varint(b, i)
            yield fn, v
        elif wt == 2:
            ln, i = _read_varint(b, i)
            yield fn, b[i:i + ln]
            i += ln
        elif wt == 5:
            yield fn, b[i:i + 4]
            i += 4
        elif wt == 1:
            yield fn, b[i:i + 8]
            i += 8
        else:
            return


class NovaEntry:
    """win.html 里的一条资源记录。"""
    __slots__ = ('name', 'md5', 'gen_id', 'gen_token', 'patch', 'variant', 'base')

    def __init__(self, name, md5, gen_id, gen_token):
        self.name = name
        self.md5 = md5
        self.gen_id = gen_id        # field3：资源修订号（该条最后更新于哪个修订；全表最大=当前修订）
        self.gen_token = gen_token  # field4：代/版本令牌（32hex，同修订共享）
        m = _VARIANT.match(name)
        if m:
            self.patch = int(m.group(1))   # 补丁号
            self.variant = m.group(2)      # u=替换 / n=纳入 / m=补丁清单
            self.base = m.group(3)         # 去前缀的基础名
        else:
            self.patch = None
            self.variant = None
            self.base = name


class NovaManifest:
    """win.html 解密+解析后的完整清单。"""

    def __init__(self, entries=None):
        self.entries = entries or {}   # name -> NovaEntry

    def res_revision(self):
        """当前资源修订号 = 全表最大 gen_id。即游戏内显示的 <客户端版本>.<此值> 的末段
        （实证：游戏显示 1.13.0.126 时，win.html 的最大 gen_id 恰为 126，且 126 的条目正是该次热更内容）。"""
        revs = [e.gen_id for e in self.entries.values() if e.gen_id]
        return max(revs) if revs else 0

    def fingerprint(self):
        """对 (name,md5) 排序求哈希，作为整份清单的轻量指纹。"""
        h = hashlib.sha256()
        for name in sorted(self.entries):
            h.update(name.encode('utf-8'))
            h.update(b'|')
            h.update((self.entries[name].md5 or '').encode('utf-8'))
            h.update(b'\n')
        return h.hexdigest()


def parse_manifest(plaintext):
    m = NovaManifest()
    for fn, val in _iter_fields(plaintext, 0, len(plaintext)):
        if fn != 1 or not isinstance(val, (bytes, bytearray)):
            continue
        rec = {}
        for cf, cv in _iter_fields(val, 0, len(val)):
            rec[cf] = cv
        name = _s(rec.get(1))
        if not name:
            continue
        m.entries[name] = NovaEntry(name, _s(rec.get(2)),
                                    rec.get(3) if isinstance(rec.get(3), int) else 0,
                                    _s(rec.get(4)))
    return m


def _s(v):
    if isinstance(v, (bytes, bytearray)):
        return v.decode('utf-8', 'replace')
    return v if isinstance(v, str) else ''


# ───────────────────────── HTTP（HEAD 探测 + GET 拉取）─────────────────────────

def _req(url):
    return urllib.request.Request(url, headers={'User-Agent': 'BestHTTP'})


def _fingerprint(h):
    # 内容变化信号，跨 CDN 且 ranged/full 一致：优先 crc64（OSS 全响应都带）；再 ETag/MD5/Last-Modified 兜底。
    return (h.get('x-oss-hash-crc64ecma')
            or (h.get('ETag') or '').strip('"')
            or h.get('Content-MD5')
            or h.get('Last-Modified') or '')


def head_manifest(region_or_url, timeout=20):
    """轻量取内容指纹：用 Range: bytes=0-0 的 GET（只下 1 字节 + 响应头）。
    比 HEAD 通用——JP 走 Cloudflare 拦 HEAD，但接受 ranged GET。"""
    url = _manifest_url(region_or_url)
    req = urllib.request.Request(url, headers={'User-Agent': 'BestHTTP', 'Range': 'bytes=0-0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        h = r.headers
        r.read()
        cr = h.get('Content-Range') or ''
        total = _int(cr.split('/')[-1]) if '/' in cr else _int(h.get('Content-Length'))
        return {
            'url': url,
            'fingerprint': _fingerprint(h),
            'last_modified': h.get('Last-Modified'),
            'length': total,
            'crc64': h.get('x-oss-hash-crc64ecma'),
        }


def get_manifest(region_or_url, timeout=60):
    """GET + 解密 + 解析 win.html，返回 (NovaManifest, 明文字节, fingerprint)。"""
    url = _manifest_url(region_or_url)
    key = _key_for(region_or_url)
    with urllib.request.urlopen(_req(url), timeout=timeout) as r:
        blob = r.read()
        fp = _fingerprint(r.headers)
    plaintext = decrypt_meta(blob, key)
    return parse_manifest(plaintext), plaintext, fp


def _manifest_url(region_or_url):
    if region_or_url.startswith('http'):
        return region_or_url
    cfg = REGION_NOVA.get(region_or_url)
    if not cfg:
        raise ValueError('未配置区服 nova 资源根：%s（已支持 cn/tw/global/jp/kr）' % region_or_url)
    return cfg['base'] + cfg['manifest']


def _key_for(region_or_url):
    cfg = REGION_NOVA.get(region_or_url)
    return cfg['key'] if cfg else None


# ───────────────────────── diff：相邻两份 win.html 快照 ─────────────────────────

def diff_manifests(old, new):
    """按 (name,md5) 比两份 NovaManifest。返回 added/changed/removed + 按补丁/变体归类。"""
    oe, ne = old.entries, new.entries
    added = [ne[n] for n in ne if n not in oe]
    removed = [oe[n] for n in oe if n not in ne]
    changed = [ne[n] for n in ne if n in oe and ne[n].md5 != oe[n].md5]

    # 按"补丁号"归类新增/变更（这才是一次热更的真实结构）
    patches = {}
    for e in added + changed:
        if e.patch is None:
            continue
        p = patches.setdefault(e.patch, {'u': 0, 'n': 0, 'm': 0, 'other': 0})
        p[e.variant if e.variant in ('u', 'n', 'm') else 'other'] += 1
    base_added = [e for e in added if e.patch is None]
    base_changed = [e for e in changed if e.patch is None]

    return {
        'added': added, 'removed': removed, 'changed': changed,
        'patches': patches,                 # {补丁号: {u,n,m,other}}
        'base_added': base_added,           # 无前缀的真·新增基础包
        'base_changed': base_changed,       # 无前缀基础包内容变更
        'changed_count': len(added) + len(changed) + len(removed),
        'res_rev': (old.res_revision(), new.res_revision()),   # 资源修订号 旧→新（= 游戏内 x.y.z.<此值>）
    }


def format_diff(d, title, top=30):
    L = ['=' * 64, title, '=' * 64]
    orev, nrev = d.get('res_rev', (0, 0))
    if orev != nrev:
        L.append('资源修订号：%s → %s（= 游戏内版本末段 .%s）' % (orev, nrev, nrev))
    L.append('清单变更 %d 项（新增 %d / 变更 %d / 移除 %d）'
             % (d['changed_count'], len(d['added']), len(d['changed']), len(d['removed'])))
    if d['patches']:
        L.append('')
        L.append('按补丁归类（p_<补丁号>_<字母>：u=替换 n=纳入 m=清单）：')
        for p in sorted(d['patches']):
            c = d['patches'][p]
            L.append('  补丁 p_%-2d：替换 %d / 纳入 %d / 清单 %d%s'
                     % (p, c['u'], c['n'], c['m'],
                        ('' if not c['other'] else ' / 其他 %d' % c['other'])))
    if d['base_added'] or d['base_changed']:
        L.append('')
        L.append('基础包（无前缀）：新增 %d / 变更 %d'
                 % (len(d['base_added']), len(d['base_changed'])))
        for e in (d['base_changed'] + d['base_added'])[:top]:
            L.append('  %s  %s' % (e.name, (e.md5 or '')[:12]))
    return '\n'.join(L)


def summarize(d):
    """给机器人的一行式摘要。无变更返回 ''。"""
    if d['changed_count'] == 0:
        return ''
    parts = []
    if d['patches']:
        seg = '、'.join('p_%d(替换%d/纳入%d)' % (p, d['patches'][p]['u'], d['patches'][p]['n'])
                       for p in sorted(d['patches']))
        parts.append('补丁 ' + seg)
    if d['base_changed']:
        parts.append('基础包变更 %d' % len(d['base_changed']))
    if d['base_added']:
        parts.append('基础包新增 %d' % len(d['base_added']))
    if d['removed']:
        parts.append('移除 %d' % len(d['removed']))
    return '；'.join(parts) if parts else ('清单变更 %d 项' % d['changed_count'])


# ───────────────────────── 快照存取 ─────────────────────────

def save_snapshot(snapdir, region, plaintext):
    os.makedirs(snapdir, exist_ok=True)
    path = os.path.join(snapdir, 'nova_%s.pb' % region)
    io.open(path, 'wb').write(plaintext)
    return path


def load_snapshot(snapdir, region):
    path = os.path.join(snapdir, 'nova_%s.pb' % region)
    if not os.path.isfile(path):
        return None
    return parse_manifest(io.open(path, 'rb').read())


def _int(v):
    try:
        return int(str(v).strip())
    except (ValueError, TypeError):
        return 0
