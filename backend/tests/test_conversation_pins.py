"""Pin contracts against a private Redis process (no server config or user data).

Run with pytest, or directly: python3 backend/tests/test_conversation_pins.py.
Requires redis-server and redis-cli; no Python Redis dependency is needed.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subsystems.user_prefs_system import patch_pins, read_pins


class RedisCLI:
    def __init__(self, socket):
        self.socket = socket

    def command(self, *args):
        return subprocess.check_output(
            ['redis-cli', '-s', self.socket, '--raw', *map(str, args)], text=True
        ).strip()

    def get(self, key):
        return self.command('GET', key)

    def eval(self, *args):
        return self.command('EVAL', *args)


@unittest.skipUnless(shutil.which('redis-server') and shutil.which('redis-cli'), 'Redis binaries required')
class ConversationPinsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='flops-pins-', dir='/tmp')
        cls.addClassCleanup(cls.tmp.cleanup)
        socket = str(Path(cls.tmp.name) / 'redis.sock')
        cls.process = subprocess.Popen(
            ['redis-server', '--port', '0', '--unixsocket', socket,
             '--save', '', '--appendonly', 'no', '--dir', cls.tmp.name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cls.addClassCleanup(cls.stop_redis)
        cls.redis = RedisCLI(socket)
        for _ in range(100):
            if Path(socket).exists():
                return
            time.sleep(0.02)
        raise RuntimeError('private Redis did not start')

    @classmethod
    def stop_redis(cls):
        cls.process.terminate()
        cls.process.wait(timeout=5)

    def setUp(self):
        self.redis.command('FLUSHDB')  # private process, never a configured server
        for cid in ['a', 'b', 'c', 'd']:
            self.redis.command('SET', f'conversation:u:{cid}', '{}')

    def patch(self, *ops):
        return patch_pins(self.redis, 'u', list(ops))

    def test_concurrent_devices_do_not_replace_each_others_members(self):
        self.patch({'op': 'add', 'id': 'a'})
        with ThreadPoolExecutor(max_workers=3) as pool:
            frames = list(pool.map(lambda op: self.patch(op), [
                {'op': 'add', 'id': 'b'}, {'op': 'add', 'id': 'c'},
                {'op': 'remove', 'id': 'a'},
            ]))
        self.assertEqual({f['seq'] for f in frames}, {2, 3, 4})
        self.assertEqual(set(read_pins(self.redis, 'u')['conversation_ids']), {'b', 'c'})

    def test_initialize_never_revives_a_cleared_list(self):
        self.assertEqual(read_pins(self.redis, 'u'),
                         {'conversation_ids': [], 'seq': 0, 'initialized': False})
        self.patch({'op': 'initialize', 'conversation_ids': ['b', 'a', 'b', 'missing']})
        self.assertEqual(read_pins(self.redis, 'u')['conversation_ids'], ['b', 'a'])
        self.patch({'op': 'remove', 'id': 'a'}, {'op': 'remove', 'id': 'b'})
        state = self.patch({'op': 'initialize', 'conversation_ids': ['a', 'b']})
        self.assertEqual(state['conversation_ids'], [])
        self.assertTrue(state['initialized'])

    def test_only_first_initialize_in_one_batch_applies(self):
        state = self.patch({'op': 'initialize', 'conversation_ids': ['b', 'a']},
                           {'op': 'initialize', 'conversation_ids': ['c']})
        self.assertEqual(state['conversation_ids'], ['b', 'a'])

    def test_initialize_cannot_overwrite_an_earlier_operation_in_the_batch(self):
        state = self.patch({'op': 'add', 'id': 'a'},
                           {'op': 'initialize', 'conversation_ids': ['c']})
        self.assertEqual(state['conversation_ids'], ['a'])

    def test_concurrent_initializers_choose_one_complete_order(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda ids: self.patch({'op': 'initialize', 'conversation_ids': ids}),
                          [['b', 'a'], ['c', 'd']]))
        self.assertIn(read_pins(self.redis, 'u')['conversation_ids'], [['b', 'a'], ['c', 'd']])

    def test_reconnect_read_retains_complete_order_and_seq(self):
        self.patch({'op': 'initialize', 'conversation_ids': ['a', 'b', 'c']})
        self.patch({'op': 'move', 'id': 'c', 'start': True},
                   {'op': 'add', 'id': 'd', 'anchor_id': 'a', 'after': True})
        self.assertEqual(read_pins(self.redis, 'u'),
                         {'conversation_ids': ['c', 'a', 'd', 'b'], 'seq': 2, 'initialized': True})

    def test_move_and_add_are_idempotent_and_deleted_conversations_are_pruned(self):
        self.patch({'op': 'initialize', 'conversation_ids': ['a', 'b', 'c']})
        ops = [{'op': 'move', 'id': 'c', 'anchor_id': 'a'}, {'op': 'add', 'id': 'b', 'start': True}]
        first = self.patch(*ops)
        self.assertEqual(self.patch(*ops)['conversation_ids'], first['conversation_ids'])
        self.redis.command('DEL', 'conversation:u:c')
        state = self.patch({'op': 'move', 'id': 'missing', 'start': True},
                           {'op': 'move', 'id': 'a', 'anchor_id': 'missing'},
                           {'op': 'add', 'id': 'missing'})
        self.assertEqual(state['conversation_ids'], ['a', 'b'])

    def test_collapse_migration_is_atomic_and_only_claimed_once(self):
        self.patch({'op': 'initialize', 'conversation_ids': ['a', 'b', 'c']})
        self.assertNotIn('collapsed_ids', read_pins(self.redis, 'u'))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda ids: self.patch({'op': 'initialize_collapsed', 'collapsed_ids': ids}),
                          [['a', 'missing'], ['b', 'c']]))
        state = read_pins(self.redis, 'u')
        self.assertIn(state['collapsed_ids'], [['a'], ['b', 'c']])
        self.assertEqual(self.patch({'op': 'initialize_collapsed', 'collapsed_ids': ['c']})['collapsed_ids'],
                         state['collapsed_ids'])

    def test_explicit_expand_blocks_legacy_migration_even_when_empty(self):
        self.patch({'op': 'add', 'id': 'a'})
        self.patch({'op': 'set_collapsed', 'id': 'a', 'collapsed': False})
        state = self.patch({'op': 'initialize_collapsed', 'collapsed_ids': ['a']})
        self.assertEqual(state['collapsed_ids'], [])
        self.assertEqual(read_pins(self.redis, 'u')['collapsed_ids'], [])

    def test_collapse_is_idempotent_pruned_and_does_not_resurrect(self):
        self.patch({'op': 'initialize', 'conversation_ids': ['a', 'b']})
        op = {'op': 'set_collapsed', 'id': 'a', 'collapsed': True}
        self.patch(op)
        self.assertEqual(self.patch(op)['collapsed_ids'], ['a'])
        state = self.patch({'op': 'move', 'id': 'b', 'start': True}, {'op': 'add', 'id': 'c'})
        self.assertEqual(state['collapsed_ids'], ['a'])
        self.patch({'op': 'remove', 'id': 'a'}, {'op': 'add', 'id': 'a'})
        self.assertEqual(read_pins(self.redis, 'u')['collapsed_ids'], [])
        self.patch(op)
        self.redis.command('DEL', 'conversation:u:a')
        state = self.patch({'op': 'set_collapsed', 'id': 'missing', 'collapsed': True})
        self.assertEqual(state['conversation_ids'], ['b', 'c'])
        self.assertEqual(state['collapsed_ids'], [])

    def test_user_isolation(self):
        self.redis.command('SET', 'conversation:other:private', json.dumps({}))
        self.assertEqual(self.patch({'op': 'add', 'id': 'private'})['conversation_ids'], [])
        self.assertFalse(read_pins(self.redis, 'other')['initialized'])


if __name__ == '__main__':
    unittest.main()
