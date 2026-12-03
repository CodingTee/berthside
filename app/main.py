"""BerthSide API: shipping document verification hub.

FastAPI entry point. Run locally:

    uvicorn app.main:app --reload --port 8000

Interactive docs: http://localhost:8000/docs
"""

from __future__ import annotations

import json
import logging
import asyncio
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.orm import Session

from app import tracing
from app.config import get_settings
from app.database import OAuthSessionLocal, SessionLocal, get_db, init_db
from app.models import EmailRecord, GatewayPolicyRecord, infer_source_mailbox
from app.routers import (
    ai_assist,
    emails,
    frontend_compat,
    gateway,
    gmail,
    ingest,
    integration,
    outlook,
    reports,
    reviews,
    shipments,
)
from app.routers.gmail import (
    RESULT_PAGE_BACK,
    RESULT_PAGE_CSS,
    RESULT_PAGE_MARK,
    RESULT_PAGE_THEME_JS,
)


tracing.configure_logging()

settings = get_settings()
gmail_poll_task = None

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Email inbox → classification → SI/BL attachment extraction → "
        "deterministic 7-field comparison → discrepancy report with "
        "human-in-the-loop review."
    ),
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    """Tag every request with a trace id and expose it to the caller."""
    trace = tracing.clean_id(request.headers.get("X-Request-ID")) or tracing.new_trace_id()
    entity = tracing.clean_id(
        request.headers.get("X-Email-ID")
        or request.query_params.get("email_id")
        or request.query_params.get("stage_id")
        or ""
    )
    trace_token = tracing.set_trace_id(trace)
    entity_token = tracing.set_entity_id(entity)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = trace
        return response
    finally:
        tracing.reset_trace_id(trace_token)
        tracing.reset_entity_id(entity_token)


app.include_router(emails.router)
app.include_router(reports.router)
app.include_router(reviews.router)
app.include_router(shipments.router)
app.include_router(ai_assist.router)
app.include_router(ingest.router)
app.include_router(integration.router)
app.include_router(gmail.router)
app.include_router(outlook.router)
app.include_router(frontend_compat.router)
app.include_router(gateway.router)



# Frontends served by this single backend (no extra Render service):
#   /hub/  -> BerthSide Dashboard / Operations Console (existing web app)
#   /desk/ -> ShipMail inbox (simulated mail client) + BerthSide side panel
# The old /ui/ and /shipmail/ paths redirect here for existing bookmarks.
WEB_DIR = Path(__file__).resolve().parent.parent / "web" / "hub"
SHIPMAIL_DIR = Path(__file__).resolve().parent.parent / "web" / "shipmail" / "frontend"
SHIPMAIL_DATA_DIR = Path(__file__).resolve().parent.parent / "web" / "shipmail" / "data"

from fastapi.staticfiles import StaticFiles  # noqa: E402


class SafeStaticFiles(StaticFiles):
    """Static file serving that answers 404 instead of crashing.

    On Windows, ``os.stat()`` on a path containing ``*`` or ``?`` raises
    ``OSError(WinError 123)`` rather than ``FileNotFoundError``. Starlette only
    expects the latter, so a request such as ``/desk/**`` escaped as an
    unhandled exception and the user saw a bare "Internal Server Error" over an
    otherwise healthy app. Treating any odd path as "not found" keeps the UI
    reachable no matter what URL a browser, scanner or typo throws at it.
    """

    def lookup_path(self, path: str):
        try:
            return super().lookup_path(path)
        except OSError:
            return "", None

    async def get_response(self, path: str, scope):
        """Fall back to the app shell for navigation-style URLs.

        A URL such as ``/desk/**`` (a stray ``*``, a bad copy/paste, a
        scanner probe) is clearly meant to be a page, not a file, so serving
        ``index.html`` is far more useful than a JSON 404. Requests for real
        files that are genuinely missing still 404 normally.
        """
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            last = path.rsplit("/", 1)[-1]
            if exc.status_code == 404 and self.html and "." not in last:
                return await super().get_response("", scope)
            raise


# The consoles were merged into /hub/ (see web/index.html). The old page URLs
# are still in bookmarks, so they redirect server-side. A static stub would
# boot the retired markup, and its poller, before navigating away.
def _query_suffix(request: Request) -> str:
    """Preserve query parameters when forwarding a legacy URL."""
    return f"?{request.url.query}" if request.url.query else ""


