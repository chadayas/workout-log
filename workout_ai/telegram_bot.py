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

if __package__:
    from .chat_history import History
else:
    from chat_history import History

API = 'http://127.0.0.1:5000/api/'
QWEN = 'http://127.0.0.1:8181/v1/chat/completions'
HELP = '''Ask a question or send an entry, e.g. “bench press 225 for 10”, “I ate two eggs” or “fries 320 cals”. Review before saving.
/weight 201.4 (lb, or add kg)
/lift bench press 225 10 3 (lb, reps, sets)
/again — repeat one saved set
/food fries 320 cals — add calories; macros optional
/food chicken bowl 720 52 78 21 (kcal, protein, carbs, fat in g)
/calories 2100 — set daily total, not a meal
/today — dashboard and workouts
/correct /lift bench press 215 10 3 — replace a preview before saving
/cancel — reject preview
/history — retention and example count
/delete_history — erase private chat history, not workouts'''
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


def generate(messages, trace, structured=False):
    trace['source'] = 'qwen' if structured else 'chat'
    start = time.monotonic()
    try:
        payload = {'messages': messages, 'temperature': 0, 'max_tokens': 128}
        if structured:
            payload['response_format'] = {'type': 'json_object'}
        result = request(QWEN, payload, timeout=150)
    finally:
        trace['model_ms'] = round((time.monotonic() - start) * 1000)
    usage = result.get('usage', {})
    trace.update(model=result.get('model'), output=result['choices'][0]['message']['content'],
                 prompt=usage.get('prompt_tokens'), completion=usage.get('completion_tokens'))
    return trace['output']


