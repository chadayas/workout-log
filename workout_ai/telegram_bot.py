#!/usr/bin/env python3
"""Private Telegram long polling client for the local workout API."""

import json
import os
import re
import time
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API = 'http://127.0.0.1:5000/api/'
QWEN = 'http://127.0.0.1:8181/v1/chat/completions'
HELP = '''Send one entry at a time, e.g. “bench press 225 for 10” or “I ate two eggs”. Review before saving.
/weight 201.4 (lb, or add kg)
/lift bench press 225 10 3 (lb, reps, sets)
/again — repeat one saved set
/food chicken bowl 720 52 78 21 (kcal, protein, carbs, fat in g)
/calories 2100 — set daily total, not a meal
/today — dashboard and workouts
/cancel — discard preview'''
ERRORS = (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError, IndexError)


def request(url, data=None, headers=None, timeout=45):
    body = None if data is None else json.dumps(data).encode()
    req = Request(url, body, {'Content-Type': 'application/json', **(headers or {})})
    with urlopen(req, timeout=timeout) as response:
        return json.load(response)


def telegram(token, method, **data):
    result = request(f'https://api.telegram.org/bot{token}/{method}', data)
    if not result['ok']:
        raise RuntimeError(method)
    return result['result']


def api(path, data=None):
    result = request(API + path, data, {'X-API-Key': os.environ['WORKOUT_LOG_API_TOKEN']})
    if data is not None and result.get('ok') is not True:
        raise RuntimeError('Unconfirmed workout write')
    return result


def interpret(text):
    prompt = '''Return JSON for ONE entry. Use one of these forms:
{"kind":"weight","lb":201.4}
{"kind":"lift","name":"bench press","lb":225,"reps":10,"sets":1}
{"kind":"food","name":"two eggs","kcal":144,"protein":13,"carbs":1,"fat":10}
{"kind":"calories","kcal":2100} only for a daily total.
Estimate food macros in grams. Default sets to 1. Never invent weights or reps. If unclear return {"kind":"unknown"}.'''
    result = request(QWEN, {
        'messages': [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': text}],
        'temperature': 0, 'max_tokens': 128, 'response_format': {'type': 'json_object'},
    }, timeout=150)
    return json.loads(result['choices'][0]['message']['content'])


def parse(text):
    weight = re.fullmatch(r'(?:/weight|weight|i weighed|weighed)\s+(\d+(?:\.\d+)?)\s*(kg|lbs?)?(?: this morning)?', text, re.I)
    if weight:
        lb = float(weight[1])
        return {'kind': 'weight', 'lb': round(lb * 2.20462262, 2) if (weight[2] or '').lower() == 'kg' else lb}
    lift = re.fullmatch(r'(.+?)\s+(\d+(?:\.\d+)?)\s*(?:lbs?\s*)?(?:x|×|for)\s*(\d+)(?: reps?)?(?:\s*(?:x|×|for|,)\s*(\d+)(?: sets?)?)?', text, re.I)
    if lift and not text.startswith('/'):
        return dict(kind='lift', name=lift[1], lb=lift[2], reps=lift[3], sets=lift[4] or 1)
    if text.startswith('/lift '):
        name, lb, reps, sets = text[6:].rsplit(None, 3)
        return dict(kind='lift', name=name, lb=lb, reps=reps, sets=sets)
    if text.startswith('/food '):
        name, kcal, protein, carbs, fat = text[6:].rsplit(None, 4)
        return dict(kind='food', name=name, kcal=kcal, protein=protein, carbs=carbs, fat=fat)
    if text.startswith('/calories '):
        return dict(kind='calories', kcal=text[10:])
    if text.startswith('/') or len(text) > 500:
        raise ValueError
    return interpret(text)


def entry(values):
    def number(key, minimum=0, integer=False):
        value = float(str(values[key]))
        if not minimum <= value <= 100000 or (integer and not value.is_integer()):
            raise ValueError
        return int(value) if integer else value

    kind = values['kind']
    if kind == 'weight':
        lb = number('lb', 0.01)
        return 'daily/weight', {'body_weight_lbs': lb}, f'Set weight to {lb:g} lb'
    if kind == 'calories':
        kcal = number('kcal', integer=True)
        return 'daily/calories', {'calories': kcal}, f'Set daily total to {kcal} kcal'
    name = values['name']
    if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name) > 100:
        raise ValueError
    name = name.strip()
    if kind == 'lift':
        lb, reps, sets = number('lb'), number('reps', 1, True), number('sets', 1, True)
        data = dict(exercise_name=name, weight_lbs=lb, reps=reps, sets=sets)
        return 'exercises', data, f'{name}: {sets} × {lb:g} lb × {reps} reps'
    if kind == 'food':
        kcal = number('kcal', integer=True)
        p, c, f = (number(key) for key in ('protein', 'carbs', 'fat'))
        data = dict(food_name=name, calories=kcal, protein_g=p, carbs_g=c, fat_g=f)
        return 'foods', data, f'{name}: {kcal} kcal, protein {p:g}g, carbs {c:g}g, fat {f:g}g'
    raise ValueError


