"""
Celery app (background jobs). Settings come from Django settings (`CELERY_*`).

Run (development, Windows -> thread pool; Linux production can use the default prefork):
    celery -A core worker -Q scrub,maintenance -P threads -c 4 -l info
    celery -A core worker -Q bla_api -P threads -c 4 -l info     # -c = max parallel BLA calls
    celery -A core beat -l info
"""
import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")

app = Celery("core")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
