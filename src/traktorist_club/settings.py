from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse
from django.utils.csp import CSP

# The repository root (.env, assets/, frontend/, staticfiles/); the Django code lives in src/.
BASE_DIR = Path(__file__).resolve().parent.parent.parent
SRC_DIR = BASE_DIR / "src"

DEV_DATABASE_URL = "postgresql://postgres:postgres@127.0.0.1:5432/traktorist_club"
DEV_SECRET_KEY = "django-insecure-dev-only-key-never-use-in-production"
ENVIRONMENTS = ("development", "production")


def normalize_admin_url(value: str) -> str:
    """Return the admin prefix without a leading slash and with a trailing one."""
    return f"{str(value).strip().strip('/')}/"


def token_mix(token: str, percent: int, towards: str) -> str:
    """CSS color: ``percent`` of the design token ``token`` mixed into the token ``towards``."""
    return f"color-mix(in oklab, var(--{token}) {percent}%, var(--{towards}))"


def validate_production_configuration(config: dict[str, object]) -> None:
    environment = config.get("ENVIRONMENT", "development")
    # A typo such as "prod" must not quietly fall back to development.
    if environment not in ENVIRONMENTS:
        raise ImproperlyConfigured(
            f"ENVIRONMENT must be one of {', '.join(ENVIRONMENTS)}, not {environment!r}."
        )
    if environment != "production":
        return

    required = {
        "SECRET_KEY": config.get("SECRET_KEY"),
        "ALLOWED_HOSTS": config.get("ALLOWED_HOSTS"),
        "DATABASE_URL": config.get("DATABASE_URL"),
        "ADMIN_URL": config.get("ADMIN_URL"),
    }

    for name, value in required.items():
        if value in (None, "", [], ()):
            raise ImproperlyConfigured(f"Production setting {name} is required.")

    secret_key = str(config["SECRET_KEY"]).strip()
    if len(secret_key) < 50 or len(set(secret_key)) < 5 or secret_key == DEV_SECRET_KEY:
        raise ImproperlyConfigured("Production SECRET_KEY must be long and random.")

    allowed_hosts = config["ALLOWED_HOSTS"]
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    if not allowed_hosts:
        raise ImproperlyConfigured("Production ALLOWED_HOSTS must not be empty.")

    admin_url = normalize_admin_url(str(config["ADMIN_URL"]))
    if admin_url in ("/", "admin/"):
        raise ImproperlyConfigured("Production ADMIN_URL must not be the default value.")
    config["ADMIN_URL"] = admin_url


env = environ.Env(
    DEBUG=(bool, False),
    ENVIRONMENT=(str, "development"),
    SECRET_KEY=(str, ""),
    ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    DATABASE_URL=(str, ""),
    ADMIN_URL=(str, "admin/"),
    SECURE_HSTS_SECONDS=(int, 31536000),
    SECURE_HSTS_INCLUDE_SUBDOMAINS=(bool, False),
    SITE_INDEXING=(bool, False),
    ADMIN_REQUIRE_2FA=(bool, False),
    GOOGLE_SHEET_ID=(str, ""),
)

environ.Env.read_env(BASE_DIR / ".env")

ENVIRONMENT = env("ENVIRONMENT")
IS_PRODUCTION = ENVIRONMENT == "production"
DEBUG = False if IS_PRODUCTION else env("DEBUG")

config = {
    "ENVIRONMENT": ENVIRONMENT,
    "SECRET_KEY": env("SECRET_KEY"),
    "ALLOWED_HOSTS": env.list("ALLOWED_HOSTS"),
    "DATABASE_URL": env("DATABASE_URL"),
    "ADMIN_URL": env("ADMIN_URL"),
}
validate_production_configuration(config)

# Local conveniences so a fresh clone runs; production never reaches these fallbacks.
if not IS_PRODUCTION:
    config["DATABASE_URL"] = config["DATABASE_URL"] or DEV_DATABASE_URL
    if not config["SECRET_KEY"] and DEBUG:
        config["SECRET_KEY"] = DEV_SECRET_KEY

SECRET_KEY = config["SECRET_KEY"]
ALLOWED_HOSTS = config["ALLOWED_HOSTS"]
ADMIN_URL = normalize_admin_url(config["ADMIN_URL"])
# Public pages ask search engines to stay away (noindex meta, robots.txt) unless this is on.
SITE_INDEXING = env("SITE_INDEXING")
# The club spreadsheet, shared as "anyone with the link can view" (importer.sources). Empty turns
# the sheet sync off. The ID is the access link itself: keep it out of the repository and logs.
GOOGLE_SHEET_ID = env("GOOGLE_SHEET_ID")