@app.get("/ui/gateway.html", include_in_schema=False)
def _legacy_gateway_page(request: Request):
    return RedirectResponse(
        url=f"/hub/{_query_suffix(request)}#gateway", status_code=302
    )


@app.get("/ui/shipments.html", include_in_schema=False)
def _legacy_shipments_page(request: Request):
    return RedirectResponse(
        url=f"/hub/{_query_suffix(request)}#lifecycle", status_code=302
    )


# Old workspace paths (/ui, /shipmail) still appear in bookmarks, emails and
# README links. Forward them to the new paths so nothing breaks. These must be
# registered AFTER the two specific legacy pages above, which keep their own
# hash-aware targets.
@app.get("/ui", include_in_schema=False)
@app.get("/ui/{rest:path}", include_in_schema=False)
def _legacy_ui_redirect(request: Request, rest: str = ""):
    return RedirectResponse(
        url=f"/hub/{rest}{_query_suffix(request)}", status_code=302
    )


@app.get("/shipmail", include_in_schema=False)
@app.get("/shipmail/{rest:path}", include_in_schema=False)
def _legacy_shipmail_redirect(request: Request, rest: str = ""):
    return RedirectResponse(
        url=f"/desk/{rest}{_query_suffix(request)}", status_code=302
    )


if WEB_DIR.is_dir():
    app.mount(
        "/hub",
        SafeStaticFiles(directory=str(WEB_DIR), html=True),
        name="hub",
    )

if SHIPMAIL_DATA_DIR.is_dir():
    # Static demo inbox (emails.json / shipments.json / attachments). Served as
    # plain files: opening the inbox costs no database or pipeline work.
    # Mounted BEFORE /desk so the more specific prefix wins.
    app.mount(
        "/desk/data",
        SafeStaticFiles(directory=str(SHIPMAIL_DATA_DIR)),
        name="desk-data",
    )

if SHIPMAIL_DIR.is_dir():
    app.mount(
        "/desk",
        SafeStaticFiles(directory=str(SHIPMAIL_DIR), html=True),
        name="desk",
    )


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    """Show humans a readable 404 instead of ``{"detail": "Not Found"}``."""
    wants_html = "text/html" in (request.headers.get("accept") or "")
    if exc.status_code != 404 or not wants_html:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return HTMLResponse(
        status_code=404,
        content=(
            "<!doctype html><html lang=\"en\" data-theme=\"dark\"><head>"
            "<meta charset='utf-8'><title>Not found</title>"
            f"<style>{RESULT_PAGE_CSS}</style></head><body><div class='card'>"
            + RESULT_PAGE_MARK
            + "<h1 style=\"color:var(--warn)\">Page not found</h1>"
            + f"<div class=\"body\"><code>{request.url.path}</code> does not exist.</div>"
            + "<div class=\"back-row\">"
            + "<a class=\"back\" href=\"/desk/\">Go to ShipMail</a>"
            + "<a class=\"back\" href=\"/hub/\">Dashboard</a>"
            + "</div></div>" + RESULT_PAGE_THEME_JS + "</body></html>"
        ),
    )


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    """Last-resort handler: never show a bare "Internal Server Error".

    Anything that still escapes is logged in full and rendered as a readable
    page carrying the failure reason, so a demo never dead-ends on an
    unreadable white screen.
    """
    import traceback

    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger = logging.getLogger("sdoc.errors")
    logger.error("Unhandled error on %s %s\n%s", request.method, request.url.path, tb)
    tail = "".join(tb.strip().splitlines(keepends=True)[-6:])
    tail = tail.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return HTMLResponse(
        status_code=500,
        content=(
            "<!doctype html><html lang=\"en\" data-theme=\"dark\"><head>"
            "<meta charset='utf-8'><title>BerthSide error</title>"
            f"<style>{RESULT_PAGE_CSS}</style>"
            "<style>.card{max-width:680px}"
            ".card pre{white-space:pre-wrap;background:var(--bg);"
            "border:1px solid var(--border-strong);border-radius:8px;padding:12px;"
            "color:var(--bad);font-size:12px;overflow:auto;font-family:var(--mono)}"
            ".body .path{font-family:var(--mono);font-size:12.5px;color:var(--accent)}"
            "</style></head><body><div class='card'>"
            + RESULT_PAGE_MARK
            + "<h1 style=\"color:var(--bad)\">BerthSide hit an error</h1>"
            + f"<div class=\"body\">Path: <span class=\"path\">{request.url.path}</span></div>"
            + f"<pre>{tail}</pre>"
            + "<div class=\"body\" style=\"margin-top:10px\">The full traceback is in the server log.</div>"
            + "<div class=\"back-row\">" + RESULT_PAGE_BACK + "</div>"
            + "</div>" + RESULT_PAGE_THEME_JS + "</body></html>"
        ),
    )


