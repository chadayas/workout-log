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

    def resolve(self, row, outcome, original=None, data=None, target=None):
        with self.db:
            self.db.execute('UPDATE messages SET outcome=? WHERE id=?', (outcome, row))
            if data is not None:
                self.db.execute('''UPDATE messages SET outcome=?, confirmed_entry=?, target=?
                                   WHERE id=?''', ('corrected' if original else 'accepted',
                                   json.dumps(data), json.dumps(target), original or row))