def interpret(text, trace):
    prompt = '''Return JSON for ONE entry. Use one of these forms:
{"kind":"weight","lb":201.4}
{"kind":"lift","name":"bench press","lb":225,"reps":10,"sets":1}
{"kind":"food","name":"two eggs","kcal":144,"protein":13,"carbs":1,"fat":10}
Estimate food macros in grams. Default sets to 1. Never invent weights or reps. If unclear return {"kind":"unknown"}.'''
    messages = [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': text}]
    return json.loads(generate(messages, trace, structured=True))


def parse(text, trace):
    trace['source'] = 'parser'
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
    total = re.fullmatch(r'(?:/calories|(?:set )?(?:my )?(?:daily total|total calories)(?: to| is)?)\s+(\d+)(?:\s*(?:cals?|kcal|calories))?', text, re.I)
    if total:
        return dict(kind='calories', kcal=total[1])
    food = text.removeprefix('/food ').strip()
    if text.startswith('/food '):
        parts = food.rsplit(None, 4)
        if len(parts) == 5 and parts[1].isdigit() and not re.fullmatch(r'cals?|kcals?|calories', parts[-1], re.I):
            name, kcal, protein, carbs, fat = parts
            return dict(kind='food', name=name, kcal=kcal, protein=protein, carbs=carbs, fat=fat)
    if not text.startswith('/') or text.startswith('/food '):
        meal = re.fullmatch(r'(?:(.*?)\s+)?(\d+)\s*(cals?|kcals?|calories)?[.!]?', food, re.I)
        if meal and (meal[3] or text.startswith('/food ')):
            name = re.sub(r'^(?:i ate|i had|add|log)\s+', '', meal[1] or '', flags=re.I)
            trace['calories_only'] = True
            return dict(kind='food', name=name or 'Calories', kcal=meal[2], protein=0, carbs=0, fat=0)
    if text.startswith('/') or len(text) > 500:
        raise ValueError
    values = interpret(text, trace)
    if values['kind'] not in ('food', 'lift', 'weight'):
        raise ValueError
    return values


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
        data = dict(food_name=name, calories=kcal, protein_g=p, carbs_g=c, fat_g=f, add_to_total=True)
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


def training_target(path, data):
    # Match the model's JSON schema, not the API payload or its calendar date.
    if path == 'daily/weight':
        return dict(kind='weight', lb=data['body_weight_lbs'])
    if path == 'daily/calories':
        return dict(kind='calories', kcal=data['calories'])
    if path == 'exercises':
        return dict(kind='lift', name=data['exercise_name'], lb=data['weight_lbs'],
                    reps=data['reps'], sets=data['sets'])
    return dict(kind='food', name=data['food_name'], kcal=data['calories'],
                protein=data['protein_g'], carbs=data['carbs_g'], fat=data['fat_g'])


class Bot:
    def __init__(self, owner, zone, history):
        self.history = history
        self.correction_id = None
        self.delete_action = None
        self.owner = owner
        self.zone = ZoneInfo(zone)
        self.pending = self.last_lift = None

    def prune(self):
        self.history.prune()
        if self.correction_id and not self.history.db.execute(
            'SELECT 1 FROM messages WHERE id=?', (self.correction_id,)
        ).fetchone():
            self.discard('expired')
        if self.last_lift and self.last_lift['date'] != datetime.now(self.zone).date().isoformat():
            self.last_lift = None

    def handle(self, message):
        if private_sender(message) != self.owner:
            return None
        text = message.get('text', '').strip()
        cmd = text.lower()
        if not text or cmd.startswith('/start '):
            return HELP
        if cmd == '/delete_history':
            self.delete_action = f"/erase_{message['message_id']}"
            return f'Erase all local chat history and training examples? Tap {self.delete_action} to confirm. Workouts and Telegram messages are not deleted.'
        erase = cmd == self.delete_action
        self.delete_action = None
        if erase:
            self.history.clear()
            self.pending = self.last_lift = self.correction_id = None
            return 'Local history and training examples erased. Workouts unchanged.'
        if cmd.startswith('/erase_'):
            return 'Confirmation expired. Use /delete_history.'
        if cmd == '/history':
            count = self.history.db.execute('SELECT COUNT(*) FROM training_examples').fetchone()[0]
            return f'Private server history: {self.history.days} days. {count} confirmed training examples. /delete_history to erase.'
        start = time.monotonic()
        row = self.history.start(message)
        trace = {}
        try:
            reply = self.respond(message, text, cmd, row, trace)
        except ERRORS as exc:
            print('Request failed:', type(exc).__name__, flush=True)
            trace['outcome'] = 'failed'
            reply = 'Request failed. Check /today before retrying. For direct commands see /help.'
        self.history.finish(row, trace, reply, round((time.monotonic() - start) * 1000))
        return reply

    def discard(self, outcome):
        if self.pending:
            self.history.resolve(self.pending[4], outcome)
        self.pending = self.correction_id = None

    def chat(self, text, day, trace):
        messages = [{'role': 'system', 'content': (
            'You are a fitness assistant. Answer briefly. You cannot save or change entries in chat. '
            'Do not claim anything was saved. Current dashboard:\n' + summary(day)[:600])}]
        turns = self.history.db.execute(
            "SELECT text, reply FROM messages WHERE source='chat' AND outcome='handled' "
            "AND received_at >= ? ORDER BY id DESC LIMIT 3", (int(time.time()) - 1800,)
        ).fetchall()
        for question, answer in reversed(turns):
            messages.extend([{'role': 'user', 'content': question[:250]},
                             {'role': 'assistant', 'content': answer[:400]}])
        messages.append({'role': 'user', 'content': text})
        return generate(messages, trace).strip() + '\n\nChat only — nothing saved.'

    def respond(self, message, text, cmd, row, trace):
        day = datetime.fromtimestamp(message['date'], self.zone).date().isoformat()
        if cmd in ('/start', '/help', ''):
            return HELP
        if cmd in ('/today', 'today', 'how many calories do i have left?'):
            return summary(day)
        if self.correction_id and re.match(r'^(?:actually|correction|i meant)[,: ]+', cmd):
            replacement = re.sub(r'^(?:actually|correction|i meant)[,: ]+', '', text, flags=re.I)
            text = '/correct ' + replacement
            cmd = text.lower()
        if not cmd.startswith('/') and cmd not in ('another set', 'same again') and len(text) <= 500:
            question = '?' in text or re.match(r'^(what|why|how|is|are|can|could|should|do|does|tell|explain|recommend)\b', cmd)
            if question and re.search(r'calories (?:do i have |are )?(?:left|remaining)|how many calories (?:have i|did i)', cmd):
                return summary(day)
            if question or not re.search(r'\d|\b(ate|had|weighed|log|add|breakfast|lunch|dinner|snack|drank|did|sets?|reps?)\b', cmd):
                return self.chat(text, day, trace)
        if cmd == '/cancel':
            self.discard('rejected')
            return 'Preview discarded.'
        if cmd.startswith('/save'):
            if not self.pending or cmd != self.pending[0]:
                return 'No matching preview. Send the entry again.'
            _, path, data, label, preview, original = self.pending
            self.pending = self.correction_id = None
            try:
                if path == 'daily/calories' and api('daily?date=' + data['date'])['food_entry_count']:
                    self.history.resolve(preview, 'blocked')
                    return 'Not saved: food entries already determine this day’s total.'
                api(path, data)
            except ERRORS:
                self.history.resolve(preview, 'unconfirmed')
                raise
            self.history.resolve(preview, 'accepted', original, data, training_target(path, data))
            if path == 'exercises':
                self.last_lift = data
            return f"Saved {data['date']}: {label}"

        original = None
        if cmd.startswith('/correct '):
            original = self.correction_id
            if not original:
                return 'Send an entry first. Corrections apply before saving only.'
            text = text.split(maxsplit=1)[1]
            trace['original'] = original
            self.discard('rejected')
            self.correction_id = original
        else:
            self.discard('superseded')
        if cmd in ('/again', 'another set', 'same again'):
            if not self.last_lift or self.last_lift['date'] != day:
                return 'Send a lift first today.'
            path, data = 'exercises', dict(self.last_lift, sets=1)
            label = f"{data['exercise_name']}: 1 × {data['weight_lbs']:g} lb × {data['reps']} reps"
        else:
            try:
                path, data, label = entry(parse(text, trace))
            except (ValueError, KeyError, TypeError):
                trace['outcome'] = 'invalid'
                if not original:
                    self.correction_id = row
                return 'Could not parse one entry. Nothing saved. Use /correct followed by a command.\n' + HELP
            if path == 'foods':
                if trace.get('calories_only'):
                    label = f"{data['food_name']}: {data['calories']} kcal (macros not provided)"
                elif trace['source'] == 'qwen':
                    label += ' (estimated)'
                current = api('daily?date=' + day)['calories'] or 0
                label = f"Add {label}\nDaily total: {current} → {current + data['calories']} kcal"
        action = f"/save_{message['message_id']}"
        self.correction_id = original or row
        trace.update(outcome='pending', preview=json.dumps(data))
        self.pending = action, path, dict(data, date=day), label, row, original
        return f'{day}: {label}\nTap {action} to save, /cancel or send /correct followed by the replacement.'


def run():
    token = os.environ['TELEGRAM_BOT_TOKEN']
    state = Path(os.environ['STATE_DIRECTORY'])
    history = History(state / 'history.db', int(os.environ.get('WORKOUT_HISTORY_DAYS', '30')))
    bot = Bot(int(os.environ['TELEGRAM_OWNER_ID']), os.environ['WORKOUT_TIMEZONE'], history)
    cursor = state / 'offset'
    offset = int(cursor.read_text() if cursor.exists() else os.environ['TELEGRAM_INITIAL_OFFSET'])
    while True:
        bot.prune()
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
            reply = bot.handle(update.get('message', {}))
            if reply:
                try:
                    telegram(token, 'sendMessage', chat_id=bot.owner, text=reply)
                except ERRORS as exc:
                    print('Reply failed:', type(exc).__name__, flush=True)


if __name__ == '__main__':
    run()
