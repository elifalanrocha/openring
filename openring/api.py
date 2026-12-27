"""FastAPI app: Vapi-compatible REST API + Twilio voice webhook + media websocket."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from loguru import logger

from . import (
    __version__,
    alerts,
    analysis,
    analytics,
    announcements,
    auth,
    campaigns,
    chats,
    drafts,
    evals,
    genesys,
    keys,
    knowledge,
    memory,
    netguard,
    overrides,
    plivo,
    prices,
    providers,
    recordings,
    routes,
    server_messages,
    sip,
    squads,
    starter,
    stats,
    telnyx,
    twilio,
    versions,
    vonage,
    wacalls,
    wavoip,
)
from .config import Settings, get_settings, is_placeholder_key
from .importer import SourceError, import_account
from .providers import ProviderError, resolve_plan
from .server_messages import AssistantRequestError, request_assistant, server_of
from .store import Store, is_phone_number, normalize_time, now_iso
from .tools import ToolError, check_tool
from .twilio import TwilioError, is_valid_signature, say_twiml, stream_twiml

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# How an outbound call that never reached the assistant ended, from Twilio's status to Vapi's endedReason.
UNREACHED = {
    "busy": "customer-busy",
    "no-answer": "customer-did-not-answer",
    "canceled": "customer-did-not-answer",
    "failed": "twilio-failed-to-connect-call",
    "completed": "twilio-failed-to-connect-call",  # answered, but the media stream never started
}
# Tunnels (ngrok, cloudflared) and reverse proxies connect from 127.0.0.1 too,
# so the peer address alone does not prove the request came from this computer.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "cf-connecting-ip")
# Twilio sends its "connected" and "start" messages right after the media websocket opens.
HANDSHAKE_TIMEOUT = 10


def _is_direct_local_request(request: Request) -> bool:
    peer = request.client.host if request.client else ""
    if peer not in LOOPBACK:
        return False
    if any(h in request.headers for h in PROXY_HEADERS):
        return False
    hostname = urlsplit("//" + request.headers.get("host", "")).hostname or ""
    return hostname in LOOPBACK


def _e164(number: str) -> str:
    return "+" + "".join(ch for ch in number if ch.isdigit())


class Refused(Exception):
    """The phone provider would not place a call; the call is already recorded as ended."""

    def __init__(self, call: dict[str, Any], detail: str):
        super().__init__(detail)
        self.call = call
        self.detail = detail


# The phone providers a number can call out through, by its `provider`.
OUTBOUND = ("twilio", "telnyx", "plivo", "vonage", "byo-phone-number", "wavoip", "wacalls")
LINE_NAMES = {"twilio": "Twilio", "telnyx": "Telnyx", "plivo": "Plivo", "vonage": "Vonage", "wavoip": "Wavoip",
              "wacalls": "WaCalls"}
# How long a transfer's instructions wait for the carrier to fetch them.
TRANSFER_WAIT_SECONDS = 120
MAX_PENDING_TRANSFERS = 1000

# Campaign fields the server keeps up to date; a client's copy of them is ignored.
CAMPAIGN_OWNED = {"id", "orgId", "createdAt", "updatedAt", "status", "endedReason", "endedAt", "error", "calls",
                  "callsCounterScheduled", "callsCounterQueued", "callsCounterInProgress",
                  "callsCounterEndedVoicemail", "callsCounterEnded"}
CAMPAIGN_UNSUPPORTED = ("workflowId", "squadId", "squadOverrides", "predialPlan", "duplicateFromCampaignId")


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or get_settings()
    store = store or Store(settings.db_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await netguard.warm_up()  # built here, in a thread, so no live call's request stalls the event loop for it
        routes.load_speed(store)  # how fast each model answered on earlier calls, for "fastest" routes
        await _starter()
        dialer.resume()
        escalations.resume()
        for assistant in store.list("assistants", limit=10_000):  # their local models load in the background
            providers.prepare_local(assistant)
        for squad in store.list("squads", limit=10_000):
            _prepare_squad(squad)
        if store.list("credentials", limit=1):
            await sip_server.start()
        await whatsapp.refresh()
        await wacalls_hub.refresh()
        cleaning = asyncio.create_task(clean_recordings_forever())
        alerting = asyncio.create_task(alerts.watch(store))

        async def keep_oauth_keys() -> None:
            while True:
                try:
                    await _app.state.refresh_oauth_keys()
                except Exception:
                    logger.exception("refreshing OAuth sign-ins failed")
                await asyncio.sleep(300)

        signed_in = asyncio.create_task(keep_oauth_keys())
        yield
        cleaning.cancel()
        alerting.cancel()
        signed_in.cancel()
        await whatsapp.stop()
        await wacalls_hub.stop()
        await sip_server.stop()
        await dialer.close()
        await escalations.close()

    app = FastAPI(title="OpenRing", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store

    if settings.api_key and is_placeholder_key(settings.api_key):
        logger.error("OPENRING_API_KEY is an example value anyone can guess; it is ignored. Set a long random key.")
        settings.api_key = ""
    if not settings.api_key:
        logger.warning("OPENRING_API_KEY is not set: the REST API only answers requests from this computer.")
    if not settings.validate_twilio_signature:
        logger.warning("VALIDATE_TWILIO_SIGNATURE=false: /twilio/voice accepts requests from anyone. Local tests only.")

    sessions = auth.Sessions(store)
    throttle = auth.Throttle()
    if settings.password and not sessions.password_set:
        if problem := auth.password_problem(settings.password):
            logger.error("OPENRING_PASSWORD ignored: {}", problem)
        else:
            sessions.set_password(settings.password)

    def signed_in(request: Request) -> bool:
        """A dashboard session: the login cookie plus the header only the dashboard sends."""
        if request.headers.get(auth.DASHBOARD_HEADER) != "dashboard":
            return False
        return sessions.valid(request.cookies.get(auth.COOKIE, ""))

    def require_key(request: Request, authorization: str = Header(default="")) -> None:
        if not settings.api_key:
            # No key to check: only this computer may call the API (tunnels and the network may not).
            if _is_direct_local_request(request) or signed_in(request):
                return
            raise HTTPException(
                status_code=401,
                detail="this server has no API key (OPENRING_API_KEY), so its API only answers this computer",
            )
        token = authorization.removeprefix("Bearer ").strip()
        if token and hmac.compare_digest(token.encode(), settings.api_key.encode()):
            return
        if signed_in(request):
            return
        raise HTTPException(status_code=401, detail="invalid or missing API key")

    def require_session(request: Request) -> None:
        if not signed_in(request):
            raise HTTPException(status_code=401, detail="sign in to the dashboard")

    auth_deps = [Depends(require_key)]

    def with_session_cookie(body: dict[str, Any], request: Request) -> JSONResponse:
        response = JSONResponse(body)
        response.set_cookie(
            auth.COOKIE,
            sessions.start(),
            max_age=auth.SESSION_SECONDS,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    def _created(gt: str | None, lt: str | None, ge: str | None, le: str | None) -> dict[str, str]:
        """Vapi's `createdAtGt`, `createdAtLt`, `createdAtGe` and `createdAtLe` as Store.list's arguments."""
        out: dict[str, str] = {}
        for key, name, value in (("created_at_gt", "createdAtGt", gt), ("created_at_lt", "createdAtLt", lt),
                                 ("created_at_ge", "createdAtGe", ge), ("created_at_le", "createdAtLe", le)):
            if value is None:
                continue
            try:
                out[key] = normalize_time(value)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"{name} must be an ISO 8601 date, "
                                                            "like 2026-11-02T13:00:00Z") from None
        return out

    def _get_or_404(collection: str, item_id: str) -> dict[str, Any]:
        doc = store.get(collection, item_id)
        if doc is None:
            raise HTTPException(status_code=404, detail=f"{collection[:-1].replace('_', ' ')} not found")
        return doc

    def _plan(assistant: dict[str, Any], **options: Any) -> providers.StackPlan:
        """The assistant's stack, with its model route (if any) filled in."""
        return resolve_plan(routes.expand(assistant, lambda route_id: store.get("routes", route_id)), **options)

    def _call_plan(target: dict[str, Any], extra: dict[str, Any] | None = None, customer: dict[str, Any] | None = None,
                   **options: Any) -> providers.StackPlan:
        """The stack of a call to a squad or an assistant, with everyone a handoff can reach."""
        first, *others = squads.cast(target, store, extra, customer)
        plan = _plan(first, **options)
        plan.team = [_plan(other, **options) for other in others]
        return plan

    def _remember(call: dict[str, Any], plan: providers.StackPlan) -> None:
        """Give each assistant on the call that remembers its callers (`callerMemory`) this caller's last calls."""
        remembered: list[str] = []
        for member in (plan, *plan.team):
            told = memory.recall(store, call, member.assistant)
            if told:
                member.messages.append({"role": "system", "content": told[0]})
                remembered = remembered or told[1]
        if remembered:
            store.update("calls", call["id"], {"rememberedCallIds": remembered})

    def _call_target(call: dict[str, Any]) -> dict[str, Any] | None:
        """Who a call record says should answer: its squad or its assistant; for an assistant that splits its
        traffic (versions.py), the version picked when the call was first looked up, kept on the call."""
        found = call.get("squad") or store.get("squads", call.get("squadId") or "") or call.get("assistant")
        if found:
            return found
        assistant = store.get("assistants", call.get("assistantId") or "")
        if not assistant or not (assistant.get("trafficPlan") or {}).get("versions"):
            return assistant
        label = call.get("assistantVersion")
        if label is None and call.get("id"):
            answers, label = versions.pick(assistant, store)
            call["assistantVersion"] = label
            store.update("calls", call["id"], {"assistantVersion": label})
            return answers
        saved = next((v for v in versions.of(store, assistant["id"]) if v["number"] == label), None)
        return {**saved["assistant"], "id": assistant["id"]} if saved else assistant

    def _prepare_squad(squad: dict[str, Any]) -> None:
        try:
            for member in squads.cast(squad, store):
                providers.prepare_local(member)
        except ProviderError as exc:
            logger.warning("squad {} can't take calls: {}", squad.get("name") or squad.get("id"), exc)

    def _validate_squad(doc: dict[str, Any]) -> None:
        if not isinstance(doc.get("members"), list):
            raise HTTPException(status_code=400, detail="members is required: the assistants of the squad, in a list")
        try:
            squads.check(doc, store)
            for member in squads.cast(doc, store):
                _validate_assistant(member)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _validate_assistant(doc: dict[str, Any], current: dict[str, Any] | None = None) -> None:
        if "announcement" in doc and doc["announcement"] is not None:
            plan = doc["announcement"]
            if not isinstance(plan, dict) or store.get("announcements", str(plan.get("audioId") or "")) is None:
                raise HTTPException(status_code=400, detail="announcement.audioId: upload the recording first "
                                                            "(POST /announcement) and use its id")
        for layer in routes.KINDS:  # a route for the model, the transcriber or the voice
            route_id = (doc.get(layer) or {}).get("routeId")
            kept = current is not None and route_id == (current.get(layer) or {}).get("routeId")
            if not route_id or kept:
                continue
            route = store.get("routes", str(route_id))
            if route is None:
                raise HTTPException(status_code=400, detail=f"{layer}.routeId: {layer} route {route_id} not found")
            if (route.get("kind") or "model") != layer:
                raise HTTPException(status_code=400, detail=f"{layer}.routeId: route {route_id} holds "
                                    f"{route.get('kind') or 'model'}s, not {layer}s")
        try:
            versions.check_plan(doc.get("trafficPlan"), store, (current or {}).get("id"))
        except versions.VersionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            _plan(doc, check_keys=False)
            model = doc.get("model") or {}
            for tool in model.get("tools") or []:
                check_tool(tool)
        except (ProviderError, ToolError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        for tool_id in (doc.get("model") or {}).get("toolIds") or []:
            if store.get("tools", str(tool_id)) is None:
                raise HTTPException(status_code=400, detail=f"model.toolIds: tool {tool_id} not found")
        for tool in (doc.get("model") or {}).get("tools") or []:
            _check_files(tool)
            for destination in (tool.get("destinations") or []) if tool.get("type") == "handoff" else []:
                wanted = destination.get("assistantId")
                if wanted and not destination.get("assistant") and store.get("assistants", str(wanted)) is None:
                    raise HTTPException(status_code=400, detail=f"handoff destination: assistant {wanted} not found")
        outputs = (doc.get("artifactPlan") or {}).get("structuredOutputIds")
        if outputs is not None and not isinstance(outputs, list):
            raise HTTPException(status_code=400, detail="artifactPlan.structuredOutputIds is a list of ids")
        for output_id in outputs or []:
            if store.get("structured_outputs", str(output_id)) is None:
                raise HTTPException(status_code=400, detail=f"artifactPlan.structuredOutputIds: structured output "
                                                            f"{output_id} not found")
        base_id = (doc.get("model") or {}).get("knowledgeBaseId")
        if base_id and store.get("knowledge_bases", str(base_id)) is None:
            raise HTTPException(status_code=400, detail=f"model.knowledgeBaseId: knowledge base {base_id} not found")

    def _check_files(tool: dict[str, Any]) -> None:
        if tool.get("type") != "query":
            return
        for base in tool.get("knowledgeBases") or []:
            for file_id in base.get("fileIds") or []:
                if store.get("files", str(file_id)) is None:
                    raise HTTPException(status_code=400, detail=f"knowledgeBases.fileIds: file {file_id} not found")

    def _validate_tool(doc: dict[str, Any]) -> None:
        try:
            check_tool(doc)
        except ToolError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _check_files(doc)

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        # Revalidate every time, so an upgraded OpenRing never shows yesterday's dashboard.
        return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/fonts/archivo.woff2", include_in_schema=False)
    def dashboard_font() -> FileResponse:
        """The dashboard's typeface (Archivo, SIL OFL 1.1), served from here so the page calls no font service."""
        return FileResponse(Path(__file__).parent / "static" / "fonts" / "archivo.woff2", media_type="font/woff2",
                            headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/icons/{name}.svg", include_in_schema=False)
    @app.get("/icons/{name}.ico", include_in_schema=False)
    @app.get("/icons/{name}.png", include_in_schema=False)
    def provider_icon(name: str) -> FileResponse:
        """Serve provider logo from static/icons/ (SVG, ICO or PNG)."""
        import re

        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise HTTPException(status_code=404, detail="not found")
        icons_dir = Path(__file__).parent / "static" / "icons"
        # Map provider IDs to icon file basenames (several providers use a different file name)
        aliases = {
            "assembly-ai": "assemblyai",
            "perplexity-ai": "perplexity",
            "11labs": "elevenlabs",
            "together-ai": "together",
            "rime-ai": "rime",
            "smallest-ai": "smallest",
            "resemble-ai": "resemble",
            "async-ai": "asyncai",
        }
        candidates = [name, aliases.get(name, "")]
        for base in candidates:
            if not base:
                continue
            for ext, media in (("svg", "image/svg+xml"), ("ico", "image/x-icon"), ("png", "image/png")):
                path = icons_dir / f"{base}.{ext}"
                if path.is_file():
                    return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=86400"})
        raise HTTPException(status_code=404, detail="not found")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    # ---- Dashboard login ---------------------------------------------------------
    @app.get("/auth/state", include_in_schema=False)
    def auth_state(request: Request) -> dict[str, Any]:
        return {
            "passwordSet": sessions.password_set,
            "signedIn": signed_in(request),
            # Before a password exists, only someone at this computer may choose it: through a
            # tunnel, a stranger with the URL could otherwise take the dashboard first.
            "canSetUp": _is_direct_local_request(request),
            "version": __version__,
        }

    @app.post("/auth/setup", include_in_schema=False)
    def auth_setup(body: dict[str, Any], request: Request) -> JSONResponse:
        if sessions.password_set:
            raise HTTPException(status_code=409, detail="a password is already set; sign in instead")
        if not _is_direct_local_request(request):
            raise HTTPException(
                status_code=403,
                detail="choose the password from the server's own computer (http://localhost), "
                "or set OPENRING_PASSWORD and restart",
            )
        password = str(body.get("password") or "")
        if problem := auth.password_problem(password):
            raise HTTPException(status_code=400, detail=problem)
        sessions.set_password(password)
        return with_session_cookie({"signedIn": True}, request)

    @app.post("/auth/login", include_in_schema=False)
    def auth_login(body: dict[str, Any], request: Request) -> JSONResponse:
        # Wrong passwords slow down the address that sent them (behind a tunnel, uvicorn takes it from
        # X-Forwarded-For). Never this computer: its owner could lock themselves out with typos, and a program
        # running here can read the settings and the database anyway.
        who = None if _is_direct_local_request(request) else (request.client.host if request.client else "?")
        if who is not None and throttle.blocked(who):
            raise HTTPException(status_code=429, detail="too many wrong passwords; wait a few minutes")
        if not sessions.check(str(body.get("password") or "")):
            if who is not None:
                throttle.fail(who)
            raise HTTPException(status_code=401, detail="wrong password")
        if who is not None:
            throttle.clear(who)
        return with_session_cookie({"signedIn": True}, request)

    @app.post("/auth/logout", include_in_schema=False)
    def auth_logout(request: Request) -> JSONResponse:
        sessions.end(request.cookies.get(auth.COOKIE, ""))
        response = JSONResponse({"signedIn": False})
        response.delete_cookie(auth.COOKIE)
        return response

    @app.post("/auth/password", include_in_schema=False, dependencies=[Depends(require_session)])
    def auth_change_password(body: dict[str, Any], request: Request) -> JSONResponse:
        if not sessions.check(str(body.get("current") or "")):
            raise HTTPException(status_code=400, detail="the current password is wrong")
        password = str(body.get("password") or "")
        if problem := auth.password_problem(password):
            raise HTTPException(status_code=400, detail=problem)
        sessions.set_password(password)  # signs out every other browser
        return with_session_cookie({"signedIn": True}, request)

    @app.get("/dashboard/info", include_in_schema=False, dependencies=[Depends(require_session)])
    def dashboard_info(request: Request) -> dict[str, Any]:
        """What the Settings and Providers pages show. Provider keys are reported as set or not, never shown."""
        base = settings.public_url or f"{request.url.scheme}://{request.url.netloc}"
        return {
            "version": __version__,
            "apiKey": settings.api_key,
            "publicUrl": settings.public_url,
            "baseUrl": base,
            "twilioVoiceUrl": base + "/twilio/voice",
            "telnyxVoiceUrl": base + "/telnyx/voice",
            "plivoVoiceUrl": base + "/plivo/voice",
            "plivoStatusUrl": base + "/plivo/status",
            "vonageVoiceUrl": base + "/vonage/voice",
            "vonageEventUrl": base + "/vonage/event",
            "genesysUrl": re.sub(r"^http", "ws", base) + "/ws/genesys",
            "sipPort": sip_server.port or settings.sip_port,
            "sipRtpPorts": settings.sip_rtp_ports,
            "envFile": os.environ.get("OPENRING_ENV_FILE", ""),
            "providers": [_with_connect(p) for p in providers.provider_status(settings)],
        }

    def _with_connect(row: dict[str, Any]) -> dict[str, Any]:
        """Tell the Providers page what to ask for. Says which fields are set, never their values."""
        spec = keys.CONNECTORS.get(row["id"])
        if spec:
            set_now = keys.current_values(row["id"])
            row["connect"] = {
                "fields": [{"env": env, "label": label, "set": bool(set_now[env])} for env, label in spec["fields"]],
                "keysUrl": spec["keysUrl"],
                "oauth": bool(spec.get("oauth")),
                "generate": bool(spec.get("generate")),
                "balance": row["id"] in keys.BALANCES,
            }
        return row

    def _use(provider: str, values: dict[str, str]) -> dict[str, Any]:
        saved = keys.apply(values)
        if provider == "twilio":  # read once at startup, so refresh the live settings too
            settings.twilio_account_sid = values["TWILIO_ACCOUNT_SID"]
            settings.twilio_auth_token = values["TWILIO_AUTH_TOKEN"]
        if provider == "telnyx":
            settings.telnyx_api_key = values["TELNYX_API_KEY"]
            settings.telnyx_public_key = values["TELNYX_PUBLIC_KEY"]
        if provider == "plivo":
            settings.plivo_auth_id = values["PLIVO_AUTH_ID"]
            settings.plivo_auth_token = values["PLIVO_AUTH_TOKEN"]
        if provider == "vonage":
            settings.vonage_application_id = values["VONAGE_APPLICATION_ID"]
            settings.vonage_private_key = values["VONAGE_PRIVATE_KEY"]
            settings.vonage_signature_secret = values["VONAGE_SIGNATURE_SECRET"]
        if provider == "genesys":
            settings.genesys_api_key = values["GENESYS_API_KEY"]
            settings.genesys_client_secret = values["GENESYS_CLIENT_SECRET"]
        where = str(keys.env_file()) if saved else None
        return {"connected": bool(all(values.values())), "saved": saved, "envFile": where}

    @app.post("/providers/{provider}/connect", include_in_schema=False, dependencies=[Depends(require_session)])
    async def connect_provider(provider: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            values = keys.clean_values(provider, body.get("values") or {})
            checked = await keys.check(provider, values)
        except keys.ConnectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**_use(provider, values), "checked": checked}

    @app.post("/providers/{provider}/test", include_in_schema=False, dependencies=[Depends(require_session)])
    async def test_provider(provider: str) -> dict[str, Any]:
        if provider not in keys.CONNECTORS:
            raise HTTPException(status_code=404, detail="unknown provider")
        values = keys.current_values(provider)
        if not all(values.values()):
            raise HTTPException(status_code=400, detail=f"{keys.NAMES[provider]} is not connected")
        try:
            checked = await keys.check(provider, values)
        except keys.ConnectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "checked": checked}

    @app.get("/providers/{provider}/balance", include_in_schema=False, dependencies=[Depends(require_session)])
    async def provider_balance(provider: str) -> dict[str, Any]:
        """What's left on the provider account (money or characters); null when the provider won't say."""
        if provider not in keys.BALANCES:
            raise HTTPException(status_code=404, detail="this provider doesn't report a balance")
        values = keys.current_values(provider)
        if not all(values.values()):
            raise HTTPException(status_code=400, detail=f"{keys.NAMES[provider]} is not connected")
        return {"balance": await keys.balance(provider, values)}

    async def _starter() -> None:
        """A new server gets an assistant to talk to, from what this computer has (see starter.py)."""
        if store.get_setting(starter.MADE) or store.list("assistants", limit=1):
            return
        from . import whisper

        local = (await ollama_models(timeout=1))["models"]
        made = starter.make(store, local, whisper.installed(), providers.kokoro_installed())
        if made:
            providers.prepare_local(made)
            logger.info("made a first assistant to talk to: {}", made["name"])

    @app.get("/providers/ollama/models", include_in_schema=False, dependencies=[Depends(require_session)])
    async def ollama_models(timeout: float = 2) -> dict[str, Any]:
        """The models pulled into the local Ollama, or `running: false` when it isn't up."""
        base = (providers.LLM_PROVIDERS["ollama"][0] or "").rstrip("/").removesuffix("/v1")
        try:
            async with netguard.http_client(timeout=timeout) as client:
                res = await client.get(base + "/api/tags")
                res.raise_for_status()
                found = res.json().get("models") or []
        except (httpx.HTTPError, ValueError, AttributeError):
            return {"running": False, "models": [], "url": base}
        return {"running": True, "models": [m["name"] for m in found if isinstance(m, dict) and m.get("name")],
                "url": base}

    @app.delete("/providers/{provider}/connect", include_in_schema=False, dependencies=[Depends(require_session)])
    def disconnect_provider(provider: str) -> dict[str, Any]:
        if provider not in keys.CONNECTORS:
            raise HTTPException(status_code=404, detail="unknown provider")
        if provider in PROVIDER_CONFIGS:  # a sign-in too, or its token would come back as the key
            app.state.oauth.remove_token(OAuthProvider(provider))
        return _use(provider, {env: "" for env, _ in keys.CONNECTORS[provider]["fields"]})

    @app.post("/providers/openrouter/oauth", include_in_schema=False, dependencies=[Depends(require_session)])
    async def openrouter_oauth(body: dict[str, Any]) -> dict[str, Any]:
        code, verifier = str(body.get("code") or ""), str(body.get("codeVerifier") or "")
        if not code or not verifier:
            raise HTTPException(status_code=400, detail="the OpenRouter sign-in did not finish; try again")
        try:
            key = await keys.exchange_openrouter_code(code, verifier)
            values = keys.clean_values("openrouter", {"OPENROUTER_API_KEY": key})
        except keys.ConnectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _use("openrouter", values)

    # ---- OAuth authentication endpoints ----
    from urllib.parse import urlsplit

    from cryptography.fernet import Fernet

    from .oauth import CIMD_PATH, PROVIDER_CONFIGS, OAuthError, OAuthManager, OAuthProvider, cimd_client_id

    # Initialize OAuth manager with encryption key from env or generate ephemeral key
    oauth_encryption_key = os.environ.get("OAUTH_ENCRYPTION_KEY", "")
    if oauth_encryption_key:
        oauth_encryption_key = oauth_encryption_key.encode()
    else:
        oauth_encryption_key = Fernet.generate_key()
        os.environ["OAUTH_ENCRYPTION_KEY"] = oauth_encryption_key.decode()
        logger.warning("OAUTH_ENCRYPTION_KEY not set: using ephemeral key. Tokens will be lost on restart.")

    oauth_manager = OAuthManager(oauth_encryption_key, store)
    app.state.oauth = oauth_manager

    def _oauth_client(provider: str) -> str:
        """The client id to sign in with: the owner's own, else (where the provider reads one) this server itself."""
        own = oauth_manager.get_client_id(provider, settings)
        return own or (cimd_client_id(settings.public_url) if PROVIDER_CONFIGS[provider].get("cimd") else "")

    def _oauth_callback_uri() -> str:
        return f"{(settings.public_url or 'http://127.0.0.1:8000').rstrip('/')}/oauth/callback"

    async def refresh_oauth_keys() -> None:
        """Put each signed-in provider's token where calls read its key, refreshed before it expires; a token that
        ran out and can't be refreshed takes the key away, so the provider shows as not connected."""
        for provider, config in PROVIDER_CONFIGS.items():
            env = config.get("key_env")
            if not env or oauth_manager.stored_token(OAuthProvider(provider)) is None:
                continue
            token = await oauth_manager.keep_fresh(
                OAuthProvider(provider), _oauth_client(provider),
                getattr(settings, f"{provider}_client_secret", "") or "")
            if token is not None:
                os.environ[env] = token.access_token
            elif os.environ.get(env, "").startswith("hf_oauth_"):
                os.environ.pop(env, None)

    app.state.refresh_oauth_keys = refresh_oauth_keys

    @app.get(CIMD_PATH, include_in_schema=False)
    def oauth_client_metadata() -> dict[str, Any]:
        """This server as an OAuth client (a Client ID Metadata Document): what Hugging Face fetches when someone
        signs in from here. Public by design; it holds no secret."""
        client_id = cimd_client_id(settings.public_url)
        if not client_id:
            raise HTTPException(status_code=404, detail="needs an https PUBLIC_URL")
        return {"client_id": client_id, "client_name": "OpenRing", "redirect_uris": [_oauth_callback_uri()],
                "token_endpoint_auth_method": "none", "client_uri": settings.public_url.rstrip("/")}

    def _valid_redirect_uri(redirect_uri: str) -> bool:
        """Allowlist: localhost/loopback (RFC 8252) or this server's PUBLIC_URL."""
        try:
            parsed = urlsplit(redirect_uri)
            if parsed.scheme not in ("http", "https"):
                return False
            if (parsed.hostname or "") in ("localhost", "127.0.0.1", "::1"):
                return True
            # Same origin as PUBLIC_URL (a prefix match would accept https://host.evil.example)
            if settings.public_url:
                public = urlsplit(settings.public_url)
                return (parsed.scheme, parsed.netloc.lower()) == (public.scheme, public.netloc.lower())
            return False
        except ValueError:
            return False

    @app.get("/oauth/authorize", include_in_schema=False, dependencies=[Depends(require_session)])
    async def oauth_authorize(provider: str, redirect_uri: str, scope: str = "") -> dict[str, Any]:
        """Initiate OAuth authorization flow for a provider."""
        if not oauth_manager.is_provider_supported(provider):
            raise HTTPException(status_code=400, detail=f"OAuth not supported for provider '{provider}'")

        provider_enum = OAuthProvider(provider)

        # Get client credentials for the provider (env override first, then default public client ID)
        client_id = _oauth_client(provider)

        # OpenRouter has its own PKCE flow (signInOpenRouter in dashboard, keys.exchange_openrouter_code)
        # The /oauth/authorize endpoint for OpenRouter is not used — dashboard calls internal flow
        if provider == "openrouter":
            raise HTTPException(
                status_code=400, detail="OpenRouter uses built-in sign-in (Connect → Sign in with OpenRouter)"
            )

        # A client read from this server's own metadata is only good for the redirect URI that document lists.
        if not redirect_uri or (client_id and client_id == cimd_client_id(settings.public_url)):
            redirect_uri = _oauth_callback_uri()

        if not _valid_redirect_uri(redirect_uri):
            raise HTTPException(status_code=400, detail="redirect_uri not allowed")

        if not client_id:
            raise HTTPException(
                status_code=400, detail=f"OAuth not configured for provider '{provider}' (missing client ID)"
            )

        # Generate PKCE pair and state
        verifier, challenge = oauth_manager.generate_pkce_pair()
        state = secrets.token_urlsafe(32)

        # Store PKCE verifier and state for callback validation
        if not hasattr(settings, "oauth_sessions"):
            settings.oauth_sessions = {}
        settings.oauth_sessions[state] = {
            "verifier": verifier,
            "provider": provider,
            "redirect_uri": redirect_uri,
            "expires": time.time() + 600,  # 10 minutes
        }

        auth_url = oauth_manager.generate_authorization_url(
            provider=provider_enum,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope or PROVIDER_CONFIGS[provider]["default_scope"],
            state=state,
            code_challenge=challenge,
        )

        return {"flow": "pkce", "authorization_url": auth_url, "state": state}

    @app.get("/oauth/callback", include_in_schema=False)
    async def oauth_callback(provider: str = "", code: str = "", state: str = "") -> Any:
        """The provider's browser redirect. It carries no dashboard header and, being cross-site, no
        SameSite=Strict cookie: the one-time state, issued to a signed-in session, is what authorizes it. The
        provider is the one the state was issued for (providers don't add it to the redirect)."""
        if not hasattr(settings, "oauth_sessions") or state not in settings.oauth_sessions:
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")

        session_data = settings.oauth_sessions.pop(state)
        provider = provider or session_data["provider"]
        if time.time() > session_data["expires"] or session_data["provider"] != provider:
            raise HTTPException(status_code=400, detail="OAuth state expired")

        if not oauth_manager.is_provider_supported(provider):
            raise HTTPException(status_code=400, detail=f"OAuth not supported for provider '{provider}'")

        # OpenRouter is not used via /oauth/* — dashboard uses signInOpenRouter() (keys.exchange_openrouter_code)
        if provider == "openrouter":
            raise HTTPException(status_code=400, detail="OpenRouter uses built-in sign-in")

        provider_enum = OAuthProvider(provider)
        client_id = _oauth_client(provider)
        client_secret = getattr(settings, f"{provider}_client_secret", "") or ""

        try:
            token = await oauth_manager.exchange_code(
                provider=provider_enum,
                client_id=client_id,
                client_secret=client_secret,
                authorization_code=code,
                redirect_uri=session_data["redirect_uri"],
                code_verifier=session_data["verifier"],
            )

            # Store the token (encrypted)
            oauth_manager.store_token(provider_enum, token)
            await refresh_oauth_keys()  # the token becomes the key calls use, where the provider takes it as one
            if PROVIDER_CONFIGS[provider].get("key_env"):  # a page for the sign-in window, which the dashboard watches
                return HTMLResponse("<!doctype html><title>OpenRing</title><p>Signed in. You can close this window."
                                    "</p><script>window.close()</script>")

            return {
                "success": True,
                "provider": provider,
                "message": f"Successfully authenticated with {provider} OAuth",
                "expires_at": token.expires_at.isoformat(),
            }

        except OAuthError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"OAuth authentication failed: {str(e)}") from e

    @app.delete("/oauth/{provider}", include_in_schema=False, dependencies=[Depends(require_session)])
    async def oauth_disconnect(provider: str) -> dict[str, Any]:
        """Disconnect OAuth provider."""
        if not oauth_manager.is_provider_supported(provider):
            raise HTTPException(status_code=400, detail=f"OAuth not supported for provider '{provider}'")

        provider_enum = OAuthProvider(provider)
        oauth_manager.remove_token(provider_enum)
        env = PROVIDER_CONFIGS[provider].get("key_env")
        if env:
            os.environ.pop(env, None)

        return {"success": True, "message": f"Disconnected from {provider} OAuth"}

    @app.get("/oauth/{provider}/status", include_in_schema=False, dependencies=[Depends(require_session)])
    async def oauth_status(provider: str) -> dict[str, Any]:
        """Check OAuth status for a provider."""
        if not oauth_manager.is_provider_supported(provider):
            raise HTTPException(status_code=400, detail=f"OAuth not supported for provider '{provider}'")

        provider_enum = OAuthProvider(provider)
        token = oauth_manager.get_token(provider_enum)

        if token:
            return {
                "connected": True,
                "provider": provider,
                "expires_at": token.expires_at.isoformat(),
                "scope": token.scope,
            }
        else:
            return {"connected": False, "provider": provider}

    @app.get("/stats", dependencies=auth_deps)
    def call_stats(days: int | None = 30, assistantId: str | None = None) -> dict[str, Any]:  # noqa: N803
        """Totals for the dashboard's overview; `days=0` covers every call, `assistantId` one assistant's calls."""
        calls = store.list("calls", limit=100_000)
        if assistantId:
            calls = [c for c in calls if c.get("assistantId") == assistantId]
        return stats.summarize(calls, days or None)

    @app.post("/analytics", dependencies=auth_deps)
    def call_analytics(body: dict[str, Any]) -> list[dict[str, Any]]:
        """Vapi's analytics queries over the call records (analytics.py)."""
        try:
            return analytics.run(store.list("calls", limit=100_000), body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/assistant/draft", dependencies=auth_deps)
    async def draft_assistant(body: dict[str, Any]) -> dict[str, Any]:
        """OpenRing's own: a name, greeting and system prompt written from a description by a connected model. Nothing
        is saved."""
        try:
            return await drafts.draft(str(body.get("description") or ""), body.get("model") if isinstance(
                body.get("model"), dict) else None)
        except drafts.DraftError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/assistant/{assistant_id}/version", status_code=201, dependencies=auth_deps)
    def save_assistant_version(assistant_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """OpenRing's own: keep the assistant as it is now as its next version (versions.py)."""
        return versions.save(store, _get_or_404("assistants", assistant_id), (body or {}).get("name"))

    @app.get("/assistant/{assistant_id}/version", dependencies=auth_deps)
    def list_assistant_versions(assistant_id: str) -> dict[str, Any]:
        """Its versions, and how the calls each one answered went."""
        assistant = _get_or_404("assistants", assistant_id)
        return {"versions": versions.of(store, assistant_id), "trafficPlan": assistant.get("trafficPlan"),
                "results": versions.results(store, assistant_id, store.list("calls", limit=10_000))}

    @app.post("/assistant/{assistant_id}/version/{version_id}/restore", dependencies=auth_deps)
    def restore_assistant_version(assistant_id: str, version_id: str) -> dict[str, Any]:
        """Make the assistant what this version holds (save a version first to keep what it is now)."""
        current = _get_or_404("assistants", assistant_id)
        version = _get_or_404("assistant_versions", version_id)
        if version.get("assistantId") != assistant_id:
            raise HTTPException(status_code=404, detail="assistant version not found")
        stale = {k: None for k in current if k not in version["assistant"] and k not in versions.OWN}
        _validate_assistant({**version["assistant"]}, current)
        return store.update("assistants", assistant_id, {**stale, **version["assistant"]})

    @app.delete("/assistant/{assistant_id}/version/{version_id}", dependencies=auth_deps)
    def delete_assistant_version(assistant_id: str, version_id: str) -> dict[str, Any]:
        version = _get_or_404("assistant_versions", version_id)
        assistant = _get_or_404("assistants", assistant_id)
        if version.get("assistantId") != assistant_id:
            raise HTTPException(status_code=404, detail="assistant version not found")
        if any(s.get("versionId") == version_id for s in (assistant.get("trafficPlan") or {}).get("versions") or []):
            raise HTTPException(status_code=400, detail="this version gets traffic: take it out of trafficPlan first")
        store.delete("assistant_versions", version_id)
        return version

    @app.get("/assistant/presets", dependencies=auth_deps)
    def assistant_presets() -> list[dict[str, Any]]:
        """OpenRing's own: whole stacks in one click (Balanced, High intelligence, Ultra fast, Cost saver), with their
        estimated cost per minute and the latency OpenRing measured for them (stats.presets)."""
        return stats.presets()

    @app.get("/assistant/{assistant_id}/profile", dependencies=auth_deps)
    def assistant_profile(assistant_id: str) -> dict[str, Any]:
        """OpenRing's own: what this assistant costs per minute and how fast it answers, per layer (stats.profile)."""
        assistant = _get_or_404("assistants", assistant_id)
        if announcements.plan_of(assistant):  # it plays a recording: the line is all it costs
            return {"announcement": True}
        try:
            plan = _plan(assistant, check_keys=False)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        mine = [c for c in store.list("calls", limit=2000) if c.get("assistantId") == assistant_id]
        return stats.profile(mine, plan)

    # ---- Assistants (same JSON shape as Vapi's /assistant) -------------------
    @app.post("/assistant", status_code=201, dependencies=auth_deps)
    def create_assistant(body: dict[str, Any]) -> dict[str, Any]:
        _validate_assistant(body)
        providers.prepare_local(body)
        return store.create("assistants", body)

    @app.get("/assistant", dependencies=auth_deps)
    def list_assistants(
        limit: int = 100, createdAtGt: str | None = None, createdAtLt: str | None = None,
        createdAtGe: str | None = None, createdAtLe: str | None = None,
    ) -> list[dict[str, Any]]:
        return store.list("assistants", limit, **_created(createdAtGt, createdAtLt, createdAtGe, createdAtLe))

    @app.get("/assistant/{assistant_id}", dependencies=auth_deps)
    def get_assistant(assistant_id: str) -> dict[str, Any]:
        return _get_or_404("assistants", assistant_id)

    @app.patch("/assistant/{assistant_id}", dependencies=auth_deps)
    def update_assistant(assistant_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("assistants", assistant_id)
        _validate_assistant({**current, **body}, current)  # an older server may have left a deleted route's id
        providers.prepare_local({**current, **body})
        return store.update("assistants", assistant_id, body)

    @app.delete("/assistant/{assistant_id}", dependencies=auth_deps)
    def delete_assistant(assistant_id: str) -> dict[str, Any]:
        _get_or_404("assistants", assistant_id)
        for squad in store.list("squads", limit=100_000):
            if any(isinstance(m, dict) and m.get("assistantId") == assistant_id for m in squad.get("members") or []):
                raise HTTPException(status_code=409, detail=f"squad '{squad.get('name') or squad['id']}' uses this "
                                                            "assistant: take it out of the squad first")
        return store.delete("assistants", assistant_id)

    # ---- Squads (Vapi's /squad): several assistants on one call ----------------------
    @app.post("/squad", status_code=201, dependencies=auth_deps)
    def create_squad(body: dict[str, Any]) -> dict[str, Any]:
        _validate_squad(body)
        _prepare_squad(body)
        return store.create("squads", body)

    @app.get("/squad", dependencies=auth_deps)
    def list_squads(limit: int = 100) -> list[dict[str, Any]]:
        return store.list("squads", limit)

    @app.get("/squad/{squad_id}", dependencies=auth_deps)
    def get_squad(squad_id: str) -> dict[str, Any]:
        return _get_or_404("squads", squad_id)

    @app.patch("/squad/{squad_id}", dependencies=auth_deps)
    def update_squad(squad_id: str, body: dict[str, Any]) -> dict[str, Any]:
        _validate_squad({**_get_or_404("squads", squad_id), **body})
        _prepare_squad({**store.get("squads", squad_id), **body})
        return store.update("squads", squad_id, body)

    @app.delete("/squad/{squad_id}", dependencies=auth_deps)
    def delete_squad(squad_id: str) -> dict[str, Any]:
        """Numbers it answered go back to having nobody attached."""
        _get_or_404("squads", squad_id)
        for number in store.list("phone_numbers", limit=100_000):
            if number.get("squadId") == squad_id:
                store.update("phone_numbers", number["id"], {"squadId": None})
        return store.delete("squads", squad_id)

    # ---- Model routes: models in order, shared by assistants (an OpenRing addition, like OmniRoute's combos)
    def _route_doc(body: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            doc = routes.clean({**(current or {}), **body})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        layer = doc.get("kind") or "model"
        for i, model in enumerate(doc["models"]):
            try:
                resolve_plan({layer: model}, check_keys=False, with_fallbacks=False)
            except ProviderError as exc:
                raise HTTPException(status_code=400, detail=f"models[{i}]: {exc}") from exc
        return doc

    @app.post("/model-route", status_code=201, dependencies=auth_deps)
    def create_route(body: dict[str, Any]) -> dict[str, Any]:
        return routes.with_status(store.create("routes", _route_doc(body)))

    @app.get("/model-route", dependencies=auth_deps)
    def list_routes(kind: str | None = None) -> list[dict[str, Any]]:
        """Every route, or only those of a `kind` ("model", "transcriber" or "voice")."""
        return [routes.with_status(r) for r in store.list("routes", limit=1000)
                if kind is None or (r.get("kind") or "model") == kind]

    @app.get("/model-route/{route_id}", dependencies=auth_deps)
    def get_route(route_id: str) -> dict[str, Any]:
        return routes.with_status(_get_or_404("routes", route_id))

    @app.patch("/model-route/{route_id}", dependencies=auth_deps)
    def update_route(route_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("routes", route_id)
        if (body.get("kind") or current.get("kind") or "model") != (current.get("kind") or "model"):
            raise HTTPException(status_code=400, detail="a route's kind can't change: make a new route, and "
                                "point the assistants that use it to that one")
        if "preset" not in body and any(k in body for k in routes.SETTINGS):
            body = {**body, "preset": "custom"}  # changing what a preset decides makes the route custom
        return routes.with_status(store.update("routes", route_id, _route_doc(body, current)))

    @app.get("/models", dependencies=auth_deps)
    async def model_choices(provider: str | None = None) -> dict[str, Any]:
        """The models to choose from, one list across providers (or one provider's): each with its cost a minute, its
        time to answer (stats) and whether this server has the provider's key."""
        names = [providers._canonical(provider)] if provider else list(providers.LLM_PROVIDERS)
        for name in names:
            if name not in providers.LLM_PROVIDERS:
                raise HTTPException(status_code=400, detail=f"model provider '{name}' is not supported")
        installed = (await ollama_models(timeout=0.5))["models"] if "ollama" in names else []
        found: list[dict[str, Any]] = []
        for name in names:
            env = providers.LLM_PROVIDERS[name][1]
            has_key = not env or bool(os.environ.get(env, "").strip())
            found += [{**m, "keySet": has_key}
                      for m in stats.model_options(name, installed if name == "ollama" else None)["models"]]
        return {"models": found, "assumes": stats.ESTIMATE}

    @app.post("/models/measure", dependencies=auth_deps)
    async def measure_model(body: dict[str, Any]) -> dict[str, Any]:
        """Ask one model for a short answer and time its first word, as a call would (a few tokens, on the
        provider's account). The time is remembered with the ones calls measure."""
        model = {"provider": str(body.get("provider") or ""), "model": str(body.get("model") or "")}
        try:
            plan = resolve_plan({"model": model}, check_keys=False, with_fallbacks=False)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = await routes.probe(model, plan)
        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])
        routes.save_speed(store)
        return result

    @app.post("/model-route/{route_id}/measure", dependencies=auth_deps)
    async def measure_route(route_id: str) -> dict[str, Any]:
        """Ask each model of the route for one short answer and time its first word, as a call would (a few
        tokens each). "fastest" routes order by these times and by the ones calls measure."""
        route = _get_or_404("routes", route_id)
        if (route.get("kind") or "model") != "model":
            raise HTTPException(status_code=400, detail="only a route of models can be measured")

        async def measure(model: dict[str, Any]) -> dict[str, Any]:
            try:  # a model saved before a rule it breaks now (a refused model.url) gets its reason, not a 500
                plan = resolve_plan({"model": model}, check_keys=False, with_fallbacks=False)
            except ProviderError as exc:
                return {"error": str(exc)}
            return await routes.probe(model, plan)

        results = await asyncio.gather(*(measure(m) for m in route.get("models") or []))
        routes.save_speed(store)
        return {**routes.with_status(route), "measured": list(results)}

    @app.get("/prices", dependencies=auth_deps)
    def price_list() -> dict[str, Any]:
        """The list prices calls are priced at: models per 1M tokens, speech-to-text per minute, voices per 1M
        characters (with ~/.openring/prices.json applied)."""
        return prices.table()

    @app.delete("/model-route/{route_id}", dependencies=auth_deps)
    def delete_route(route_id: str) -> dict[str, Any]:
        """Assistants on a deleted route go back to what their own `model`, `transcriber` or `voice` says."""
        _get_or_404("routes", route_id)
        for assistant in store.list("assistants", limit=100_000):
            for layer in routes.KINDS:
                config = assistant.get(layer) or {}
                if config.get("routeId") == route_id:
                    own = {k: v for k, v in config.items() if k != "routeId"}
                    store.update("assistants", assistant["id"], {layer: own})
        return store.delete("routes", route_id)

    # ---- Tools (Vapi's /tool: saved once, used by assistants through model.toolIds) ----
    @app.post("/tool", status_code=201, dependencies=auth_deps)
    def create_tool(body: dict[str, Any]) -> dict[str, Any]:
        _validate_tool(body)
        return store.create("tools", body)

    @app.get("/tool", dependencies=auth_deps)
    def list_tools(
        limit: int = 100, createdAtGt: str | None = None, createdAtLt: str | None = None,
        createdAtGe: str | None = None, createdAtLe: str | None = None,
    ) -> list[dict[str, Any]]:
        return store.list("tools", limit, **_created(createdAtGt, createdAtLt, createdAtGe, createdAtLe))

    @app.get("/tool/{tool_id}", dependencies=auth_deps)
    def get_tool(tool_id: str) -> dict[str, Any]:
        return _get_or_404("tools", tool_id)

    @app.patch("/tool/{tool_id}", dependencies=auth_deps)
    def update_tool(tool_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("tools", tool_id)
        _validate_tool({**current, **body})
        return store.update("tools", tool_id, body)

    @app.delete("/tool/{tool_id}", dependencies=auth_deps)
    def delete_tool(tool_id: str) -> dict[str, Any]:
        _get_or_404("tools", tool_id)
        return store.delete("tools", tool_id)

    # ---- Files and knowledge bases (Vapi's /file and /knowledge-base) --------------------
    @app.post("/file", status_code=201, dependencies=auth_deps)
    async def upload_file(file: UploadFile) -> dict[str, Any]:
        """Keep a file's text, searchable by `query` tools. The file itself isn't kept."""
        if not store.can_search:
            raise HTTPException(status_code=400, detail="this Python's SQLite has no full-text search (FTS5)")
        data = await file.read(knowledge.MAX_FILE_BYTES + 1)
        if len(data) > knowledge.MAX_FILE_BYTES:
            raise HTTPException(status_code=413,
                                detail=f"a file has at most {knowledge.MAX_FILE_BYTES // 1_000_000} MB")
        name = (file.filename or "file").replace("\\", "/").rsplit("/", 1)[-1][:200]
        try:
            text = await asyncio.to_thread(knowledge.extract_text, name, data)
        except knowledge.KnowledgeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        passages = await asyncio.to_thread(knowledge.chunks, text)
        doc = store.create("files", {"name": name, "originalName": name, "bytes": len(data), "status": "done",
                                     "mimetype": file.content_type, "parsedTextBytes": len(text.encode()),
                                     "passages": len(passages)})
        await asyncio.to_thread(store.index_file, doc["id"], passages)
        return doc

    @app.get("/file", dependencies=auth_deps)
    def list_files(limit: int = 100) -> list[dict[str, Any]]:
        return store.list("files", limit)

    @app.get("/file/{file_id}", dependencies=auth_deps)
    def get_file(file_id: str) -> dict[str, Any]:
        return _get_or_404("files", file_id)

    @app.patch("/file/{file_id}", dependencies=auth_deps)
    def update_file(file_id: str, body: dict[str, Any]) -> dict[str, Any]:
        _get_or_404("files", file_id)
        return store.update("files", file_id, {k: v for k, v in body.items() if k == "name"})

    @app.delete("/file/{file_id}", dependencies=auth_deps)
    def delete_file(file_id: str) -> dict[str, Any]:
        """Its text goes for good; tools listing it go on with their other files."""
        _get_or_404("files", file_id)
        store.forget_file(file_id)
        return store.delete("files", file_id)

    def _validate_base(doc: dict[str, Any]) -> None:
        try:
            knowledge.check(doc, "a knowledge base")
        except knowledge.KnowledgeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _check_files({"type": "query", "knowledgeBases": [doc]})

    @app.post("/knowledge-base", status_code=201, dependencies=auth_deps)
    def create_knowledge_base(body: dict[str, Any]) -> dict[str, Any]:
        _validate_base(body)
        return store.create("knowledge_bases", body)

    @app.get("/knowledge-base", dependencies=auth_deps)
    def list_knowledge_bases(limit: int = 100) -> list[dict[str, Any]]:
        return store.list("knowledge_bases", limit)

    @app.get("/knowledge-base/{base_id}", dependencies=auth_deps)
    def get_knowledge_base(base_id: str) -> dict[str, Any]:
        return _get_or_404("knowledge_bases", base_id)

    @app.patch("/knowledge-base/{base_id}", dependencies=auth_deps)
    def update_knowledge_base(base_id: str, body: dict[str, Any]) -> dict[str, Any]:
        _validate_base({**_get_or_404("knowledge_bases", base_id), **body})
        return store.update("knowledge_bases", base_id, body)

    @app.delete("/knowledge-base/{base_id}", dependencies=auth_deps)
    def delete_knowledge_base(base_id: str) -> dict[str, Any]:
        _get_or_404("knowledge_bases", base_id)
        return store.delete("knowledge_bases", base_id)

    # ---- SIP trunks (Vapi's /credential with provider byo-sip-trunk) ----------------------
    def _trunk_view(doc: dict[str, Any]) -> dict[str, Any]:
        view = {**sip.without_password(doc), "sipListening": sip_server.listening}
        if sip_server.error:
            view["sipError"] = sip_server.error
        if doc["id"] in sip_server.registered:
            view["sipRegistered"] = sip_server.registered[doc["id"]]
        return view

    def _check_trunk(doc: dict[str, Any]) -> None:
        try:
            sip.check_trunk(doc)
        except sip.SipError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/credential", status_code=201, dependencies=auth_deps)
    async def create_credential(body: dict[str, Any]) -> dict[str, Any]:
        _check_trunk(body)
        doc = store.create("credentials", body)
        await sip_server.start()
        return _trunk_view(doc)

    @app.get("/credential", dependencies=auth_deps)
    def list_credentials(limit: int = 100) -> list[dict[str, Any]]:
        return [_trunk_view(doc) for doc in store.list("credentials", limit)]

    @app.get("/credential/{credential_id}", dependencies=auth_deps)
    def get_credential(credential_id: str) -> dict[str, Any]:
        return _trunk_view(_get_or_404("credentials", credential_id))

    @app.patch("/credential/{credential_id}", dependencies=auth_deps)
    async def update_credential(credential_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("credentials", credential_id)
        plan = body.get("outboundAuthenticationPlan")
        if isinstance(plan, dict) and "authPassword" not in plan:  # the API never shows it, so it stays unless replaced
            old = (current.get("outboundAuthenticationPlan") or {}).get("authPassword")
            body = {**body, "outboundAuthenticationPlan": {**plan, **({"authPassword": old} if old else {})}}
        _check_trunk({**current, **body})
        doc = store.update("credentials", credential_id, body)
        await sip_server.start()
        return _trunk_view(doc)

    @app.delete("/credential/{credential_id}", dependencies=auth_deps)
    async def delete_credential(credential_id: str) -> dict[str, Any]:
        _get_or_404("credentials", credential_id)
        for number in store.list("phone_numbers", limit=100_000):
            if number.get("credentialId") == credential_id:
                raise HTTPException(status_code=409, detail=f"{number.get('number')} uses this trunk: delete it first")
        doc = store.delete("credentials", credential_id)
        await sip_server.refresh()
        return sip.without_password(doc)

    # ---- Import from another Vapi-compatible API ------------------------------------
    @app.post("/import", dependencies=auth_deps)
    async def import_from_api(body: dict[str, Any]) -> dict[str, Any]:
        """Copy an account's tools, assistants and Twilio numbers. The key is used once, never stored."""
        try:
            return await import_account(str(body.get("baseUrl") or "https://api.vapi.ai"),
                                        str(body.get("apiKey") or ""), store)
        except SourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- Phone numbers --------------------------------------------------------
    def _check_number(doc: dict[str, Any]) -> None:
        if doc.get("provider") == "wacalls":
            if not settings.wacalls_url:
                raise HTTPException(status_code=400, detail="WACALLS_URL is not set: it is the address of your WaCalls "
                                                            "server (e.g. http://127.0.0.1:8080)")
            if not wacalls.is_session(doc.get("wacallsSession")):
                raise HTTPException(status_code=400, detail="wacallsSession is required: the id of the WaCalls "
                                                            "session linked to this WhatsApp number")
        if doc.get("provider") == "wavoip" and not wavoip.is_token(doc.get("wavoipToken")):
            raise HTTPException(status_code=400, detail="wavoipToken is required: the token of the Wavoip device "
                                                        "linked to this WhatsApp number")
        trunk = doc.get("provider") == "byo-phone-number"
        if trunk:
            if store.get("credentials", str(doc.get("credentialId") or "")) is None:
                raise HTTPException(status_code=400, detail="credentialId: a byo-phone-number needs a saved SIP trunk")
            # An extension or a carrier's own format, as on Vapi, when the number says so.
            if doc.get("numberE164CheckEnabled") is False and sip.NUMBER.fullmatch(str(doc.get("number") or "")):
                return
        if not is_phone_number(doc.get("number")):
            raise HTTPException(status_code=400, detail="number must be a phone number with its country code "
                                                        "(E.164, e.g. +15551234567)")

    def _number_view(doc: dict[str, Any]) -> dict[str, Any]:
        """A phone number as the API shows it. A WhatsApp number (Wavoip) keeps its token and says how its device is."""
        if doc.get("provider") == "wacalls":
            return {**doc, **wacalls_hub.view(doc)}
        if doc.get("provider") != "wavoip":
            return doc
        return {**wavoip.without_token(doc), **whatsapp.view(doc["id"])}

    async def _number_saved(doc: dict[str, Any], was: dict[str, Any] | None = None) -> dict[str, Any]:
        if "wavoip" in (doc.get("provider"), (was or {}).get("provider")):
            await whatsapp.refresh()
        if "wacalls" in (doc.get("provider"), (was or {}).get("provider")):
            await wacalls_hub.refresh()
        return _number_view(doc)

    @app.post("/phone-number", status_code=201, dependencies=auth_deps)
    async def create_phone_number(body: dict[str, Any]) -> dict[str, Any]:
        _check_number(body)
        if body.get("assistantId"):
            _get_or_404("assistants", body["assistantId"])
        if body.get("squadId"):
            _get_or_404("squads", body["squadId"])
        body.setdefault("provider", "twilio")
        return await _number_saved(store.create("phone_numbers", body))

    @app.get("/phone-number", dependencies=auth_deps)
    def list_phone_numbers(
        limit: int = 100, createdAtGt: str | None = None, createdAtLt: str | None = None,
        createdAtGe: str | None = None, createdAtLe: str | None = None,
    ) -> list[dict[str, Any]]:
        found = store.list("phone_numbers", limit, **_created(createdAtGt, createdAtLt, createdAtGe, createdAtLe))
        return [_number_view(doc) for doc in found]

    @app.get("/phone-number/{number_id}", dependencies=auth_deps)
    def get_phone_number(number_id: str) -> dict[str, Any]:
        return _number_view(_get_or_404("phone_numbers", number_id))

    @app.patch("/phone-number/{number_id}", dependencies=auth_deps)
    async def update_phone_number(number_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("phone_numbers", number_id)
        if any(key in body for key in ("number", "credentialId", "provider", "wavoipToken", "wacallsSession")):
            _check_number({**current, **body})
        if body.get("assistantId"):
            _get_or_404("assistants", body["assistantId"])
        if body.get("squadId"):
            _get_or_404("squads", body["squadId"])
        return await _number_saved(store.update("phone_numbers", number_id, body), current)

    @app.delete("/phone-number/{number_id}", dependencies=auth_deps)
    async def delete_phone_number(number_id: str) -> dict[str, Any]:
        _get_or_404("phone_numbers", number_id)
        gone = store.delete("phone_numbers", number_id)
        if gone.get("provider") == "wavoip":
            await whatsapp.refresh()
        if gone.get("provider") == "wacalls":
            await wacalls_hub.refresh()
        return wavoip.without_token(gone)

    # ---- Calls ------------------------------------------------------------------
    @app.get("/call", dependencies=auth_deps)
    def list_calls(
        limit: int = 100, createdAtGt: str | None = None, createdAtLt: str | None = None,
        createdAtGe: str | None = None, createdAtLe: str | None = None, assistantId: str | None = None,  # noqa: N803
    ) -> list[dict[str, Any]]:
        created = _created(createdAtGt, createdAtLt, createdAtGe, createdAtLe)
        if not assistantId:
            return store.list("calls", limit, **created)
        mine = [c for c in store.list("calls", 10_000, **created) if c.get("assistantId") == assistantId]
        return mine[:max(limit, 0)]

    def _finished_recording(call_id: str) -> tuple[dict[str, Any], Path]:
        call = _get_or_404("calls", call_id)
        if recordings.is_being_written(call["id"]):
            raise HTTPException(status_code=409, detail="the call is still going on, so its recording isn't finished")
        path = recordings.path_for(call["id"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="this call has no recording")
        return call, path

    @app.get("/call/{call_id}/recording", dependencies=auth_deps)
    def call_recording(call_id: str) -> Response:
        _, path = _finished_recording(call_id)
        # A conversation: no copies in caches along the way, and browsers play it as audio, nothing else.
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        return FileResponse(path, media_type="audio/wav", headers=headers)

    @app.delete("/call/{call_id}/recording", dependencies=auth_deps)
    def delete_call_recording(call_id: str) -> dict[str, Any]:
        """Delete the audio for good (someone asked, or the disk is filling up). The transcript stays."""
        call, path = _finished_recording(call_id)
        try:
            return _forget_recording(call, path)
        except OSError as exc:  # Windows refuses while someone is downloading it
            raise HTTPException(status_code=409, detail="the recording is in use; try again in a moment") from exc

    def _forget_recording(call: dict[str, Any], path: Path) -> dict[str, Any]:
        path.unlink()
        # A store update replaces the field: the transcript and the latency stay in the artifact.
        artifact = {**(call.get("artifact") or {}), "recordingUrl": None, "stereoRecordingUrl": None}
        return store.update("calls", call["id"], {"artifact": artifact})

    def clean_recordings() -> int:
        """Delete the recordings past the retention period. Returns how many went."""
        days = recordings.retention_days(store)
        deleted = 0
        for call_id in recordings.old_recordings(days, lambda c: store.get("calls", c) is not None):
            try:
                _forget_recording(store.get("calls", call_id), recordings.path_for(call_id))
                deleted += 1
            except OSError as exc:  # in use right now: the next round gets it
                logger.warning("recording of call {} not deleted yet: {}", call_id, exc)
        if deleted:
            logger.info("deleted {} recordings older than {} days", deleted, days)
        return deleted

    async def clean_recordings_forever() -> None:
        while True:
            try:
                await asyncio.to_thread(clean_recordings)
            except Exception:
                logger.exception("cleaning old recordings failed; trying again later")
            await asyncio.sleep(recordings.CLEANUP_SECONDS)

    def _recordings_settings() -> dict[str, Any]:
        return {"retentionDays": recordings.retention_days(store), **recordings.usage()}

    @app.get("/settings/recordings", dependencies=auth_deps)
    def recordings_settings() -> dict[str, Any]:
        return _recordings_settings()

    @app.patch("/settings/recordings", dependencies=auth_deps)
    def update_recordings_settings(body: dict[str, Any]) -> dict[str, Any]:
        """How many days recordings are kept; 0 keeps them for good. Old ones go in the next cleaning, within hours."""
        days = body.get("retentionDays")
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= recordings.MAX_RETENTION_DAYS:
            raise HTTPException(status_code=400, detail=f"retentionDays is a whole number from 0 (keep them for good) "
                                                        f"to {recordings.MAX_RETENTION_DAYS}")
        store.set_setting(recordings.RETENTION_KEY, str(days))
        return _recordings_settings()

    @app.get("/settings/alerts", dependencies=auth_deps)
    def alert_settings() -> dict[str, Any]:
        """OpenRing's own: where a failed call is reported (empty: nowhere)."""
        return {"alertWebhook": alerts.webhook(store)}

    @app.patch("/settings/alerts", dependencies=auth_deps)
    async def update_alert_settings(body: dict[str, Any]) -> dict[str, Any]:
        try:
            url = await alerts.check_url(body.get("alertWebhook"))
        except alerts.AlertError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store.set_setting(alerts.KEY, url)
        return {"alertWebhook": url}

    @app.post("/settings/alerts/test", dependencies=auth_deps)
    async def test_alert() -> dict[str, Any]:
        """Send a test message to the saved alert address."""
        try:
            return {"sent": await alerts.test(store)}
        except alerts.AlertError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/call/{call_id}", dependencies=auth_deps)
    def get_call(call_id: str) -> dict[str, Any]:
        return _get_or_404("calls", call_id)

    @app.get("/call/{call_id}/webhooks", dependencies=auth_deps)
    def call_webhooks(call_id: str) -> list[dict[str, Any]]:
        """OpenRing's own: the messages this call sent to your servers since OpenRing started, and how each went."""
        _get_or_404("calls", call_id)
        return server_messages.deliveries(call_id)

    @app.patch("/call/{call_id}", dependencies=auth_deps)
    def update_call(call_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """A call's `name` can change, as on Vapi; the rest is the record of what happened."""
        _get_or_404("calls", call_id)
        name = body.get("name")
        if set(body) - {"name"} or not isinstance(name, str) or len(name) > 40:
            raise HTTPException(status_code=400, detail="only name can change on a call: a text of up to 40 characters")
        return store.update("calls", call_id, {"name": name}) or _get_or_404("calls", call_id)

    @app.delete("/call/{call_id}", dependencies=auth_deps)
    def delete_call(call_id: str) -> dict[str, Any]:
        """Delete a call for good: its record, its transcript and its recording."""
        call = _get_or_404("calls", call_id)
        if call.get("status") == "in-progress" or recordings.is_being_written(call["id"]):
            raise HTTPException(status_code=409, detail="the call is still going on; delete it once it has ended")
        path = recordings.path_for(call["id"])
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:  # Windows refuses while someone is downloading it
            raise HTTPException(status_code=409, detail="the recording is in use; try again in a moment") from exc
        return store.delete("calls", call["id"]) or call

    def _outbound_number(number_id: str) -> dict[str, Any]:
        number = _get_or_404("phone_numbers", number_id)
        if (number.get("provider") or "twilio") not in OUTBOUND:
            raise HTTPException(status_code=400, detail="outbound calls go through Twilio, Telnyx, Plivo and Vonage "
                                                        "numbers and SIP trunks")
        return number

    def _customer(value: Any, where: str, *, sip_address: bool = False) -> dict[str, Any]:
        """A Vapi customer with its number in E.164. Its `assistantOverrides` go to the call, not the record."""
        customer = dict(value) if isinstance(value, dict) else {}
        if customer.get("sipUri") and not customer.get("number"):
            if not sip_address:
                raise HTTPException(status_code=400, detail=f"{where}.sipUri: a campaign calls numbers; use number")
            if not sip.is_address(str(customer["sipUri"])):
                raise HTTPException(status_code=400, detail=f"{where}.sipUri must be like sip:name@host")
            return customer
        if not is_phone_number(customer.get("number")):
            raise HTTPException(status_code=400, detail=f"{where}.number must be a phone number with its country code "
                                                        "(E.164, e.g. +5511999999999)")
        customer["number"] = _e164(str(customer["number"]))
        return customer

    def _check_outbound(assistant: dict[str, Any], number: dict[str, Any]) -> None:
        """Everything an outbound call needs before it's dialed: a working assistant, and Twilio with a public URL or
        a SIP trunk."""
        _validate_assistant(assistant)
        if announcements.plan_of(assistant):
            if (number.get("provider") or "twilio") != "twilio":
                raise HTTPException(status_code=400, detail="a recorded message plays through Twilio numbers only, "
                                                            "for now")
        else:
            try:
                _plan(assistant)
            except ProviderError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if number.get("provider") == "byo-phone-number":
            if store.get("credentials", str(number.get("credentialId") or "")) is None:
                raise HTTPException(status_code=400, detail="the number's SIP trunk was deleted")
            return
        provider = number.get("provider") or "twilio"
        if provider == "wavoip":  # the device's token is on the number, and Wavoip is reached from here
            return
        if provider == "wacalls":  # the session is on the number, and WaCalls is reached from here
            if not settings.wacalls_url:
                raise HTTPException(status_code=400, detail="WhatsApp calls through WaCalls need WACALLS_URL")
            return
        if provider == "telnyx":
            if not (settings.telnyx_api_key and (number.get("texmlApplicationId") or settings.telnyx_application_id)):
                raise HTTPException(status_code=400, detail="outbound calls through Telnyx need TELNYX_API_KEY and a "
                                                            "TeXML application: TELNYX_APPLICATION_ID, or "
                                                            "texmlApplicationId on the number")
        elif provider == "plivo":
            if not (settings.plivo_auth_id and settings.plivo_auth_token):
                raise HTTPException(status_code=400, detail="outbound calls need PLIVO_AUTH_ID and PLIVO_AUTH_TOKEN")
        elif provider == "vonage":
            if not (settings.vonage_application_id and settings.vonage_private_key):
                raise HTTPException(status_code=400, detail="outbound calls need VONAGE_APPLICATION_ID and "
                                                            "VONAGE_PRIVATE_KEY")
            try:
                vonage.load_key(settings.vonage_private_key)
            except vonage.VonageError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif not (settings.twilio_account_sid and settings.twilio_auth_token):
            raise HTTPException(status_code=400, detail="outbound calls need TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN")
        if not settings.public_url:
            raise HTTPException(status_code=400, detail=f"outbound calls need PUBLIC_URL (where "
                                                        f"{LINE_NAMES[provider]} reaches you)")

    async def dial(
        number: dict[str, Any], customer: dict[str, Any], record: dict[str, Any], assistant: dict[str, Any]
    ) -> dict[str, Any]:
        """Has Twilio or the SIP trunk call `customer` from `number`. `record` names the assistant (and overrides) for
        the call; `assistant` is it with those applied, for what Twilio does before anyone talks to it."""
        person = {k: v for k, v in customer.items() if k != "assistantOverrides"}
        call = store.create("calls", {"type": "outboundPhoneCall", "status": "queued", **record,
                                      "phoneNumberId": number["id"], "customer": person})
        to = person.get("number") or person["sipUri"]
        if number.get("provider") == "byo-phone-number":
            trunk = store.get("credentials", str(number.get("credentialId") or "")) or {}
            try:
                if not sip_server.listening:
                    await sip_server.start()
                await sip_server.place_call(call["id"], to, str(number["number"]), trunk)
            except (sip.SipError, OSError) as exc:
                patch = {"status": "ended", "endedReason": "sip-failed-to-connect-call", "endedAt": now_iso()}
                raise Refused(store.update("calls", call["id"], patch), str(exc)) from exc
            return store.update("calls", call["id"], {"phoneCallProvider": "sip"})
        if number.get("provider") == "wavoip":
            try:
                wavoip_id = await whatsapp.place_call(call["id"], to, number)
            except wavoip.WavoipError as exc:
                patch = {"status": "ended", "endedReason": "wavoip-failed-to-connect-call", "endedAt": now_iso()}
                raise Refused(store.update("calls", call["id"], patch), str(exc)) from exc
            return store.update("calls", call["id"], {"phoneCallProvider": "wavoip", "phoneCallProviderId": wavoip_id})
        if number.get("provider") == "wacalls":
            try:
                wacalls_id = await wacalls_hub.place_call(call["id"], to, number)
            except wacalls.WacallsError as exc:
                patch = {"status": "ended", "endedReason": "wacalls-failed-to-connect-call", "endedAt": now_iso()}
                raise Refused(store.update("calls", call["id"], patch), str(exc)) from exc
            return store.update("calls", call["id"], {"phoneCallProvider": "wacalls",
                                                      "phoneCallProviderId": wacalls_id})
        provider = number.get("provider") or "twilio"
        here, there = settings.public_url, _e164(number["number"])
        try:
            if provider == "telnyx":
                sid = await telnyx.create_call(
                    settings.telnyx_api_key, number.get("texmlApplicationId") or settings.telnyx_application_id,
                    to=to, from_=there, url=f"{here}/telnyx/voice?callId={call['id']}",
                    status_callback=f"{here}/telnyx/status?callId={call['id']}",
                )
            elif provider == "plivo":
                sid = await plivo.create_call(
                    settings.plivo_auth_id, settings.plivo_auth_token, to=to, from_=there,
                    answer_url=f"{here}/plivo/voice?callId={call['id']}",
                    hangup_url=f"{here}/plivo/status?callId={call['id']}",
                )
            elif provider == "vonage":
                sid = await vonage.create_call(
                    settings.vonage_application_id, settings.vonage_private_key, to=to, from_=there,
                    ws_url=f"{settings.public_ws_url}/ws/vonage?callId={call['id']}",
                    event_url=f"{here}/vonage/event?callId={call['id']}",
                )
            else:
                sid = await twilio.create_call(
                    settings.twilio_account_sid,
                    settings.twilio_auth_token,
                    to=to,
                    from_=there,
                    url=f"{here}/twilio/voice?callId={call['id']}",
                    status_callback=f"{here}/twilio/status?callId={call['id']}",
                    machine_detection=twilio.machine_detection(assistant),
                )
        except (TwilioError, telnyx.TelnyxError, plivo.PlivoError, vonage.VonageError, httpx.HTTPError) as exc:
            patch = {"status": "ended", "endedReason": f"{provider}-failed-to-connect-call", "endedAt": now_iso()}
            raise Refused(store.update("calls", call["id"], patch), str(exc)) from exc
        return store.update("calls", call["id"], {"phoneCallProviderId": sid or None, "phoneCallProvider": provider})

    @app.post("/call", status_code=201, dependencies=auth_deps)
    async def create_call(body: dict[str, Any]) -> dict[str, Any]:
        """Outbound phone call, Vapi-style: the assistant calls `customer.number` from one of your numbers."""
        for key in ("schedulePlan", "customers"):  # dialing now would be a wrong call to a real person
            if body.get(key):
                raise HTTPException(status_code=400, detail=f"{key} is not supported on /call yet: "
                                                            "one call, now. Use /campaign to schedule or call a list")
        number = _outbound_number(str(body.get("phoneNumberId") or ""))
        customer = _customer(body.get("customer"), "customer", sip_address=True)
        if (number.get("provider") or "twilio") in ("telnyx", "plivo", "vonage") and not customer.get("number"):
            raise HTTPException(status_code=400, detail="customer.number is required: this line calls phone numbers")
        extra = overrides.combine(customer.get("assistantOverrides"), body.get("assistantOverrides"))
        transient = body.get("assistant") if isinstance(body.get("assistant"), dict) else None
        squad = body.get("squad") if isinstance(body.get("squad"), dict) else None
        squad_id = body.get("squadId") or (None if transient or body.get("assistantId") or number.get("assistantId")
                                           else number.get("squadId"))
        # A transient assistant or squad lives in the call record, as on Vapi.
        record: dict[str, Any]
        if squad is not None:
            _validate_squad(squad)
            target, record = squad, {"squad": squad}
        elif squad_id:
            target = _get_or_404("squads", str(squad_id))
            record = {"squadId": target["id"]}
        elif transient is not None:
            _validate_assistant(transient)
            target, record = transient, {"assistant": transient}
        else:
            target = _get_or_404("assistants", str(body.get("assistantId") or number.get("assistantId") or ""))
            record = {"assistantId": target["id"]}
        try:
            team = squads.cast(target, store, extra, customer)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        applied = team[0]
        for member in team:
            _check_outbound(member, number)
        if extra:
            record["assistantOverrides"] = extra
        try:
            return await dial(number, customer, record, applied)
        except Refused as exc:
            carrier = LINE_NAMES.get(number.get("provider") or "twilio", "The SIP trunk")
            raise HTTPException(status_code=400, detail=f"{carrier} did not place the call: {exc.detail}") from exc

    # ---- Campaigns (Vapi's /campaign): one assistant calls a list of people --------------
    def _campaign_doc(body: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
        """The campaign as stored: checked the way a run would trip on it, numbers in E.164."""
        doc = {k: v for k, v in {**(current or {}), **body}.items() if k not in CAMPAIGN_OWNED}
        if not str(doc.get("name") or "").strip():
            raise HTTPException(status_code=400, detail="name is required")
        for key in CAMPAIGN_UNSUPPORTED:
            if doc.get(key):
                raise HTTPException(status_code=400, detail=f"{key} is not supported yet")
        if doc.get("dialPlan"):
            if doc.get("phoneNumberId") or doc.get("customers"):
                raise HTTPException(status_code=400, detail="use phoneNumberId with customers, or dialPlan, not both")
            if not isinstance(doc["dialPlan"], list):
                raise HTTPException(status_code=400, detail="dialPlan must be a list of {phoneNumberId, customers}")
            entries = [e if isinstance(e, dict) else {} for e in doc["dialPlan"]]
            doc["dialPlan"] = [
                {**entry, "phoneNumberId": str(entry.get("phoneNumberId") or ""),
                 "customers": [_customer(c, f"dialPlan[{i}].customers[{j}]")
                               for j, c in enumerate(entry.get("customers") or [])]}
                for i, entry in enumerate(entries)
            ]
        else:
            if not doc.get("phoneNumberId"):
                raise HTTPException(status_code=400, detail="phoneNumberId is required: the number that calls")
            if not isinstance(doc.get("customers"), list) or not doc["customers"]:
                raise HTTPException(status_code=400,
                                    detail='customers is required: who to call, e.g. [{"number": "+5511912345678"}]')
            doc["customers"] = [_customer(c, f"customers[{i}]") for i, c in enumerate(doc["customers"])]
        # The same person twice in one campaign would get two automated calls: keep the first.
        seen: set[str] = set()

        def first_time(customer: dict[str, Any]) -> bool:
            fresh = customer["number"] not in seen
            seen.add(customer["number"])
            return fresh

        if doc.get("dialPlan"):
            doc["dialPlan"] = [{**entry, "customers": [c for c in entry["customers"] if first_time(c)]}
                               for entry in doc["dialPlan"]]
        else:
            doc["customers"] = [c for c in doc["customers"] if first_time(c)]
        planned = campaigns.dials(doc)
        if not planned:
            raise HTTPException(status_code=400, detail="the campaign has nobody to call")
        if len(planned) > campaigns.MAX_CUSTOMERS:
            raise HTTPException(status_code=400, detail=f"a campaign calls at most {campaigns.MAX_CUSTOMERS:,} people")
        try:
            concurrency = int(doc.get("maxConcurrency") or campaigns.DEFAULT_CONCURRENCY)
        except (TypeError, ValueError):
            concurrency = 0
        if not 1 <= concurrency <= campaigns.MAX_CONCURRENCY:
            raise HTTPException(status_code=400, detail=f"maxConcurrency goes from 1 to {campaigns.MAX_CONCURRENCY}")
        doc["maxConcurrency"] = concurrency
        if (retry := doc.get("retryPlan")) is not None:
            lo, hi = campaigns.RETRY_MINUTES
            try:
                attempts = int(retry.get("maxAttempts", 1))
                minutes = int(retry.get("delayMinutes", campaigns.DEFAULT_RETRY_MINUTES))
            except (AttributeError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="retryPlan is {maxAttempts, delayMinutes}") from exc
            if not 1 <= attempts <= campaigns.MAX_ATTEMPTS:
                raise HTTPException(status_code=400,
                                    detail=f"retryPlan.maxAttempts goes from 1 to {campaigns.MAX_ATTEMPTS}")
            if not lo <= minutes <= hi:
                raise HTTPException(status_code=400, detail=f"retryPlan.delayMinutes goes from {lo} to {hi}")
            doc["retryPlan"] = {"maxAttempts": attempts, "delayMinutes": minutes}
        if (schedule := doc.get("schedulePlan")) is not None:
            if not isinstance(schedule, dict) or not schedule.get("earliestAt"):
                raise HTTPException(status_code=400, detail="schedulePlan.earliestAt is required")
            try:
                earliest = campaigns.parse_time(schedule["earliestAt"])
                latest = campaigns.parse_time(schedule.get("latestAt"))
            except ValueError as exc:
                raise HTTPException(status_code=400,
                                    detail="schedulePlan times are ISO 8601, e.g. 2026-11-03T13:00:00Z") from exc
            if latest and earliest and latest <= earliest:
                raise HTTPException(status_code=400, detail="schedulePlan.latestAt must come after earliestAt")
        base = doc.get("assistantOverrides")
        checked: set[str] = set()
        for number_id, customer in planned:
            number = _outbound_number(number_id)
            assistant_id = doc.get("assistantId") or number.get("assistantId")
            if not assistant_id:
                raise HTTPException(status_code=400,
                                    detail=f"assistantId is required: {number['number']} has no assistant attached")
            assistant = _get_or_404("assistants", str(assistant_id))
            if number_id not in checked:
                _check_outbound(overrides.apply(assistant, base), number)
                checked.add(number_id)
            if overrides.changes_assistant(customer.get("assistantOverrides")):
                _check_outbound(overrides.apply(assistant, overrides.combine(base, customer["assistantOverrides"]),
                                                customer), number)
        return doc

    async def dial_for_campaign(campaign: dict[str, Any], number_id: str, customer: dict[str, Any]) -> dict[str, Any]:
        try:
            number = _outbound_number(number_id)
            assistant = _get_or_404("assistants", str(campaign.get("assistantId") or number.get("assistantId") or ""))
            extra = overrides.combine(campaign.get("assistantOverrides"), customer.get("assistantOverrides"))
            applied = overrides.apply(assistant, extra, customer)
            _check_outbound(applied, number)
        except HTTPException as exc:
            raise campaigns.Stop(str(exc.detail)) from exc
        record = {"assistantId": assistant["id"], "campaignId": campaign["id"],
                  **({"assistantOverrides": extra} if extra else {})}
        try:
            return await dial(number, customer, record, applied)
        except Refused as exc:
            logger.warning("campaign {}: {} was not called: {}", campaign["id"], customer["number"], exc.detail)
            return exc.call

    dialer = campaigns.Dialer(store, dial_for_campaign)
    app.state.dialer = dialer

    # ---- Recorded messages and on-call escalations (announcements.py) ----------------------------
    @app.post("/announcement", status_code=201, dependencies=auth_deps)
    async def upload_announcement(file: UploadFile) -> dict[str, Any]:
        """A recording (WAV or MP3, up to 10 MB) for assistants that play a message instead of talking."""
        data = await file.read(announcements.MAX_BYTES + 1)
        name = (file.filename or "recording").replace("\\", "/").rsplit("/", 1)[-1]
        try:
            return await asyncio.to_thread(announcements.save, store, name, data)
        except announcements.AnnouncementError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/announcement", dependencies=auth_deps)
    def list_announcements(limit: int = 100) -> list[dict[str, Any]]:
        return store.list("announcements", limit)

    @app.get("/announcement/{audio_id}", dependencies=auth_deps)
    def get_announcement(audio_id: str) -> dict[str, Any]:
        return _get_or_404("announcements", audio_id)

    @app.delete("/announcement/{audio_id}", dependencies=auth_deps)
    def delete_announcement(audio_id: str) -> dict[str, Any]:
        audio = _get_or_404("announcements", audio_id)
        users = [a.get("name") or a["id"] for a in store.list("assistants", limit=10_000)
                 if (announcements.plan_of(a) or {}).get("audioId") == audio_id]
        if users:
            raise HTTPException(status_code=409, detail=f"assistants play this recording: {', '.join(users)}")
        announcements.remove(store, audio)
        return audio

    async def dial_for_escalation(escalation: dict[str, Any], person: dict[str, Any]) -> dict[str, Any]:
        number = store.get("phone_numbers", escalation["phoneNumberId"])
        assistant = store.get("assistants", escalation["assistantId"])
        record = {"assistantId": escalation["assistantId"], "escalationId": escalation["id"]}
        if number is None or assistant is None:
            return store.create("calls", {"type": "outboundPhoneCall", "status": "ended", **record, "customer": person,
                                          "endedReason": "escalation-number-or-assistant-deleted",
                                          "endedAt": now_iso()})
        try:
            return await dial(number, person, record, assistant)
        except Refused as exc:
            return exc.call

    escalations = announcements.Escalations(store, dial_for_escalation)
    app.state.escalations = escalations

    @app.post("/escalation", status_code=201, dependencies=auth_deps)
    async def create_escalation(body: dict[str, Any]) -> dict[str, Any]:
        """Call an on-call list in order until someone presses the confirmation key (OpenRing's own)."""
        number = _outbound_number(str(body.get("phoneNumberId") or ""))
        if (number.get("provider") or "twilio") != "twilio":
            raise HTTPException(status_code=400, detail="escalations call through Twilio numbers only, for now")
        assistant = _get_or_404("assistants", str(body.get("assistantId") or ""))
        if announcements.plan_of(assistant) is None:
            raise HTTPException(status_code=400, detail="assistantId: an assistant that plays a recording "
                                                        "(its announcement.audioId)")
        try:
            checked = announcements.check_escalation(body)
        except announcements.AnnouncementError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        people = [_customer(c, f"customers[{i}]") for i, c in enumerate(body["customers"])]
        _check_outbound(assistant, number)
        prompt = str(body.get("confirmPrompt") or "")[:200]
        doc = store.create("escalations", {
            "name": str(body.get("name") or "")[:80], "phoneNumberId": number["id"], "assistantId": assistant["id"],
            "customers": people, **checked, **({"confirmPrompt": prompt} if prompt else {}),
            "status": "in-progress", "attempts": []})
        escalations.start(doc["id"])
        return doc

    @app.get("/escalation", dependencies=auth_deps)
    def list_escalations(limit: int = 100) -> list[dict[str, Any]]:
        return store.list("escalations", limit)

    @app.get("/escalation/{escalation_id}", dependencies=auth_deps)
    def get_escalation(escalation_id: str) -> dict[str, Any]:
        return _get_or_404("escalations", escalation_id)

    @app.patch("/escalation/{escalation_id}", dependencies=auth_deps)
    def cancel_escalation(escalation_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Stop calling (`{"status": "cancelled"}`); a call already ringing finishes."""
        _get_or_404("escalations", escalation_id)
        if body != {"status": "cancelled"}:
            raise HTTPException(status_code=400, detail='an escalation can only be stopped: {"status": "cancelled"}')
        stopped = store.claim("escalations", escalation_id, "in-progress",
                              {"status": "ended", "endedReason": "cancelled", "endedAt": now_iso()})
        return stopped or _get_or_404("escalations", escalation_id)

    _eval_tasks: set[asyncio.Task] = set()  # runs under way, kept so they are not collected before they end

    def _page(found: list[dict[str, Any]], limit: int) -> dict[str, Any]:
        results = found[:max(limit, 0)]
        return {"results": results, "metadata": {"itemsPerPage": len(results), "totalItems": len(found),
                                                 "currentPage": 1}}

    def _output_doc(body: dict[str, Any]) -> dict[str, Any]:
        try:
            doc = analysis.check_output(body)
        except analysis.AnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        for assistant_id in doc.get("assistantIds") or []:
            _get_or_404("assistants", assistant_id)
        return doc

    @app.post("/structured-output", status_code=201, dependencies=auth_deps)
    def create_structured_output(body: dict[str, Any]) -> dict[str, Any]:
        """Data a model pulls out of every call of the assistants that link it (Vapi's structured outputs)."""
        return store.create("structured_outputs", _output_doc(body))

    @app.get("/structured-output", dependencies=auth_deps)
    def list_structured_outputs(limit: int = 100) -> dict[str, Any]:
        return _page(store.list("structured_outputs", limit=1000), limit)

    @app.post("/structured-output/run", dependencies=auth_deps)
    async def run_structured_output(body: dict[str, Any]) -> dict[str, Any]:
        """Run an output (`structuredOutputId`, or `structuredOutput` given here) on ended calls. With
        `previewEnabled`, on one call, the result comes back and the call is left as it was; otherwise up to 100
        calls get it in their `artifact.structuredOutputs`, in the background."""
        if body.get("structuredOutputId"):
            output = _get_or_404("structured_outputs", str(body["structuredOutputId"]))
        else:
            output = {**_output_doc(body.get("structuredOutput") or {}), "id": "transient"}
        call_ids = body.get("callIds")
        preview = body.get("previewEnabled") is True
        if not isinstance(call_ids, list) or not call_ids or len(call_ids) > (1 if preview else 100):
            raise HTTPException(status_code=400, detail="callIds: one call to preview, up to 100 to update")
        calls = [_get_or_404("calls", str(i)) for i in call_ids]
        if any(c.get("status") != "ended" for c in calls):
            raise HTTPException(status_code=400, detail="callIds: only ended calls have a transcript to read")

        def plan_of(call: dict[str, Any]) -> providers.StackPlan:
            target = _call_target(call)
            if target is None:
                raise HTTPException(status_code=400, detail=f"call {call['id']}: its assistant is gone")
            return _call_plan(target, check_keys=False)

        plans = [plan_of(c) for c in calls]
        if preview:
            found = await analysis.extract([output], plans[0], calls[0])
            return {"previewEnabled": True, "callId": calls[0]["id"], "structuredOutputs": found["structuredOutputs"]}

        async def update_all() -> None:
            from .bot import analysis_changes

            for call, plan in zip(calls, plans):
                try:
                    found = await analysis.extract([output], plan, call)
                    store.update("calls", call["id"], analysis_changes(store.get("calls", call["id"]), None, found))
                except Exception:  # one call failing leaves the others
                    logger.exception("structured output on call {} failed", call["id"])

        task = asyncio.create_task(update_all())
        _eval_tasks.add(task)
        task.add_done_callback(_eval_tasks.discard)
        return {"message": f"running on {len(calls)} call(s); each gets artifact.structuredOutputs when done"}

    @app.get("/structured-output/{output_id}", dependencies=auth_deps)
    def get_structured_output(output_id: str) -> dict[str, Any]:
        return _get_or_404("structured_outputs", output_id)

    @app.patch("/structured-output/{output_id}", dependencies=auth_deps)
    def update_structured_output(output_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("structured_outputs", output_id)
        return store.update("structured_outputs", output_id, _output_doc({**current, **body}))

    @app.delete("/structured-output/{output_id}", dependencies=auth_deps)
    def delete_structured_output(output_id: str) -> dict[str, Any]:
        doc = _get_or_404("structured_outputs", output_id)
        store.delete("structured_outputs", output_id)
        return doc

    @app.post("/eval", status_code=201, dependencies=auth_deps)
    def create_eval(body: dict[str, Any]) -> dict[str, Any]:
        """A scripted chat and checks on the assistant's answers (Vapi's chat.mockConversation, evals.py)."""
        try:
            return store.create("evals", evals.check_eval(body))
        except evals.EvalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/eval", dependencies=auth_deps)
    def list_evals(limit: int = 100) -> dict[str, Any]:
        return _page(store.list("evals", limit=1000), limit)

    @app.get("/eval/run", dependencies=auth_deps)
    def list_eval_runs(limit: int = 100, evalId: str | None = None) -> dict[str, Any]:  # noqa: N803 (Vapi's name)
        found = [r for r in store.list("eval_runs", limit=1000) if not evalId or r.get("evalId") == evalId]
        return _page(found, limit)

    @app.get("/eval/run/{run_id}", dependencies=auth_deps)
    def get_eval_run(run_id: str) -> dict[str, Any]:
        return _get_or_404("eval_runs", run_id)

    @app.delete("/eval/run/{run_id}", dependencies=auth_deps)
    def delete_eval_run(run_id: str) -> dict[str, Any]:
        doc = _get_or_404("eval_runs", run_id)
        store.delete("eval_runs", run_id)
        return doc

    @app.get("/eval/{eval_id}", dependencies=auth_deps)
    def get_eval(eval_id: str) -> dict[str, Any]:
        return _get_or_404("evals", eval_id)

    @app.patch("/eval/{eval_id}", dependencies=auth_deps)
    def update_eval(eval_id: str, body: dict[str, Any]) -> dict[str, Any]:
        current = _get_or_404("evals", eval_id)
        try:
            checked = evals.check_eval({**current, **body})
        except evals.EvalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return store.update("evals", eval_id, checked)

    @app.delete("/eval/{eval_id}", dependencies=auth_deps)
    def delete_eval(eval_id: str) -> dict[str, Any]:
        doc = _get_or_404("evals", eval_id)
        store.delete("evals", eval_id)
        return doc

    @app.post("/chat", status_code=201, dependencies=auth_deps)
    async def create_chat(body: dict[str, Any]) -> dict[str, Any]:
        """Vapi's chat: one text turn with an assistant (chats.py)."""
        try:
            said = chats.check_input(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        previous = _get_or_404("chats", str(body["previousChatId"])) if body.get("previousChatId") else None
        assistant_id = body.get("assistantId") or (previous or {}).get("assistantId")
        assistant = body.get("assistant") or (_get_or_404("assistants", str(assistant_id)) if assistant_id else None)
        extra = body.get("assistantOverrides")
        if not isinstance(assistant, dict) or (extra is not None and not isinstance(extra, dict)):
            raise HTTPException(status_code=400, detail="give an assistantId or an assistant object")
        try:
            chats.check_assistant(overrides.apply(assistant, extra))
            plan = _plan(overrides.apply(assistant, extra), check_keys=False)  # text: no transcriber, no voice
            history = list((previous or {}).get("messages") or [])
            greeting = plan.assistant.get("firstMessage")
            mode = plan.assistant.get("firstMessageMode") or "assistant-speaks-first"
            if previous is None and greeting and mode == "assistant-speaks-first":
                history.append({"role": "assistant", "content": greeting})
            history += said
            output, cost = await chats.reply(plan, history, store)
        except (ProviderError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except httpx.HTTPError as exc:  # never the address or the key
            raise HTTPException(status_code=502, detail=f"the model couldn't answer ({type(exc).__name__})") from None
        kept = {"name": body.get("name"), "assistantId": None if body.get("assistant") else assistant_id,
                "previousChatId": body.get("previousChatId"), "cost": cost}
        return store.create("chats", {"input": body["input"], "output": output, "messages": [*history, *output],
                                      **{k: v for k, v in kept.items() if v is not None}})

    @app.get("/chat", dependencies=auth_deps)
    def list_chats(limit: int = 100, assistantId: str | None = None) -> dict[str, Any]:  # noqa: N803
        """Paginated like Vapi's: `{results, metadata}`."""
        found = [c for c in store.list("chats", limit=10_000)
                 if not assistantId or c.get("assistantId") == assistantId]
        results = found[:max(limit, 0)]
        meta = {"itemsPerPage": len(results), "totalItems": len(found), "currentPage": 1}
        return {"results": results, "metadata": meta}

    @app.get("/chat/{chat_id}", dependencies=auth_deps)
    def get_chat(chat_id: str) -> dict[str, Any]:
        return _get_or_404("chats", chat_id)

    @app.delete("/chat/{chat_id}", dependencies=auth_deps)
    def delete_chat(chat_id: str) -> dict[str, Any]:
        _get_or_404("chats", chat_id)
        return store.delete("chats", chat_id)

    @app.post("/eval/run", status_code=201, dependencies=auth_deps)
    async def run_eval(body: dict[str, Any]) -> dict[str, Any]:
        """Run a saved eval (`evalId`) or one given here (`eval`) against an assistant or a squad's first member.
        Answers at once with the queued run; `GET /eval/run/{id}` has it once `status` is "ended"."""
        if body.get("evalId"):
            eval_doc = _get_or_404("evals", str(body["evalId"]))
        else:
            try:
                eval_doc = evals.check_eval(body.get("eval") or {})
            except evals.EvalError as exc:
                raise HTTPException(status_code=400, detail=f"eval: {exc}") from exc
        target = body.get("target") or {}
        if not isinstance(target, dict) or target.get("type") not in ("assistant", "squad"):
            raise HTTPException(status_code=400, detail='target is {"type": "assistant", "assistantId"} or a squad')
        if target["type"] == "assistant":
            assistant = target.get("assistant") or _get_or_404("assistants", str(target.get("assistantId") or ""))
        else:
            squad = target.get("squad") or _get_or_404("squads", str(target.get("squadId") or ""))
            try:
                assistant = squads.cast(squad, store)[0]
            except squads.SquadError as exc:
                raise HTTPException(status_code=400, detail=f"target: {exc}") from exc
        try:
            plan = _plan(assistant, check_keys=False)  # a chat: no transcriber, no voice
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=f"target: {exc}") from exc
        shown_target = {k: v for k, v in target.items() if k in ("type", "assistantId", "squadId")}
        run = store.create("eval_runs", {"type": "eval", "status": "queued", "target": shown_target,
                                         **({"evalId": eval_doc["id"]} if eval_doc.get("id") else {"eval": eval_doc})})

        async def go() -> None:
            store.update("eval_runs", run["id"], {"status": "running"})
            try:
                outcome = await evals.run(eval_doc, plan, store)
            except Exception as exc:  # the run ends either way, saying why
                logger.exception("eval run {} failed", run["id"])
                outcome = {"status": "ended", "endedReason": "error", "endedMessage": exc.__class__.__name__,
                           "results": []}
            store.update("eval_runs", run["id"], {**outcome, "endedAt": now_iso()})

        task = asyncio.create_task(go())
        _eval_tasks.add(task)
        task.add_done_callback(_eval_tasks.discard)
        return run

    @app.post("/campaign", status_code=201, dependencies=auth_deps)
    async def create_campaign(body: dict[str, Any]) -> dict[str, Any]:
        doc = _campaign_doc(body)
        campaign = store.create("campaigns", {**doc, "status": "scheduled", "calls": {},
                                              **campaigns.counters({**doc, "calls": {}})})
        dialer.start(campaign["id"])
        return campaign

    @app.get("/campaign", dependencies=auth_deps)
    def list_campaigns(limit: int = 100, status: str | None = None) -> dict[str, Any]:
        """Paginated like Vapi's: `{results, metadata}`."""
        found = [c for c in store.list("campaigns", limit=campaigns.MAX_CUSTOMERS)
                 if not status or c.get("status") == status]
        results = found[:max(limit, 0)]
        meta = {"itemsPerPage": len(results), "totalItems": len(found), "currentPage": 1}
        return {"results": results, "metadata": meta}

    @app.get("/campaign/{campaign_id}", dependencies=auth_deps)
    def get_campaign(campaign_id: str) -> dict[str, Any]:
        return _get_or_404("campaigns", campaign_id)

    @app.patch("/campaign/{campaign_id}", dependencies=auth_deps)
    async def update_campaign(campaign_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Rename it, set `status` to "cancelled" (or "ended", Vapi's older word) to stop it, or change it before
        it starts."""
        current = _get_or_404("campaigns", campaign_id)
        changes = {k: v for k, v in body.items() if k not in CAMPAIGN_OWNED}
        if set(changes) - {"name"}:
            if current.get("status") != "scheduled":
                raise HTTPException(status_code=400, detail="a campaign that started can only be renamed or cancelled")
            changes = _campaign_doc(changes, current)
        elif "name" in changes and not str(changes["name"] or "").strip():
            raise HTTPException(status_code=400, detail="name is required")
        if "status" not in body:
            return store.update("campaigns", campaign_id, changes)
        if body["status"] not in ("cancelled", "ended"):
            raise HTTPException(status_code=400, detail='status: set "cancelled" to stop the campaign')
        # The dialer may start the campaign meanwhile, so the stop is claimed from the status it has now.
        for _ in range(2):
            status = (store.get("campaigns", campaign_id) or {}).get("status")
            if status not in campaigns.LIVE:
                raise HTTPException(status_code=400, detail=f"the campaign is already {status}")
            reason = f"campaign.{status}.ended-by-user"
            stop = {**changes, "status": "cancelled", "endedReason": reason, "endedAt": now_iso()}
            if stopped := store.claim("campaigns", campaign_id, status, stop):
                return stopped
        raise HTTPException(status_code=409, detail="the campaign changed while stopping it; try again")

    @app.delete("/campaign/{campaign_id}", dependencies=auth_deps)
    def delete_campaign(campaign_id: str) -> dict[str, Any]:
        """Deletes the campaign; it calls nobody else, and calls already going finish."""
        _get_or_404("campaigns", campaign_id)
        return store.delete("campaigns", campaign_id)

    # Browser calls outlive the request that starts them; holding the tasks keeps them from being collected.
    web_calls: set[asyncio.Task] = set()

    @app.post("/call/web", status_code=201, dependencies=auth_deps)
    async def create_web_call(body: dict[str, Any]) -> dict[str, Any]:
        """Talk to an assistant from the browser: answers the page's WebRTC offer and starts the call."""
        from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

        from .bot import run_call, web_transport

        target = _get_or_404("squads", str(body["squadId"])) if body.get("squadId") else \
            _get_or_404("assistants", str(body.get("assistantId") or ""))
        if not body.get("sdp"):
            raise HTTPException(status_code=400, detail="sdp is required: the browser's WebRTC offer")
        # Variables have no caller to fill them here; they say nothing rather than "{{customer.name}}".
        try:
            if overrides.changes_assistant(body.get("assistantOverrides")):
                for member in squads.cast(target, store, body.get("assistantOverrides")):
                    _validate_assistant(member)
            plan = _call_plan(target, body.get("assistantOverrides"))
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        connection = SmallWebRTCConnection()
        try:
            await connection.initialize(sdp=body["sdp"], type=body.get("type") or "offer")
        except Exception as exc:  # aiortc raises several error types for a malformed offer
            raise HTTPException(status_code=400, detail=f"invalid WebRTC offer: {exc}") from exc
        call = store.create(
            "calls",
            {"type": "webCall", "status": "in-progress", "startedAt": now_iso(),
             "squadId" if squads.is_squad(target) else "assistantId": target["id"]},
        )
        task = asyncio.create_task(run_call(web_transport(connection), plan=plan, call_id=call["id"], store=store))
        web_calls.add(task)
        task.add_done_callback(web_calls.discard)
        answer = connection.get_answer()
        return {**call, "answer": {"sdp": answer["sdp"], "type": answer["type"]}}

    # ---- Twilio -------------------------------------------------------------------
    async def twilio_form(request: Request) -> dict[str, str]:
        """The webhook's form fields, once the request is proven to come from Twilio."""
        form = {k: str(v) for k, v in (await request.form()).items()}
        if not settings.validate_twilio_signature:
            return form
        # Without the token there is no way to tell Twilio from anyone else, so refuse.
        if not settings.twilio_auth_token:
            logger.error("refused a call: set TWILIO_AUTH_TOKEN so OpenRing can check it comes from Twilio")
            raise HTTPException(
                status_code=403, detail="TWILIO_AUTH_TOKEN is not set, so the Twilio signature cannot be checked"
            )
        # Twilio signs the exact URL it requested, query string included.
        base = settings.public_url or f"{request.url.scheme}://{request.url.netloc}"
        url = base + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if not is_valid_signature(settings.twilio_auth_token, url, form, request.headers.get("X-Twilio-Signature", "")):
            logger.warning("refused a request to {}: invalid Twilio signature", url)
            raise HTTPException(status_code=403, detail="invalid Twilio signature")
        return form

    async def answer_inbound(
        caller: str, called: str, provider_call_id: str | None, provider: str
    ) -> dict[str, Any] | str:
        """Record an incoming call and pick its assistant. Returns the call, or what to tell the caller."""
        number = store.find_phone_number(called)
        assistant_id = (number or {}).get("assistantId")
        squad_id = None if assistant_id else (number or {}).get("squadId")
        ask = server_of(number) if number and not assistant_id and not squad_id else None
        assistant_id = assistant_id or (None if ask or squad_id else settings.default_assistant_id)
        answers = store.get("squads", squad_id) if squad_id else store.get("assistants", assistant_id or "")
        if not ask and answers is None:
            return "No assistant is attached to this number."

        call = store.create(
            "calls",
            {
                "type": "inboundPhoneCall",
                "status": "queued",
                "squadId" if squad_id else "assistantId": squad_id or assistant_id,
                "phoneNumberId": (number or {}).get("id"),
                "customer": {"number": caller},
                "phoneCallProvider": provider,
                "phoneCallProviderId": provider_call_id,
            },
        )
        if ask:
            try:
                answer = await request_assistant(ask, call, number)
                if "assistantId" in answer and store.get("assistants", answer["assistantId"]) is None:
                    raise AssistantRequestError("assistant-request-returned-unknown-assistant",
                                                f"assistant {answer['assistantId']} not found")
                if "squadId" in answer and store.get("squads", answer["squadId"]) is None:
                    raise AssistantRequestError("assistant-request-returned-unknown-assistant",
                                                f"squad {answer['squadId']} not found")
                if "assistant" in answer:
                    _validate_assistant(answer["assistant"])
                if "squad" in answer:
                    _validate_squad(answer["squad"])
                if overrides.changes_assistant(answer.get("assistantOverrides")):
                    target = answer.get("assistant") or answer.get("squad") or \
                        store.get("assistants" if "assistantId" in answer else "squads",
                                  answer.get("assistantId") or answer.get("squadId"))
                    for member in squads.cast(target, store, answer["assistantOverrides"], call.get("customer")):
                        _validate_assistant(member)
            except (AssistantRequestError, HTTPException, ProviderError) as exc:
                reason = getattr(exc, "ended_reason", "assistant-request-returned-invalid-assistant")
                logger.warning("call {}: assistant-request to {} failed: {}", call["id"],
                               netguard.safe_url_for_logs(ask["url"]), getattr(exc, "detail", exc))
                store.update("calls", call["id"], {"status": "ended", "endedReason": reason, "endedAt": now_iso()})
                return "Sorry, this line cannot take calls right now."
            call = store.update("calls", call["id"], answer)
        logger.info("{} call {} from {} to {}; streaming it to {}", provider, call["id"], caller, called,
                    call.get("assistantId") or call.get("squadId") or "a transient assistant")
        return call

    def left_on_voicemail(call: dict[str, Any], answered_by: str) -> str | None:
        """A machine answered an outbound call. The TwiML that ends the call: a recording, or just hanging up.
        None when the assistant has a sentence to leave: the call goes on to it, with `answeredBy` on the record."""
        try:
            assistant = squads.cast(_call_target(call) or {}, store, call.get("assistantOverrides"),
                                    call.get("customer"))[0]
        except ProviderError:  # nobody left to answer: hang up
            assistant = {}
        message = str(assistant.get("voicemailMessage") or "").strip()
        logger.info("call {}: answered by {}", call["id"], answered_by)
        if message and answered_by != "fax" and not twilio.is_recording(message):
            store.claim("calls", call["id"], "queued", {"answeredBy": answered_by})  # so a replay changes nothing
            return None
        patch = {"status": "ended", "endedReason": "voicemail", "endedAt": now_iso(), "answeredBy": answered_by}
        store.claim("calls", call["id"], "queued", patch)
        return twilio.play_twiml(message) if message and answered_by != "fax" else twilio.hangup_twiml()

    @app.post("/twilio/voice")
    async def twilio_voice(request: Request) -> Response:
        form = await twilio_form(request)
        if not settings.public_url:
            logger.error("PUBLIC_URL is not set; Twilio cannot reach the media websocket")
            return Response(say_twiml("This line is not configured yet."), media_type="application/xml")

        # An outbound call we placed (POST /call): the callee answered and Twilio asks what to play.
        if call_id := request.query_params.get("callId"):
            call = store.get("calls", call_id)
            if not call or call.get("phoneCallProviderId") not in (None, form.get("CallSid")):
                logger.warning("call {}: Twilio call {} is not this call; not connecting", call_id, form.get("CallSid"))
                return Response(say_twiml("Sorry, this call could not be connected."), media_type="application/xml")
            if form.get("AnsweredBy") in twilio.MACHINE and (twiml := left_on_voicemail(call, form["AnsweredBy"])):
                return Response(twiml, media_type="application/xml")
            if twiml := announced(call):
                return Response(twiml, media_type="application/xml")
            logger.info("call {} answered; streaming it to its assistant", call_id)
            params = {"callId": call_id, **({"assistantId": call["assistantId"]} if call.get("assistantId") else {})}
            return Response(stream_twiml(settings.public_ws_url + "/ws/twilio", params), media_type="application/xml")

        # A call through a Twilio SIP domain or trunk says sip:+1555...@...; the number in it is what counts.
        answer = await answer_inbound(sip.user_of(form.get("From", "")), sip.user_of(form.get("To", "")),
                                      form.get("CallSid"), "twilio")
        if isinstance(answer, str):
            return Response(say_twiml(answer), media_type="application/xml")
        params = {"callId": answer["id"]}
        if answer.get("assistantId"):
            params["assistantId"] = answer["assistantId"]
        return Response(stream_twiml(settings.public_ws_url + "/ws/twilio", params), media_type="application/xml")

    async def telnyx_form(request: Request) -> dict[str, str]:
        """The webhook's fields, once its Ed25519 signature proves it comes from Telnyx."""
        body = await request.body()
        if settings.validate_telnyx_signature:
            if not settings.telnyx_public_key:
                logger.error("refused a call: set TELNYX_PUBLIC_KEY so OpenRing can check it comes from Telnyx")
                raise HTTPException(status_code=403,
                                    detail="TELNYX_PUBLIC_KEY is not set, so the signature cannot be checked")
            timestamp = request.headers.get("telnyx-timestamp", "")
            signature = request.headers.get("telnyx-signature-ed25519", "")
            if not telnyx.is_valid_signature(settings.telnyx_public_key, timestamp, body, signature):
                logger.warning("refused a request to {}: invalid Telnyx signature", request.url.path)
                raise HTTPException(status_code=403, detail="invalid Telnyx signature")
        if request.headers.get("content-type", "").startswith("application/json"):
            data = json.loads(body or b"{}")
            return {str(k): str(v) for k, v in (data if isinstance(data, dict) else {}).items()}
        return {k: str(v) for k, v in (await request.form()).items()}

    # The Telnyx account a call belongs to, from its webhook (a transfer needs it), until the call's stream starts.
    telnyx_accounts: dict[str, tuple[str, float]] = {}

    def remember_telnyx_account(call_id: str, form: dict[str, str]) -> None:
        now = time.monotonic()
        for stale in [k for k, (_, until) in telnyx_accounts.items() if until < now]:
            telnyx_accounts.pop(stale)
        if form.get("AccountSid"):
            telnyx_accounts[call_id] = (form["AccountSid"], now + TRANSFER_WAIT_SECONDS)

    @app.post("/telnyx/voice")
    async def telnyx_voice(request: Request) -> Response:
        """Voice URL of a Telnyx TeXML Application: connects an incoming call to its assistant."""
        form = await telnyx_form(request)
        if not settings.public_url:
            logger.error("PUBLIC_URL is not set; Telnyx cannot reach the media websocket")
            return Response(say_twiml("This line is not configured yet."), media_type="application/xml")
        # Telnyx's stream start carries no custom parameters, so the call id rides in the websocket URL.
        if call_id := request.query_params.get("callId"):  # an outgoing call we placed (POST /call), answered
            call = store.get("calls", call_id)
            if not call or call.get("status") != "queued":
                logger.warning("call {}: Telnyx asked for a call that isn't waiting; not connecting", call_id)
                return Response(say_twiml("Sorry, this call could not be connected."), media_type="application/xml")
            logger.info("call {} answered; streaming it to its assistant", call_id)
            remember_telnyx_account(call_id, form)
            return Response(telnyx.stream_texml(f"{settings.public_ws_url}/ws/telnyx?callId={call_id}"),
                            media_type="application/xml")
        answer = await answer_inbound(sip.user_of(form.get("From", "")), sip.user_of(form.get("To", "")),
                                      form.get("CallSid") or form.get("CallControlId"), "telnyx")
        if isinstance(answer, str):
            return Response(say_twiml(answer), media_type="application/xml")
        remember_telnyx_account(answer["id"], form)
        url = f"{settings.public_ws_url}/ws/telnyx?callId={answer['id']}"
        return Response(telnyx.stream_texml(url), media_type="application/xml")

    @app.post("/telnyx/status", status_code=204)
    async def telnyx_status(request: Request) -> Response:
        """Final status of an outgoing Telnyx call. Records the calls that never reached the assistant."""
        form = await telnyx_form(request)
        logger.info("call {}: Telnyx status {}", request.query_params.get("callId"), form.get("CallStatus"))
        if reason := telnyx.UNREACHED.get(form.get("CallStatus", "")):
            patch = {"status": "ended", "endedReason": reason, "endedAt": now_iso()}
            store.claim("calls", request.query_params.get("callId", ""), "queued", patch)
        return Response(status_code=204)

    # ---- Plivo ---------------------------------------------------------------------
    async def plivo_form(request: Request) -> dict[str, str]:
        """The webhook's fields, once their signature proves the request comes from Plivo."""
        if request.method == "GET":
            fields, signed = dict(request.query_params), {}  # a GET's fields are in the URL, which is signed whole
        else:
            fields = {k: str(v) for k, v in (await request.form()).items()}
            signed = fields
        if settings.validate_plivo_signature:
            if not settings.plivo_auth_token:
                logger.error("refused a request: set PLIVO_AUTH_TOKEN so OpenRing can check it comes from Plivo")
                raise HTTPException(status_code=403,
                                    detail="PLIVO_AUTH_TOKEN is not set, so the signature cannot be checked")
            # Plivo signs the exact URL it requested, query string included.
            base = settings.public_url or f"{request.url.scheme}://{request.url.netloc}"
            url = base + request.url.path + (f"?{request.url.query}" if request.url.query else "")
            given = ",".join(h for h in (request.headers.get("X-Plivo-Signature-V3", ""),
                                         request.headers.get("X-Plivo-Signature-Ma-V3", "")) if h)
            if not plivo.is_valid_signature(settings.plivo_auth_token, request.method, url, signed,
                                            request.headers.get("X-Plivo-Signature-V3-Nonce", ""), given):
                logger.warning("refused a request to {}: invalid Plivo signature", url)
                raise HTTPException(status_code=403, detail="invalid Plivo signature")
        return fields

    @app.api_route("/plivo/voice", methods=["GET", "POST"])
    async def plivo_voice(request: Request) -> Response:
        """Answer URL of a Plivo Application: connects a call to its assistant."""
        form = await plivo_form(request)
        if not settings.public_url:
            logger.error("PUBLIC_URL is not set; Plivo cannot reach the media websocket")
            return Response(plivo.say_xml("This line is not configured yet."), media_type="application/xml")
        # The call id rides in the websocket's URL: Plivo's stream start carries no custom parameters.
        if call_id := request.query_params.get("callId"):  # an outgoing call we placed (POST /call), answered
            call = store.get("calls", call_id)
            if not call or call.get("status") != "queued":
                logger.warning("call {}: Plivo asked for a call that isn't waiting; not connecting", call_id)
                return Response(plivo.say_xml("Sorry, this call could not be connected."),
                                media_type="application/xml")
            logger.info("call {} answered; streaming it to its assistant", call_id)
            return Response(plivo.stream_xml(f"{settings.public_ws_url}/ws/plivo?callId={call_id}"),
                            media_type="application/xml")
        answer = await answer_inbound(sip.user_of(form.get("From", "")), sip.user_of(form.get("To", "")),
                                      form.get("CallUUID"), "plivo")
        if isinstance(answer, str):
            return Response(plivo.say_xml(answer), media_type="application/xml")
        return Response(plivo.stream_xml(f"{settings.public_ws_url}/ws/plivo?callId={answer['id']}"),
                        media_type="application/xml")

    @app.api_route("/plivo/status", methods=["GET", "POST"], status_code=204)
    async def plivo_status(request: Request) -> Response:
        """Hangup URL of an outgoing Plivo call. Records the calls that never reached the assistant."""
        form = await plivo_form(request)
        logger.info("call {}: Plivo status {}", request.query_params.get("callId"), form.get("CallStatus"))
        if reason := plivo.UNREACHED.get(form.get("CallStatus", "")):
            patch = {"status": "ended", "endedReason": reason, "endedAt": now_iso()}
            store.claim("calls", request.query_params.get("callId", ""), "queued", patch)
        return Response(status_code=204)

    # Where Plivo is sent to fetch a transfer's instructions: a token that works once, for the chosen number.
    plivo_transfers: dict[str, tuple[str, float]] = {}

    @app.api_route("/plivo/transfer/{token}", methods=["GET", "POST"])
    async def plivo_transfer(token: str, request: Request) -> Response:
        await plivo_form(request)
        wanted = plivo_transfers.pop(token, None)
        if wanted is None or wanted[1] < time.monotonic():
            return Response(plivo.hangup_xml(), media_type="application/xml")
        return Response(plivo.dial_xml(wanted[0]), media_type="application/xml")

    # ---- Vonage ----------------------------------------------------------------------
    async def vonage_params(request: Request) -> dict[str, Any]:
        """The webhook's fields, once its signed token proves the request comes from Vonage."""
        body = await request.body()
        if settings.validate_vonage_signature:
            if not settings.vonage_signature_secret:
                logger.error("refused a request: set VONAGE_SIGNATURE_SECRET so OpenRing can check it's Vonage's")
                raise HTTPException(status_code=403,
                                    detail="VONAGE_SIGNATURE_SECRET is not set, so the signature cannot be checked")
            token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not vonage.verify_webhook(settings.vonage_signature_secret, token, body,
                                         application_id=settings.vonage_application_id):
                logger.warning("refused a request to {}: invalid Vonage signature", request.url.path)
                raise HTTPException(status_code=403, detail="invalid Vonage signature")
        fields: dict[str, Any] = dict(request.query_params)
        if body and request.headers.get("content-type", "").startswith("application/json"):
            try:
                sent = json.loads(body)
            except ValueError:
                sent = None
            fields.update(sent if isinstance(sent, dict) else {})
        return fields

    @app.api_route("/vonage/voice", methods=["GET", "POST"])
    async def vonage_voice(request: Request) -> Response:
        """Answer URL of a Vonage Application: answers with the NCCO that connects a call to its assistant."""
        fields = await vonage_params(request)
        if not settings.public_url:
            logger.error("PUBLIC_URL is not set; Vonage cannot reach the media websocket")
            return JSONResponse(vonage.say_ncco("This line is not configured yet."))
        caller = str(fields.get("from") or "")
        caller = "+" + caller if caller.isdigit() else caller
        answer = await answer_inbound(caller, str(fields.get("to") or ""), str(fields.get("uuid") or "") or None,
                                      "vonage")
        if isinstance(answer, str):
            return JSONResponse(vonage.say_ncco(answer))
        return JSONResponse(vonage.connect_ncco(f"{settings.public_ws_url}/ws/vonage?callId={answer['id']}"))

    @app.api_route("/vonage/event", methods=["GET", "POST"], status_code=204)
    async def vonage_event(request: Request) -> Response:
        """Event URL of a Vonage Application. Records the outgoing calls that never reached the assistant."""
        fields = await vonage_params(request)
        status = str(fields.get("status") or "")
        logger.info("call {}: Vonage status {}", request.query_params.get("callId"), status)
        if reason := vonage.UNREACHED.get(status):
            patch = {"status": "ended", "endedReason": reason, "endedAt": now_iso()}
            store.claim("calls", request.query_params.get("callId", ""), "queued", patch)
        return Response(status_code=204)

    def announced(call: dict[str, Any]) -> str | None:
        """The TwiML of a call whose assistant plays a recording, or None for a conversation."""
        assistant = call.get("assistant") or store.get("assistants", str(call.get("assistantId") or ""))
        plan = announcements.plan_of(assistant)
        if plan is None:
            return None
        audio = store.get("announcements", str(plan["audioId"]))
        if audio is None:
            store.update("calls", call["id"], {"status": "ended", "endedReason": "announcement-not-found",
                                               "endedAt": now_iso()})
            return say_twiml("Sorry, this message is no longer available.")
        mode = "escalation" if call.get("escalationId") else "announcement"
        store.claim("calls", call["id"], "queued", {"status": "in-progress", "startedAt": now_iso(), "mode": mode})
        url = f"{settings.public_url}/announcement/play/{links.make(audio['id'])}"
        if mode == "announcement":
            return twilio.play_twiml(url)
        escalation = store.get("escalations", call["escalationId"]) or {}
        digit = escalation.get("confirmDigit", "1")
        prompt = escalation.get("confirmPrompt") or announcements.CONFIRM_PROMPT.format(digit=digit)
        return twilio.confirm_twiml(url, f"{settings.public_url}/twilio/ack?callId={call['id']}", digit, prompt)

    links = announcements.Links()

    @app.get("/announcement/play/{token}", include_in_schema=False)
    def play_announcement(token: str) -> FileResponse:
        """The recording of one call, for the carrier: a one-hour link, never the recording's id."""
        audio = store.get("announcements", links.audio(token) or "")
        if audio is None or not announcements.path_for(audio).is_file():
            raise HTTPException(status_code=404, detail="not found")
        media = "audio/wav" if audio["format"] == "wav" else "audio/mpeg"
        return FileResponse(announcements.path_for(audio), media_type=media, headers={"Cache-Control": "no-store"})

    @app.post("/twilio/ack")
    async def twilio_ack(request: Request) -> Response:
        """The key someone pressed on an escalation call. The right one stops the escalation."""
        form = await twilio_form(request)
        call = store.get("calls", request.query_params.get("callId", ""))
        if not call or call.get("phoneCallProviderId") not in (None, form.get("CallSid")):
            return Response(twilio.hangup_twiml(), media_type="application/xml")
        escalation = store.get("escalations", str(call.get("escalationId") or ""))
        if escalation and form.get("Digits") == escalation.get("confirmDigit", "1"):
            store.update("calls", call["id"], {"acknowledged": True})
            if escalation.get("status") == "in-progress":
                escalations.acknowledged(escalation["id"], call)
            logger.info("escalation {}: confirmed by {}", escalation["id"], (call.get("customer") or {}).get("number"))
            return Response(say_twiml("Confirmed. Thank you."), media_type="application/xml")
        return Response(announced({**call, "status": "queued"}) or twilio.hangup_twiml(), media_type="application/xml")

    @app.post("/twilio/status", status_code=204)
    async def twilio_status(request: Request) -> Response:
        """Final status of an outbound call. Records the calls that never reached the assistant, and ends the ones that
        played a recording (no stream to end them)."""
        form = await twilio_form(request)
        logger.info("call {}: Twilio status {}", request.query_params.get("callId"), form.get("CallStatus"))
        played = store.get("calls", request.query_params.get("callId", "")) or {}
        if played.get("mode") and played.get("status") == "in-progress" and form.get("CallStatus") == "completed":
            from .bot import line_cost

            seconds = float(form.get("CallDuration") or 0)
            line = line_cost(played, seconds, store)
            usd = line[0] if line and line[0] is not None else None
            breakdown = {"stt": 0, "llm": 0, "tts": 0, "total": round(usd or 0, 6),
                         **({"line": round(usd, 6)} if usd is not None else {"unpriced": [f"phone line ({line[1]})"]}
                            if line else {})}
            store.update("calls", played["id"], {"status": "ended", "endedAt": now_iso(), "durationSeconds": seconds,
                                                 "endedReason": "assistant-ended-call", "cost": breakdown["total"],
                                                 "costBreakdown": breakdown})
            return Response(status_code=204)
        if reason := UNREACHED.get(form.get("CallStatus", "")):
            # Only a call still queued: one whose stream connected is closed by the bot itself.
            patch = {"status": "ended", "endedReason": reason, "endedAt": now_iso()}
            store.claim("calls", request.query_params.get("callId", ""), "queued", patch)
        return Response(status_code=204)

    async def run_phone_call(
        call: dict[str, Any],
        refuse: Callable[[str], Awaitable[None]],
        build: Callable[[], Any],
        transfer: Callable[[str], Awaitable[None]] | None = None,
        sample_rate: int | None = None,
    ) -> None:
        """Run a claimed phone call with its assistant. `refuse(why)` hangs up when the call can't start."""
        from .bot import PHONE_SAMPLE_RATE, run_call

        call_id = call["id"]
        logger.info("call {} media stream connected", call_id)
        # The assistant comes from the call record, never from the stream's parameters.
        target = _call_target(call)
        if target is None:
            store.update("calls", call_id, {"status": "ended", "endedReason": "assistant-not-found"})
            await refuse("the call's assistant was deleted")
            return
        # This call's overrides and variables: a campaign's `{{customer.name}}`, an assistant-request's changes.
        try:
            plan = _call_plan(target, call.get("assistantOverrides"), call.get("customer"))
        except ProviderError as exc:
            logger.error("call {} cannot start: {}", call_id, exc)
            store.update("calls", call_id, {"status": "ended", "endedReason": f"provider-error: {exc}"})
            await refuse(str(exc))
            return
        if call.get("answeredBy"):  # a voicemail answered (see left_on_voicemail): leave the message and hang up
            plan.first_message, plan.leave_message = plan.assistant.get("voicemailMessage"), True
        else:
            _remember(call, plan)
        await run_call(build(), plan=plan, call_id=call_id, store=store,
                       sample_rate=sample_rate or PHONE_SAMPLE_RATE,
                       transfer=transfer)

    async def media_stream(websocket: WebSocket, provider: str) -> None:
        from pipecat.runner.utils import parse_telephony_websocket

        from .bot import plivo_transport, telnyx_transport, twilio_transport

        await websocket.accept()
        try:
            transport, call_data = await asyncio.wait_for(parse_telephony_websocket(websocket), HANDSHAKE_TIMEOUT)
        except TimeoutError:
            await websocket.close(code=1008)
            return
        except ValueError:  # closed before the handshake
            return
        if provider == "twilio":
            call_id = str((call_data.get("body") or {}).get("callId") or "")
        else:
            call_id = websocket.query_params.get("callId", "")
        # Claiming moves the call out of "queued" in one step, so each call gets exactly one
        # media stream: a replayed or second connection for the same call is refused.
        call = None
        if transport == provider and call_id:
            call = store.claim("calls", call_id, "queued", {"status": "in-progress", "startedAt": now_iso()})
        if call is None:
            logger.warning("refused media stream for call {}: unknown or already connected", call_id or "?")
            await websocket.close(code=1008)
            return
        transfer = None
        # Plivo's own id for the call is the one its stream starts with.
        call_sid = (call_data.get("call_id") if provider == "plivo" else None) or call.get("phoneCallProviderId") \
            or call_data.get("call_id")
        if provider == "plivo" and settings.plivo_auth_id and settings.plivo_auth_token and call_sid:

            async def transfer(number: str) -> None:
                now = time.monotonic()
                for stale in [k for k, (_, until) in plivo_transfers.items() if until < now]:
                    plivo_transfers.pop(stale)
                if len(plivo_transfers) >= MAX_PENDING_TRANSFERS:
                    raise plivo.PlivoError("too many transfers waiting")
                token = secrets.token_urlsafe(24)
                plivo_transfers[token] = (_e164(number), now + TRANSFER_WAIT_SECONDS)
                await plivo.transfer_call(settings.plivo_auth_id, settings.plivo_auth_token, call_sid,
                                          f"{settings.public_url}/plivo/transfer/{token}")

        if provider == "twilio" and settings.twilio_account_sid and settings.twilio_auth_token and call_sid:

            async def transfer(number: str) -> None:
                twiml = twilio.dial_twiml(_e164(number))
                await twilio.redirect_call(settings.twilio_account_sid, settings.twilio_auth_token, call_sid, twiml)

        telnyx_account = telnyx_accounts.pop(call_id, ("", 0.0))[0]
        if provider == "telnyx" and settings.telnyx_api_key and telnyx_account and call.get("phoneCallProviderId"):

            async def transfer(number: str) -> None:
                await telnyx.update_call(settings.telnyx_api_key, telnyx_account, call["phoneCallProviderId"],
                                         telnyx.dial_texml(_e164(number)))

        async def hang_up(_why: str) -> None:
            await websocket.close()

        build = {"twilio": twilio_transport, "telnyx": telnyx_transport, "plivo": plivo_transport}[provider]
        await run_phone_call(call, hang_up, lambda: build(websocket, dict(call_data), settings), transfer)

    async def run_sip_call(call_id: str, session: sip.Session) -> None:
        """A SIP call that's connected, either way: it runs like any phone call, and is hung up when it ends."""
        call = store.claim("calls", call_id, "queued", {"status": "in-progress", "startedAt": now_iso()})
        if call is None:
            logger.warning("refused SIP call {}: unknown or already connected", call_id)
            await session.hang_up()
            return

        async def refuse(_why: str) -> None:
            await session.hang_up()

        try:
            await run_phone_call(call, refuse, lambda: sip.transport_for(session), session.transfer)
        finally:
            await session.hang_up()

    def sip_call_failed(call_id: str, reason: str) -> None:
        """A SIP call that never reached the assistant."""
        store.claim("calls", call_id, "queued", {"status": "ended", "endedReason": reason, "endedAt": now_iso()})

    async def run_wavoip_call(call_id: str, session: wavoip.Session) -> None:
        """A WhatsApp call that's connected, either way: it runs like any phone call, and is hung up when it ends."""
        call = store.claim("calls", call_id, "queued", {"status": "in-progress", "startedAt": now_iso()})
        if call is None:
            logger.warning("refused WhatsApp call {}: unknown or already connected", call_id)
            await session.hang_up()
            return

        async def refuse(_why: str) -> None:
            await session.hang_up()

        try:
            await run_phone_call(call, refuse, lambda: wavoip.transport_for(session), None,
                                 sample_rate=wavoip.SAMPLE_RATE)
        finally:
            await session.hang_up()

    async def answer_wavoip(number_id: str, caller: str, wavoip_id: str) -> dict[str, Any] | str:
        number = store.get("phone_numbers", number_id)
        if number is None:
            return "This number was deleted."
        return await answer_inbound(caller, str(number.get("number") or ""), wavoip_id, "wavoip")

    whatsapp = wavoip.Hub(
        lambda: store.list("phone_numbers", limit=10_000), answer=answer_wavoip, run=run_wavoip_call,
        failed=sip_call_failed, url=settings.wavoip_url,
    )
    app.state.whatsapp = whatsapp

    async def answer_wacalls(number_id: str, caller: str, wacalls_id: str) -> dict[str, Any] | str:
        number = store.get("phone_numbers", number_id)
        if number is None:
            return "This number was deleted."
        return await answer_inbound(caller, str(number.get("number") or ""), wacalls_id, "wacalls")

    wacalls_hub = wacalls.Hub(
        lambda: store.list("phone_numbers", limit=10_000), answer=answer_wacalls, run=run_wavoip_call,
        failed=sip_call_failed, url=settings.wacalls_url,
    )
    app.state.wacalls = wacalls_hub

    async def answer_sip(caller: str, called: str, sip_call_id: str) -> dict[str, Any] | str:
        return await answer_inbound(caller, called, sip_call_id, "sip")

    low, _, high = settings.sip_rtp_ports.partition("-")
    sip_server = sip.Server(
        host=settings.sip_host, port=settings.sip_port, public_ip=settings.sip_public_ip,
        rtp_ports=(int(low), int(high or low)), trunks=lambda: store.list("credentials", limit=1000),
        answer=answer_sip, run=run_sip_call, failed=sip_call_failed,
    )
    app.state.sip = sip_server

    @app.websocket("/ws/twilio")
    async def twilio_media(websocket: WebSocket) -> None:
        await media_stream(websocket, "twilio")

    @app.websocket("/ws/telnyx")
    async def telnyx_media(websocket: WebSocket) -> None:
        await media_stream(websocket, "telnyx")

    @app.websocket("/ws/plivo")
    async def plivo_media(websocket: WebSocket) -> None:
        await media_stream(websocket, "plivo")

    @app.websocket("/ws/vonage")
    async def vonage_media(websocket: WebSocket) -> None:
        """A Vonage call: the websocket its NCCO connected. The call id rides in the URL; Vonage's first message says
        the websocket is connected, and its audio is 16 kHz linear PCM."""
        from .bot import WIDEBAND_SAMPLE_RATE, vonage_transport

        await websocket.accept()
        call_id = websocket.query_params.get("callId", "")
        try:
            first = json.loads(await asyncio.wait_for(websocket.receive_text(), HANDSHAKE_TIMEOUT))
        except WebSocketDisconnect:
            return
        except (TimeoutError, ValueError, KeyError, RuntimeError):  # silence, bytes, or not JSON
            await websocket.close(code=1008)
            return
        call = None
        if isinstance(first, dict) and first.get("event") == "websocket:connected" and call_id:
            call = store.claim("calls", call_id, "queued", {"status": "in-progress", "startedAt": now_iso()})
        if call is None:
            logger.warning("refused media stream for call {}: unknown or already connected", call_id or "?")
            await websocket.close(code=1008)
            return
        uuid = call.get("phoneCallProviderId")
        credentials = (settings.vonage_application_id, settings.vonage_private_key)
        line = (store.get("phone_numbers", call.get("phoneNumberId") or "") or {}).get("number")
        moved = False
        transfer = None
        if all(credentials) and uuid and line:

            async def transfer(number: str) -> None:
                nonlocal moved
                await vonage.transfer_call(*credentials, uuid, number, line)
                moved = True  # the call lives on with someone else: it must not be hung up

        async def hang_up(_why: str) -> None:
            await websocket.close()

        try:
            await run_phone_call(call, hang_up, lambda: vonage_transport(websocket), transfer,
                                 sample_rate=WIDEBAND_SAMPLE_RATE)
        finally:
            if all(credentials) and uuid and not moved:  # closing the websocket may not end the call by itself
                try:
                    await vonage.hang_up(*credentials, uuid)
                except (vonage.VonageError, httpx.HTTPError) as exc:  # the caller is usually gone already
                    logger.debug("call {}: hanging up on Vonage: {}", call_id, exc)

    # ---- Genesys Cloud (Audio Connector, AudioHook protocol) ------------------------
    def genesys_refusal(websocket: WebSocket) -> str | None:
        """Why this connection is not Genesys with our Audio Connector credentials, or None when it is."""
        if not (settings.genesys_api_key and settings.genesys_client_secret):
            return "set GENESYS_API_KEY and GENESYS_CLIENT_SECRET (Providers > Genesys Cloud)"
        given = websocket.headers.get("x-api-key", "")
        if not hmac.compare_digest(given.encode(), settings.genesys_api_key.encode()):
            return "wrong X-API-KEY"
        target = websocket.url.path + (f"?{websocket.url.query}" if websocket.url.query else "")
        authority = urlsplit(settings.public_url).netloc or websocket.headers.get("host", "")
        return genesys.check_signature(dict(websocket.headers.items()), target, authority,
                                       api_key=settings.genesys_api_key, client_secret=settings.genesys_client_secret)

    @app.websocket("/ws/genesys")
    async def genesys_media(websocket: WebSocket) -> None:
        """A Genesys Cloud call. The Architect flow picks the assistant with an `assistantId` input variable, or
        the called number does; other input variables fill the assistant's {{variables}}. Back in Architect,
        output variables say what happened: `action` is "finished" or "transfer" (with `transferTo`)."""
        from pipecat.serializers.genesys import GenesysAudioHookSerializer

        from .bot import genesys_transport

        if problem := genesys_refusal(websocket):
            logger.warning("refused a Genesys connection: {}", problem)
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            first = await asyncio.wait_for(websocket.receive_text(), HANDSHAKE_TIMEOUT)
            opening = json.loads(first)
        except WebSocketDisconnect:
            return
        except (TimeoutError, ValueError, KeyError):  # silence, or not JSON text
            await websocket.close(code=1008)
            return
        if not isinstance(opening, dict) or opening.get("type") != "open":
            await websocket.close(code=1008)
            return
        serializer = GenesysAudioHookSerializer()
        opened = await serializer.deserialize(first)  # also keeps the session's caller and variables
        for frame in opened if isinstance(opened, list) else [opened]:  # Pipecat 1.19 answers a list, 1.18 a frame
            await websocket.send_text(json.dumps(frame.message))

        async def refuse(why: str) -> None:
            """Ends the session with an error, so the Architect flow takes its failure path."""
            logger.warning("Genesys call {} refused: {}", serializer.conversation_id, why)
            message = serializer.create_disconnect_message(reason="error", action="finished", info=why)
            await websocket.send_text(json.dumps(message))
            await websocket.close()

        participant = serializer.participant or {}
        inputs = dict(serializer.input_variables or {})
        caller, called = genesys.number(participant.get("ani")), genesys.number(participant.get("dnis"))
        if wanted := str(inputs.pop("assistantId", "") or ""):
            if store.get("assistants", wanted) is None:
                await refuse(f"assistant {wanted} not found")
                return
            number = store.find_phone_number(called) if called else None
            call: dict[str, Any] | str = store.create("calls", {
                "type": "inboundPhoneCall", "status": "queued", "assistantId": wanted,
                "phoneNumberId": (number or {}).get("id"), "customer": {"number": caller},
                "phoneCallProvider": "genesys", "phoneCallProviderId": serializer.conversation_id,
            })
        else:
            call = await answer_inbound(caller, called, serializer.conversation_id, "genesys")
        if isinstance(call, str):
            await refuse(call)
            return
        customer = dict(call.get("customer") or {})
        if participant.get("aniName"):
            customer["name"] = participant["aniName"]
        patch: dict[str, Any] = {"customer": customer, "status": "in-progress", "startedAt": now_iso()}
        if inputs:
            patch["assistantOverrides"] = overrides.combine({"variableValues": inputs}, call.get("assistantOverrides"))
        claimed = store.claim("calls", call["id"], "queued", patch)
        if claimed is None:
            await refuse("the call is already connected")
            return
        serializer.set_output_variables({"action": "finished", "callId": claimed["id"]})

        async def transfer(number: str) -> None:
            """Genesys moves the call: the Architect flow reads `action` and `transferTo` when the connector ends."""
            serializer.set_output_variables({"action": "transfer", "transferTo": number, "callId": claimed["id"]})
            message = serializer.create_disconnect_message(reason="completed",
                                                           output_variables=serializer.output_variables)
            await websocket.send_text(json.dumps(message))

        await run_phone_call(claimed, refuse, lambda: genesys_transport(websocket, serializer), transfer)

    return app
