#!/usr/bin/env python3
"""Run interactively as root on clearmind-server to pair a dedicated Telegram bot."""

import os
import re
import secrets
import subprocess
import time
from getpass import getpass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bot import ERRORS, private_sender, telegram


CONFIG = Path('/etc/workout-telegram.env')
SERVICE = 'workout-telegram.service'


def pair(token):
    username = telegram(token, 'getMe')['username']
    if telegram(token, 'getWebhookInfo')['url']:
        raise SystemExit('This bot already has a webhook. Create a dedicated bot with @BotFather.')
    nonce = secrets.token_hex(16)
    print('Open this private link in Telegram and press Start within five minutes:')
    print(f'https://t.me/{username}?start={nonce}', flush=True)
    deadline = time.monotonic() + 300
    offset = 0
    while time.monotonic() < deadline:
        for update in telegram(token, 'getUpdates', offset=offset, timeout=20, allowed_updates=['message']):
            offset = update['update_id'] + 1
            message = update.get('message', {})
            sender = private_sender(message)
            if sender and message.get('text') == '/start ' + nonce:
                return sender, offset
    raise SystemExit('Pairing timed out. Run setup again.')


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run as root.')
    if CONFIG.exists():
        raise SystemExit(f'Already paired. Manage with systemctl status {SERVICE}.')
    token = getpass('Dedicated @BotFather bot token (hidden): ').strip()
    if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
        raise SystemExit('Invalid bot token format.')
    zone = input('Timezone [America/New_York]: ').strip() or 'America/New_York'
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise SystemExit('Unknown timezone.') from None
    try:
        owner, offset = pair(token)
        telegram(token, 'sendMessage', chat_id=owner, text='Account paired. Starting the service; try /today in a few seconds.')
    except ERRORS as exc:
        raise SystemExit(f'Telegram pairing failed ({type(exc).__name__}). Check your token and connection.') from None
    os.umask(0o077)
    with CONFIG.open('x') as config:
        config.write(f'TELEGRAM_BOT_TOKEN={token}\nTELEGRAM_OWNER_ID={owner}\nWORKOUT_TIMEZONE={zone}\n')
        config.write(f'TELEGRAM_INITIAL_OFFSET={offset}\n')
    subprocess.run(['systemctl', 'enable', '--now', SERVICE], check=True)
    subprocess.run(['systemctl', 'is-active', SERVICE], check=True)
    print('Send /today to your bot.')


if __name__ == '__main__':
    main()
