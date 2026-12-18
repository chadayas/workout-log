#!/usr/bin/env python3
"""Private Telegram long polling client for the local workout API."""

import json
import os
import re
import time
from contextvars import ContextVar
from datetime import datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__:
    from . import tools
    from .chat_history import History
else:
    import tools
    from chat_history import History

active_calls = ContextVar('active_calls', default=None)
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
/foods — today's meal IDs; /edit ID KCAL or /delete ID
/workouts 7 and /weights 7 — history (1–90 days)
/target — calorie goal
/correct /lift bench press 215 10 3 — replace a preview before saving
/cancel — reject preview
/history — retention and example count
/stats — today's food latency and cache measurements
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
    started = time.perf_counter()
    success = False
    try:
        result = request(API + path, data, {'X-API-Key': os.environ['WORKOUT_LOG_API_TOKEN']})
        if data is not None and result.get('ok') is not True:
            raise RuntimeError('Unconfirmed workout write')
        success = True
        return result
    finally:
        calls = active_calls.get()
        if calls is not None:
            calls.append(('Workout API write' if data is not None else 'Workout API read',
                          (time.perf_counter() - started) * 1000, success))


def generate(messages, trace, schema=None):
    trace.setdefault('source', 'qwen' if schema else 'chat')
    start = time.monotonic()
    result = None
    try:
        payload = {'messages': messages, 'temperature': 0, 'max_tokens': 128}
        if schema:
            payload['json_schema'] = schema
        result = request(QWEN, payload, timeout=150)
    finally:
        elapsed = (time.monotonic() - start) * 1000
        trace['model_ms'] = trace.get('model_ms', 0) + round(elapsed)
        trace.setdefault('calls', []).append(('Qwen', elapsed, result is not None,
                                             result.get('timings') if result else None))
    usage = result.get('usage', {})
    output = result['choices'][0]['message']['content']
    trace.setdefault('output', output)
    trace['model'] = result.get('model')
    for key in ('prompt', 'completion'):
        trace[key] = trace.get(key, 0) + usage.get(key + '_tokens', 0)
    return output


def parse(text, trace):
    if not text.startswith('/'):
        if len(text) > 500:
            raise ValueError
        return tools.call(text, generate, trace)
    trace['source'] = 'parser'
    command, _, args = text.partition(' ')
    if command == '/weight':
        weight = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(kg|lbs?)?', args.strip(), re.I)
        if not weight:
            raise ValueError
        lb = float(weight[1])
        return dict(kind='weight', lb=round(lb * 2.20462262, 2) if (weight[2] or '').lower() == 'kg' else lb)
    if command == '/lift':
        name, lb, reps, sets = args.rsplit(None, 3)
        return dict(kind='lift', name=name, lb=lb, reps=reps, sets=sets)
    if command == '/calories':
        return dict(kind='calories', kcal=args)
    if command == '/food':
        parts = args.rsplit(None, 4)
        if len(parts) == 5 and parts[1].isdigit() and not re.fullmatch(r'cals?|kcals?|calories', parts[-1], re.I):
            name, kcal, protein, carbs, fat = parts
            return dict(kind='food', name=name, kcal=kcal, protein=protein, carbs=carbs, fat=fat)
        meal = re.fullmatch(r'(.+?)\s+(\d+)\s*(?:cals?|kcals?|calories)?', args.strip(), re.I)
        if meal:
            trace['calories_only'] = True
            return dict(kind='food', name=meal[1], kcal=meal[2], protein=0, carbs=0, fat=0)
    if command in ('/weights', '/workouts'):
        days = int(args or 7)
        if 1 <= days <= 90:
            return dict(kind='weight_history' if command == '/weights' else 'workout_history', days=days)
    if command == '/edit':
        food_id, kcal = map(int, args.split())
        if 0 <= kcal <= 100000:
            return dict(kind='update_food', id=food_id, kcal=kcal)
    if command == '/delete':
        return dict(kind='delete_food', id=int(args))
    if command == '/target':
        return dict(kind='calorie_target')
    if command == '/again':
        return dict(kind='repeat_set')
    raise ValueError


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


def calorie_line(day, daily):
    target = api('settings/calorie-target')['calorie_target']
    kcal = daily['calories'] or 0
    balance = f'{target-kcal} remaining' if kcal <= target else f'{kcal-target} over target'
    return f'{day}: {kcal}/{target} kcal ({balance})'


