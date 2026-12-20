"""The queue between checkout and shipping: a Valkey stream with one consumer group."""

from __future__ import annotations

import redis

STREAM = "paid-orders"
GROUP = "shipping"

Message = dict[str, str]


class OrderQueue:
    """A message stays in the stream until it is done, so a shipping service that crashes finds it again."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client
        # Messages that were taken but not finished before a restart come first
        self.unfinished_first = True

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

    def done(self, message_id: str) -> None:
        with self.client.pipeline() as both:
            both.xack(STREAM, GROUP, message_id)
            both.xdel(STREAM, message_id)
            both.execute()

    def waiting(self) -> int | None:
        """How many orders are not shipped yet; None when the queue does not answer."""
        try:
            return self.client.xlen(STREAM)
        except redis.RedisError:
            return None
