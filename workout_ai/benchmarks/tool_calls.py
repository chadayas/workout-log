"""python -m workout_ai.benchmarks.tool_calls [llama-port]; never uses the production workout API."""

import json
import logging
import os
import platform
import secrets
import sys
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timezone

from werkzeug.serving import make_server

import app
from workout_ai import telegram_bot as bot


# One continuous session. Check API-visible results, not just syntactically valid JSON.
CASES = [
    ('ate 2 310 cal sausage burritos', 'food', '620/2600'),
    ('I ate fries 320 calories how much left?', 'food', '1660 remaining'),
    ('change fries to 400 calories', 'update_food', '1020/2600'),
    ('delete fries', 'delete_food', '620/2600'),
    ('bench 225 for 10', 'lift', '225 lb × 10'),
    ('I weighed 180 today', 'weight', '180 lb'),
    ('show my last 7 days of workouts', 'workout_history', '225 lb × 10'),
    ('weight history past 7 days', 'weight_history', '180 lb'),
    ('what is my calorie target?', 'calorie_target', '2600'),
    ('how many calories do I have left?', 'dashboard', '1980 remaining'),
    ('What is a squat?', 'chat', 'Chat only'),
]


def measure(history):
    client = bot.Bot(1, 'UTC', history)
    results = []
    stamp = int(datetime.now(timezone.utc).timestamp())

    def send(text, mid):
        response = client.handle({'message_id': mid, 'text': text, 'date': stamp,
                                  'from': {'id': 1}, 'chat': {'id': 1, 'type': 'private'}})
        record = history.db.execute('SELECT model_output, latency_ms FROM messages WHERE telegram_id=?', (mid,)).fetchone()
        return response, *record

    for idx, (text, expected, check) in enumerate(CASES, 1):
        mid = 2 * idx
        preview, raw, latency = send(text, mid)
        prediction = json.loads(raw) if raw else {}
        result = {'input': text, 'expected': expected, 'prediction': prediction, 'initial_ms': latency}
        reply = preview
        if client.pending:
            result['preview'] = preview.split('\nTap ')[0]
            reply, _, result['save_ms'] = send(f'/save_{mid}', mid + 1)
        result['reply'] = reply
        result['passed'] = prediction.get('kind') == expected and check in reply
        if idx == 1:
            result['raw_arguments_correct'] = (prediction.get('quantity') == 2 and prediction.get('kcal') == 310
                                               and 'sausage burrito' in prediction.get('name', '').lower())
            entries = bot.api('foods?date=' + datetime.fromtimestamp(stamp, timezone.utc).date().isoformat())['entries']
            result['passed'] &= (len(entries) == 1 and entries[0]['calories'] == 620
                                 and 'burrito' in entries[0]['food_name'].lower() and '620 kcal' in preview)
        results.append(result)
    return results


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8181
    bot.QWEN = f'http://127.0.0.1:{port}/v1/chat/completions'
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    os.environ['WORKOUT_LOG_API_TOKEN'] = secrets.token_hex(24)
    with tempfile.TemporaryDirectory() as tmp:
        app.DB_PATH = tmp + '/workouts.db'
        with make_server('127.0.0.1', 0, app.app) as server:
            bot.API = f'http://127.0.0.1:{server.server_port}/api/'
            threading.Thread(target=server.serve_forever, daemon=True).start()
            history = bot.History(tmp + '/history.db')
            with closing(history.db):
                results = measure(history)
            server.shutdown()
    props = bot.request(f'http://127.0.0.1:{port}/props')
    print(json.dumps({'machine': platform.machine(), 'quantization': props['model_ftype'],
                      'runtime': props.get('build_info'), 'passed': sum(r['passed'] for r in results),
                      'cases': results}, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