def summary(day):
    daily = api('daily?date=' + day)
    target = api('settings/calorie-target')['calorie_target']
    kcal = daily['calories'] or 0
    weight = daily['body_weight_lbs']
    lines = [f'{day}: {kcal}/{target} kcal ({target-kcal} remaining)',
             f"Protein {daily['protein_g']}g, carbs {daily['carbs_g']}g, fat {daily['fat_g']}g",
             'No weigh-in' if weight is None else f'Weight: {weight:g} lb']
    for row in api('exercises?date=' + day):
        lines.append(f"{row['exercise_name']}: {row['sets']} × {row['weight_lbs']:g} lb × {row['reps']}")
    return '\n'.join(lines)[:4000]


def private_sender(message):
    sender = message.get('from', {}).get('id')
    chat = message.get('chat', {})
    if chat.get('type') == 'private' and chat.get('id') == sender:
        return sender
    return None


class Bot:
    def __init__(self, owner, zone):
        self.owner = owner
        self.zone = ZoneInfo(zone)
        self.pending = self.last_lift = None

    def handle(self, message):
        if private_sender(message) != self.owner:
            return None
        text = message.get('text', '').strip()
        cmd = text.lower()
        day = datetime.fromtimestamp(message['date'], self.zone).date().isoformat()
        if cmd in ('/start', '/help', ''):
            return HELP
        if cmd in ('/today', 'today', 'how many calories do i have left?'):
            return summary(day)
        if cmd == '/cancel':
            self.pending = None
            return 'Preview discarded.'
        if cmd.startswith('/save'):
            if not self.pending or cmd != self.pending[0]:
                return 'No matching preview. Send the entry again.'
            _, path, data, label = self.pending
            self.pending = None
            if path == 'daily/calories' and api('daily?date=' + data['date'])['food_entry_count']:
                return 'Not saved: food entries already determine this day’s total.'
            api(path, data)
            if path == 'exercises':
                self.last_lift = data
            return f"Saved {data['date']}: {label}"

        self.pending = None
        if cmd in ('/again', 'another set', 'same again'):
            if not self.last_lift or self.last_lift['date'] != day:
                return 'Send a lift first today.'
            path, data = 'exercises', dict(self.last_lift, sets=1)
            label = f"{data['exercise_name']}: 1 × {data['weight_lbs']:g} lb × {data['reps']} reps"
        else:
            try:
                path, data, label = entry(parse(text))
            except (ValueError, KeyError, TypeError):
                return 'Could not parse one entry. Nothing saved.\n' + HELP
            if path == 'foods':
                if not text.startswith('/food '):
                    label += ' (estimated)'
                daily = api('daily?date=' + day)
                if not daily['food_entry_count'] and daily['calories'] is not None:
                    label += f"\nFood totals will replace the displayed {daily['calories']} kcal manual total."
        action = f"/save_{message['message_id']}"
        self.pending = action, path, dict(data, date=day), label
        return f'{day}: {label}\nTap {action} to save or /cancel.'


def run():
    token = os.environ['TELEGRAM_BOT_TOKEN']
    bot = Bot(int(os.environ['TELEGRAM_OWNER_ID']), os.environ['WORKOUT_TIMEZONE'])
    cursor = Path(os.environ['STATE_DIRECTORY']) / 'offset'
    offset = int(cursor.read_text() if cursor.exists() else os.environ['TELEGRAM_INITIAL_OFFSET'])
    while True:
        try:
            updates = telegram(token, 'getUpdates', offset=offset, timeout=25, allowed_updates=['message'])
        except ERRORS as exc:
            print('Telegram poll failed:', type(exc).__name__, flush=True)
            time.sleep(5)
            continue
        for update in updates:
            # Advance before any non-idempotent API write. Never replay a save after restart.
            offset = update['update_id'] + 1
            tmp = cursor.with_suffix('.tmp')
            tmp.write_text(str(offset))
            tmp.replace(cursor)
            try:
                reply = bot.handle(update.get('message', {}))
            except ERRORS as exc:
                print('Request failed:', type(exc).__name__, flush=True)
                reply = 'Request failed. Check /today before retrying. For direct commands see /help.'
            if reply:
                try:
                    telegram(token, 'sendMessage', chat_id=bot.owner, text=reply)
                except ERRORS as exc:
                    print('Reply failed:', type(exc).__name__, flush=True)


if __name__ == '__main__':
    run()
