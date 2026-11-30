"""Owner-authenticated worker reports, not independent broker attestations."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from pydantic import Field

from quant_engine.terminal.models import Model


class WorkerReport(Model):
    id: UUID
    configuration_version: int = Field(ge=0, strict=True)
    status: str = Field(min_length=1, max_length=100, pattern=r'^[a-z_]+$')
    detail: str = Field(default='', max_length=500)
    observed_at: datetime


def execution_status(store, who, version, now=None):
    now = now or datetime.now(timezone.utc)
    rows = store.list(*who, 'heartbeat', parent='paper_execution', limit=1)
    if not rows:
        return {'status': 'disconnected', 'acknowledged_version': None}
    row = rows[0]
    payload = row['payload']
    observed = datetime.fromisoformat(payload['observed_at'])
    fresh = timedelta(0) <= now - observed < timedelta(seconds=90)
    return {'status': 'worker_report_received' if fresh else 'worker_report_stale',
            'reported_status': payload['status'], 'detail': payload['detail'],
            'last_seen': payload['observed_at'], 'data_kind': 'paper',
            'acknowledged_version': payload['configuration_version'] if fresh and version == payload['configuration_version'] else None,
            'verification': 'Owner-authenticated report; not independently verified broker state'}
