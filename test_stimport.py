# SPDX-License-Identifier: AGPL-3.0-only
"""Run with python -B -m unittest -v on Termux or Linux. Only temporary data is used."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import stimport as st


def chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def png(doc=None, pixel=0):
    head = chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 0, 0, 0, 0))
    image = chunk(b'IDAT', zlib.compress(bytes([0, pixel])))
    text = b'' if doc is None else chunk(b'tEXt', b'chara\0' + base64.b64encode(st.encode(doc)))
    return st.PNG + head + image + text + chunk(b'IEND', b'')


def card(name='Example', content='first'):
    return {'spec': 'chara_card_v2', 'spec_version': '2.0',
            'data': {'name': name, 'description': 'Test', 'first_mes': 'Hello',
                     'character_book': {'entries': [{'content': content, 'keys': ['a']}],
                                        'extensions': {}},
                     'extensions': {'example': {'items': [1, 2]}, 'fav': True},
                     'alternate_greetings': ['Hi', 'Hello'], 'tags': ['Test']}}


BOOK = {'entries': {'0': {'uid': 0, 'key': ['x'], 'content': 'text'}}}
PRESET = {'prompts': [{'identifier': 'main'}], 'prompt_order': [{'order': []}]}


class ImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        root = self.home / 'SillyTavern'
        data = root / 'data' / 'default-user'
        downloads = self.home / 'storage' / 'downloads'
        overrides = patch.multiple(st, HOME=self.home, ROOT=root, DATA=data,
                                   DOWNLOADS=downloads, STATE=self.home / '.local/share/stimport')
        overrides.start()
        self.addCleanup(overrides.stop)
        self.inbox = downloads / 'STImport'
        self.cards = data / 'characters'
        self.avatar = root / 'public/img/ai4.png'
        self.avatar.parent.mkdir(parents=True)
        self.avatar.write_bytes(png())
        self.inbox.mkdir(parents=True)
        for folder in st.FOLDERS.values():
            (data / folder).mkdir(parents=True)

    def put(self, name, obj):
        path = self.inbox / name
        path.write_bytes(obj if isinstance(obj, bytes) else st.encode(obj))
        return path

    def run_batch(self, preview=False):
        if not preview:
            st.STATE.mkdir(parents=True, exist_ok=True)
        instance = st.Importer(preview)
        with contextlib.redirect_stdout(io.StringIO()) as capture:
            status = instance.batch(sorted(self.inbox.iterdir()))
        self.assertEqual(status, 0, capture.getvalue())
        return instance.counts

    def cli(self, *args, check=True):
        return subprocess.run([sys.executable, '-B', st.__file__, *args],
                              env=dict(os.environ, HOME=str(self.home)), text=True,
                              capture_output=True, check=check, timeout=20)

    def read_card(self, name):
        return st.extract_card((self.cards / name).read_bytes())[2]

    def test_mixed_batch_and_originals(self):
        self.put('a.JSON', b'\xef\xbb\xbf' + st.encode(card('示例')))
        self.put('b.PNG', png(card('Picture'), 200))
        self.put('c.json', BOOK)
        self.put('d.json', PRESET)
        self.put('photo.png', png())
        self.put('other.json', {'name': 'config', 'description': 'Example'})
        self.put('notes.txt', b'test')
        originals = {p: p.read_bytes() for p in self.inbox.iterdir()}
        preview = self.cli('-n').stdout
        self.assertIn('示例.png', preview)
        self.assertFalse(st.STATE.exists())
        self.assertFalse(list(self.cards.iterdir()))
        output = self.cli().stdout
        self.assertIn('角色卡 2', output)
        self.assertIn('跳过 3', output)
        self.assertEqual({p.name for p in self.cards.iterdir()}, {'示例.png', 'Picture.png'})
        self.assertEqual(st.parse((st.DATA / 'worlds/c.json').read_bytes()), BOOK)
        self.assertEqual(st.parse((st.DATA / 'OpenAI Settings/d.json').read_bytes()), PRESET)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in originals.items()))
        self.assertIn('示例.png', self.cli('--last').stdout)
        self.assertIn('已处理 4', self.cli().stdout)
        self.assertEqual(len(list(st.records())), 4)

    def test_v3_and_legacy_formats(self):
        doc = card('Three')
        doc.update(spec='chara_card_v3', spec_version='3.0', chat='ignore', avatar='/ignored')
        doc['data']['assets'] = [{'type': 'icon', 'uri': 'ccdefault:'}]
        self.put('v3.json', doc)
        self.put('v1.json', {'name': 'One', 'first_mes': 'Start', 'tags': 'alpha,beta',
                             'description': 'A', 'extensions': {'extra': 7}})
        self.put('legacy.json', {'char_name': 'Old', 'char_persona': 'B', 'char_greeting': 'Hi',
                                 'example_dialogue': 'Sample', 'world_scenario': 'Place'})
        self.assertEqual(self.run_batch()['角色卡'], 3)
        meta = self.read_card('Three.png')
        self.assertEqual(set(meta), {b'chara', b'ccv3'})
        for key, spec in zip((b'chara', b'ccv3'), st.CARD_SPECS):
            part = meta[key][2]
            self.assertEqual(part['spec'], spec)
            self.assertNotIn('chat', part)
            self.assertFalse(part['data']['extensions']['fav'])
            self.assertEqual(part['data']['assets'], doc['data']['assets'])
            self.assertEqual(part['data']['extensions']['example'], {'items': [1, 2]})
            self.assertEqual(part['data']['character_book'], doc['data']['character_book'])
            self.assertEqual(part['data']['alternate_greetings'], ['Hi', 'Hello'])
        one = self.read_card('One.png')[b'ccv3'][2]['data']
        self.assertEqual(one['tags'], ['alpha', 'beta'])
        self.assertEqual(one['extensions']['extra'], 7)
        old = self.read_card('Old.png')[b'ccv3'][2]['data']
        self.assertEqual([old[k] for k in st.TEXT_FIELDS], ['B', '', 'Place', 'Hi', 'Sample'])

    def test_repeats_and_different_embedded_book(self):
        first = self.put('a.json', card())
        self.put('b.json', json.dumps(card(), indent=4).encode())
        self.put('c.json', card(content='changed'))
        self.put('d.json', card(content='third'))
        counts = self.run_batch(True)
        self.assertEqual((counts['角色卡'], counts['跳过']), (3, 1))
        self.assertFalse(list(self.cards.iterdir()))
        self.assertEqual(self.cli().returncode, 0)
        self.assertEqual({p.name for p in self.cards.iterdir()},
                         {'Example.png', 'Example1.png', 'Example2.png'})
        first.rename(self.inbox / 'renamed.json')
        self.put('new-copy.png', (self.cards / 'Example.png').read_bytes())
        self.assertEqual(self.run_batch()['角色卡'], 0)
        self.assertEqual(len(list(st.records())), 3)

    def test_conflicts_with_existing_files_and_chats(self):
        original = self.cards / 'Example.png'
        raw = png(card(content='original'), 40)
        original.write_bytes(raw)
        (st.DATA / 'chats/Example1').mkdir(parents=True)
        (st.DATA / 'thumbnails/avatar').mkdir(parents=True)
        (st.DATA / 'thumbnails/avatar/Example2.png').write_bytes(b'old')
        self.put('new.json', card())
        self.put('existing.png', raw)
        (st.DATA / 'worlds/x.json').write_bytes(b'old')
        (st.DATA / 'OpenAI Settings/y.json').write_bytes(b'old')
        self.put('x.json', BOOK)
        self.put('y.json', PRESET)
        self.cli()
        self.assertEqual(original.read_bytes(), raw)
        self.assertTrue((self.cards / 'Example3.png').is_file())
        self.assertEqual(len(list(self.cards.iterdir())), 2)
        for folder, name in [('worlds', 'x'), ('OpenAI Settings', 'y')]:
            self.assertEqual((st.DATA / folder / (name + '.json')).read_bytes(), b'old')
            self.assertTrue((st.DATA / folder / (name + ' (2).json')).is_file())

    def test_skip_invalid_and_ambiguous_files(self):
        bad = [None, {}, [], {'name': 'ordinary', 'description': 'text'},
               {'name': 'config', 'extension_settings': {}, 'first_mes': 'x'},
               {'spec': 'chara_card_v3', 'name': 'invalid', 'first_mes': 'x'},
               {'name': 'Invalid', 'first_mes': []}, {'name': ' .. ', 'first_mes': 'x'},
               {'name': 'Invalid', 'first_mes': 'x', 'extensions': []},
               dict(card(), **PRESET), dict(card(), **BOOK), dict(PRESET, **BOOK),
               {'spec': 'chara_card_v2', 'data': {'name': 'empty'}},
               {'constructor': {}, 'name': 'untrusted', 'first_mes': 'x'},
               {'char_name': 'mixed', 'name': 'other', 'char_greeting': 'hi'},
               {'entries': {}}, b'{', b'{"a":NaN}']
        for i, value in enumerate(bad):
            self.put(str(i) + '.json', value)
        self.put('damaged.png', png(card())[:-2])
        self.put('not-a-png.png', b'no image')
        self.put('wrong-crc.png', png(card())[:-1] + b'\xff')
        self.put('link.json', card()).rename(self.home / 'outer.json')
        (self.inbox / 'link.json').symlink_to(self.home / 'outer.json')
        self.assertEqual(self.run_batch()['跳过'], len(bad) + 4)
        self.assertFalse(list(self.cards.iterdir()))
        self.assertFalse(list(st.records()))

    def test_same_text_different_picture_is_kept(self):
        self.put('a.json', card())
        self.put('b.png', png(card(), pixel=220))
        self.assertEqual(self.run_batch()['角色卡'], 2)

    def test_numbered_existing_without_cache_or_history(self):
        source = card()
        saved = st.card_png(st.json_card(source), st.avatar_template(), 'old')
        (self.cards / 'Example1.png').write_bytes(saved)
        (st.DATA / 'worlds/book (2).json').write_text(json.dumps(BOOK, indent=4))
        self.put('renamed.json', source)
        self.put('book.json', BOOK)
        self.assertEqual(self.run_batch()['跳过'], 2)
        self.assertEqual((self.cards / 'Example1.png').read_bytes(), saved)
        self.assertFalse(list(st.records()))

    def test_missing_and_custom_default_avatar(self):
        self.avatar.unlink()
        self.put('card.json', card())
        self.put('book.json', BOOK)
        self.put('other.png', png(card('Other')))
        counts = self.run_batch()
        self.assertEqual((counts['角色卡'], counts['世界书'], counts['跳过']), (1, 1, 1))
        self.avatar.write_bytes(png(card('Unrelated')))
        self.assertEqual(self.run_batch()['角色卡'], 1)
        self.assertEqual(self.read_card('Example.png')[b'chara'][2]['name'], 'Example')
        self.assertEqual(self.avatar.read_bytes(), png(card('Unrelated')))

    def test_ordinary_avatar_and_no_index(self):
        index = self.home / '.cache/st-fast'
        index.mkdir(parents=True)
        key = st.sha(b'st-1.20.1-shallow-v1\0' + str(self.cards.resolve()).encode())
        broken = index / (key + '.json')
        broken.write_bytes(b'broken\nunreadable')
        self.put('one.json', card())
        self.assertEqual(self.run_batch()['角色卡'], 1)
        self.assertEqual(broken.read_bytes(), b'broken\nunreadable')
        self.assertEqual(self.run_batch()['已处理'], 1)

    def test_cache_and_no_replace(self):
        self.put('one.json', card())
        self.cli()
        dest = self.cards / 'Example.png'
        old = dest.read_bytes()
        with self.assertRaises(FileExistsError):
            st.publish(dest, b'replacement')
        self.assertEqual(dest.read_bytes(), old)
        self.assertFalse(list(self.cards.glob('*.part')))
        store = self.home / 'cache'
        store.mkdir()
        entry = next(st.records())
        meta = self.read_card(dest.name)
        self.assertTrue(st.prepare_cache(store, dest, entry, meta))
        target = next(store.iterdir())
        self.assertEqual(json.loads(st.parse(target.read_bytes())['value']), meta[b'ccv3'][2])
        target.write_bytes(b'existing')
        self.assertFalse(st.prepare_cache(store, dest, entry, meta))
        self.assertEqual(target.read_bytes(), b'existing')

    def test_folder_preview_and_limits(self):
        self.inbox.rmdir()
        self.cli('-n')
        self.assertFalse(self.inbox.exists())
        self.cli()
        self.assertTrue(self.inbox.is_dir())
        self.assertNotEqual(self.cli('../outside', check=False).returncode, 0)
        (self.inbox / 'nested').mkdir()
        (self.inbox / 'nested/not-imported.json').write_bytes(st.encode(card()))
        self.put('.hidden.json', card())
        self.cli()
        self.assertFalse(list(self.cards.iterdir()))
        other = st.DOWNLOADS / 'alternate folder'
        other.mkdir()
        (other / 'one.json').write_bytes(st.encode(card()))
        self.cli(other.name)
        self.assertTrue((self.cards / 'Example.png').is_file())

    def test_duplicate_record_survives_update(self):
        self.put('st.json', PRESET)
        self.cli()
        data = (st.STATE / 'imports.jsonl').read_bytes()
        self.put('new.json', card())
        self.cli()
        self.assertTrue((st.STATE / 'imports.jsonl').read_bytes().startswith(data))
        self.assertEqual(len(list(st.records())), 2)
        self.assertNotIn('st.json', self.cli('--last').stdout)


if __name__ == '__main__':
    unittest.main()
