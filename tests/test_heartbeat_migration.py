import sqlite3
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from sql import Flavor, Table
from trytond.model import ModelSQL
from trytond.modules.videovigilance import camera, configuration


class HeartbeatMigrationTestCase(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE location (id INTEGER PRIMARY KEY, active BOOLEAN, '
            'service_token_encrypted TEXT)')
        self.db.execute('CREATE TABLE config (id INTEGER PRIMARY KEY, service_status TEXT, '
            'service_last_seen TEXT, camera_heartbeat_interval INTEGER)')
        self.db.execute("INSERT INTO config VALUES (1, 'offline', '2020-01-02 03:04:05', 17)")
        previous_flavor = Flavor.get()
        Flavor.set(Flavor(paramstyle='qmark'))
        self.addCleanup(Flavor.set, previous_flavor)

    def migrate(self):
        db = self.db

        class Handler:
            def __init__(self, table):
                self.table = table

            def column_exist(self, name):
                return any(row[1] == name for row in db.execute(
                        'PRAGMA table_info(%s)' % self.table))

        class Config:
            _table = 'config'
            __table__ = staticmethod(lambda: Table('config'))
            __table_handler__ = staticmethod(lambda module: Handler('config'))

        def register(cls, module):
            for name, kind in (
                    ('camera_heartbeat_interval', 'INTEGER DEFAULT 5'),
                    ('camera_heartbeat_failures', 'INTEGER DEFAULT 1'),
                    ('service_heartbeat_interval', 'INTEGER DEFAULT 5'),
                    ('service_heartbeat_misses', 'INTEGER DEFAULT 1'),
                    ('service_status', "TEXT DEFAULT 'unknown'"),
                    ('service_last_seen', 'TEXT')):
                if not Handler('location').column_exist(name):
                    db.execute('ALTER TABLE location ADD COLUMN %s %s' % (name, kind))

        with (patch.object(camera.Location, '_table', 'location'),
                patch.object(camera.Location, '__table__', return_value=Table('location')),
                patch.object(camera.Location, '__table_handler__', return_value=Handler('location')),
                patch.object(camera.backend.TableHandler, 'table_exist', return_value=True),
                patch.object(camera, 'Pool', return_value=SimpleNamespace(get=lambda name: Config)),
                patch.object(camera, 'Transaction', return_value=SimpleNamespace(connection=db)),
                patch.object(ModelSQL, '__register__', classmethod(register))):
            camera.Location.__register__('videovigilance')

    def test_single_location_recovers_and_repeat_preserves_changes(self):
        self.db.execute("INSERT INTO location VALUES (1, 1, 'credential')")
        self.db.execute("INSERT INTO location VALUES (2, 0, 'inactive')")
        self.migrate()
        self.assertEqual(self.db.execute('SELECT service_status, service_last_seen, '
                'camera_heartbeat_interval FROM location WHERE id=1').fetchone(),
            ('offline', '2020-01-02 03:04:05', 17))
        self.assertEqual(self.db.execute('SELECT service_status FROM location WHERE id=2')
            .fetchone(), ('unknown',))

        db = self.db
        class Location:
            @staticmethod
            def lock_for_heartbeat(locations):
                pass

            @staticmethod
            def write(locations, values):
                db.execute('UPDATE location SET service_status=?, service_last_seen=? WHERE id=?',
                    (values['service_status'], values['service_last_seen'], locations[0].id))

            def __new__(cls, id):
                status, = db.execute('SELECT service_status FROM location WHERE id=?', (id,))\
                    .fetchone()
                return SimpleNamespace(id=id, name='Home', service_status=status,
                    camera_heartbeat_interval=17, camera_heartbeat_failures=1,
                    service_heartbeat_interval=5)

        class Camera:
            apply_heartbeat = staticmethod(lambda cameras, now: [])

        pool = SimpleNamespace(get=lambda name: Location if name.endswith('.location') else Camera)
        with (patch.object(configuration, 'Pool', return_value=pool),
                patch.object(configuration, '_', side_effect=lambda text: text),
                patch.object(configuration, 'without_check_access', nullcontext),
                patch.object(configuration.Configuration, '_send') as send,
                patch('trytond.modules.videovigilance.push.local_time', return_value='now')):
            configuration.Configuration.service_heartbeat(Location(1), [])
        self.assertEqual([notice['type'] for notice in send.call_args.args[0]], ['service_up'])
        self.db.execute('UPDATE location SET camera_heartbeat_interval=42 WHERE id=1')
        self.migrate()
        status, seen, interval = self.db.execute('SELECT service_status, service_last_seen, '
            'camera_heartbeat_interval FROM location WHERE id=1').fetchone()
        self.assertEqual((status, interval), ('online', 42))
        self.assertNotEqual(seen, '2020-01-02 03:04:05')
        self.assertEqual(self.db.execute('SELECT service_token_encrypted FROM location WHERE id=1')
            .fetchone(), ('credential',))

    def test_ambiguous_or_no_eligible_location_stays_unknown(self):
        for rows in (((1, 1, 'a'), (2, 1, 'b')), ((1, 0, 'a'), (2, 1, ''))):
            with self.subTest(rows=rows):
                self.db.executemany('INSERT INTO location VALUES (?, ?, ?)', rows)
                self.migrate()
                self.assertEqual(self.db.execute('SELECT service_status, service_last_seen '
                    'FROM location ORDER BY id').fetchall(), [('unknown', None)] * 2)
                self.db.execute('DROP TABLE location')
                self.db.execute('CREATE TABLE location (id INTEGER PRIMARY KEY, active BOOLEAN, '
                    'service_token_encrypted TEXT)')

    def test_partial_migration_preserves_existing_status(self):
        self.db.execute("INSERT INTO location VALUES (1, 1, 'credential')")
        self.db.execute("ALTER TABLE location ADD COLUMN service_status TEXT DEFAULT 'unknown'")
        self.db.execute("UPDATE location SET service_status='online'")
        self.migrate()
        self.assertEqual(self.db.execute('SELECT service_status, service_last_seen FROM location')
            .fetchone(), ('online', '2020-01-02 03:04:05'))
        self.migrate()
        self.assertEqual(self.db.execute('SELECT service_status, service_last_seen FROM location')
            .fetchone(), ('online', '2020-01-02 03:04:05'))

    def test_partial_migration_and_missing_legacy_columns(self):
        self.db.execute("INSERT INTO location VALUES (1, 1, 'credential')")
        self.db.execute("ALTER TABLE location ADD COLUMN service_status TEXT DEFAULT 'unknown'")
        self.db.execute("UPDATE location SET service_status='online'")
        self.db.execute('ALTER TABLE config DROP COLUMN service_last_seen')
        self.migrate()
        self.assertEqual(self.db.execute('SELECT service_status, service_last_seen FROM location')
            .fetchone(), ('online', None))


if __name__ == '__main__':
    unittest.main()
