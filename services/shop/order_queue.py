"""The queue between checkout and shipping: a Valkey stream with one consumer group."""

from __future__ import annotations

from contextlib import suppress

import redis

STREAM = "paid-orders"
GROUP = "shipping"
# How long shipping recognises a message that comes twice
REMEMBER_SECONDS = 7 * 24 * 3600

Message = dict[str, str]


class OrderQueue:
    """A message stays in the stream until it is done, so a shipping service that crashes finds it again."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client
        # Messages that were taken but not finished before a restart come first
        self.unfinished_first = True
        self.last_length = 0

    @classmethod
    def connect(cls, url: str) -> OrderQueue:
        """Connects on first use. Protocol 2, because the form of the answers depends on the protocol."""
        return cls(redis.Redis.from_url(url, decode_responses=True, protocol=2, socket_timeout=2))

    def open(self) -> None:
        """Creates the stream and the group. Messages sent before that are kept: the group starts at the beginning."""
        try:
            self.client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as error:
            if "BUSYGROUP" not in str(error):  # it exists already
                raise

    def put(self, message: Message) -> None:
        self.client.xadd(STREAM, message)

    def take(self) -> tuple[str, Message] | None:
        """The next message, or None when none arrived within half a second."""
        position = "0" if self.unfinished_first else ">"
        answer = self.client.xreadgroup(GROUP, "shipping-1", {STREAM: position}, count=1, block=500)
        messages = answer[0][1] if answer else []
        if messages:
            return messages[0]
        if self.unfinished_first:
            self.unfinished_first = False
            return self.take()
        return None

    def already_shipped(self, order_id: str) -> bool:
        return bool(self.client.exists(f"shipped:{order_id}"))

    def done(self, message_id: str, order_id: str) -> None:
        """Confirms the message and remembers the order, all in one step."""
        with self.client.pipeline() as together:
            together.set(f"shipped:{order_id}", 1, ex=REMEMBER_SECONDS)
            together.xack(STREAM, GROUP, message_id)
            together.xdel(STREAM, message_id)
            together.execute()

    def waiting(self) -> int:
        """How many messages are not done yet. During an outage the last known number, because nothing is shipped."""
        with suppress(redis.RedisError):
            self.last_length = self.client.xlen(STREAM)
        return self.last_length
