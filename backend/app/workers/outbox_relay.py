"""Transactional Outbox Relay publishing committed DB events to Redis Streams."""

import json
import signal
import time
from typing import Any, List, Tuple

from sqlalchemy import select

from app.config import settings
from app.core.database import (
    IS_SQLITE,
    JobEventModel,
    JobModel,
    OutboxEventModel,
    SessionLocal,
    init_db,
    utc_now,
)
from app.core.jobs_repo import event_model_to_view, job_model_to_view
from app.core.queue import emit_job_sse, queue_broker
from app.schemas.jobs import JobStatus

_RUNNING = True


def _handle_stop(_signum, _frame):
    global _RUNNING
    _RUNNING = False


def relay_once(broker: Any = None, batch_size: int = 50) -> int:
    """Publish unpublished outbox rows to Redis Streams and emit SSE transitions."""
    active_broker = broker or queue_broker
    sse_notifications: List[Tuple[str, dict]] = []
    published_count = 0

    with SessionLocal() as session:
        stmt = (
            select(OutboxEventModel)
            .where(OutboxEventModel.published_at.is_(None))
            .order_by(OutboxEventModel.id.asc())
            .limit(batch_size)
        )
        if not IS_SQLITE:
            stmt = stmt.with_for_update(skip_locked=True)

        events = session.scalars(stmt).all()
        if not events:
            return 0

        now = utc_now()
        for ev in events:
            payload = json.loads(ev.payload_json)
            active_broker.publish(ev.stream_name, payload)
            ev.published_at = now
            published_count += 1

            if ev.event_type == "JOB_ENQUEUE":
                job = session.get(JobModel, ev.aggregate_id)
                if job and job.status == JobStatus.QUEUED.value:
                    job.status = JobStatus.STORED.value
                    job.stage_detail = f"Dispatched to {ev.stream_name}"
                    job.updated_at = now
                    job_ev = JobEventModel(
                        job_id=job.id,
                        status=JobStatus.STORED.value,
                        lane=job.lane,
                        attempt=job.attempt_count,
                        message=f"Outbox event #{ev.id} published to Redis Stream {ev.stream_name}",
                        metadata_json=json.dumps({"outbox_id": ev.id, "stream": ev.stream_name}),
                        created_at=now,
                    )
                    session.add(job_ev)
                    session.flush()
                    sse_notifications.append(
                        (
                            job.id,
                            {
                                "type": "job_update",
                                "job": job_model_to_view(job).model_dump(mode="json"),
                                "event": event_model_to_view(job_ev).model_dump(mode="json"),
                            },
                        )
                    )

        session.commit()

    for job_id, payload in sse_notifications:
        emit_job_sse(active_broker, job_id, payload)

    return published_count


def main() -> None:
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)
    init_db()
    queue_broker.ensure_all_groups()
    print("[outbox-relay] Started transactional outbox relay.")

    while _RUNNING:
        try:
            count = relay_once()
            if count == 0:
                time.sleep(settings.OUTBOX_POLL_INTERVAL_SECONDS)
        except Exception as exc:
            print(f"[outbox-relay] Error: {exc}")
            time.sleep(1.0)


if __name__ == "__main__":
    main()