INSTALLED_APPS = [
    # Unfold must come before django.contrib.admin. This config installs the project's admin site
    # (Unfold plus the 2FA login, src/traktorist_club/admin_site.py) as django.contrib.admin.site.
    "traktorist_club.apps.UnfoldConfig",
    "unfold.contrib.filters",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "axes",
    "django_tailwind_cli",
    "club",
    "importer",
    "live",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "traktorist_club.security.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Last, as django-axes requires.
    "axes.middleware.AxesMiddleware",
]

AUTHENTICATION_BACKENDS = [
    # First, so a locked-out username and IP never reach the password check.
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

ROOT_URLCONF = "traktorist_club.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [SRC_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "club.context_processors.site",
                "live.context_processors.organizer",
            ],
        },
    },
]

WSGI_APPLICATION = "traktorist_club.wsgi.application"
ASGI_APPLICATION = "traktorist_club.asgi.application"

DATABASES = {
    "default": {
        **env.db_url_config(config["DATABASE_URL"]),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    },
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "ru-ru"
TIME_ZONE = "Europe/Chisinau"
USE_I18N = True
USE_TZ = True
# Russian strings for Unfold, which ships no translations (compiled by compilemessages).
LOCALE_PATHS = [SRC_DIR / "locale"]

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "assets"]

# Tailwind standalone CLI (no Node). The source stays outside STATICFILES_DIRS so collectstatic
# never picks it up. The binary (.django_tailwind_cli/) and the build output
# (assets/css/tailwind.css) are gitignored.
TAILWIND_CLI_SRC_CSS = "frontend/source.css"
TAILWIND_CLI_DIST_CSS = "css/tailwind.css"
# Pinned so the image build is reproducible (the default "latest" asks GitHub). Bump by hand.
TAILWIND_CLI_VERSION = "4.3.3"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Live game screens: how often an open board fetches what the other phones changed.
LIVE_POLL_SECONDS = 20
# The blind timer display counts seconds itself and resyncs with the server this often; the sync
# also brings the table events, so this is how late an announcement can be (docs/deploy.md
# "Resource budget" has the cost per display).
TIMER_SYNC_SECONDS = 1
# Theme nights: a bust or a rebuy reaches the display only once it is this old (a wrong tap undone
# within the hold is never shown), and not at all once it is older than the max age (a display
# back online does not replay the evening; the winner is the exception).
THEME_EVENT_HOLD_SECONDS = 0
THEME_EVENT_MAX_AGE_SECONDS = 60
# The break screen shows each of the theme's tips this long.
THEME_TIP_SECONDS = 12
# Uploaded theme sounds (mp3, ogg, wav) are stored in the database: keep them small.
THEME_SOUND_MAX_BYTES = 1024 * 1024
# A theme's break screen image (Обложка): jpg, png or webp, stored in the database.
THEME_COVER_MAX_BYTES = 3 * 1024 * 1024
# A theme's progress icon (Значок прогресса): png or webp with transparency, stored in the database.
THEME_PROGRESS_ICON_MAX_BYTES = 512 * 1024

# Behind Caddy in production: the client address is the last X-Forwarded-For entry, which Caddy
# sets itself (a client-sent value is replaced), and the app port is reachable only through Caddy.
# Used by django-axes (traktorist_club.security.client_ip).
BEHIND_PROXY = IS_PRODUCTION

# Content Security Policy (Django's built-in middleware, on in development too so violations show
# up locally). Public pages load nothing but their own static files. The admin gets a wider policy
# in traktorist_club.security: Unfold runs the standard Alpine.js build (needs 'unsafe-eval') and
# writes inline styles.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF],
    "style-src": [CSP.SELF],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.NONE],
    "form-action": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
}
ADMIN_CSP = {
    **SECURE_CSP,
    "script-src": [CSP.SELF, CSP.UNSAFE_EVAL],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
}

# Two-factor login for the admin (TOTP through django-otp). Off by default in every environment,
# production included: the login is then Unfold's plain password form. Turn it on with
# ADMIN_REQUIRE_2FA=True, after every staff user has a device (`manage.py totp_enroll <username>`),
# or they are locked out.
ADMIN_REQUIRE_2FA = env("ADMIN_REQUIRE_2FA")
OTP_TOTP_ISSUER = "Клуб Тракториста"

