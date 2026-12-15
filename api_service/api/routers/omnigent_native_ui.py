"""Serve the native Omnigent web app through MoonMind-scoped routes.

MoonLadderStudios/MoonMind#3638 (design source #3628; depends on #3633 opaque
``chat_binding_id`` persistence + resolution and #3634 the binding-scoped
HTTP/SSE API facade). This router serves the provider-maintained native Omnigent
web application as the Workflow Chat UI at the server-owned, binding-scoped
route (``docs/UI/WorkflowChatPanel.md`` §4, ``docs/Omnigent/OmnigentBridge.md``
§4.2, §6 ``workflowChat``):

```text
GET /omnigent-ui/workflow-chat/{chatBindingId}[?embedded=1]
GET /omnigent-ui/workflow-chat/{chatBindingId}/{ui_path:path}
```

It is not a copy of the native React app and not an open reverse proxy: the
browser loads the stock native UI assets and every application request
exclusively through this MoonMind-scoped route, which serves the bundled stock
UI (or proxies the upstream server in a source-only checkout), with a browser-safe
binding-scoped bootstrap injected, and never lets the browser connect directly
to the upstream Omnigent server.

Every request (embedded or full-page) independently authenticates the MoonMind
caller, resolves and authorizes the durable ``chatBindingId`` binding, gates on
the native-UI enable controls, strips MoonMind credentials before
forwarding upstream, injects only the server-side upstream credential, and
applies the embedded vs full-page security-header policy. The runtime-neutral
mechanics live in :mod:`moonmind.omnigent.native_ui`.
"""

from __future__ import annotations

import html
import logging
import mimetypes
import posixpath
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from api_service.api.routers.omnigent_bridge import (
    _effective_capabilities,
    _facade_liveness_state,
    _get_bridge_store,
    _get_execution_service,
    _require_bridge_enabled,
    _resolve_and_authorize_chat_binding,
)
from api_service.api.workflow_chat_access import get_workflow_chat_access
from moonmind.omnigent.bridge_config import OmnigentBridgeConfig
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.omnigent.machine_client import OmnigentMachineToken
from moonmind.omnigent.native_ui import (
    CODE_NATIVE_CHAT_UNAVAILABLE,
    NATIVE_UI_MOUNT_PREFIX,
    build_chat_bootstrap,
    is_document_request,
    is_valid_chat_binding_id,
    native_ui_security_headers,
    native_ui_unavailable_reason,
    presentation_mode_from_query,
    render_native_ui_document,
    scoped_ui_base,
    upstream_path_for,
)
from moonmind.omnigent.settings import (
    resolved_api_token,
    resolved_native_ui_serving_enabled,
    resolved_server_url,
)
from moonmind.omnigent.workflow_chat_facade import WorkflowChatFacadeError, is_read_only
from moonmind.security.operator_admission import OperatorAdmission

logger = logging.getLogger(__name__)

# The bridge store dependency is reused verbatim so a test overriding
# ``_get_bridge_store`` on the app also overrides it for this router.
_get_bridge_store_dep = _get_bridge_store

# The native UI is served under this fixed, server-owned mount prefix. It is the
# router prefix used when the app includes this router (mirrors
# ``WORKFLOW_CHAT_BINDINGS_MOUNT_PATH`` in ``omnigent_bridge``).
NATIVE_UI_MOUNT_PATH = NATIVE_UI_MOUNT_PREFIX

native_ui_router = APIRouter(tags=["Omnigent Native UI"])

# The maximum single upstream asset MoonMind proxies through the scoped route.
_NATIVE_UI_MAX_ASSET_BYTES = 25 * 1024 * 1024
_NATIVE_UI_UPSTREAM_TIMEOUT = httpx.Timeout(30.0)
_NATIVE_UI_ASSET_ROOT = (
    Path(__file__).resolve().parents[3] / "omnigent/omnigent/server/static/web-ui"
)


class NativeUiUpstreamError(RuntimeError):
    """The upstream native UI/server could not be reached or served."""


