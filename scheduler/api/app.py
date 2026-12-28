import pytz

from fastapi import Depends, FastAPI
from croniter import croniter
from api.models import SchedulerEntity, NextTimeToRun
from api.service_keys import require_service_key

from datetime import datetime

# Every endpoint checks the caller's key first (api/service_keys.py).
app = FastAPI(dependencies=[Depends(require_service_key)])


@app.post("/render_next_run")
def render_next_run(scheduler_entity: SchedulerEntity) -> NextTimeToRun:
    tz = pytz.timezone(scheduler_entity.timezone)
    now = datetime.now(tz=tz)
    c = croniter(scheduler_entity.cron_expression, now)
    rendered_next_time = datetime.fromtimestamp(c.get_next(), tz=tz)
    return NextTimeToRun(timestamp=rendered_next_time)
