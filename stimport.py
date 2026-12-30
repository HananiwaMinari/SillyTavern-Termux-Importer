#!/data/data/com.termux/files/usr/bin/python
# SPDX-License-Identifier: AGPL-3.0-only
"""Import mixed SillyTavern files in Termux. No server access or plug-in required."""
import argparse
import base64
import binascii
from collections import Counter, defaultdict
import ctypes
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tempfile
import time
import unicodedata
import uuid
import zlib

VERSION = '1.2.0'
HOME = Path.home()
ROOT = HOME / 'SillyTavern'
if not ROOT.exists() and (HOME / 'sillytavern').is_dir():
    ROOT = HOME / 'sillytavern'
DATA = ROOT / 'data' / 'default-user'
DOWNLOADS = HOME / 'storage' / 'downloads'
STATE = HOME / '.local' / 'share' / 'stimport'
INBOX = 'STImport'
FOLDERS = {'角色卡': 'characters', '预设': 'OpenAI Settings', '世界书': 'worlds'}
PNG = b'\x89PNG\r\n\x1a\n'
CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
FORBIDDEN = re.compile(r'[/\\?<>:*|"]')
RESERVED = re.compile(r'^(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?$', re.I)
DANGEROUS = {'__proto__', 'prototype', 'constructor'}
MAX_FILE = 500 * 1024 * 1024
CARD_SPECS = ('chara_card_v2', 'chara_card_v3')
TEXT_FIELDS = ('description', 'personality', 'scenario', 'first_mes', 'mes_example')


class Skip(Exception):
    """The file is unsuitable or was already imported."""


def clean(text):
    return CONTROL.sub('', str(text))


def norm(text):
    return unicodedata.normalize('NFC', text).casefold()


def stem(text):
    text = FORBIDDEN.sub('', clean(text)).strip().rstrip('. ').lstrip('. ')
    if not text or text.lower() in DANGEROUS or RESERVED.fullmatch(text):
        raise Skip('文件名无效，请先改名')
    return text.encode('utf-8')[:235].decode('utf-8', 'ignore').rstrip('. ')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reject_constant(_):
    raise ValueError('invalid JSON number')


def parse(data):
    return json.loads(data.decode('utf-8-sig'), parse_constant=reject_constant)