class NativeUiUpstreamResponse:
    """A minimal, browser-safe view of one upstream asset/document response."""

    __slots__ = ("status_code", "content", "media_type", "location")

    def __init__(
        self,
        *,
        status_code: int,
        content: bytes,
        media_type: str,
        location: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.media_type = media_type
        self.location = location

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and bool(self.location)


class NativeUiUpstream:
    """Read bundled native assets, or fetch them from the Omnigent server.

    The browser never talks to the upstream server: MoonMind fetches assets with
    the server-side credential and forwards no browser/MoonMind headers upstream
    (``stripMoonMindCredentialsUpstream``/``injectUpstreamCredentialsServerSide``,
    OmnigentBridge.md §6). Redirects are surfaced (not auto-followed) so the
    router can keep them inside the scoped route.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | OmnigentMachineToken = "",
        transport: httpx.AsyncBaseTransport | None = None,
        asset_root: Path | None = None,
    ) -> None:
        self._base = str(base_url).rstrip("/")
        self._api_token = api_token
        self._transport = transport
        self._asset_root = asset_root.resolve() if asset_root is not None else None

    def _fetch_bundled(self, path: str) -> NativeUiUpstreamResponse:
        assert self._asset_root is not None
        relative = unquote(urlsplit(path).path).lstrip("/") or "index.html"
        try:
            asset = (self._asset_root / relative).resolve()
            if not asset.is_relative_to(self._asset_root) or not asset.is_file():
                return NativeUiUpstreamResponse(
                    status_code=404, content=b"", media_type="text/plain"
                )
            with asset.open("rb") as stream:
                content = stream.read(_NATIVE_UI_MAX_ASSET_BYTES + 1)
        except (OSError, ValueError) as exc:
            raise NativeUiUpstreamError(
                "Bundled native UI asset could not be read."
            ) from exc
        if len(content) > _NATIVE_UI_MAX_ASSET_BYTES:
            raise NativeUiUpstreamError("Native UI asset exceeds the limit.")
        return NativeUiUpstreamResponse(
            status_code=200,
            content=content,
            media_type=mimetypes.guess_type(asset.name)[0]
            or "application/octet-stream",
        )

    def _headers(self) -> dict[str, str]:
        # Only the server-side upstream credential is injected; no browser or
        # MoonMind header is forwarded (credential separation, issue §5).
        headers = {"Accept": "*/*"}
        if self._api_token and isinstance(self._api_token, str):
            headers["Authorization"] = f"Bearer {self._api_token}"
        return headers

    async def fetch(self, path: str) -> NativeUiUpstreamResponse:
        if self._asset_root is not None:
            return self._fetch_bundled(path)
        if not self._base:
            raise NativeUiUpstreamError(
                "Upstream Omnigent server URL is not configured."
            )
        url = f"{self._base}{path}"
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                auth=None if isinstance(self._api_token, str) else self._api_token,
                timeout=_NATIVE_UI_UPSTREAM_TIMEOUT,
                follow_redirects=False,
            ) as client:
                # Stream the (decoded) body and abort as soon as the cumulative
                # decoded size exceeds the limit, so a very large or highly
                # compressed upstream response cannot buffer unbounded bytes into
                # API-service memory before the length check runs.
                async with client.stream(
                    "GET", url, headers=self._headers()
                ) as response:
                    location = response.headers.get("location")
                    media_type = (
                        response.headers.get("content-type", "application/octet-stream")
                        .split(";")[0]
                        .strip()
                        or "application/octet-stream"
                    )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > _NATIVE_UI_MAX_ASSET_BYTES:
                            raise NativeUiUpstreamError(
                                "Upstream native UI asset exceeds the limit."
                            )
                        chunks.append(chunk)
                    content = b"".join(chunks)
        except httpx.HTTPError as exc:  # noqa: BLE001 - one bounded failure surface
            raise NativeUiUpstreamError(str(exc)) from exc
        return NativeUiUpstreamResponse(
            status_code=response.status_code,
            content=content,
            media_type=media_type,
            location=location,
        )


def get_native_ui_upstream(
    _config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
) -> NativeUiUpstream:
    """Use the image's native UI bundle, or the server for an unbuilt checkout."""

    return NativeUiUpstream(
        base_url=resolved_server_url(),
        api_token=resolved_api_token(),
        asset_root=(
            _NATIVE_UI_ASSET_ROOT
            if (_NATIVE_UI_ASSET_ROOT / "index.html").is_file()
            else None
        ),
    )


def _native_chat_unavailable(
    *, mode: str, is_document: bool, reason: str, status_code: int = 503
) -> Response:
    """Return an actionable native-chat-unavailable response, safe to expose.

    Fails with a stable, non-topology-revealing state rather than partially
    bypassing the scoped facade (issue #3638 requirement 6). Documents get a
    minimal branded HTML page the embedding shell can present; asset requests get
    a stable JSON error.
    """

    headers = native_ui_security_headers(mode=mode, is_document=is_document)
    if is_document:
        # ``reason`` is server-generated, but escape it for the HTML context so
        # a future caller-supplied value can never break out of the element.
        safe_reason = html.escape(reason, quote=True)
        body = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<title>Workflow Chat unavailable</title></head><body>"
            '<main role="main"><h1>Workflow chat is unavailable</h1>'
            "<p>The native Omnigent chat could not be served for this workflow.</p>"
            f'<p data-reason="{safe_reason}">Reason: {safe_reason}</p></body></html>'
        )
        return HTMLResponse(content=body, status_code=status_code, headers=headers)
    return JSONResponse(
        content={"detail": {"code": CODE_NATIVE_CHAT_UNAVAILABLE, "reason": reason}},
        status_code=status_code,
        headers=headers,
    )


