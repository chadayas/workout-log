import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from werkzeug.serving import make_server

import app
from workout_ai import telegram_bot as tg


class TelegramTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.object(app, 'DB_PATH', tmp.name + '/log.db'),
                  patch.dict(os.environ, WORKOUT_LOG_API_TOKEN='test-only')):
            p.start()
            self.addCleanup(p.stop)
        server = make_server('127.0.0.1', 0, app.app)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = patch.object(tg, 'API', f'http://127.0.0.1:{server.server_port}/api/')
        url.start()
        self.addCleanup(url.stop)
        self.bot = tg.Bot(11, 'America/New_York')

    def send(self, text, mid=1, sender=11, chat='private'):
        return self.bot.handle({'text': text, 'message_id': mid, 'date': 1735693200,
                                'from': {'id': sender}, 'chat': {'id': sender, 'type': chat}})

    def test_owner_confirmation_and_repeat(self):
        self.assertIn('2024-12-31', self.send('bench press 225 for 10'))
        self.assertIsNone(self.send('/save_1', sender=12))
        self.assertIsNone(self.send('/save_1', chat='group'))
        self.assertNotIn('Bench Press', self.send('/today'))
        self.send('/save_1')
        self.send('/save_1')
        self.send('another set', 3)
        self.send('/save_3')
        self.assertIn('Bench Press: 2 × 225 lb × 10', self.send('/today'))

    def test_food_totals_and_weight(self):
        self.send('/weight 90 kg')
        self.send('/save_1')
        self.send('/calories 2000', 2)
        self.send('/save_2')
        self.assertIn('2000/2600', self.send('/today'))
        self.assertIn('replace', self.send('/food chicken bowl 720 52 78 21', 3))
        self.send('/save_3')
        self.send('/calories 800', 4)
        self.assertIn('Not saved', self.send('/save_4'))
        summary = self.send('/today')
        self.assertIn('198.42 lb', summary)
        self.assertIn('720/2600', summary)
        self.assertIn('Protein 52', summary)

    def test_bad_values_and_stale_previews(self):
        self.send('/lift curls 25 12 3')
        self.send('/weight 180', 2)
        self.send('/save_1')
        self.send('/cancel')
        self.send('/save_2')
        for text in ('/lift curls 25 10 0', '/weight -1', '/food x 20 nan 0 0'):
            self.assertIn('Nothing saved', self.send(text))
        self.assertNotIn('Curls', self.send('/today'))
        self.assertIn('No weigh-in', self.send('/today'))
