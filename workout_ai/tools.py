"""Closed JSON tool vocabulary shared by llama.cpp and the Telegram dispatcher."""

import json
import re


SIGNATURES = {
    'food': 'name quantity kcal',
    'lift': 'name lb reps sets',
    'weight': 'lb',
    'update_food': 'name kcal',
    'delete_food': 'name',
    'dashboard': '',
    'workout_history': 'days',
    'weight_history': 'days',
    'calorie_target': '',
    'repeat_set': '',
    'chat': '',
}


def signature(kind, args):
    properties = {'kind': {'const': kind}}
    for key in args.split():
        properties[key] = {'type': {'name': 'string', 'lb': 'number'}.get(key, 'integer')}
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


SCHEMAS = {k: signature(k, v) for k, v in SIGNATURES.items()}
PROMPT = '''Call one tool as JSON. Use kind and its fields:
''' + '\n'.join(f'{k}: {v}' for k, v in SIGNATURES.items()) + '''
food = eaten meal. Copy food name, quantity (default 1), kcal PER ITEM (estimate if missing). For a meal plus a question log food first.
lift = exercise in pounds; default sets 1. weight = body weigh-in.
update_food changes calories of a saved meal. delete_food removes it.
dashboard = today's progress or remaining calories. calorie_target = goal. History days default 7.
Use chat for advice, conversation or unclear messages.'''


READ = ('dashboard', 'workout_history', 'weight_history', 'calorie_target', 'chat')
READ_PROMPT = '''Select one JSON tool by kind:
chat: advice, explanations or general questions
dashboard: calories left or today's progress
calorie_target: calorie goal
weight_history(days): past weights
workout_history(days): past exercises
Default days 7.'''


_SMALL = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split()
_COUNTS = {word: n for n, word in enumerate(_SMALL)}
for _tens, _word in enumerate('twenty thirty forty fifty sixty seventy eighty ninety'.split(), 2):
    _COUNTS[_word] = _tens * 10
    for _unit in range(1, 10):
        _COUNTS[f'{_word} {_SMALL[_unit]}'] = _tens * 10 + _unit
_COUNTS['one hundred'] = 100
_COUNT = re.compile(r'\b(?:\d+(?:\.\d+)?|' + '|'.join(reversed(_COUNTS)) + r')\b')


def _meal_quantity(text, amount):
    if (re.match(r'[\s,]*(?:in\s+)?(?:total|altogether|combined)\b', text[amount.end():], re.I)
            or re.search(r'\b(?:total|combined)(?:\s+of)?\s*$', text[:amount.start()], re.I)):
        return 1
    prefix = text[:amount.start()].lower().replace('-', ' ')
    counts = list(_COUNT.finditer(prefix))
    if counts and re.fullmatch(r'\s*[x×]?\s*', prefix[counts[-1].end():]):
        count = counts[-1].group()
    elif re.search(r'\b(?:each|apiece|per item)\b', text, re.I):
        if len(counts) != 1:
            raise ValueError('Ambiguous count')
        count = counts[0].group()
    else:
        return 1
    return _COUNTS[count] if count in _COUNTS else int(count)


