from celery import Celery
from app.core.config import (CELERY_BROKER_URL, CELERY_RESULT_BACKEND, CELERY_ALWAYS_EAGER,
                             TASK_SOFT_TIME_LIMIT, TASK_TIME_LIMIT)

celery_app = Celery("plan2sim", broker=CELERY_BROKER_URL, backend=CELERY_RESULT_BACKEND,
                    include=["app.workers.tasks"])
celery_app.conf.update(task_always_eager=CELERY_ALWAYS_EAGER, task_eager_propagates=True,
                       task_soft_time_limit=TASK_SOFT_TIME_LIMIT, task_time_limit=TASK_TIME_LIMIT)
