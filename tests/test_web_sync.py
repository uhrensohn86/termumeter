"""Loopback-only integration checks with synthetic data in a temporary directory."""
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import ha_sync
import storage
import web
import web_tariffs


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        item = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.rows.append(item)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(accepted=item['reading_id'],
            history_count=len(item['history']) + self.server.error_count,
            monthly_count=len(item['monthly']))).encode())

    def log_message(self, *args):
        pass


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for obj, key, value in [(storage, 'DB_FILE', root/'test.db'),
                                (web, 'DB_FILE', root/'test.db'),
                                (web.core, 'CONFIG_FILE', root/'settings.json'),
                                (ha_sync, 'PREFS', root/'prefs.json'),
                                (ha_sync, 'CONFIG', root/'pair.json'),
                                (ha_sync, 'status', 'Bereit'),
                                (ha_sync, 'last_signature', None),
                                (ha_sync, 'interval', 0)]:
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)
        storage.init_database()
        self.server = self.launch(HTTPServer(('127.0.0.1', 0), web.Handler))

    def launch(self, server):
        threading.Thread(target=server.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, path, form=None, host=None):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=4)
        try:
            c.request('POST' if form else 'GET', path, urlencode(form) if form else None,
                      {'Host': host} if host else {})
            r = c.getresponse()
            return r.status, r.read().decode()
        finally:
            c.close()

    def populate(self, count=2):
        storage.create_meter('TEST-METER', 'iec_mode_d', name='Synthetic')
        for i in range(count):
            stamp = (datetime(2025, 1, 1) + timedelta(days=i)).isoformat()
            storage.save_reading(1, stamp, None, None, True,
                {'1.8.0': dict(value=str(i+1), raw=f'{i+1}*kWh', unit='kWh')}, 'iec_mode_d')

    def test_empty_and_assets(self):
        for path in ('/', '/meters', '/static/style.css', '/static/app.js', '/api/read/status'):
            status, body = self.request(path)
            self.assertEqual(status, 200, body[:100])
            self.assertTrue(body)
        self.assertNotIn('Jetzt abgleichen', self.request('/')[1])

    def test_requests(self):
        self.assertEqual(self.request('/', host='invalid.example')[0], 403)
        for route in ('/heimenergie/send', '/heimenergie/settings', '/api/read/start', '/tariff'):
            self.assertEqual(self.request(route, {'token':'bad'})[0], 403)

    def test_pages(self):
        self.populate()
        for path in ('/', '/meters','/meter/overview?id=1','/reading?id=1',
                     '/readings?id=1','/consumption?id=1','/tariff?id=1','/meter?id=1'):
            status, body = self.request(path)
            self.assertEqual(status, 200, path + body[-400:])
        self.assertRegex(self.request('/reading?id=1')[1], 'Parity OK|Parität OK')

    def test_tariff(self):
        self.populate()
        with web_tariffs.connect(web.DB_FILE) as db:
            web_tariffs.save(db, 1, dict(action='create', name='Sample', since='2025-01-01',
                                         energy='0,25', monthly='31'))
            rates = web_tariffs.schedule(db, 1)
        self.assertEqual(web_tariffs.costs([(datetime(2025,1,1),Decimal(1)),
            (datetime(2025,1,2),Decimal(5))], rates), (Decimal(1),Decimal(1)))

    def test_sync(self):
        self.populate(65)
        receiver = self.launch(HTTPServer(('127.0.0.1', 0), Receiver))
        receiver.rows = []
        receiver.error_count = 0
        ha_sync.CONFIG.write_text(json.dumps(dict(url=f'http://127.0.0.1:{receiver.server_port}',
                                                key='synthetic', meter=1)))
        self.assertIn('Jetzt abgleichen', self.request('/')[1])
        self.assertEqual(self.request('/heimenergie/send', {'token':web._ACTION_TOKEN})[0],303)
        self.assertEqual([len(x['history']) for x in receiver.rows], [64,1])
        self.assertEqual(receiver.rows[0]['delta'], '1')
        ha_sync.synchronize(web, manual=False)
        self.assertEqual(len(receiver.rows), 2)
        receiver.error_count = 1
        with self.assertRaises(ValueError):
            ha_sync.synchronize(web)

    def test_interval(self):
        for n in (0,30,2592000):
            self.assertEqual(ha_sync.seconds(n),n)
        for n in (-1,29,2592001):
            with self.assertRaises(ValueError):
                ha_sync.seconds(n)
