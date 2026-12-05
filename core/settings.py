"""
Project settings (one file for every environment).

Everything that differs between development and production comes from
environment variables / the `.env` file (see `.env.example`):
  * DJANGO_DEBUG=True   -> local development
  * DJANGO_DEBUG=False  -> production: HTTPS, HSTS, secure cookies switch on
Never hard-code secrets here.
"""
from datetime import timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env")

# --------------------------------------------------------------------------
# Core
# --------------------------------------------------------------------------
SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=[])

# The business has exactly ONE company. It has no table, only a name.
# Starting value only: the Company Admin changes name, logo, favicon and color in the app.
COMPANY_NAME = env("COMPANY_NAME", default="Dail Scrub")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third party
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    # local
    "apps.common",
    "apps.branches",
    "apps.accounts",
    "apps.audit",
    "apps.rbac",
    "apps.scrub",
    "apps.bla",
    "apps.tcpa",
    "apps.company",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"
WSGI_APPLICATION = "core.wsgi.application"
ASGI_APPLICATION = "core.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --------------------------------------------------------------------------
# Database  (SQLite for local dev, PostgreSQL in production via DB_* variables)
# --------------------------------------------------------------------------
DB_ENGINE = env("DB_ENGINE", default="sqlite")
if DB_ENGINE == "postgres":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("DB_NAME"),
            "USER": env("DB_USER"),
            "PASSWORD": env("DB_PASSWORD"),
            "HOST": env("DB_HOST", default="localhost"),
            "PORT": env("DB_PORT", default="5432"),
            "CONN_MAX_AGE": env.int("DB_CONN_MAX_AGE", default=60),
            "CONN_HEALTH_CHECKS": True,
            "ATOMIC_REQUESTS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "ATOMIC_REQUESTS": True,
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------
# Auth / users / passwords
# --------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",  # keep so old hashes still verify
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Account lockout policy (see apps/accounts/services.py)
AUTH_MAX_FAILED_LOGINS = env.int("AUTH_MAX_FAILED_LOGINS", default=5)
AUTH_LOCKOUT_MINUTES = env.int("AUTH_LOCKOUT_MINUTES", default=15)
# Seconds a just-rotated refresh token may be sent again (two tabs / reload mid-refresh)
# without being treated as theft. 0 = off. Needs a shared cache (Redis) with several workers.
REFRESH_REUSE_GRACE_SECONDS = env.int("REFRESH_REUSE_GRACE_SECONDS", default=20)

# --------------------------------------------------------------------------
# Django REST framework
# --------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.accounts.authentication.BranchAwareJWTAuthentication"],
    # RBAC is the default: every endpoint must declare `required_permissions`
    "DEFAULT_PERMISSION_CLASSES": ["apps.rbac.drf.RBACPermission"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.StandardPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "60/min",
        "user": "600/min",
        "login": "10/min",
        "refresh": "60/min",
        "password": "5/min",
        "scrub_single": env("THROTTLE_SCRUB_SINGLE", default="30/min"),
        "scrub_upload": env("THROTTLE_SCRUB_UPLOAD", default="30/hour"),
        "scrub_download": env("THROTTLE_SCRUB_DOWNLOAD", default="60/min"),
        "tcpa_webhook": env("THROTTLE_TCPA_WEBHOOK", default="120/min"),
    },
    "EXCEPTION_HANDLER": "apps.common.exceptions.api_exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": f"{COMPANY_NAME} API",
    "DESCRIPTION": "Branch based management API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "ENUM_NAME_OVERRIDES": {
        "PositionEnum": "apps.accounts.models.Position.choices",
        "RolePositionEnum": [("branch_head", "Branch Head"), ("employee", "Employee")],
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env.int("JWT_ACCESS_MINUTES", default=15)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env.int("JWT_REFRESH_DAYS", default=7)),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": False,  # we do it ourselves in the login service
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
    "USER_AUTHENTICATION_RULE": "apps.accounts.authentication.user_authentication_rule",
}

# Refresh token cookie
REFRESH_COOKIE_NAME = "refresh_token"
REFRESH_COOKIE_PATH = "/api/v1/auth/"
REFRESH_COOKIE_SAMESITE = env("REFRESH_COOKIE_SAMESITE", default="Strict")
# Secure = HTTPS only. Local http://localhost cannot use it, so it follows DEBUG.
REFRESH_COOKIE_SECURE = env.bool("REFRESH_COOKIE_SECURE", default=not DEBUG)

# --------------------------------------------------------------------------
# CORS / CSRF
# --------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=CORS_ALLOWED_ORIGINS)

# --------------------------------------------------------------------------
# I18N / static
# --------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# --------------------------------------------------------------------------
# Cache (used by throttling). Use Redis in production so limits are shared
# between workers: CACHE_URL=redis://host:6379/1
# --------------------------------------------------------------------------
CACHES = {"default": env.cache("CACHE_URL", default="locmemcache://default")}

