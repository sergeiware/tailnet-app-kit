from __future__ import annotations

SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'self'; frame-ancestors 'self'; object-src 'none'"
    ),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
}

RESPONSE_KINDS: tuple[str, ...] = ("html", "api", "asset", "error")

REGISTRY_FIELDS: tuple[str, ...] = ("id", "title", "path", "upstream", "kind", "health")
REGISTRY_REQUIRED_FIELDS: tuple[str, ...] = ("id", "title", "path", "upstream", "kind")
REGISTRY_KINDS: tuple[str, ...] = ("portal", "external")
SHELL_APPS_PATH = "/api/apps"

HEALTH_PATH = "/healthz"

SHELL_APP = "portal"
ROOT_PATH = "/"
HEALTH_TIMEOUT_SECONDS = 2.0

IDENTITY_HEADER = "Tailscale-User-Login"

RECEIPTS_ROUTE = "/.well-known/tailnet-app-kit/receipts.json"

EVENTS_PATH = "/api/events"
STATE_PATH = "/api/state"
SSE_STATE_EVENT = "state"
SSE_ERROR_EVENT = "upstream-error"

PORT_ENV = "TAILNET_APP_PORT"
HOST_ENV = "TAILNET_APP_HOST"
STATE_DIR_ENV = "TAILNET_APP_STATE_DIR"
REVISION_ENV = "TAILNET_APP_REVISION"
ALLOWED_HOSTS_ENV = "TAILNET_APP_ALLOWED_HOSTS"
REPORT_ENV = "TAILNET_APP_KIT_REPORT"

CHECK_VERSION = "1"

OLD_SHELL_MARKERS: tuple[str, ...] = (
    "This page could not be displayed",
    "App switcher",
    "App Portal home",
)

CLAUSE_KINDS: dict[str, tuple[str, ...]] = {
    "WA-1": ("host",),
    "WA-2": ("host",),
    "WA-3": ("repo", "remote"),
    "WA-4": ("remote",),
    "WA-5": ("repo", "remote"),
    "WA-6": ("repo", "remote"),
    "WA-7": ("host",),
    "WA-8": ("host",),
    "WA-9": ("host",),
    "WA-10": ("remote",),
    "WA-11": ("repo", "remote"),
    "WA-12": ("host", "remote"),
    "WA-13": ("repo", "host", "remote"),
    "WA-14": ("repo",),
    "WA-15": ("repo",),
    "WA-16": ("repo",),
    "WA-18": ("remote",),
}

RECORDED_CLAUSES: tuple[str, ...] = tuple(CLAUSE_KINDS)
RECEIPT_KINDS: tuple[str, ...] = ("repo", "host", "remote")
RESULTS: tuple[str, ...] = ("pass", "fail")


def clauses_of_kind(kind: str) -> tuple[str, ...]:
    return tuple(clause for clause, kinds in CLAUSE_KINDS.items() if kind in kinds)