def _browser_canonical_path(path: str) -> str:
    """Percent-decode a redirect path the way a browser resolves it.

    ``urlsplit``/``posixpath.normpath`` do not decode percent-encoded dot
    segments, but browsers treat ``/%2e%2e/`` as traversal when following a
    ``Location``. Decoding (repeatedly, to also catch double-encoded
    ``%252e``) before the prefix check keeps the allowlist decision aligned
    with what the browser will actually navigate to. Only the path is
    decoded; query and fragment cannot move the navigation off-path.
    """

    decoded = str(path or "")
    for _ in range(4):
        recoded = unquote(decoded)
        if recoded == decoded:
            break
        decoded = recoded
    return decoded


def _rewrite_upstream_location(location: str, *, scoped_base: str) -> str:
    """Keep an upstream redirect inside the binding-scoped route.

    A root-absolute upstream ``Location`` is re-based onto the scoped route and an
    absolute upstream URL collapses to the scoped root, so a redirect can never
    escape to an unscoped upstream session route or reveal upstream topology
    (issue #3638 requirement 5).

    Relative redirects (including ones with ``..`` parent segments such as
    ``../../../../api/executions``) are resolved against the scoped base and then
    normalized; if the normalized target would walk above the binding mount — a
    path the browser would otherwise collapse outside the scoped route — the
    rewrite fails closed to the scoped root instead of emitting the escaping
    segments verbatim.

    Percent-encoded dot segments (``/%2e%2e/``) are browser-canonicalized
    before the prefix check: ``urlsplit`` leaves them encoded while browsers
    decode them into traversal, so an encoded escape would otherwise pass the
    allowlist and resolve outside the binding-scoped route.
    """

    base = scoped_base.rstrip("/")
    target = str(location or "").strip()
    if not target:
        return base + "/"
    split = urlsplit(target)
    suffix = ""
    if split.query:
        suffix += "?" + split.query
    if split.fragment:
        suffix += "#" + split.fragment
    if split.scheme or split.netloc:
        # Absolute (possibly upstream-host) URL: keep only the path, scoped.
        raw = split.path or "/"
        combined = base + (raw if raw.startswith("/") else "/" + raw)
    elif split.path.startswith("/"):
        # Root-absolute upstream path re-based onto the scoped route.
        combined = base + split.path
    else:
        # Relative redirect: resolve against the scoped base so parent segments
        # cannot walk above the binding mount.
        combined = f"{base}/{split.path}"
    normalized = posixpath.normpath(_browser_canonical_path(combined))
    if normalized != base and not normalized.startswith(base + "/"):
        # Traversal escaped the binding mount: never emit an out-of-scope
        # Location the browser would normalize to an arbitrary same-origin path.
        return base + "/"
    return normalized + suffix