# --------------------------------------------------------------------------
# Background jobs (Celery + Redis)
# --------------------------------------------------------------------------
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = None  # results live in PostgreSQL (ScrubJob), never in Redis
CELERY_TASK_IGNORE_RESULT = True
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ACKS_LATE = True  # a crashed worker's task runs again (tasks are idempotent)
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1  # long tasks: take one at a time
CELERY_TASK_TIME_LIMIT = 6 * 3600
CELERY_TASK_SOFT_TIME_LIMIT = 6 * 3600 - 60
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 6 * 3600 + 600}
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TASK_DEFAULT_QUEUE = "scrub"
CELERY_TASK_ROUTES = {
    "apps.scrub.tasks.clean_job": {"queue": "scrub"},
    "apps.scrub.tasks.check_shard": {"queue": "bla_api"},
    "apps.scrub.tasks.finish_job": {"queue": "scrub"},
    "apps.bla.tasks.build_export": {"queue": "scrub"},
    "apps.scrub.tasks.*": {"queue": "maintenance"},
    "apps.bla.tasks.*": {"queue": "maintenance"},
    "apps.tcpa.tasks.*": {"queue": "maintenance"},
}
CELERY_BEAT_SCHEDULE = {
    "scrub-stuck-jobs": {"task": "apps.scrub.tasks.fail_stuck_jobs", "schedule": 300.0},
    "scrub-partitions": {"task": "apps.scrub.tasks.maintain_partitions", "schedule": 3600.0},
    "scrub-old-files": {"task": "apps.scrub.tasks.delete_old_files", "schedule": 3600.0},
    "bla-partitions": {"task": "apps.bla.tasks.maintain_partitions", "schedule": 3600.0},
    "bla-api-log-cleanup": {"task": "apps.bla.tasks.delete_old_api_calls", "schedule": 86400.0},
    "bla-export-maintenance": {"task": "apps.bla.tasks.maintain_exports", "schedule": 600.0},
    "tcpa-partitions": {"task": "apps.tcpa.tasks.maintain_partitions", "schedule": 3600.0},
    "tcpa-cleanup": {"task": "apps.tcpa.tasks.cleanup", "schedule": 86400.0},
}

# --------------------------------------------------------------------------
# Scrub engine (plan 03)
# --------------------------------------------------------------------------
# Uploaded files / exports are PRIVATE: never served by URL, only through one-time links.
# STORAGE_BACKEND=local -> this server's disk (SCRUB_STORAGE_ROOT), outside any web folder
# STORAGE_BACKEND=s3    -> private, encrypted S3 bucket (see "Md files/media-setup.md")
STORAGE_BACKEND = env("STORAGE_BACKEND", default="local")
SCRUB_STORAGE_ROOT = Path(env("SCRUB_STORAGE_ROOT", default=str(BASE_DIR / "private_media")))
AWS_STORAGE_BUCKET_NAME = env("AWS_STORAGE_BUCKET_NAME", default="")
AWS_S3_REGION_NAME = env("AWS_S3_REGION_NAME", default="us-east-1")
AWS_S3_LOCATION = env("AWS_S3_LOCATION", default="private")  # folder inside the bucket
AWS_S3_ENDPOINT_URL = env("AWS_S3_ENDPOINT_URL", default=None)  # only for S3-compatible services
AWS_S3_KMS_KEY_ID = env("AWS_S3_KMS_KEY_ID", default="")  # empty = SSE-S3 (AES256)
if STORAGE_BACKEND not in ("local", "s3"):
    raise ValueError("STORAGE_BACKEND must be 'local' or 's3'.")
if STORAGE_BACKEND == "s3":
    if not AWS_STORAGE_BUCKET_NAME:
        raise ValueError("STORAGE_BACKEND=s3 needs AWS_STORAGE_BUCKET_NAME.")
    _encryption = (
        {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": AWS_S3_KMS_KEY_ID}
        if AWS_S3_KMS_KEY_ID else {"ServerSideEncryption": "AES256"}
    )
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        "private": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": AWS_STORAGE_BUCKET_NAME,
                "region_name": AWS_S3_REGION_NAME,
                "endpoint_url": AWS_S3_ENDPOINT_URL,
                "location": AWS_S3_LOCATION,
                # Keys: from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY env vars, or (best on AWS)
                # the server's IAM role. Never written in code.
                "default_acl": None,  # bucket owner enforced: no per-file ACLs, nothing public
                "file_overwrite": False,  # never replace an existing object by accident
                "object_parameters": _encryption,  # every object encrypted at rest
                "querystring_auth": True,  # if a URL is ever made, it is signed...
                "querystring_expire": 60,  # ...and expires in 60 seconds
                "signature_version": "s3v4",
                "addressing_style": "virtual",
            },
        },
    }
