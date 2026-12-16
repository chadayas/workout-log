#!/usr/bin/env python3
"""Chat with the local workout-ai service without writing to the workout log."""

import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


URL = "http://127.0.0.1:8181/v1/chat/completions"


def chat(messages):
    payload = json.dumps({
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 256,
        "stream": True,
    }).encode()
    request = Request(URL, data=payload, headers={"Content-Type": "application/json"})
    parts = []
    with urlopen(request, timeout=180) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return "".join(parts)
            event = json.loads(data)
            if "error" in event:
                raise RuntimeError(event["error"]["message"])
            for choice in event["choices"]:
                token = choice["delta"].get("content")
                if token:
                    print(token, end="", flush=True)
                    parts.append(token)
    raise RuntimeError("Response ended before completion.")


def main():
    print("Local Qwen chat (no logging). /clear resets history. Type exit to quit.")
    messages = []
    while True:
        text = input("\nYou: ").strip()
        if text.lower() in ("exit", "quit"):
            return
        if not text:
            continue
        if text == "/clear":
            messages.clear()
            print("History cleared.")
            continue
        messages.append({"role": "user", "content": text})
        print("Qwen: ", end="", flush=True)
        try:
            reply = chat(messages)
        except HTTPError as exc:
            print(f"\nHTTP {exc.code}: {exc.read().decode(errors='replace')}", file=sys.stderr)
            messages.pop()
            continue
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"\nChat failed: {exc}", file=sys.stderr)
            messages.pop()
            continue
        print()
        messages.append({"role": "assistant", "content": reply})


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        print()