# django-axes: 5 failed logins for the same username from the same address lock that pair out for
# an hour. Unlock early with `manage.py axes_reset_username <username>`. Its admin pages are plain
# Django ModelAdmins (not Unfold), so they stay off.
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(hours=1)
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
AXES_RESET_ON_SUCCESS = True
AXES_CLIENT_IP_CALLABLE = "traktorist_club.security.client_ip"
AXES_ENABLE_ADMIN = False
AXES_COOLOFF_MESSAGE = "Слишком много неудачных попыток входа. Попробуйте снова через час."

# Warnings and errors to stdout, where Docker collects them. Django's default sends nothing to the
# console when DEBUG is off.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}


# Admin theme: a work tool that echoes the ledger. Raw colors live only in assets/css/tokens.css
# (loaded through STYLES); Unfold's 50-950 scales are mixed from those tokens in oklab (oklch loses
# the hue of the near-neutral paper and ink). Base runs from the near-white surface to ink, with a
# paper-tinted page background (50); primary is ink, like the active year in the public switcher.
# Stamp red is only for danger and warning states (assets/css/admin.css remaps Unfold's red and
# orange). Light mode only: assets/js/admin-theme.js overrides a stored dark preference, so the
# "-dark" font colors below just repeat the light ones.
UNFOLD = {
    "SITE_TITLE": "Клуб Тракториста",
    "SITE_HEADER": "Клуб Тракториста",
    "SITE_URL": "/",
    "SHOW_VIEW_ON_SITE": False,
    # Under the site name in the sidebar: the organizers' phone screens.
    "SITE_DROPDOWN": [
        {"title": "Живая игра", "link": lambda request: reverse("live:index")},
    ],
    "THEME": "light",
    "BORDER_RADIUS": "2px",
    "STYLES": [
        lambda request: static("css/tokens.css"),
        lambda request: static("css/admin.css"),
    ],
    "SCRIPTS": [
        lambda request: static("js/admin-theme.js"),
    ],
    # The same tab icon as the public pages (templates/includes/favicons.html).
    "SITE_FAVICONS": [
        {
            "rel": "icon",
            "sizes": "any",
            "type": "image/svg+xml",
            "href": lambda request: static("icons/favicon.svg"),
        },
        {
            "rel": "icon",
            "sizes": "32x32",
            "type": "image/png",
            "href": lambda request: static("icons/favicon-32.png"),
        },
        {
            "rel": "apple-touch-icon",
            "href": lambda request: static("icons/live-180.png"),
        },
    ],
    "COLORS": {
        "base": {
            "50": token_mix("paper", 60, "surface"),
            "100": token_mix("ink", 7, "surface"),
            "200": token_mix("ink", 13, "surface"),
            "300": token_mix("ink", 24, "surface"),
            "400": token_mix("ink", 42, "surface"),
            "500": token_mix("ink", 56, "surface"),
            "600": token_mix("ink", 68, "surface"),
            "700": token_mix("ink", 78, "surface"),
            "800": token_mix("ink", 87, "surface"),
            "900": token_mix("ink", 94, "surface"),
            "950": "var(--ink)",
        },
        "primary": {
            "50": token_mix("ink", 4, "surface"),
            "100": token_mix("ink", 8, "surface"),
            "200": token_mix("ink", 15, "surface"),
            "300": token_mix("ink", 28, "surface"),
            "400": token_mix("ink", 45, "surface"),
            "500": token_mix("ink", 65, "surface"),
            "600": "var(--ink)",
            "700": "var(--ink)",
            "800": "var(--ink)",
            "900": "var(--ink)",
            "950": "var(--ink)",
        },
        "font": {
            "subtle-light": "var(--muted)",
            "subtle-dark": "var(--muted)",
            "default-light": "var(--color-base-800)",
            "default-dark": "var(--color-base-800)",
            "important-light": "var(--ink)",
            "important-dark": "var(--ink)",
        },
    },
}

if IS_PRODUCTION:
    # Hashed file names, so Caddy can cache /static/ for a year. The manifest is written by
    # collectstatic in the image build.
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
    }
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # Preload is deliberately off: it is hard to undo, and the domain is a DuckDNS subdomain.
    SECURE_HSTS_SECONDS = env("SECURE_HSTS_SECONDS")
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env("SECURE_HSTS_INCLUDE_SUBDOMAINS")
    SECURE_HSTS_PRELOAD = False
    # Both are intentional choices above, so acknowledge them instead of hiding other warnings.
    SILENCED_SYSTEM_CHECKS = ["security.W021"]
    if not SECURE_HSTS_INCLUDE_SUBDOMAINS:
        SILENCED_SYSTEM_CHECKS.append("security.W005")
