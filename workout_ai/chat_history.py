"""Owner-only training history, separate from the workout database."""

import json
import os
import sqlite3
import time


class History:
    def __init__(self, path, days=30):
        if days < 1:
            raise ValueError('WORKOUT_HISTORY_DAYS must be positive')
        self.days = days
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.executescript('''
            PRAGMA secure_delete=ON;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at INTEGER NOT NULL,
                telegram_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                reply TEXT,
                source TEXT NOT NULL DEFAULT 'command',
                model TEXT, model_output TEXT, model_ms INTEGER,
                prompt_tokens INTEGER, completion_tokens INTEGER,
                latency_ms INTEGER,
                preview TEXT, outcome TEXT NOT NULL DEFAULT 'interrupted',
                original_id INTEGER, confirmed_entry TEXT, target TEXT
            );
            CREATE INDEX IF NOT EXISTS messages_time ON messages(received_at);
            CREATE TABLE IF NOT EXISTS call_metrics (
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                component TEXT NOT NULL, elapsed_ms REAL NOT NULL, success INTEGER NOT NULL,
                cached_tokens INTEGER, evaluated_tokens INTEGER, prompt_ms REAL,
                generated_tokens INTEGER, generation_ms REAL
            );
            CREATE INDEX IF NOT EXISTS metrics_message ON call_metrics(message_id);
            CREATE VIEW IF NOT EXISTS training_examples AS
                SELECT id, text AS input, target, outcome FROM messages
                WHERE outcome IN ('accepted', 'corrected') AND target IS NOT NULL
                AND original_id IS NULL AND source IN ('qwen', 'parser')
                AND substr(text, 1, 1) != '/';
            UPDATE messages SET outcome='expired' WHERE outcome='pending';
        ''')
        self.prune()

    def prune(self):
        with self.db:
            self.db.execute('DELETE FROM messages WHERE received_at <= ?',
                            (int(time.time()) - self.days * 86400,))

    def clear(self):
        with self.db:
            self.db.execute('DELETE FROM messages')

    def start(self, message):
        with self.db:
            return self.db.execute(
                'INSERT INTO messages(received_at, telegram_id, text) VALUES (?, ?, ?)',
                (int(time.time()), message['message_id'], message['text']),
            ).lastrowid

    def finish(self, row, trace, reply, elapsed):
        with self.db:
            self.db.execute('''UPDATE messages SET reply=:reply, latency_ms=:latency,
                source=:source, model=:model, model_output=:output, model_ms=:model_ms,
                prompt_tokens=:prompt, completion_tokens=:completion, preview=:preview,
                outcome=:outcome, original_id=:original WHERE id=:id''', {
                    'id': row, 'reply': reply, 'latency': elapsed, 'source': trace.get('source', 'command'),
                    'model': trace.get('model'), 'output': trace.get('output'), 'model_ms': trace.get('model_ms'),
                    'prompt': trace.get('prompt'), 'completion': trace.get('completion'),
                    'preview': trace.get('preview'), 'outcome': trace.get('outcome', 'handled'),
                    'original': trace.get('original'),
                })

            for call in trace.get('calls', ()):
                self.record_call(row, *call)

    def record_call(self, row, component, elapsed, success, timings=None):
        timing = timings or {}
        self.db.execute('''INSERT INTO call_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (row, component, elapsed, success, timing.get('cache_n'),
                         timing.get('prompt_n'), timing.get('prompt_ms'),
                         timing.get('predicted_n'), timing.get('predicted_ms')))

    def food_stats(self, start, end):
        food = '''WITH food AS (SELECT id, telegram_id, latency_ms, model_ms FROM messages
                  WHERE received_at>=? AND received_at<? AND json_extract(preview, '$.food_name') IS NOT NULL) '''
        count, latency, models, model_ms = self.db.execute(
            food + 'SELECT COUNT(*), AVG(latency_ms), COUNT(model_ms), AVG(model_ms) FROM food',
            (start, end)).fetchone()
        if not count:
            return 'No food previews recorded today.'
        lines = [f'Food previews today: {count} (including corrections)',
                 f'Average preview: {latency/1000:.2f}s']
        if models:
            lines.append(f'Qwen: {model_ms/1000:.2f}s average across {models} previews')
        metrics = self.db.execute(food + '''
            SELECT component, COUNT(*), AVG(elapsed_ms), SUM(cached_tokens), SUM(evaluated_tokens),
                   SUM(prompt_ms), SUM(generated_tokens), SUM(generation_ms)
            FROM call_metrics WHERE success AND message_id IN (
                SELECT id FROM food UNION SELECT messages.id FROM messages
                JOIN food ON messages.text='/save_' || food.telegram_id
            ) GROUP BY component''', (start, end))
        for component, count, ms, cached, evaluated, prompt, generated, generation in metrics:
            if component == 'Qwen':
                if cached is not None and evaluated is not None and cached + evaluated:
                    lines.append(f'Prompt cache: {cached}/{cached+evaluated} tokens reused')
                if prompt and generation:
                    lines.append(f'Prompt: {evaluated*1000/prompt:.1f} tok/s; generation: {generated*1000/generation:.1f} tok/s')
            else:
                lines.append(f'{component}: {ms:.1f} ms/call (n={count})')
        return '\n'.join(lines)

    def resolve(self, row, outcome, original=None, data=None, target=None):
        with self.db:
            self.db.execute('UPDATE messages SET outcome=? WHERE id=?', (outcome, row))
            if data is not None:
                self.db.execute('''UPDATE messages SET outcome=?, confirmed_entry=?, target=?
                                   WHERE id=?''', ('corrected' if original else 'accepted',
                                   json.dumps(data), json.dumps(target), original or row))