def summary(day):
    daily = api('daily?date=' + day)
    weight = daily['body_weight_lbs']
    lines = [calorie_line(day, daily),
             f"Protein {daily['protein_g']}g, carbs {daily['carbs_g']}g, fat {daily['fat_g']}g",
             'No weigh-in' if weight is None else f'Weight: {weight:g} lb']
    for row in api('exercises?date=' + day):
        lines.append(f"{row['exercise_name']}: {row['sets']} × {row['weight_lbs']:g} lb × {row['reps']}")
    return '\n'.join(lines)[:4000]


def read_tool(values, day):
    kind = values['kind']
    if kind == 'dashboard':
        return summary(day)
    if kind == 'calorie_target':
        return f"Daily target: {api('settings/calorie-target')['calorie_target']} kcal."
    metric = 'weight' if kind == 'weight_history' else 'workouts'
    days = values['days']
    rows = api(f'history/{metric}?end={day}&days={days}')
    lines = [f'{metric.title()}, last {days} days through {day}:']
    if not rows:
        return lines[0] + ' no entries.'
    for r in rows:
        if metric == 'weight':
            lines.append(f"{r['date']}: {r['body_weight_lbs']:g} lb")
        else:
            lines.append(f"{r['date']}: {r['exercise_name']} {r['sets']} × {r['weight_lbs']:g} lb × {r['reps']}")
    return '\n'.join(lines)


def adjust(values, day):
    foods = api('foods?date=' + day)['entries']
    if 'id' in values:
        matches = [f for f in foods if f['id'] == values['id']]
    else:
        name = values['name'].strip().casefold()
        matches = [f for f in foods if name in f['food_name'].casefold()]
    if len(matches) != 1:
        raise ValueError
    food = matches[0]
    data = dict(food_name=food['food_name'], previous_calories=food['calories'])
    label = f"#{food['id']} {food['food_name']} ({food['calories']} kcal)"
    if values['kind'] == 'delete_food':
        data['action'] = 'delete'
        label = 'Delete ' + label
    else:
        data.update(action='update', calories=values['kcal'])
        label = f"Change {label} to {values['kcal']} kcal (macros unchanged)"
    return f"foods/{food['id']}/adjust", data, label


def answer(question, facts, trace):
    # The API record is authoritative even if the second generation fails.
    if not question:
        return facts
    try:
        reply = generate([
            {'role': 'system', 'content': 'Answer in one short sentence using only the tool result. Copy numbers exactly. Do not claim actions not in the result.'},
            {'role': 'user', 'content': f'Question: {question}\nTool result: {facts[:700]}'},
        ], trace).strip()
    except ERRORS:
        return facts
    # A small model often paraphrases incorrectly. Only use a generated summary
    # when it preserves the complete sequence of values for a read-only result.
    numbers = r'\d+(?:\.\d+)?'
    if (not reply or len(reply) > 300 or re.search(r'\b(saved|logged|deleted|updated)\b', reply, re.I)
            or re.findall(numbers, reply) != re.findall(numbers, facts)):
        return facts
    return reply


def private_sender(message):
    sender = message.get('from', {}).get('id')
    chat = message.get('chat', {})
    if chat.get('type') == 'private' and chat.get('id') == sender:
        return sender
    return None


