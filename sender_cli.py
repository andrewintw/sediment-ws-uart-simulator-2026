"""Optional CLI WebSocket sender (replaces upstream source e.g. Mac Mini).

Sends a sample JSON payload every N seconds to controller.py:
    python sender_cli.py --interval 2 --led 0.7 --co2
"""

import argparse
import asyncio
import json
from datetime import datetime

import websockets


async def main() -> None:
    parser = argparse.ArgumentParser(description="Send mock sensor JSON over WebSocket.")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/input")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--led", type=float, default=0.02)
    parser.add_argument("--co2", action="store_true")
    args = parser.parse_args()

    async with websockets.connect(args.url) as ws:
        print(f"Connected to {args.url}")
        while True:
            # 依目前時間產生與 firmware_mock.json 相同格式的 payload
            now = datetime.now()
            payload = {
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M"),
                "led": round(max(0.0, min(1.0, args.led)), 4),
                "co2": bool(args.co2),
            }
            text = json.dumps(payload, ensure_ascii=False)
            await ws.send(text)
            ack = await ws.recv()  # 等待 controller 回傳 {"ok": true, "emitted": [...]}
            print(f"TX {text}  |  RX {ack}")
            await asyncio.sleep(max(0.2, args.interval))


if __name__ == "__main__":
    asyncio.run(main())
