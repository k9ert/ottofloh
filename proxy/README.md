# proxy/ — Python proxy for manage-offer + cancel-stand

Free Python hosting (Render, Railway, Fly.io, …) alternative to the Cloudflare
Worker, used by `frontend/manage.html`. The existing Worker keeps handling
`/register` and `/confirm`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Health check, returns `{"ok": true, "status": "ok"}` |
| GET | `/manage-offer?token=…` | Registration details: `name`, `address`, `offer` (Airtable `Notes`), `status`, `cancelled`, `editable` |
| POST / PATCH | `/manage-offer` | Body `{"token": "…", "offer": "…"}`. Writes Airtable `Notes` (1–500 chars). Only for `Status = confirmed`; cancelled stands get 409 |
| POST | `/cancel-stand` | Body `{"token": "…"}`. Sets Airtable `Status` to `cancelled`. Idempotent |

`token` is the existing `ConfirmationToken` from the confirmation email.

## Environment variables

| Variable | Required | Default |
| --- | --- | --- |
| `AIRTABLE_API_KEY` | yes | – |
| `AIRTABLE_BASE_ID` | no | `appbtLFYW5FJqeDj2` |
| `AIRTABLE_TABLE_NAME` | no | `Registrations` |
| `ALLOWED_ORIGINS` | no | `https://ottofloh.de,https://www.ottofloh.de,https://ottofloh-staging.pages.dev` + localhost dev origins |
| `CANCELLED_STATUS` | no | `cancelled` |

The Airtable `Status` field must contain the option `cancelled` if it is a
single-select field.

## Run locally

```bash
cd proxy
pip install -r requirements.txt
AIRTABLE_API_KEY=… uvicorn main:app --reload --port 8000
pytest
```

## Deploy

Set the root directory to `proxy/`; the `Procfile` starts
`uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}`. From the repository
root use `uvicorn proxy.main:app --host 0.0.0.0 --port $PORT`.