def _parse_received_at(value):
    """Convert common JSON datetime formats into a Python datetime."""
    if not value:
        return None

    if isinstance(value, datetime):
        return value

    if not isinstance(value, str):
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def seed_email_records() -> None:
    """
    Import the static inbox JSON files into EmailRecord.

    This intentionally does NOT process attachments, run OCR, classify emails,
    or generate reports. It only makes the inbox available to the Review Desk.

    This is lightweight enough to run during application startup on Render's
    Free instance.
    """
    inbox_dir = Path(settings.data_source) / "inbox"

    if not inbox_dir.is_dir():
        logging.warning(
            "Inbox directory not found: %s. "
            "Skipping email database seeding.",
            inbox_dir,
        )
        return

    email_files = sorted(inbox_dir.glob("email_*.json"))

    if not email_files:
        logging.warning(
            "No email JSON files found in %s.",
            inbox_dir,
        )
        return

    db = SessionLocal()

    try:
        existing_ids = {
            row.email_id
            for row in db.query(EmailRecord.email_id).all()
        }

        added = 0

        for path in email_files:
            try:
                with path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                logging.warning(
                    "Could not read inbox file %s: %s",
                    path,
                    exc,
                )
                continue

            email_id = (
                data.get("email_id")
                or data.get("id")
                or data.get("message_id")
                or path.stem
            )

            if not email_id:
                logging.warning(
                    "Skipping %s because no email ID was found.",
                    path,
                )
                continue

            email_id = str(email_id)

            if email_id in existing_ids:
                continue

            sender = (
                data.get("sender")
                or data.get("from")
                or data.get("email")
                or ""
            )

            subject = data.get("subject") or ""

            body = (
                data.get("body")
                or data.get("text")
                or data.get("content")
                or ""
            )

            attachments = (
                data.get("attachments")
                or data.get("files")
                or []
            )

            if not isinstance(attachments, list):
                attachments = [str(attachments)]

            received_at = _parse_received_at(
                data.get("received_at")
                or data.get("timestamp")
                or data.get("date")
            )

            record = EmailRecord(
                email_id=email_id,
                sender=str(sender),
                subject=str(subject),
                body=str(body),
                attachments=attachments,
                received_at=received_at,
                source_mailbox=infer_source_mailbox(email_id, str(sender)),
            )

            db.add(record)
            existing_ids.add(email_id)
            added += 1

        if added:
            db.commit()

        logging.info(
            "Inbox database seeding complete: %s new emails imported, "
            "%s JSON files found.",
            added,
            len(email_files),
        )

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


@app.on_event("startup")
def on_startup() -> None:
    """
    Initialize the database and import lightweight inbox metadata.

    Heavy document processing is intentionally skipped during startup.
    This prevents the Render Free instance from exceeding its 512 MB
    memory limit.
    """
    init_db()

    # The gateway console's AI engine selection is authoritative once a policy
    # row exists; .env only covers the pre-policy boot.
    try:
        from app.services import ai_service
        db = SessionLocal()
        try:
            pol = db.query(GatewayPolicyRecord).first()
            if pol and pol.engine:
                ai_service.set_runtime_provider(pol.engine)
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 - never block startup on this
        logging.warning("AI provider restore failed: %s", exc)

    try:
        seed_email_records()
    except Exception as exc:
        logging.warning(
            "Inbox database seeding failed: %s",
            exc,
        )

    logging.info(
        "Database initialized. "
        "Heavy inbox processing skipped during startup."
    )

    try:
        from app.integrations.outlook import auth as outlook_auth
        outlook_auth.ensure_callback_listener()
    except Exception as exc:
        logging.warning("Outlook callback listener failed: %s", exc)

    global gmail_poll_task, imap_poll_task
    if settings.gmail_polling_enabled:
        gmail_poll_task = asyncio.create_task(_gmail_poll_loop())
    if settings.imap_host and settings.imap_host.strip():
        imap_poll_task = asyncio.create_task(_imap_poll_loop())