SCRUB_MAX_FILE_MB = env.int("SCRUB_MAX_FILE_MB", default=100)
SCRUB_MAX_XLSX_UNPACKED_MB = env.int("SCRUB_MAX_XLSX_UNPACKED_MB", default=1500)  # zip-bomb guard
SCRUB_FILE_KEEP_DAYS = env.int("SCRUB_FILE_KEEP_DAYS", default=7)
SCRUB_BATCH_SIZE = env.int("SCRUB_BATCH_SIZE", default=5000)  # numbers per check batch
# Parts per file = big API calls per check (the old project used 2). By valid numbers:
#   up to 500,000 -> 2, more than 500,000 -> 3    ("threshold:parts", more tiers can be added)
SCRUB_PARTS_DEFAULT = env.int("SCRUB_PARTS_DEFAULT", default=2)
SCRUB_PARTS_TIERS = [
    tuple(int(x) for x in tier.split(":"))
    for tier in env.list("SCRUB_PARTS_TIERS", default=["500000:3"])
]
SCRUB_STUCK_MINUTES = env.int("SCRUB_STUCK_MINUTES", default=15)
SCRUB_DOWNLOAD_LINK_SECONDS = env.int("SCRUB_DOWNLOAD_LINK_SECONDS", default=60)

# --------------------------------------------------------------------------
# Blacklist Alliance (plan 03). The key is a secret: only from .env, never logged.
# --------------------------------------------------------------------------
BLA_API_KEY = env("BLA_API_KEY", default="")
BLA_BULK_URL = env(
    "BLA_BULK_URL", default="https://api.blacklistalliance.net/standard/api/v3/bulklookup/key/"
)
BLA_BATCH_SIZE = env.int("BLA_BATCH_SIZE", default=1000)  # numbers per call when not in big-call mode
BLA_TIMEOUT_SECONDS = env.int("BLA_TIMEOUT_SECONDS", default=30)
# Big calls (files): exactly 1 call per part; its time limit grows with its size
# (BLA_SECONDS_PER_1000 seconds per 1,000 numbers, at least BLA_TIMEOUT_SECONDS).
BLA_SECONDS_PER_1000 = env.int("BLA_SECONDS_PER_1000", default=3)
BLA_MAX_RETRIES = env.int("BLA_MAX_RETRIES", default=3)
BLA_CLEAN_DAYS = env.int("BLA_CLEAN_DAYS", default=7)
BLA_CLEAN_CODES = env.list("BLA_CLEAN_CODES", default=["federal-dnc"])
BLA_API_LOG_KEEP_DAYS = env.int("BLA_API_LOG_KEEP_DAYS", default=90)
BLA_EXPORT_MAX_RUNNING_PER_USER = env.int("BLA_EXPORT_MAX_RUNNING_PER_USER", default=2)

# --------------------------------------------------------------------------
# TCPA Litigator List (plan 04). Username / password are secrets: only from .env, never logged.
# --------------------------------------------------------------------------
TCPA_URL = env("TCPA_URL", default="https://api.tcpalitigatorlist.com")
TCPA_BACKUP_URL = env("TCPA_BACKUP_URL", default="https://api101.tcpalitigatorlist.com")  # emergencies only
TCPA_USERNAME = env("TCPA_USERNAME", default="")
TCPA_PASSWORD = env("TCPA_PASSWORD", default="")
TCPA_TYPE = env("TCPA_TYPE", default="all")  # tcpa + dnc_complainers + federal DNC + state DNC
TCPA_CLEAN_CODES = env.list("TCPA_CLEAN_CODES", default=["federal_dnc"])
TCPA_CLEAN_DAYS = env.int("TCPA_CLEAN_DAYS", default=7)
TCPA_SMALL_LIST_MAX = env.int("TCPA_SMALL_LIST_MAX", default=3000)  # above: TCPA queued job
TCPA_TIMEOUT_SECONDS = env.int("TCPA_TIMEOUT_SECONDS", default=30)
TCPA_SECONDS_PER_1000 = env.int("TCPA_SECONDS_PER_1000", default=3)
TCPA_MAX_RETRIES = env.int("TCPA_MAX_RETRIES", default=3)
# Queued jobs: the webhook says "ready"; polling is the safety net (slower when a webhook is set up).
TCPA_WEBHOOK_SECRET = env("TCPA_WEBHOOK_SECRET", default="")
TCPA_POLL_SECONDS = env.int("TCPA_POLL_SECONDS", default=10)
TCPA_POLL_SECONDS_WITH_WEBHOOK = env.int("TCPA_POLL_SECONDS_WITH_WEBHOOK", default=60)
TCPA_JOB_MAX_WAIT_MINUTES = env.int("TCPA_JOB_MAX_WAIT_MINUTES", default=30)
TCPA_API_LOG_KEEP_DAYS = env.int("TCPA_API_LOG_KEEP_DAYS", default=90)

# --------------------------------------------------------------------------
# Logging  (security events go to the "security" logger)
# --------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"},
    },
    "loggers": {
        "security": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "apps": {"handlers": ["console"], "level": env("APP_LOG_LEVEL", default="INFO"), "propagate": False},
    },
}

# --------------------------------------------------------------------------
# Production hardening (automatic when DEBUG is False)
# --------------------------------------------------------------------------
if not DEBUG:
    SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=True)
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    REFRESH_COOKIE_SECURE = True
