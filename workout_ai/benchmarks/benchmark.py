#!/usr/bin/env python3
"""Run on the workout-ai host. Print a JSON report; no workout data is read or saved."""

import json
import subprocess
from datetime import datetime, timezone
from statistics import mean
from time import perf_counter
from urllib.request import Request, urlopen


URL = 'http://127.0.0.1:8181/v1/chat/completions'
OPTIONS = dict(temperature=0, max_tokens=60, stream=True, cache_prompt=False)
CASES = {
    'exercise': (
        'Extract exercise, weight_lbs, reps, sets as JSON only: bench press 225 lbs for 10 reps, 3 sets.',
        {'exercise': 'bench press', 'weight_lbs': 225, 'reps': 10, 'sets': 3},
    ),
    'weight': (
        'Extract body_weight_lbs as JSON only: I weighed 201.4 lbs this morning.',
        {'body_weight_lbs': 201.4},
    ),
    'calories': (
        'Extract calories as JSON only: lunch was 640 kcal.',
        {'calories': 640},
    ),
}


def measure(prompt, expected):
    payload = dict(OPTIONS, messages=[{'role': 'user', 'content': prompt}])
    request = Request(URL, json.dumps(payload).encode(), {'Content-Type': 'application/json'})
    first = timings = None
    parts = []
    start = perf_counter()
    with urlopen(request, timeout=180) as stream:
        for line in stream:
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                break
            event = json.loads(data)
            if 'error' in event:
                raise RuntimeError(event['error'])
            if 'timings' in event:
                timings = event['timings']
            for choice in event['choices']:
                text = choice['delta'].get('content')
                if text:
                    if first is None:
                        first = perf_counter()
                    parts.append(text)
        else:
            raise RuntimeError('Incomplete stream')
    elapsed = perf_counter() - start
    if first is None or not timings:
        raise RuntimeError('Missing response text or llama.cpp timings')
    response = ''.join(parts).strip()
    try:
        parsed = json.loads(response.removeprefix('```json').removesuffix('```').strip())
    except json.JSONDecodeError:
        parsed = None
    memory = subprocess.check_output(['systemctl', 'show', 'workout-ai', '-p', 'MemoryCurrent', '--value'])
    return {
        'model': event['model'], 'runtime': event['system_fingerprint'],
        'response': response, 'fields_match': parsed == expected,
        'ttft_ms': round((first - start) * 1000, 2), 'elapsed_ms': round(elapsed * 1000, 2),
        'service_memory_bytes_after_request': int(memory), 'timings': timings,
    }


def main():
    report = {'started_utc': datetime.now(timezone.utc).isoformat(), 'options': OPTIONS, 'cases': {}}
    for name, (prompt, expected) in CASES.items():
        samples = [measure(prompt, expected) for _ in range(2)]
        averages = {key: mean(s[key] for s in samples) for key in ('ttft_ms', 'elapsed_ms')}
        for key in ('prompt_per_second', 'predicted_per_second'):
            averages[key] = mean(s['timings'][key] for s in samples)
        report['cases'][name] = {
            'prompt': prompt, 'expected': expected, 'samples': samples, 'mean': averages,
        }
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