def call(text, generate, trace):
    # Keep standalone questions read-only; allow a meal followed by a question.
    prompt, allowed = PROMPT, tuple(SCHEMAS)
    if re.match(r'(?:please )?(?:change|update|edit|adjust|remove|delete)\b', text, re.I):
        prompt = 'Choose update_food to change meal calories, delete_food to remove a meal. Copy name and kcal.'
        allowed = ('update_food', 'delete_food')
    elif re.search(r'\bhistory\b', text, re.I) and re.search(r'\b(weight|workouts?|exercises?|weigh-ins?)\b', text, re.I):
        prompt = 'Choose weight_history for past weigh-ins or workout_history for exercise records. Return days (default 7).'
        allowed = ('weight_history', 'workout_history')
    elif (_COUNT.match(text.lower()) and
          re.search(r'\d+\s*(?:kcals?|cals?|calories)\b[^?]+[,;.!]\s*(?:what|how)\b', text, re.I)):
        allowed = ('food', *READ)
    elif re.match(r'(?:what|how|why|show|tell|is|are|should|recommend|explain|history)\b', text, re.I) or (
            not re.search(r'\b(?:ate|had|log|add|did|drank)\b', text, re.I)
            and re.search(r'\?|\bhistory\b', text, re.I)):
        prompt, allowed = READ_PROMPT, READ
    elif re.match(r'(?:i )?(?:weighed|weigh|weight|weigh-in)\b', text, re.I):
        prompt, allowed = 'Return JSON kind weight with lb for a weigh-in, else chat.', ('weight', 'chat')
    schema = {'oneOf': [SCHEMAS[k] for k in allowed]}
    messages = [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': text}]
    values = json.loads(generate(messages, trace, schema=schema))
    kind = values['kind']
    if kind not in allowed or set(values) != {'kind', *SIGNATURES[kind].split()}:
        raise ValueError('Unknown tool signature')
    for key, value in values.items():
        if key in ('name', 'kind'):
            if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 100:
                raise ValueError('Invalid text')
        elif type(value) is not int and not (key == 'lb' and type(value) is float):
            raise ValueError('Invalid tool argument')
        elif not 0 <= value <= 100000:
            raise ValueError('Invalid number')
    if kind in ('lift', 'weight', 'update_food'):
        numbers = {float(n) for n in re.findall(r'\d+(?:\.\d+)?', text)}
        required = ('lb', 'reps') if kind == 'lift' else ('lb',) if kind == 'weight' else ('kcal',)
        if any(values[k] not in numbers for k in required):
            raise ValueError('Unverified numeric argument')
        if kind == 'lift' and values['sets'] != 1 and values['sets'] not in numbers:
            raise ValueError('Unverified set count')
        if kind == 'weight' and re.search(r'\bkg\b', text, re.I):
            values['lb'] = round(values['lb'] * 2.20462262, 2)
    if kind in ('weight_history', 'workout_history') and not 1 <= values['days'] <= 90:
        raise ValueError('Invalid history range')
    if kind == 'food':
        quantity = values.pop('quantity')
        kcal = values['kcal']
        # Numbers with units are authoritative. In “N K cal <item>”, K is per item.
        amounts = list(re.finditer(r'(?<![\d.,-])\b(\d+)\s*(?:kcals?|cals?|calories)\b', text, re.I))
        if len(amounts) > 1:
            raise ValueError('Multiple calorie amounts')
        if amounts:
            amount = amounts[0]
            quantity = _meal_quantity(text, amount)
            kcal = int(amount[1])
        if not 1 <= quantity <= 100 or not 0 < kcal * quantity <= 100000:
            raise ValueError('Invalid meal quantity')
        if not any(word in text.casefold() for word in values['name'].casefold().split() if len(word) > 1):
            raise ValueError('Unverified meal name')
        if quantity > 1:
            values['name'] = f"{quantity} × {values['name']}"
        values['kcal'] = quantity * kcal
        trace.update(calories_only=bool(amounts), estimated=not amounts, quantity=quantity, kcal_each=kcal)
        if amounts:
            values.update(protein=0, carbs=0, fat=0)
        else:
            nutrition = [{'role': 'user', 'content': f"Estimate TOTAL protein, carbs, fat in grams for {values['name']} ({values['kcal']} kcal). Return JSON."}]
            macro_schema = {'type': 'object', 'properties': {k: {'type': 'number'} for k in ('protein', 'carbs', 'fat')},
                            'required': ['protein', 'carbs', 'fat'], 'additionalProperties': False}
            macros = json.loads(generate(nutrition, trace, schema=macro_schema))
            for key in macro_schema['required']:
                values[key] = macros[key]
    return values
