import json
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
        self.history = tg.History(tmp.name + '/history.db', days=2)
        self.addCleanup(self.history.db.close)
        self.bot = tg.Bot(11, 'America/New_York', self.history)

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
        self.assertIn('2000 → 2720', self.send('/food chicken bowl 720 52 78 21', 3))
        self.send('/save_3')
        self.send('/calories 800', 4)
        self.assertIn('Not saved', self.send('/save_4'))
        summary = self.send('/today')
        self.assertIn('198.42 lb', summary)
        self.assertIn('2720/2600', summary)
        self.assertIn('Protein 52', summary)

    def test_calories_only_correction_adds_to_manual_then_food_totals(self):
        self.send('/calories 2100')
        self.send('/save_1')
        self.send('fries 500 calories', 2)
        preview = self.send('/correct /food mcdonald fries 320 cals', 3)
        self.assertIn('2100 → 2420', preview)
        self.assertIn('2100/2600', self.send('/today'))
        self.send('/save_3')
        self.assertIn('2420/2600', self.send('/today'))
        self.assertIn('2420 → 2520', self.send('I ate an apple 100 kcal', 4))
        self.send('/save_4')
        self.assertIn('2520/2600', self.send('how many calories do I have left?'))
        foods = tg.api('foods?date=2024-12-31')['entries']
        self.assertEqual([(f['food_name'], f['calories']) for f in foods],
                         [('Previous manual total', 2100), ('mcdonald fries', 320), ('an apple', 100)])
        self.assertEqual(json.loads(self.examples()[0][1])['kind'], 'food')

    def test_simple_food_without_existing_total(self):
        self.assertIn('0 → 320', self.send('mcdonald fries 320 cals'))
        self.send('/save_1')
        self.assertIn('320/2600', self.send('/today'))
        self.assertIn('320 → 640', self.send('/food fries 320', 2))

    def test_conversational_correction_replaces_pending_preview(self):
        self.send('fries 500 calories')
        self.assertIn('0 → 320', self.send('Actually, fries 320 cals', 2))
        self.assertIn('No matching', self.send('/save_1'))
        self.send('/save_2')
        self.assertIn('320/2600', self.send('/today'))

    def examples(self):
        return self.history.db.execute('SELECT input, target, outcome FROM training_examples').fetchall()

    def test_correction_pairs_original_with_saved_result_only(self):
        self.send('bench 225 for 10')
        self.send('/correct /lift incline bench 225 10 3', 2)
        self.send('/save_1')
        self.assertEqual(self.examples(), [])
        self.send('/save_2')
        [(text, target, outcome)] = self.examples()
        self.assertEqual((text, outcome), ('bench 225 for 10', 'corrected'))
        self.assertEqual(json.loads(target), dict(kind='lift', name='incline bench', lb=225, reps=10, sets=3))
        self.assertIn('Incline Bench: 3 ×', self.send('/today'))

    def test_rejections_failed_saves_and_expiry(self):
        self.send('weight 170')
        self.send('/cancel')
        self.send('weight 171', 2)
        with patch.object(tg, 'api', side_effect=TimeoutError):
            self.send('/save_2')
        self.assertEqual(self.examples(), [])
        outcomes = dict(self.history.db.execute('SELECT text, outcome FROM messages'))
        self.assertEqual(outcomes['weight 170'], 'rejected')
        self.assertEqual(outcomes['weight 171'], 'unconfirmed')
        self.send('weight 172', 3)
        self.send('/save_3')
        self.assertEqual(self.examples()[0][2], 'accepted')
        self.send('weight 173', 4)
        self.history.db.execute('UPDATE messages SET received_at=received_at-172800')
        self.send('/help', 5)
        self.bot.prune()
        self.assertEqual(self.history.db.execute('SELECT text FROM messages').fetchall(), [('/help',)])
        self.assertIn('No matching', self.send('/save_4'))

    def test_private_erasure_preserves_workouts(self):
        self.send('weight 177', sender=12)
        self.send('/start private-pairing-code')
        self.assertEqual(self.history.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.send('weight 180')
        self.send('/save_1')
        self.send('/delete_history', 3)
        self.send('/erase_3', sender=12)
        self.assertEqual(len(self.examples()), 1)
        self.send('/erase_3')
        self.assertEqual(self.history.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertIn('180 lb', self.send('/today'))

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
