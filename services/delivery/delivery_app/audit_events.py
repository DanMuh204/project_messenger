"""Only pass identifiers and server-controlled enums. Never serialize requests."""
import json
from datetime import datetime, timezone
from uuid import uuid4


def audit_event(event, result, **fields):
    entry = dict(category="security", service="delivery", event=event,
                 event_id=str(uuid4()), timestamp=datetime.now(timezone.utc).isoformat(),
                 result=result, **fields)
    try:
        print(json.dumps(entry, default=str), flush=True)
    except OSError:
        # A broken stdout must not change the result of a committed operation.
        pass
