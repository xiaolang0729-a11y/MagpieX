"""An ephemeral private loopback. Even in live mode these objects cannot reach the network."""

import json

from cryptography.fernet import Fernet

from .protocol import Gateway
from .store import Store


class Loopback:
    def __init__(self):
        self.event = None
        self.reply = None

    async def send(self, *args, **kwargs):
        if len(args) == 4:
            self.event = args[3]
        else:
            self.reply = args[3]


async def simulate(text, routes):
    db = Store(":memory:", Fernet.generate_key())
    transport = Loopback()
    gateway = Gateway(db, routes, transport, transport)
    owner = {"user_id": "local-only"}
    try:
        db.bind(owner)
        for agent in routes:
            db.subscribe(agent, "loopback", "", "demo-" + agent)
        db.receive(
            owner, "", [{"id": "1", "sender": owner["user_id"], "context": "local", "text": text}], routes
        )
        if not await gateway.deliver_once():
            return {"accepted": False, "agent": "", "reply": ""}
        event = transport.event["data"]
        args = {key: event[key] for key in ("ticket", "message_id")}
        msg = await gateway.call("wechat_get_message", args)
        body = json.loads(msg["content"][0]["text"])
        await gateway.call(
            "wechat_reply",
            {**args, "text": "模拟回执 · " + body["agent"] + " 已收到「" + body["text"][:100] + "」"},
        )
        return {"accepted": True, "agent": event["agent"], "reply": transport.reply}
    finally:
        db.db.close()
