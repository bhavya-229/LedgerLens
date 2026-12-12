"""Redis Streams queue and Pub/Sub SSE event bus with in-memory test fallback."""

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
import json
import threading
from typing import Any, AsyncIterator, Dict, List, Optional
import uuid

import redis
from redis.exceptions import ResponseError

from app.config import settings


@dataclass
class StreamMessage:
    """Normalized stream entry delivered to a worker consumer."""

    stream_name: str
    message_id: str
    fields: Dict[str, str]


class RedisStreamsBroker:
    """Production queue & SSE event broker backed by Redis Streams + Pub/Sub."""

    def __init__(self, redis_url: Optional[str] = None):
        self.redis_url = redis_url or settings.REDIS_URL
        self._client = redis.Redis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=5,
        )

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False

    def ensure_group(self, stream_name: str, group_name: str) -> None:
        try:
            self._client.xgroup_create(name=stream_name, groupname=group_name, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def ensure_all_groups(self) -> None:
        self.ensure_group(settings.STREAM_FAST_DIGITAL, settings.CONSUMER_GROUP_FAST)
        self.ensure_group(settings.STREAM_HEAVY_OCR, settings.CONSUMER_GROUP_OCR)
        self.ensure_group(settings.STREAM_WEBHOOKS, settings.CONSUMER_GROUP_WEBHOOKS)

    def publish(self, stream_name: str, fields: Dict[str, Any]) -> str:
        encoded = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in fields.items()}
        return str(self._client.xadd(stream_name, encoded))

    def read_group(
        self,
        stream_name: str,
        group_name: str,
        consumer_name: str,
        count: int = 1,
        block_ms: int = 1000,
    ) -> List[StreamMessage]:
        self.ensure_group(stream_name, group_name)
        results = self._client.xreadgroup(
            groupname=group_name,
            consumername=consumer_name,
            streams={stream_name: ">"},
            count=count,
            block=block_ms,
        )
        messages: List[StreamMessage] = []
        for s_name, entries in results or []:
            for msg_id, fields in entries:
                messages.append(
                    StreamMessage(stream_name=str(s_name), message_id=str(msg_id), fields=dict(fields))
                )
        return messages

    def ack(self, stream_name: str, group_name: str, message_id: str) -> None:
        self._client.xack(stream_name, group_name, message_id)

    def autoclaim(
        self,
        stream_name: str,
        group_name: str,
        consumer_name: str,
        min_idle_ms: int,
        count: int = 10,
    ) -> List[StreamMessage]:
        self.ensure_group(stream_name, group_name)
        resp = self._client.xautoclaim(
            name=stream_name,
            groupname=group_name,
            consumername=consumer_name,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
        # redis-py returns (next_start_id, [(msg_id, fields), ...], [deleted_ids])
        entries = resp[1] if isinstance(resp, (list, tuple)) and len(resp) > 1 else []
        messages: List[StreamMessage] = []
        for msg_id, fields in entries:
            if fields:
                messages.append(
                    StreamMessage(stream_name=stream_name, message_id=str(msg_id), fields=dict(fields))
                )
        return messages

    def stream_depth(self, stream_name: str) -> int:
        try:
            return int(self._client.xlen(stream_name))
        except Exception:
            return 0

    def publish_sse(self, channel: str, payload: Dict[str, Any]) -> None:
        try:
            self._client.publish(channel, json.dumps(payload))
        except Exception:
            pass

    async def subscribe_sse(self, channels: List[str]) -> AsyncIterator[Dict[str, Any]]:
        """Yield parsed Pub/Sub messages asynchronously for SSE clients."""
        import redis.asyncio as aioredis

        async_client = aioredis.from_url(self.redis_url, decode_responses=True)
        pubsub = async_client.pubsub()
        await pubsub.subscribe(*channels)
        try:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                if msg is None:
                    yield {"type": "ping"}
                    continue
                if msg.get("type") == "message":
                    try:
                        data = json.loads(msg["data"])
                    except Exception:
                        data = {"raw": msg["data"]}
                    yield {"type": "event", "data": data}
        finally:
            try:
                await pubsub.unsubscribe(*channels)
                await pubsub.close()
                await async_client.close()
            except Exception:
                pass


class InMemoryQueueBroker:
    """Thread-safe in-memory Redis Streams test double for unit/integration tests."""

    def __init__(self):
        self._lock = threading.Lock()
        self._streams: Dict[str, deque] = defaultdict(deque)
        self._pending: Dict[tuple[str, str], Dict[str, StreamMessage]] = defaultdict(dict)
        self._subscribers: Dict[str, List[asyncio.Queue]] = defaultdict(list)

    def ping(self) -> bool:
        return True

    def ensure_group(self, stream_name: str, group_name: str) -> None:
        return None

    def ensure_all_groups(self) -> None:
        return None

    def publish(self, stream_name: str, fields: Dict[str, Any]) -> str:
        msg_id = f"0-{uuid.uuid4().hex[:12]}"
        encoded = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in fields.items()}
        with self._lock:
            self._streams[stream_name].append(
                StreamMessage(stream_name=stream_name, message_id=msg_id, fields=encoded)
            )
        return msg_id

    def read_group(
        self,
        stream_name: str,
        group_name: str,
        consumer_name: str,
        count: int = 1,
        block_ms: int = 50,
    ) -> List[StreamMessage]:
        out: List[StreamMessage] = []
        with self._lock:
            q = self._streams[stream_name]
            while q and len(out) < count:
                msg = q.popleft()
                self._pending[(stream_name, group_name)][msg.message_id] = msg
                out.append(msg)
        return out

    def ack(self, stream_name: str, group_name: str, message_id: str) -> None:
        with self._lock:
            self._pending[(stream_name, group_name)].pop(message_id, None)

    def autoclaim(
        self,
        stream_name: str,
        group_name: str,
        consumer_name: str,
        min_idle_ms: int,
        count: int = 10,
    ) -> List[StreamMessage]:
        with self._lock:
            return list(self._pending[(stream_name, group_name)].values())[:count]

    def stream_depth(self, stream_name: str) -> int:
        with self._lock:
            return len(self._streams[stream_name])

    def publish_sse(self, channel: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
        for q in subs:
            try:
                q.put_nowait(payload)
            except Exception:
                pass

    async def subscribe_sse(self, channels: List[str]) -> AsyncIterator[Dict[str, Any]]:
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            for ch in channels:
                self._subscribers[ch].append(q)
        try:
            while True:
                try:
                    data = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield {"type": "event", "data": data}
                except asyncio.TimeoutError:
                    yield {"type": "ping"}
        finally:
            with self._lock:
                for ch in channels:
                    if q in self._subscribers.get(ch, []):
                        self._subscribers[ch].remove(q)


def emit_job_sse(broker: Any, job_id: str, event_payload: Dict[str, Any]) -> None:
    """Publish a job event to both job-specific and global SSE channels."""
    broker.publish_sse(f"job_events:{job_id}", event_payload)
    broker.publish_sse("job_events:all", event_payload)


queue_broker: Any = RedisStreamsBroker()