@app.on_event("shutdown")
async def on_shutdown() -> None:
    global gmail_poll_task, imap_poll_task
    if gmail_poll_task:
        gmail_poll_task.cancel()
        try:
            await gmail_poll_task
        except asyncio.CancelledError:
            pass
    if imap_poll_task:
        imap_poll_task.cancel()
        try:
            await imap_poll_task
        except asyncio.CancelledError:
            pass


async def _imap_poll_loop() -> None:
    """Continuous background poller for inbound IMAP mailbox."""
    from app.database import SessionLocal
    from app.services.imap_poller import poll_imap_inbox

    interval = max(settings.imap_poll_interval_seconds, 8)
    logging.info("Started IMAP background listener (interval: %ds)", interval)

    while True:
        try:
            if settings.imap_host and settings.imap_host.strip():
                db = SessionLocal()
                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, poll_imap_inbox, db)
                finally:
                    db.close()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logging.warning("Background IMAP polling error: %s", exc)
        await asyncio.sleep(interval)


async def _gmail_poll_loop() -> None:
    """Optional background poller for the dedicated Gmail demo account.

    Writes to the OAuth session: synced operator mail and its verdicts belong
    to the ShipMail workspace, and the hub database must stay untouched by it.
    """
    from app.integrations.gmail import sync as gmail_sync

    while True:
        db = OAuthSessionLocal()
        try:
            gmail_sync.poll_and_process(db, limit=settings.gmail_max_results)
        except Exception as exc:  # noqa: BLE001
            logging.warning("Gmail polling failed: %s", exc)
        finally:
            db.close()
        await asyncio.sleep(max(settings.gmail_poll_interval_seconds, 10))


@app.get("/", tags=["meta"])
def root():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/hub/")


@app.get("/meta", tags=["meta"])
def meta():
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "endpoints": [
            "GET  /emails",
            "GET  /emails/{email_id}",
            "POST /emails/{email_id}/process",
            "POST /emails/process-all",
            "GET  /reports",
            "GET  /reports/{report_id_or_email_id}",
            "GET  /reports/summary/stats",
            "GET  /reports/submission/json",
            "POST /reviews/{email_id}",
            "GET  /shipments",
            "GET  /shipments/{shipment_id}",
            "GET  /shipments/{shipment_id}/versions",
            "GET  /shipments/{shipment_id}/version-diff",
            "GET  /shipments/{shipment_id}/issues",
            "POST /issues/{issue_id}/approve",
            "POST /issues/{issue_id}/reject",
            "POST /shipments/{shipment_id}/generate-corrected-draft",
            "GET  /api/health",
            "POST /api/process",
            "GET  /api/results           (stored results, never reprocesses)",
            "GET  /api/results/{key}     (email_id | message_id | cache_key)",
            "POST /api/mock-customer-db/request-document",
            "POST /api/v1/analyze",
            "POST /api/v1/ingest",
            "GET  /api/gmail/status",
            "GET  /api/gmail/connect",
            "POST /api/gmail/poll",
            "GET  /api/gmail/messages",
            "GET  /api/gmail/attachment/{email_id}/{filename}",
            "GET  /ai/issues/{issue_id}/explain",
            "GET  /ai/issues/{issue_id}/suggest",
            "GET  /ai/shipments/{shipment_id}/correction-email",
            "POST /ai/ambiguous-interpretation",
            "GET  /health",
            "GET  /hub/  (P1 frontend: Review Desk)",
            "GET  /desk/  (ShipMail inbox + BerthSide side panel)",
            "GET  /api/summary, /api/emails, /api/emails/{id}, "
            "/api/emails/{id}/review, /api/review-queue, "
            "/api/attachments/{path}",
        ],
    }


@app.get("/health", tags=["meta"])
def health(db: Session = Depends(get_db)):
    from app.models import EmailRecord, ReportRecord

    return {
        "status": "ok",
        "app_name": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "database": settings.database_url.split("://")[0],
        "data_source": settings.data_source,
        "ai_provider": settings.ai_provider,
        "emails_cached": db.query(EmailRecord).count(),
        "reports_stored": db.query(ReportRecord).count(),
    }