def encode(data, canonical=False):
    return json.dumps(data, sort_keys=canonical, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def obj_hash(value):
    return sha(encode(value, True))


def stamp(s):
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def read_source(source, before):
    if before.st_size <= 0 or before.st_size > MAX_FILE:
        raise Skip('空文件或超过 500 MiB')
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        if stamp(os.fstat(fd)) != stamp(before):
            raise Skip('文件正在变化，复制完成后再运行')
        data = f.read(before.st_size + 1)
        if len(data) != before.st_size or stamp(os.fstat(fd)) != stamp(before):
            raise Skip('文件正在变化，复制完成后再运行')
    return data


def json_card(obj):
    """Validate an explicit card or a recognizable legacy export before conversion."""
    tagged = 'spec' in obj
    if tagged:
        if obj['spec'] not in CARD_SPECS or not isinstance(obj.get('data'), dict):
            raise Skip('不支持的角色卡版本或缺少 data')
        data = dict(obj['data'])
    elif 'char_name' in obj:
        if 'name' in obj or 'data' in obj or not ('char_persona' in obj or 'char_greeting' in obj):
            raise Skip('旧版角色字段不完整或相互冲突')
        data = dict(obj)
        for old, new in (('char_name', 'name'), ('char_persona', 'description'),
                         ('char_greeting', 'first_mes'), ('world_scenario', 'scenario'),
                         ('example_dialogue', 'mes_example')):
            if old in data:
                if new in data and data[new] != data[old]:
                    raise Skip('两种角色格式的字段冲突')
                data[new] = data.pop(old)
    else:
        # A generic name and description are common in unrelated configuration files.
        if ('data' in obj or not ('first_mes' in obj or 'mes_example' in obj
                                 or {'description', 'personality', 'scenario'} <= obj.keys())):
            raise Skip('缺少可识别的角色卡字段')
        data = dict(obj)
    if (data.keys() & DANGEROUS or not isinstance(data.get('name'), str)
            or not data['name'].strip()):
        raise Skip('角色卡缺少有效名称或包含不安全的字段')
    if not any(k in data for k in TEXT_FIELDS) or any(
            not isinstance(data[k], str) for k in TEXT_FIELDS if k in data):
        raise Skip('缺少角色资料或角色文本格式错误')
    if not isinstance(data.get('extensions', {}), dict):
        raise Skip('角色卡 extensions 格式错误')
    if not tagged:
        if not any(data.get(key, '').strip() for key in TEXT_FIELDS):
            raise Skip('旧版角色卡没有可用的角色文本')
        for key in ('chat', 'avatar', 'create_date', 'date_added', 'fav', 'json_data'):
            data.pop(key, None)
        if isinstance(data.get('tags'), str):
            data['tags'] = [v.strip() for v in data['tags'].split(',') if v.strip()]
    for key in (*TEXT_FIELDS, 'creator', 'character_version', 'system_prompt',
                'post_history_instructions'):
        data.setdefault(key, '')
    data.setdefault('creator_notes', data.get('creatorcomment', ''))
    data.setdefault('alternate_greetings', [])
    data.setdefault('tags', [])
    if isinstance(data.get('character_book'), dict):
        data['character_book'] = dict(data['character_book'])
        data['character_book'].setdefault('extensions', {})
    for key in ('tags', 'alternate_greetings'):
        if not isinstance(data[key], list) or not all(isinstance(x, str) for x in data[key]):
            raise Skip('角色卡标签或开场白格式错误')
    ext = dict(data.get('extensions', {}))
    if not tagged:
        for key in ('talkativeness', 'world'):
            if key in data:
                ext.setdefault(key, data[key])
    ext['fav'] = False
    data['extensions'] = ext
    result = dict(obj) if tagged else {}
    result.pop('json_data', None)
    result.pop('chat', None)
    result.update(data=data, avatar='none', fav=False)
    for key in ('name', *TEXT_FIELDS, 'tags'):
        result[key] = data[key]
    return result


def json_kind(obj):
    if not isinstance(obj, dict):
        raise Skip('JSON 顶层应为对象')
    if obj.keys() & DANGEROUS or obj.keys() & {'oai_settings', 'power_user', 'extension_settings'}:
        raise Skip('配置文件或不支持的 JSON')
    book = 'entries' in obj
    prompts, order = obj.get('prompts'), obj.get('prompt_order')
    preset = 'prompts' in obj or 'prompt_order' in obj
    card = (obj.get('spec') in CARD_SPECS or 'char_name' in obj or 'first_mes' in obj
            or 'mes_example' in obj or {'name', 'description', 'personality', 'scenario'} <= obj.keys())
    if sum((book, preset, card)) > 1:
        raise Skip('混合了不同类型的字段，需手动确认')
    if card:
        return '角色卡'
    if book:
        entries = obj['entries']
        if (isinstance(entries, dict) and entries and all(
                isinstance(e, dict) and isinstance(e.get('content'), str)
                and isinstance(e.get('key'), list) and 'uid' in e
                for e in entries.values())):
            return '世界书'
        raise Skip('世界书为空或不是酒馆原生 entries 对象格式')
    if (isinstance(prompts, list) and isinstance(order, list)
            and all(isinstance(p, dict) and isinstance(p.get('identifier'), str) for p in prompts)
            and all(isinstance(p, dict) and isinstance(p.get('order'), list) for p in order)
            and (prompts or any(k in obj for k in ('openai_max_context', 'new_chat_prompt', 'wi_format')))):
        return '预设'
    raise Skip('未识别的 JSON，保留原件')


def chunks(raw):
    if not raw.startswith(PNG):
        raise Skip('不是 PNG 文件')
    pos = 8
    view = memoryview(raw)
    seen_image = False
    while pos + 12 <= len(raw):
        length, typ = struct.unpack_from('>I4s', raw, pos)
        end = pos + 12 + length
        if end > len(raw) or (pos == 8 and (typ != b'IHDR' or length != 13)):
            raise Skip('PNG 不完整')
        if zlib.crc32(view[pos+4:end-4]) != struct.unpack_from('>I', raw, end-4)[0]:
            raise Skip('PNG 校验失败，检查文件是否完整')
        data = view[pos+8:end-4]
        if typ == b'IDAT' and length:
            seen_image = True
        yield typ, data, pos, end
        if typ == b'IEND' and seen_image and length == 0:
            return
        pos = end
    raise Skip('PNG 缺少图片数据或结束标记')


def extract_card(raw):
    meta = {}
    image = hashlib.sha256()
    for typ, data, left, right in chunks(raw):
        if typ in (b'IDAT', b'IHDR', b'tRNS', b'PLTE', b'acTL', b'fcTL', b'fdAT'):
            if typ != b'IDAT':
                image.update(typ)
            image.update(data)
        if typ != b'tEXt':
            continue
        key = bytes(data[:6]).lower().partition(b'\0')[0]
        if key not in (b'ccv3', b'chara') or bytes(data[len(key):len(key)+1]) != b'\0':
            continue
        if key in meta:
            raise Skip('同一 PNG 里有多段同版资料，需手动确认')
        b64 = bytes(data[len(key)+1:]).translate(None, b' \r\n\t')
        doc = parse(base64.b64decode(b64 + b'=' * (-len(b64) % 4), validate=True))
        if not isinstance(doc, dict):
            raise Skip('PNG 中的角色资料格式无效')
        meta[key] = (left, right, doc)
    if not meta:
        raise Skip('普通图片，没有 chara 或 ccv3 角色资料')
    doc = meta[b'ccv3' if b'ccv3' in meta else b'chara'][2]
    body = doc.get('data', doc) if 'spec' in doc else doc
    if not isinstance(body, dict) or not isinstance(body.get('name'), str) or not body['name'].strip():
        raise Skip('缺少有效的角色名称')
    if not any(isinstance(body.get(k), str) for k in ('description', 'first_mes', 'personality', 'scenario')):
        raise Skip('缺少角色资料，需手动确认')
    if doc.get('spec') and not isinstance(doc.get('data'), dict):
        raise Skip('角色卡缺少 data')
    # Ignore only fields managed by SillyTavern, never merge on a title alone.
    ident = {k: v for k, v in body.items() if k not in ('fav', 'chat', 'avatar', 'create_date', 'date_added')}
    ext = ident.get('extensions')
    if isinstance(ext, dict):
        ident['extensions'] = {k: v for k, v in ext.items() if k != 'fav'}
        if not ident['extensions']:
            ident.pop('extensions')
    return body['name'], image.hexdigest() + ':' + obj_hash(ident), meta


def metadata_chunk(key, doc):
    chunk = b'tEXt' + key + b'\0' + base64.b64encode(encode(doc))
    return struct.pack('>I', len(chunk) - 4) + chunk + struct.pack('>I', zlib.crc32(chunk))


def avatar_template():
    """Use only the local default avatar. Ignore paths and URLs in imported data."""
    path = DATA.parent.parent / 'public' / 'img' / 'ai4.png'
    if not regular(path):
        raise Skip('找不到酒馆默认头像 public/img/ai4.png，已保留 JSON 原件')
    raw = read_source(path, path.lstat())
    head = bytearray(PNG)
    for typ, data, left, right in chunks(raw):
        if typ == b'IEND':
            if len(data):
                raise Skip('默认头像结束标记损坏')
            tail = raw[left:right]
            continue
        if (typ in (b'tEXt', b'iTXt', b'zTXt') and
                bytes(data[:6]).lower().partition(b'\0')[0] in (b'ccv3', b'chara')):
            continue
        head.extend(raw[left:right])
    return bytes(head), tail


def card_png(doc, template, created):
    head, tail = template
    v2 = dict(doc, spec='chara_card_v2', spec_version='2.0', create_date=created)
    v3 = dict(doc, spec='chara_card_v3', spec_version='3.0', create_date=created)
    return b''.join((head, metadata_chunk(b'chara', v2), metadata_chunk(b'ccv3', v3), tail))


def new_card(raw, meta, created):
    # Only the import copy gets a new date. Both metadata versions retain their own payload.
    out = bytearray()
    last = 0
    for key, (left, right, doc) in sorted(meta.items(), key=lambda kv: kv[1][0]):
        doc.pop('chat', None)
        doc['fav'] = False
        doc['create_date'] = created
        if isinstance(doc.get('data'), dict):
            ext = doc['data'].get('extensions')
            if isinstance(ext, dict):
                ext['fav'] = False
        out.extend(memoryview(raw)[last:left])
        out.extend(metadata_chunk(key, doc))
        last = right
    out.extend(memoryview(raw)[last:])
    return out


def publish(path, data):
    # Android Python omits os.link. Publish in the same directory without replacing a file.
    fd, tmp = tempfile.mkstemp(prefix='.stimport-', suffix='.part', dir=path.parent)
    pending = True
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        libc = ctypes.CDLL(None, use_errno=True)
        if hasattr(libc, 'renameat2'):
            at_fdcwd, no_replace = -100, 1
            move = libc.renameat2
            move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            move.restype = ctypes.c_int
            if move(at_fdcwd, os.fsencode(tmp), at_fdcwd, os.fsencode(path), no_replace) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), str(path))
            pending = False
        elif hasattr(os, 'link'):
            os.link(tmp, path, follow_symlinks=False)
        else:
            raise RuntimeError('系统不支持防覆盖写入，已保留原件')
    finally:
        if pending:
            os.unlink(tmp)


def regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def records():
    path = STATE / 'imports.jsonl'
    if not regular(path):
        return
    with path.open('rb') as f:
        for line in f:
            try:
                x = json.loads(line)
                if (x['kind'] in FOLDERS and Path(x['file']).name == x['file']
                        and all(k in x for k in ('run', 'source', 'stamp', 'sha256', 'identity', 'name', 'when'))):
                    yield x
            except (ValueError, KeyError, TypeError):
                continue


def remember(rec):
    fd = os.open(STATE / 'imports.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'ab') as f:
        f.write(encode(rec) + b'\n')
        f.flush()
        os.fsync(f.fileno())


def last_batch():
    last = []
    for row in records():
        if last and last[0]['run'] != row['run']:
            last.clear()
        last.append(row)
    if not last:
        print('还没有成功导入的记录。')
        return
    print('上次成功导入', len(last), '个文件  ', last[-1]['when'])
    for row in reversed(last):
        print(clean(f"[{row['kind']}] {row['name']}   →   {row['file']}"))

# Only prepare this exact release's existing cache type. Never modify the list index.
CACHE_FILES = {
    'src/endpoints/characters.js': '2d0833bfec62d38b9ad113d888b26b4d74bc4c66559acdfbf143df7ebfd0e30d',
    'src/character-card-parser.js': 'b74541cd54bb3fe3ab39b3e040f6dba824b263ed9344e4dcf98363e4e148e07c',
    'node_modules/node-persist/src/local-storage.js': '3021336e6c040481ad46ef278e6f2c81ef29702eb52f11fea01dec10f7bc0260',
}


def cache_path():
    root = DATA.parent.parent
    store = DATA.parent / '_cache' / 'characters'
    try:
        if not store.is_dir() or store.resolve() != root.resolve() / 'data/_cache/characters':
            return None
        if not all(sha((root / f).read_bytes()) == expected for f, expected in CACHE_FILES.items()):
            return None
        config = (root / 'config.yaml').read_text(encoding='utf-8')
        if not re.search(r'(?m)^dataRoot:[ \t]*\./data[ \t]*$', config):
            return None
        if not re.search(r'(?m)^  useDiskCache:[ \t]*true[ \t]*$', config):
            return None
        return store
    except (OSError, UnicodeError):
        return None


def cache_record(dest, st, meta):
    # The same path and fractional milliseconds as getCacheKey + fs.statSync in Node.js.
    sec, ns = divmod(st.st_mtime_ns, 1_000_000_000)
    ms = str(sec * 1000 + ns / 1_000_000).removesuffix('.0')
    key = 'data/default-user/characters/' + dest.name + '-' + ms
    # SillyTavern prefers the ccv3 record when both metadata formats are present.
    body = meta[b'ccv3' if b'ccv3' in meta else b'chara'][2]
    text = encode(body).decode('utf-8')
    return sha(key.encode('utf-8')), encode({'key': key, 'value': text})


def prepare_cache(store, dest, entry, meta):
    if store is None:
        return False
    try:
        before = dest.lstat()
        if not stat.S_ISREG(before.st_mode) or sha(dest.read_bytes()) != entry['saved_sha256']:
            return False
        filename, body = cache_record(dest, before, meta)
        if stamp(dest.lstat()) != stamp(before):
            return False
        target = store / filename
        try:
            publish(target, body)
        except FileExistsError:
            # The normal server may have indexed this card at the same time.
            return regular(target) and target.read_bytes() == body
        return True
    except (OSError, ValueError, RuntimeError, OverflowError, RecursionError):
        return False


def index_names():
    """Use only current shallow names to find renamed cards without re-reading the library."""
    result = defaultdict(list)
    directory = DATA / 'characters'
    schema = b'st-1.20.1-shallow-v1\0' + str(directory.resolve()).encode()
    index = HOME / '.cache' / 'st-fast' / (sha(schema) + '.json')
    try:
        header, raw = index.read_bytes().split(b'\n', 1)
        if header.decode() != sha(raw):
            return result
        for filename, entry in parse(raw):
            if isinstance(filename, str) and filename.endswith('.png') and Path(filename).name == filename:
                result[norm(entry['row']['name'])].append(filename)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        pass
    return result


def newest():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class Importer:
    def __init__(self, preview):
        self.preview = preview
        self.run = uuid.uuid4().hex
        self.history = {}
        self.by_file = {}
        self.identities = {}
        self.cached = {}
        self.avatar = None
        self.names = index_names()
        self.store = None if preview else cache_path()
        self.dirs = {k: DATA / sub for k, sub in FOLDERS.items()}
        self.known = {}
        self.numbered = defaultdict(list)
        self.sizes = defaultdict(list)
        self.counts = Counter()
        for kind, directory in self.dirs.items():
            if directory.is_symlink() or not directory.is_dir() or directory.resolve().parent != DATA.resolve():
                raise RuntimeError('找不到原有酒馆目录，已停止：' + str(directory))
            self.known[kind] = {}
            with os.scandir(directory) as files:
                for f in files:
                    self.known[kind][norm(f.name)] = f.name
                    if f.is_file(follow_symlinks=False):
                        # Find numbered copies even without an import log or a list index.
                        base, suffix = os.path.splitext(f.name)
                        if kind == '角色卡' and suffix.lower() == '.png':
                            unnumbered = base.rstrip('0123456789')
                        elif kind != '角色卡' and suffix.lower() == '.json':
                            unnumbered = re.sub(r' \([0-9]+\)$', '', base)
                        else:
                            continue
                        if unnumbered != base:
                            self.numbered[kind, norm(unnumbered)].append(f.name)
                        try:
                            self.sizes[kind, f.stat(follow_symlinks=False).st_size].append(f.name)
                        except FileNotFoundError:
                            continue
        self.reserved = set()
        for sub in ('chats', 'thumbnails/avatar'):
            path = DATA / sub
            if path.is_dir():
                for x in os.listdir(path):
                    self.reserved.add(norm(x if sub == 'chats' else Path(x).stem))
        for item in records():
            if regular(self.dirs[item['kind']] / item['file']):
                self.register(item)

    def register(self, item):
        self.history[item['sha256']] = item
        self.by_file[item['source']] = item
        self.identities[item['kind'], item['identity']] = item['file']
        self.known[item['kind']][norm(item['file'])] = item['file']

    def equal_existing(self, kind, title, base, source, identity, size):
        if (kind, identity) in self.identities:
            return self.identities[kind, identity]
        names = set(self.sizes[kind, size])
        names.update(self.numbered[kind, norm(Path(base).stem)])
        if kind == '角色卡':
            names.update(self.names.get(norm(title), ()))
        for filename in (source.name, base):
            candidate = self.known[kind].get(norm(filename))
            if candidate:
                names.add(candidate)
        for filename in names:
            key = kind, filename
            dest = self.dirs[kind] / filename
            if key not in self.cached:
                try:
                    if not regular(dest) or dest.stat().st_size > MAX_FILE:
                        continue
                    raw = dest.read_bytes()
                    self.cached[key] = extract_card(raw)[1] if kind == '角色卡' else obj_hash(parse(raw))
                except (OSError, ValueError, OverflowError, Skip, RecursionError):
                    self.cached[key] = None
            if self.cached.get(key) == identity:
                return filename
        return None

    def available(self, kind, base, ext):
        for i in range(10000):
            name = base if i == 0 else f'{base}{i}' if kind == '角色卡' else f'{base} ({i+1})'
            if kind == '角色卡' and norm(name) in self.reserved:
                continue
            filename = name + ext
            if norm(filename) not in self.known[kind] and not os.path.lexists(self.dirs[kind] / filename):
                return filename
        raise Skip('同名文件过多')

    def process(self, path):
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode):
            raise Skip('只读取普通文件')
        ext = path.suffix.lower()
        if ext not in ('.png', '.json'):
            raise Skip('仅支持 PNG / JSON 角色卡、聊天补全预设和世界书 JSON')
        old = self.by_file.get(path.name)
        if old and old['stamp'] == stamp(s):
            self.counts['已处理'] += 1
            return
        raw = read_source(path, s)
        digest = sha(raw)
        if digest in self.history:
            raise Skip('已导入 ' + self.history[digest]['file'])
        date = newest()
        if ext == '.json':
            document = parse(raw)
            kind = json_kind(document)
        else:
            kind = '角色卡'
        converted = kind == '角色卡' and ext == '.json'
        if converted:
            doc = json_card(document)
            if self.avatar is None:
                self.avatar = avatar_template()
            raw = card_png(doc, self.avatar, date)
            if len(raw) > MAX_FILE:
                raise Skip('转换后的角色卡超过 500 MiB')
            ext = '.png'
        if kind == '角色卡':
            title, identity, meta = extract_card(raw)
            name = stem(title)
        else:
            identity = obj_hash(document)
            name = stem(path.stem)
            title = name
        existing = self.equal_existing(kind, title, name + ext, path, identity, len(raw))
        if existing:
            raise Skip('内容已存在 ' + existing)
        filename = self.available(kind, name, ext)
        entry = {'run': self.run, 'when': date, 'source': path.name, 'stamp': stamp(s),
                 'sha256': digest, 'identity': identity, 'kind': kind,
                 'file': filename, 'name': title}
        if not self.preview:
            if kind == '角色卡':
                output = raw if converted else new_card(raw, meta, date)
                if converted:
                    verified = (title == doc['data']['name'] and
                                all(part[2]['data'] == doc['data'] for part in meta.values()))
                else:
                    verified = extract_card(output)[:2] == (title, identity)
                if not verified:
                    raise Skip('导入副本校验不一致')
            else:
                output = raw.removeprefix(b'\xef\xbb\xbf')
            entry['saved_sha256'] = sha(output)
            if stamp(path.lstat()) != stamp(s):
                raise Skip('源文件刚刚发生变化，请稍后再运行')
            dest = self.dirs[kind] / filename
            publish(dest, output)
            try:
                remember(entry)
            except OSError as exc:
                print(clean(f'注意，{filename} 已写入，但导入记录未保存：{exc}'))
                self.counts['错误'] += 1
        if not self.preview and kind == '角色卡' and prepare_cache(self.store, dest, entry, meta):
            self.counts['已缓存'] += 1
        self.register(entry)
        self.counts[kind] += 1
        print(clean(f'[{kind}] {path.name} → {filename}'), flush=True)

    def batch(self, sources):
        for p in sources:
            try:
                self.process(p)
            except Skip as exc:
                self.counts['跳过'] += 1
                print(clean(f'[跳过] {p.name} · {exc}'), flush=True)
            except (UnicodeError, ValueError, binascii.Error, RecursionError, OverflowError, struct.error):
                self.counts['跳过'] += 1
                print(clean(f'[跳过] {p.name} · 数据格式不完整或不受支持'), flush=True)
            except (OSError, RuntimeError) as exc:
                self.counts['错误'] += 1
                print(clean(f'[未完成] {p.name} · {exc}'), flush=True)
        label = '预览，未写入' if self.preview else '导入完成'
        print(label, '  '.join(f'{k} {self.counts[k]}' for k in (*FOLDERS, '已处理', '跳过', '错误')))
        if not self.preview and sum(self.counts[k] for k in FOLDERS):
            if self.counts['角色卡']:
                print(f"新卡读取缓存 {self.counts['已缓存']}/{self.counts['角色卡']}。其余由酒馆在刷新时生成。")
            print('原件已保留。刷新酒馆，清空搜索和筛选，按「最新」排列。上批清单用 stimport --last 查看。')
        elif not sources:
            print('文件夹里没有待导入的文件。')
        return 1 if self.counts['错误'] else 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='stimport', description=(
        '批量导入 PNG / JSON 角色卡、聊天补全预设和世界书。保留原件，不覆盖已有文件。'))
    parser.add_argument('folder', nargs='?', help='Download 里的单个文件夹名，默认 STImport')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('-n', '--preview', '--dry-run', action='store_true', help='只预览分类和重名结果')
    actions.add_argument('--last', action='store_true', help='查看上一次成功导入的清单')
    parser.add_argument('--version', action='version', version='stimport ' + VERSION)
    options = parser.parse_args()
    if options.last:
        last_batch()
        return 0
    folder = options.folder or INBOX
    if Path(folder).name != folder or folder.startswith('.') or not folder.strip():
        raise RuntimeError('请只输入 Download 下的一个文件夹名，例如 stimport "新卡"')
    directory = DOWNLOADS / folder
    if directory.is_symlink():
        raise RuntimeError('不能使用指向其他位置的链接')
    if not options.folder and not options.preview:
        directory.mkdir(exist_ok=True)
    if options.preview and not directory.exists() and DOWNLOADS.is_dir():
        print('预览，未写入。请先在 Download 下创建文件夹 ' + clean(folder))
        return 0
    if directory.resolve(strict=True).parent != DOWNLOADS.resolve(strict=True):
        raise RuntimeError('请使用 Download 下的独立文件夹')
    print('本次来源  Download/' + clean(folder), flush=True)
    paths = [f for f in directory.iterdir() if not f.name.startswith('.') and not f.is_dir()]
    paths.sort(key=lambda p: (p.lstat().st_mtime_ns, p.name))
    if not paths:
        print('文件夹里没有待导入的文件。放入 PNG 和 JSON 后再执行 stimport。')
        return 0
    if options.preview:
        return Importer(True).batch(paths)
    STATE.mkdir(mode=0o700, exist_ok=True, parents=True)
    fd = os.open(STATE / 'import.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('另一个 stimport 正在运行，请等它结束。')
        return Importer(False).batch(paths)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit('已中止。完成的文件已保留，可再次运行继续。')
    except PermissionError as exc:
        sys.exit('没有读写权限。请在手机 Termux 确认存储权限和下载目录。' + clean(exc))
    except (OSError, RuntimeError) as exc:
        sys.exit('无法继续。' + clean(exc))