def training_target(path, data):
    # Match the model's JSON schema, not the API payload or its calendar date.
    if path.endswith('/adjust'):
        target = dict(kind=data['action'] + '_food', name=data['food_name'])
        if data['action'] == 'update':
            target['kcal'] = data['calories']
        return target
    if path == 'daily/weight':
        return dict(kind='weight', lb=data['body_weight_lbs'])
    if path == 'daily/calories':
        return dict(kind='calories', kcal=data['calories'])
    if path == 'exercises':
        return dict(kind='lift', name=data['exercise_name'], lb=data['weight_lbs'],
                    reps=data['reps'], sets=data['sets'])
    quantity, _, name = data['food_name'].partition(' × ')
    if name and quantity.isdigit() and 1 <= int(quantity) <= 100 and data['calories'] % int(quantity) == 0:
        return dict(kind='food', name=name, quantity=int(quantity), kcal=data['calories'] // int(quantity))
    return dict(kind='food', name=data['food_name'], quantity=1, kcal=data['calories'])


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
        self.reply_row = None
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
        if cmd == '/stats':
            midnight = datetime.now(self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
            return self.history.food_stats(midnight.timestamp(), (midnight + timedelta(days=1)).timestamp())
        if cmd == '/history':
            count = self.history.db.execute('SELECT COUNT(*) FROM training_examples').fetchone()[0]
            return f'Private server history: {self.history.days} days. {count} confirmed training examples. /delete_history to erase.'
        start = time.monotonic()
        row = self.history.start(message)
        trace = {'calls': []}
        token = active_calls.set(trace['calls'])
        try:
            reply = self.respond(message, text, cmd, row, trace)
        except ERRORS as exc:
            print('Request failed:', type(exc).__name__, flush=True)
            trace['outcome'] = 'failed'
            reply = 'Request failed. Check /today before retrying. For direct commands see /help.'
        finally:
            active_calls.reset(token)
        self.history.finish(row, trace, reply, round((time.monotonic() - start) * 1000))
        self.reply_row = row
        return reply

    def discard(self, outcome):
        if self.pending:
            self.history.resolve(self.pending[4], outcome)
        self.pending = self.correction_id = None

    def chat(self, text, day, trace):
        trace['source'] = 'chat'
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
        if cmd in ('another set', 'same again'):
            text = cmd = '/again'
        if cmd == '/today':
            return summary(day)
        if cmd == '/foods':
            rows = api('foods?date=' + day)['entries']
            return '\n'.join(f"#{r['id']} {r['food_name']}: {r['calories']} kcal" for r in rows) or 'No foods logged today.'
        if self.correction_id and re.match(r'^(?:actually|correction|i meant)[,: ]+', cmd):
            replacement = re.sub(r'^(?:actually|correction|i meant)[,: ]+', '', text, flags=re.I)
            text = '/correct ' + replacement
            cmd = text.lower()
        if cmd == '/cancel':
            self.discard('rejected')
            return 'Preview discarded.'
        if cmd.startswith('/save'):
            if not self.pending or cmd != self.pending[0]:
                return 'No matching preview. Send the entry again.'
            _, path, data, label, preview, original, question = self.pending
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
            facts = f"Saved {data['date']}: {label.splitlines()[0]}"
            if path.startswith('foods') or path == 'daily/calories':
                try:
                    totals = calorie_line(data['date'], api('daily?date=' + data['date']))
                except ERRORS:
                    return facts + '\nTotals unavailable. Check /today.'
                follow_up = question if question and '?' in question else None
                facts += '\n' + answer(follow_up, totals, trace)
            return facts

        original = None
        if cmd.startswith('/correct '):
            original = self.correction_id
            if not original:
                return 'Send an entry first. Corrections apply before saving only.'
            text = text.split(maxsplit=1)[1]
            trace['original'] = original
            self.discard('rejected')
            self.correction_id = original
        try:
            values = parse(text, trace)
            kind = values['kind']
            question = text if trace['source'] == 'qwen' else None
            if kind == 'chat':
                return self.chat(text, day, trace)
            if kind in tools.READ:
                return answer(question, read_tool(values, day), trace)
            if kind == 'repeat_set':
                if not self.last_lift or self.last_lift['date'] != day:
                    return 'Send a lift first today.'
                values = training_target('exercises', self.last_lift)
                values['sets'] = 1
            if kind in ('update_food', 'delete_food'):
                path, data, label = adjust(values, day)
            else:
                path, data, label = entry(values)
        except (ValueError, KeyError, TypeError):
            trace['outcome'] = 'invalid'
            if not original and not self.pending:
                self.correction_id = row
            return 'No unambiguous entry. Nothing saved. Check /foods for meal IDs or /help for commands.'
        if not original:
            self.discard('superseded')
        if path == 'foods':
            if trace.get('calories_only'):
                unit = f" at {trace['kcal_each']} kcal each" if trace.get('quantity', 1) > 1 else ''
                label = f"{data['food_name']}{unit}: {data['calories']} kcal (macros not provided)"
            elif trace.get('estimated'):
                label += ' (estimated)'
            current = api('daily?date=' + day)['calories'] or 0
            label = f"Add {label}\nDaily total: {current} → {current + data['calories']} kcal"
        action = f"/save_{message['message_id']}"
        self.correction_id = original or row
        trace.update(outcome='pending', preview=json.dumps(data))
        self.pending = action, path, dict(data, date=day), label, row, original, question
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
            message = update.get('message', {})
            reply = bot.handle(message)
            if reply:
                row = bot.reply_row
                for start in range(0, len(reply), 4000):
                    started = time.perf_counter()
                    success = False
                    try:
                        telegram(token, 'sendMessage', chat_id=bot.owner, text=reply[start:start + 4000])
                        success = True
                    except ERRORS as exc:
                        print('Reply failed:', type(exc).__name__, flush=True)
                        break
                    finally:
                        if row:
                            with history.db:
                                history.record_call(row, 'Telegram send', (time.perf_counter() - started) * 1000, success)


if __name__ == '__main__':
    run()
