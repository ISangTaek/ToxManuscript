import os
from secrets import token_urlsafe
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("WEIDU_DATA", BASE_DIR / ".preview"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DEMO = os.environ.get("WEIDU_DEMO", "1") == "1"
DEBUG = DEMO


def preview_secret():
    key_path = DATA_DIR / "secret-key"
    try:
        with key_path.open("x", encoding="ascii") as key_file:
            key_file.write(token_urlsafe(48))
    except FileExistsError:
        pass
    return key_path.read_text(encoding="ascii").strip()


SECRET_KEY = preview_secret() if DEMO else os.environ["WEIDU_SECRET"]
ALLOWED_HOSTS = os.environ.get("WEIDU_HOSTS", "127.0.0.1,localhost").split(",")
ROOT_URLCONF = "desk.urls"
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.messages", "django.contrib.staticfiles", "editorial",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
if not DEMO:
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3", "NAME": DATA_DIR / "desk.sqlite3",
    "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
}}
if os.environ.get("WEIDU_DB_HOST"):
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": os.environ["WEIDU_DB_HOST"], "NAME": os.environ.get("WEIDU_DB_NAME", "weidu"),
        "USER": os.environ.get("WEIDU_DB_USER", "weidu"), "PASSWORD": os.environ["WEIDU_DB_PASSWORD"],
    }
AUTH_USER_MODEL = "editorial.Account"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"
TIME_ZONE = "Asia/Shanghai"
USE_TZ = True
LANGUAGE_CODE = "zh-hans"
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / ".static"
MEDIA_ROOT = DATA_DIR / "attachments"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATA_UPLOAD_MAX_MEMORY_SIZE = 3 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
SESSION_COOKIE_SECURE = not DEMO
CSRF_COOKIE_SECURE = not DEMO
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = not DEMO
CSRF_TRUSTED_ORIGINS = [origin for origin in os.environ.get("WEIDU_CSRF_ORIGINS", "").split(",") if origin]
EMAIL_BACKEND = ("django.core.mail.backends.filebased.EmailBackend" if DEMO
                 else "django.core.mail.backends.smtp.EmailBackend")
EMAIL_FILE_PATH = DATA_DIR / "outbox"
EMAIL_HOST = "smtp.163.com"
EMAIL_PORT = 465
EMAIL_USE_SSL = True
EMAIL_TIMEOUT = 15
