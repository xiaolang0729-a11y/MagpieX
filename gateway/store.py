"""Single process, one verified Weixin owner. All mutations are synchronous transactions."""

import hashlib
import json
import secrets
import sqlite3
import time

from cryptography.fernet import Fernet

from .policy import SENSITIVE, looks_sensitive

TTL = 86400
LEASE = 86400
MAX_DELAY = 600
CLOUD_WAIT_LIMIT = 1800


def now():
    return int(time.time())


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_id(prefix):
    return prefix + "_" + secrets.token_urlsafe(20)


class StateError(Exception):
    pass


class Store:
    def __init__(self, path, key):
        self.cipher = Fernet(key)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA secure_delete=ON;
          CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY,v BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS subscriptions(
            agent TEXT PRIMARY KEY, id TEXT UNIQUE, dest TEXT, cfg BLOB, expires INTEGER);
          CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, source TEXT UNIQUE, agent TEXT, sub TEXT,
            data BLOB, created INTEGER, state TEXT, tries INTEGER, due INTEGER,
            reply TEXT, client_id TEXT, error TEXT);
          CREATE INDEX IF NOT EXISTS job_due ON jobs(state,due);
          CREATE TABLE IF NOT EXISTS cloud_jobs(
            id TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL, data BLOB, created INTEGER,
            updated INTEGER, state TEXT, due INTEGER, error TEXT, approved INTEGER,
            tries INTEGER NOT NULL DEFAULT 0);
          CREATE INDEX IF NOT EXISTS cloud_state ON cloud_jobs(state);
        """)
        # Fail closed on a mismatched key. Never resend an ambiguous reply.
        with self.db:
            if self.get("key_check") is None:
                self.put("key_check", True)
            self.db.execute("UPDATE jobs SET state='unknown' WHERE state='sending'")
            self.db.execute(
                """UPDATE cloud_jobs SET state='unknown',error='interrupted',data=NULL,updated=?
                   WHERE state IN ('running','sending')""",
                (now(),),
            )

    def seal(self, obj):
        return self.cipher.encrypt(json.dumps(obj, ensure_ascii=False).encode())

    def open(self, value):
        return json.loads(self.cipher.decrypt(value))

    def get(self, name, default=None):
        row = self.db.execute("SELECT v FROM config WHERE k=?", (name,)).fetchone()
        return self.open(row[0]) if row else default

    def put(self, name, obj):
        self.db.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (name, self.seal(obj)))

    def bind(self, account):
        with self.db:
            if self.get("account"):
                raise StateError("已有微信连接，请先断开。")
            self.put("account", account)
            self.db.execute("DELETE FROM config WHERE k='wechat_expired'")
            self.put("bound_ms", time.time_ns() // 1_000_000)
            self.put("cursor", "")

    def retire_expiries(self):
        """Detach expired progress from the previous route, retaining deduplication and original TTL."""
        self.db.execute(
            "UPDATE cloud_jobs SET error='route_changed' WHERE state='failed' AND error='expired'"
        )

    def renew(self, account):
        """Replace a revoked session only for the same verified Weixin identity."""
        with self.db:
            old = self.get("account")
            if not old or not account.get("user_id") or old["user_id"] != account["user_id"]:
                raise StateError("微信账号不同，已保留原有绑定。")
            from .owner_ops import clear

            self.db.execute("DELETE FROM config WHERE k='pending_media'")
            clear(self, schedules=old["bot_id"] != account["bot_id"])
            if old["bot_id"] != account["bot_id"]:
                # Context tokens and cursors are scoped to the old bot.
                self.retire_expiries()
                self.db.execute(
                    """UPDATE cloud_jobs SET state='failed',data=NULL,error='route_changed',updated=?
                       WHERE state IN ('review','queued','ready','running')""",
                    (now(),),
                )
                self.put("cursor", "")
                self.put("bound_ms", time.time_ns() // 1_000_000)
            self.put("account", account)
            self.db.execute("DELETE FROM config WHERE k='wechat_expired'")

    def forget(self):
        from .owner_ops import clear

        with self.db:
            clear(self, schedules=True)
            self.db.execute(
                "DELETE FROM config WHERE k IN ('account','cursor','bound_ms','pilot_job','wechat_expired','pending_media')"
            )
            self.db.execute("DELETE FROM jobs")
            self.db.execute("DELETE FROM cloud_jobs")
            self.db.execute("DELETE FROM subscriptions")

    def active(self, agent):
        return self.db.execute(
            "SELECT * FROM subscriptions WHERE agent=? AND expires>?", (agent, now())
        ).fetchone()

    def subscription_id(self, agent, url):
        current = self.active(agent)
        if current and current["dest"] != digest(url):
            raise StateError("该 Agent 已绑定其他会话。请先在原会话停止订阅或由管理员移除。")
        return current["id"] if current else new_id("sub")

    def subscribe(self, agent, url, secret, sub_id):
        with self.db:
            current = self.active(agent)
            if current and (current["id"] != sub_id or current["dest"] != digest(url)):
                raise StateError("订阅已变更，请重试。")
            cfg = {"url": url, "secret": secret, "start_ms": time.time_ns() // 1_000_000}
            if current:
                old = self.open(current["cfg"])
                cfg["start_ms"] = old.get("start_ms", cfg["start_ms"])
                if old["secret"] != secret:
                    cfg.update(previous=old["secret"], until=now() + 300)
                elif old.get("until", 0) > now():
                    cfg = old
            expiry = now() + LEASE
            self.db.execute("DELETE FROM jobs WHERE agent=? AND sub!=?", (agent, sub_id))
            self.db.execute(
                "INSERT OR REPLACE INTO subscriptions VALUES (?,?,?,?,?)",
                (agent, sub_id, digest(url), self.seal(cfg), expiry),
            )
            return expiry

    def remove(self, agent, url=None):
        with self.db:
            rec = self.db.execute("SELECT dest FROM subscriptions WHERE agent=?", (agent,)).fetchone()
            if rec and (url is None or rec[0] == digest(url)):
                self.db.execute("DELETE FROM subscriptions WHERE agent=?", (agent,))
                self.db.execute("DELETE FROM jobs WHERE agent=?", (agent,))

    def receive(self, account, cursor, msgs, routes, cloud=None):
        # Persist the iLink cursor atomically with all accepted messages.
        accepted = []
        with self.db:
            pilot_seen = self.get("pilot_seen", {}).values()
            for msg in msgs:
                if msg["sender"] != account["user_id"] or not msg["context"] or not msg["id"]:
                    continue
                body = msg["text"].strip()
                media = getattr(cloud, "media", False)
                if msg.get("attachments") or msg.get("media_error"):
                    if not media:
                        continue
                    # Invalid captions must never silently turn into standalone text requests.
                    if len(body) > 4000:
                        msg = {**msg, "media_error": "附件说明太长，请缩短到 4000 字内并重发。"}
                        body = ""
                elif not body:
                    continue
                if getattr(cloud, "direct_tasks", False) and body.split(maxsplit=1)[:1] != ["/codex"]:
                    # Slash-prefixed requests are also plain JSON input in the dedicated
                    # single-agent gateway. /status and /cancel remain local controls.
                    words = ["/" + cloud.agent, body]
                elif (
                    media
                    and body in ("/cancel", "/status")
                    or getattr(cloud, "natural", False)
                    and not body.startswith(("/", "／"))
                ):
                    words = ["/" + cloud.agent, body]
                else:
                    words = body.split(maxsplit=1)
                if len(words) != 2 or not words[0].startswith("/") or len(words[1]) > 4000:
                    continue
                agent = words[0][1:]
                if agent not in routes:
                    continue
                source = digest(account["user_id"] + ":" + str(msg["id"]))
                if source in pilot_seen:
                    continue
                if cloud and agent == cloud.agent:
                    mid = cloud.enqueue(account, msg, words[1], source)
                    if mid:
                        accepted.append(mid)
                    continue
                sub = self.active(agent)
                if not sub or looks_sensitive(words[1]):
                    # No subscription callback or retained message for likely credentials.
                    continue
                if self.db.execute("SELECT 1 FROM cloud_jobs WHERE source=?", (source,)).fetchone():
                    continue
                if "sent_ms" in msg and msg["sent_ms"] < self.open(sub["cfg"]).get("start_ms", 0):
                    continue
                event_id = new_id("wx")
                data = self.seal(
                    {
                        "text": words[1],
                        "context": msg["context"],
                        "owner": account["user_id"],
                        "ticket": secrets.token_urlsafe(32),
                    }
                )
                if self.db.execute(
                    """INSERT OR IGNORE INTO jobs
                   VALUES(?,?,?,?,?,?,'queued',0,?,NULL,NULL,NULL)""",
                    (event_id, source, agent, sub["id"], data, now(), now()),
                ).rowcount:
                    accepted.append(event_id)
            self.put("cursor", cursor)
        return accepted

    def pending(self):
        return self.db.execute(
            """SELECT j.*,s.cfg FROM jobs j JOIN subscriptions s ON s.id=j.sub
             WHERE state='queued' AND due<=? AND s.expires>? AND created>?
             ORDER BY j.rowid LIMIT 1""",
            (now(), now(), now() - MAX_DELAY),
        ).fetchone()

    def record_delivery(self, row, reason=None, retry=False):
        tries = row["tries"] + 1
        state = "delivered" if not reason else ("queued" if retry and tries < 10 else "failed")
        with self.db:
            self.db.execute(
                """UPDATE jobs SET state=?, error=?,tries=?,due=?
                WHERE id=? AND state='queued'""",
                (state, reason, tries, now() + min(600, 2**tries), row["id"]),
            )

    def lookup(self, event_id, ticket):
        rec = self.db.execute(
            """SELECT j.* FROM jobs j JOIN subscriptions s ON s.id=j.sub
           WHERE j.id=? AND j.created>? AND s.expires>?""",
            (event_id, now() - TTL, now()),
        ).fetchone()
        if rec:
            data = self.open(rec["data"])
            if secrets.compare_digest(ticket.encode(), data["ticket"].encode()):
                # Apply the current privacy rules to receipts issued before an upgrade.
                if looks_sensitive(data["text"]):
                    raise StateError(SENSITIVE)
                return rec, data
        raise StateError("该消息不存在、已失效或凭据不匹配。")

    def reserve_reply(self, event_id, ticket, text):
        with self.db:
            rec, data = self.lookup(event_id, ticket)
            if looks_sensitive(text):
                raise StateError("回复可能含有凭据，未发送。请先移除敏感信息。")
            if rec["state"] == "replied" and rec["reply"] == digest(text):
                return None
            if rec["state"] not in ("delivered", "queued") or rec["reply"]:
                raise StateError("已有回复或上次结果不确定，禁止重复发送。")
            account = self.get("account")
            if not account or data["owner"] != account["user_id"]:
                raise StateError("微信账号未连接。")
            client = new_id("reply")
            self.db.execute(
                "UPDATE jobs SET state='sending',reply=?,client_id=? WHERE id=?",
                (digest(text), client, event_id),
            )
            return account, data["context"], client

    def finish_reply(self, event_id, success):
        with self.db:
            self.db.execute(
                "UPDATE jobs SET state=? WHERE id=? AND state='sending'",
                ("replied" if success else "unknown", event_id),
            )

    def cleanup(self):
        from .attachments import expire

        with self.db:
            expire(self)
            self.db.execute(
                """UPDATE cloud_jobs SET state='failed',error='expired',data=NULL,updated=?
                   WHERE (state IN ('review','queued') AND created<=?) OR (state='ready' AND updated<=?)""",
                (now(), now() - CLOUD_WAIT_LIMIT, now() - CLOUD_WAIT_LIMIT),
            )
            self.db.execute(
                """DELETE FROM cloud_jobs WHERE updated<=?
                   AND state IN ('replied','failed','unknown','rejected','superseded')""",
                (now() - TTL,),
            )
            self.db.execute(
                "UPDATE jobs SET state='failed',error='stale' WHERE state='queued' AND created<=?",
                (now() - MAX_DELAY,),
            )
            self.db.execute("DELETE FROM subscriptions WHERE expires<=?", (now(),))
            self.db.execute(
                """DELETE FROM jobs WHERE created<=?
                OR sub NOT IN (SELECT id FROM subscriptions)""",
                (now() - TTL,),
            )

    def stats(self):
        states = dict(self.db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
        subs = dict(self.db.execute("SELECT agent,expires FROM subscriptions WHERE expires>?", (now(),)))
        return {"counts": states, "subscriptions": subs, "bound": bool(self.get("account"))}
