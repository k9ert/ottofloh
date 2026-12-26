"""FastAPI proxy for managing Ottofloh registrations (manage-offer + cancel-stand).

Free Python-hosting alternative to the Cloudflare Worker for the seller
self-service page ``frontend/manage.html``. The Airtable API key stays
server-side.

Auth uses the existing ``ConfirmationToken`` that sellers already receive in
their confirmation email (``confirm.html?token=...``).

Routes:
  GET   /health                      - health check
  GET   /manage-offer?token=...      - read safe registration details
  POST  /manage-offer                - update the offer (Airtable ``Notes``)
  PATCH /manage-offer                - same as POST
  POST  /cancel-stand                - set ``Status`` to ``cancelled``

Environment variables:
  AIRTABLE_API_KEY      (required) Airtable PAT with read/write on the base
  AIRTABLE_BASE_ID      default appbtLFYW5FJqeDj2 (production)
  AIRTABLE_TABLE_NAME   default Registrations
  ALLOWED_ORIGINS       comma-separated CORS origins
  CANCELLED_STATUS      default cancelled
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("ottofloh.proxy")

AIRTABLE_API_URL = "https://api.airtable.com/v0"
DEFAULT_BASE_ID = "appbtLFYW5FJqeDj2"
DEFAULT_TABLE_NAME = "Registrations"
DEFAULT_ALLOWED_ORIGINS = [
    "https://ottofloh.de",
    "https://www.ottofloh.de",
    "https://ottofloh-staging.pages.dev",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

# Same limit the Worker applies in sanitize() (worker/index.js).
MAX_OFFER_LENGTH = 500
# Tokens are generated as 24 base36 chars; accept a safe superset that cannot
# break out of an Airtable formula string literal.
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{10,64}$")

STATUS_CONFIRMED = "confirmed"

MSG_TOKEN_MISSING = "Kein Token gefunden. Bitte überprüfen Sie den Link in Ihrer E-Mail."
MSG_TOKEN_INVALID = "Der Link ist ungültig oder abgelaufen."
MSG_UPSTREAM = "Der Dienst ist gerade nicht erreichbar. Bitte versuchen Sie es später erneut."
MSG_NOT_CONFIGURED = "Der Dienst ist nicht konfiguriert. Bitte versuchen Sie es später erneut."
MSG_CANCELLED = "Dieser Stand wurde storniert und kann nicht mehr bearbeitet werden."
MSG_NOT_CONFIRMED = "Bitte bestätigen Sie zuerst Ihre Anmeldung über den Link in Ihrer E-Mail."


class ApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def allowed_origins() -> list[str]:
    raw = _env("ALLOWED_ORIGINS")
    if not raw:
        return list(DEFAULT_ALLOWED_ORIGINS)
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


def cancelled_status() -> str:
    return _env("CANCELLED_STATUS", "cancelled")


def validate_token(token: Any) -> str:
    if token is None or (isinstance(token, str) and not token.strip()):
        raise ApiError(400, MSG_TOKEN_MISSING)
    if not isinstance(token, str):
        raise ApiError(400, MSG_TOKEN_INVALID)
    token = token.strip()
    if not TOKEN_RE.match(token):
        raise ApiError(400, MSG_TOKEN_INVALID)
    return token


def validate_offer(value: Any) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "Bitte geben Sie Ihr Angebot als Text ein.")
    # Drop control characters except newline and tab.
    offer = "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 32).strip()
    if not offer:
        raise ApiError(400, "Das Angebot darf nicht leer sein.")
    if len(offer) > MAX_OFFER_LENGTH:
        raise ApiError(400, f"Das Angebot darf höchstens {MAX_OFFER_LENGTH} Zeichen lang sein.")
    return offer


def _airtable_url(record_id: str | None = None) -> str:
    base = _env("AIRTABLE_BASE_ID", DEFAULT_BASE_ID)
    table = _env("AIRTABLE_TABLE_NAME", DEFAULT_TABLE_NAME)
    url = f"{AIRTABLE_API_URL}/{quote(base, safe='')}/{quote(table, safe='')}"
    if record_id:
        url += f"/{quote(record_id, safe='')}"
    return url


async def airtable_request(method: str, *, record_id: str | None = None,
                           params: dict | None = None, body: dict | None = None) -> httpx.Response:
    api_key = _env("AIRTABLE_API_KEY")
    if not api_key:
        logger.error("AIRTABLE_API_KEY is not set")
        raise ApiError(503, MSG_NOT_CONFIGURED)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.request(method, _airtable_url(record_id), params=params,
                                        json=body, headers=headers)
    except httpx.HTTPError as exc:
        logger.error("Airtable request failed: %s", type(exc).__name__)
        raise ApiError(502, MSG_UPSTREAM) from None
    if resp.status_code >= 400:
        # Log the status only; never the key or response bodies.
        logger.error("Airtable responded with HTTP %s", resp.status_code)
        raise ApiError(502, MSG_UPSTREAM)
    return resp


async def find_record_by_token(token: str) -> dict:
    formula = '{ConfirmationToken}="' + token + '"'
    resp = await airtable_request("GET", params={"filterByFormula": formula, "maxRecords": 2})
    try:
        records = resp.json().get("records") or []
    except ValueError:
        raise ApiError(502, MSG_UPSTREAM) from None
    # Exact match check (Airtable string comparison is case-insensitive).
    matches = [r for r in records if (r.get("fields") or {}).get("ConfirmationToken") == token]
    if not matches:
        raise ApiError(404, MSG_TOKEN_INVALID)
    return matches[0]


def is_cancelled(fields: dict) -> bool:
    return str(fields.get("Status") or "").strip().lower() == cancelled_status().lower()


def public_view(fields: dict) -> dict:
    """Only non-sensitive display fields; never Email, Phone or ConfirmationToken."""
    status = str(fields.get("Status") or "")
    cancelled = is_cancelled(fields)
    return {
        "name": fields.get("Name") or "",
        "address": fields.get("Address") or "",
        "offer": fields.get("Notes") or "",
        "status": status,
        "cancelled": cancelled,
        "editable": (not cancelled) and status == STATUS_CONFIRMED,
    }


async def read_json_object(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        raise ApiError(400, "Ungültige Anfrage.") from None
    if not isinstance(data, dict):
        raise ApiError(400, "Ungültige Anfrage.")
    return data


def _token_from(data: dict, request: Request) -> str:
    raw = data["token"] if "token" in data else request.query_params.get("token")
    return validate_token(raw)


app = FastAPI(title="Ottofloh Manage Proxy", docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins(),
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type"],
    max_age=86400,
)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse({"ok": False, "error": exc.message}, status_code=exc.status_code)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        message = "Nicht gefunden."
    elif exc.status_code == 405:
        message = "Methode nicht erlaubt."
    else:
        message = "Anfrage fehlgeschlagen."
    return JSONResponse({"ok": False, "error": message}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse({"ok": False, "error": "Ungültige Anfrage."}, status_code=400)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    logger.error("Unhandled error: %s", type(exc).__name__)
    return JSONResponse({"ok": False, "error": MSG_UPSTREAM}, status_code=500)


@app.get("/health")
async def health():
    return {"ok": True, "status": "ok"}


@app.get("/manage-offer")
async def get_manage_offer(token: str | None = None):
    token = validate_token(token)
    record = await find_record_by_token(token)
    return {"ok": True, **public_view(record.get("fields") or {})}


async def _update_offer(request: Request):
    data = await read_json_object(request)
    token = _token_from(data, request)
    raw_offer = data["offer"] if "offer" in data else data.get("notes")
    offer = validate_offer(raw_offer)

    record = await find_record_by_token(token)
    fields = record.get("fields") or {}
    if is_cancelled(fields):
        raise ApiError(409, MSG_CANCELLED)
    if fields.get("Status") != STATUS_CONFIRMED:
        raise ApiError(403, MSG_NOT_CONFIRMED)

    resp = await airtable_request("PATCH", record_id=record["id"], body={"fields": {"Notes": offer}})
    try:
        updated = resp.json().get("fields") or {}
    except ValueError:
        updated = {}
    merged = {**fields, **updated, "Notes": offer}
    return {"ok": True, "message": "Ihr Angebot wurde gespeichert.", **public_view(merged)}


@app.post("/manage-offer")
async def post_manage_offer(request: Request):
    return await _update_offer(request)


@app.patch("/manage-offer")
async def patch_manage_offer(request: Request):
    return await _update_offer(request)


@app.post("/cancel-stand")
async def cancel_stand(request: Request):
    data = await read_json_object(request)
    token = _token_from(data, request)

    record = await find_record_by_token(token)
    fields = record.get("fields") or {}
    if is_cancelled(fields):
        return {"ok": True, "already_cancelled": True,
                "message": "Ihr Stand war bereits storniert.", **public_view(fields)}

    new_status = cancelled_status()
    # typecast lets Airtable create the "cancelled" option if Status is a select field.
    resp = await airtable_request("PATCH", record_id=record["id"],
                                  body={"fields": {"Status": new_status}, "typecast": True})
    try:
        updated = resp.json().get("fields") or {}
    except ValueError:
        updated = {}
    merged = {**fields, **updated, "Status": new_status}
    return {"ok": True, "already_cancelled": False,
            "message": "Ihr Stand wurde storniert.", **public_view(merged)}
