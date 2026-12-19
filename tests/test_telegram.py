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
        self.predictions = []
        client = tg.request

        def transport(url, data=None, headers=None, timeout=45):
            if url != tg.QWEN:
                return client(url, data, headers, timeout)
            if 'json_schema' in data:
                content = json.dumps(self.predictions.pop(0))
            else:
                content = 'See the recorded totals.'
            return {'choices': [{'message': {'content': content}}],
                    'timings': dict(cache_n=80, prompt_n=20, prompt_ms=2000,
                                    predicted_n=30, predicted_ms=6000)}

        model = patch.object(tg, 'request', transport)
        model.start()
        self.addCleanup(model.stop)

    def send(self, text, mid=1, sender=11, chat='private'):
        return self.bot.handle({'text': text, 'message_id': mid, 'date': 1735693200,
                                'from': {'id': sender}, 'chat': {'id': sender, 'type': chat}})

    def test_owner_confirmation_and_repeat(self):
        self.predictions.append(dict(kind='lift', name='bench press', lb=225, reps=10, sets=1))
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
        self.predictions.extend([dict(kind='food', name='fries', quantity=1, kcal=500),
                                 dict(kind='food', name='an apple', quantity=1, kcal=100),
                                 dict(kind='dashboard')])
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
        self.predictions.append(dict(kind='food', name='mcdonald fries', quantity=1, kcal=320))
        self.assertIn('0 → 320', self.send('mcdonald fries 320 cals'))
        self.send('/save_1')
        self.assertIn('320/2600', self.send('/today'))
        self.assertIn('320 → 640', self.send('/food fries 320', 2))

    def test_conversational_correction_replaces_pending_preview(self):
        self.predictions.extend(dict(kind='food', name='fries', quantity=1, kcal=n) for n in (500, 320))
        self.send('fries 500 calories')
        self.assertIn('0 → 320', self.send('Actually, fries 320 cals', 2))
        self.assertIn('No matching', self.send('/save_1'))
        self.send('/save_2')
        self.assertIn('320/2600', self.send('/today'))

    def examples(self):
        return self.history.db.execute('SELECT input, target, outcome FROM training_examples').fetchall()

    def test_correction_pairs_original_with_saved_result_only(self):
        self.predictions.append(dict(kind='lift', name='bench', lb=225, reps=10, sets=1))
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
        self.predictions.extend(dict(kind='weight', lb=n) for n in range(170, 174))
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
        self.predictions.append(dict(kind='weight', lb=180))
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

    def test_food_measurements_scope_and_erasure(self):
        self.assertIsNone(self.send('/stats', sender=12))
        self.send('/weight 170', 10)
        self.send('/save_10', 11)
        self.assertIn('No food previews', self.send('/stats'))
        self.predictions.append(dict(kind='food', name='apple', quantity=1, kcal=100))
        self.send('apple 100 calories', 12)
        self.send('/save_12', 13)
        stats = self.send('/stats', 14)
        self.assertIn('Prompt cache: 80/100', stats)
        self.assertIn('Prompt: 10.0 tok/s; generation: 5.0 tok/s', stats)
        self.assertRegex(stats, r'Workout API write: .* \(n=1\)')
        self.assertRegex(stats, r'Workout API read: .* \(n=3\)')
        self.assertIn('No food previews', self.history.food_stats(0, 1))
        self.send('/delete_history', 15)
        self.send('/erase_15', 16)
        self.assertEqual(self.history.db.execute('SELECT COUNT(*) FROM call_metrics').fetchone()[0], 0)

    def test_spelled_out_pizza_count_survives_preview_save_and_training(self):
        self.predictions.append(dict(kind='food', name='pizzas', quantity=2, kcal=390))
        preview = self.send('I ate two 390 cal pizzas', 101)
        self.assertIn('2 × pizzas at 390 kcal each: 780 kcal', preview)
        self.assertIn('0 → 780', preview)
        self.assertIn('0/2600', self.send('/today'))
        self.assertIn('780/2600', self.send('/save_101'))
        self.assertEqual(json.loads(self.examples()[0][1]),
                         dict(kind='food', name='pizzas', quantity=2, kcal=390))

    def test_explicit_per_item_and_combined_calories(self):
        for text, total in [('I ate TWO 390 cal pizzas today', 780),
                            ('two pizzas 390 calories each', 780),
                            ('two pizzas 390 calories total', 390),
                            ('two pizzas 390 cal combined', 390),
                            ('two 390 cal pizzas, what is my total?', 780),
                            ('three 100 kcal tacos', 300),
                            ('twenty-one 10 cal crackers', 210),
                            ('2 × 390 kcal pizzas', 780)]:
            with self.subTest(text=text):
                name = next(word for word in ('pizzas', 'tacos', 'crackers') if word in text)
                self.predictions.append(dict(kind='food', name=name, quantity=1, kcal=10))
                self.assertIn(f'0 → {total} kcal', self.send(text))

    def test_quantity_overrides_incorrect_model_math(self):
        self.predictions.append(dict(kind='food', name='sausage burritos', quantity=1, kcal=310))
        preview = self.send('ate 2 310 cal sausage burritos')
        self.assertIn('620 kcal', preview)
        self.assertIn('0/2600', self.send('/today'))
        self.assertIn('1980 remaining', self.send('/save_1'))
        self.assertIn('620/2600', self.send('/today'))
        self.assertEqual(json.loads(self.examples()[0][1]),
                         dict(kind='food', name='sausage burritos', quantity=2, kcal=310))

    def test_edit_delete_and_stale_confirmation(self):
        self.predictions.extend([dict(kind='update_food', name='fries', kcal=400),
                                 dict(kind='delete_food', name='fries')])
        self.send('/food fries 320')
        self.send('/save_1')
        self.assertIn('400 kcal', self.send('change fries to 400 calories', 2))
        self.assertIn('320/2600', self.send('/today'))
        self.assertIn('400/2600', self.send('/save_2'))
        self.send('delete fries', 3)
        tg.api('foods/1/adjust', dict(date='2024-12-31', food_name='fries', previous_calories=400,
                                     action='update', calories=410))
        self.assertIn('failed', self.send('/save_3'))
        self.assertIn('410/2600', self.send('/today'))
        self.send('/delete 1', 4)
        self.assertIn('0/2600', self.send('/save_4'))

    def test_read_tools_and_untrusted_outputs(self):
        self.predictions.extend([dict(kind='weight_history', days=7), dict(kind='workout_history', days=7),
                                 dict(kind='calorie_target'), dict(kind='delete_food', name='bread'),
                                 dict(kind='weight', lb=999)])
        self.send('/weight 170')
        self.send('/save_1')
        self.send('/lift curls 30 10 3', 2)
        self.send('/save_2')
        self.assertIn('170 lb', self.send('show my weight history'))
        self.assertIn('Curls', self.send('show my past workouts'))
        self.assertIn('2600 kcal', self.send('what is my calorie target?'))
        self.assertIn('Nothing saved', self.send('What did I eat?'))
        self.assertIn('Nothing saved', self.send('I weighed 150'))
        self.assertIsNone(self.bot.pending)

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