def _is_safe_scoped_redirect(target: str, *, scoped_base: str) -> bool:
    """Return whether a rewritten redirect target is a safe same-origin scoped path.

    Allowlist check applied at the redirect sink: no scheme/host, and the path
    stays exactly on (or under) the binding-scoped base. Upstream ``Location``
    values are untrusted, and the scoped base embeds the caller-supplied
    binding id, so the sink re-validates instead of trusting the rewrite alone.
    The path is browser-canonicalized first so percent-encoded traversal that
    survived the rewrite still fails closed here.
    """

    base = scoped_base.rstrip("/")
    split = urlsplit(str(target or ""))
    if split.scheme or split.netloc:
        return False
    # Browser-canonicalize and normalize before the prefix check: a decoded
    # `/..` still literally starts with the base prefix, so compare the same
    # normalized form the rewrite layer emits.
    path = posixpath.normpath(_browser_canonical_path(split.path or ""))
    return path == base or path == base + "/" or path.startswith(base + "/")


async def _serve_native_ui(
    *,
    chat_binding_id: str,
    ui_path: str,
    embedded: Any,
    config: OmnigentBridgeConfig,
    user: OperatorAdmission,
    service: Any,
    store: OmnigentBridgeSessionStore,
    upstream: NativeUiUpstream,
) -> Response:
    mode = presentation_mode_from_query(embedded)
    document = is_document_request(ui_path)

    # 0. Reject malformed binding ids before any store lookup, redirect, or
    #    HTML rendering reflects them. Server-generated ids are
    #    ``chatb_`` + urlsafe-base64; anything else fails closed as unknown.
    if not is_valid_chat_binding_id(chat_binding_id):
        return _native_chat_unavailable(
            mode=mode,
            is_document=document,
            reason="binding_unknown_or_unauthorized",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    # 1. Authorize the caller against the durable binding before anything else,
    #    so an unauthorized caller cannot even probe whether assets exist.
    try:
        row = await _resolve_and_authorize_chat_binding(
            chat_binding_id=chat_binding_id,
            operation="serve_native_ui",
            user=user,
            service=service,
            store=store,
        )
    except WorkflowChatFacadeError:
        # Non-enumerating: unknown binding and unauthorized caller collapse to
        # one unavailable state (never reveals whether a binding exists).
        return _native_chat_unavailable(
            mode=mode,
            is_document=document,
            reason="binding_unknown_or_unauthorized",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    # 2. Gate on the explicit enable controls. Compatibility is enforced by the
    # scoped route map and bootstrap contract, not by the server build identity.
    reason = native_ui_unavailable_reason(
        omnigent_enabled=bool(config.enabled),
        serving_enabled=resolved_native_ui_serving_enabled(),
    )
    if reason is not None:
        return _native_chat_unavailable(mode=mode, is_document=document, reason=reason)

    # 3. Read the bundled asset or proxy the server's SPA document/asset.
    scoped_base = scoped_ui_base(chat_binding_id)
    try:
        response = await upstream.fetch(upstream_path_for(ui_path))
    except NativeUiUpstreamError:
        logger.info(
            "omnigent.native_ui upstream unavailable binding=%s document=%s",
            chat_binding_id,
            document,
        )
        return _native_chat_unavailable(
            mode=mode, is_document=document, reason="native_ui_upstream_unavailable"
        )

    headers = native_ui_security_headers(mode=mode, is_document=document)

    if response.is_redirect and response.location is not None:
        rewritten = _rewrite_upstream_location(
            response.location, scoped_base=scoped_base
        )
        # Sink-side allowlist: only emit a same-origin path that stays on the
        # binding-scoped base. Anything else fails closed to the scoped root
        # so an upstream Location can never become an open redirect.
        if not _is_safe_scoped_redirect(rewritten, scoped_base=scoped_base):
            rewritten = scoped_base.rstrip("/") + "/"
        target = urlsplit(rewritten)
        if target.scheme or target.netloc or "\\" in rewritten:
            return _native_chat_unavailable(
                mode=mode, is_document=document, reason="native_ui_upstream_unavailable"
            )
        return RedirectResponse(
            # Construct a root-relative URL with exactly one leading slash.
            # The checks above retain binding scope and reject backslashes.
            url="/" + rewritten.lstrip("/"),
            status_code=response.status_code,
            headers=headers,
        )

    if not document:
        # Hashed static asset: proxy bytes unchanged under the scoped route.
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type=response.media_type,
            headers=headers,
        )

    if response.status_code >= 400:
        return _native_chat_unavailable(
            mode=mode, is_document=True, reason="native_ui_upstream_unavailable"
        )

    # 4. SPA document: inject the browser-safe binding-scoped bootstrap and scope
    #    the asset URLs so every subsequent request stays on the MoonMind origin.
    session_status = str(getattr(row, "status", "") or "")
    capability_set = await _effective_capabilities(row, user)
    bootstrap = build_chat_bootstrap(
        chat_binding_id=chat_binding_id,
        mode=mode,
        read_only=is_read_only(session_status),
        capabilities=capability_set.capabilities,
        state=_facade_liveness_state(row),
        capability_schema_version=capability_set.schema_version,
        capability_authority_digest=capability_set.authority_digest,
        disabled_reasons=capability_set.disabled_reasons,
    )
    rendered = render_native_ui_document(
        response.content.decode("utf-8", "replace"),
        bootstrap=bootstrap,
        scoped_base=scoped_base,
    )
    return HTMLResponse(content=rendered, status_code=200, headers=headers)


@native_ui_router.get(
    "/{chat_binding_id}",
    include_in_schema=False,
    operation_id="serve_native_workflow_chat_ui_root",
)
async def serve_native_workflow_chat_ui_root(
    chat_binding_id: str,
    embedded: str | None = Query(default=None),
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_workflow_chat_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store_dep),
    upstream: NativeUiUpstream = Depends(get_native_ui_upstream),
) -> Response:
    """Serve the native Omnigent SPA document for a binding (root route)."""

    return await _serve_native_ui(
        chat_binding_id=chat_binding_id,
        ui_path="",
        embedded=embedded,
        config=config,
        user=user,
        service=service,
        store=store,
        upstream=upstream,
    )


@native_ui_router.get(
    "/{chat_binding_id}/{ui_path:path}",
    include_in_schema=False,
    operation_id="serve_native_workflow_chat_ui_asset",
)
async def serve_native_workflow_chat_ui_asset(
    chat_binding_id: str,
    ui_path: str,
    embedded: str | None = Query(default=None),
    config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    user: OperatorAdmission = Depends(get_workflow_chat_access),
    service: Any = Depends(_get_execution_service),
    store: OmnigentBridgeSessionStore = Depends(_get_bridge_store_dep),
    upstream: NativeUiUpstream = Depends(get_native_ui_upstream),
) -> Response:
    """Serve a scoped native UI asset or an SPA deep-link/refresh document."""

    return await _serve_native_ui(
        chat_binding_id=chat_binding_id,
        ui_path=ui_path,
        embedded=embedded,
        config=config,
        user=user,
        service=service,
        store=store,
        upstream=upstream,
    )


__all__ = [
    "NATIVE_UI_MOUNT_PATH",
    "NativeUiUpstream",
    "NativeUiUpstreamError",
    "NativeUiUpstreamResponse",
    "get_native_ui_upstream",
    "native_ui_router",
]
