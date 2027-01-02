"""Narrow adapter for MoviePilot standard v3.4.1+. No direct SQL, user-supplied paths or qB mutations."""

import threading
import time
from collections.abc import Mapping

import qbittorrentapi
from app.adapters.web.security.access import verify_token
from app.api.context import get_host_runtime
from app.application.directory import DirectoryHelper
from app.application.downloader import DownloaderHelper
from app.runtime.version import get_app_version
from app.sdk.queries import get_download_history, list_download_history
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict

from .control import VERSION, Actor, Control, control_routes, resolve
from .diagnostics import panel_checks, requirements
from .settings import library_mounts, panel_model, panel_options, resolve_mounts
from .source import close_client
from .stream import PRIVATE, data_routes, denied


def _downloaders():
    # get_configs() excludes disabled services. No qB connection or login is needed for the form.
    try:
        configs = DownloaderHelper().get_configs()
    except (RuntimeError, ValueError):
        return {}
    return {name: item for name, item in configs.items() if item.type == "qbittorrent"}


def _local_dirs():
    try:
        return DirectoryHelper().get_download_dirs()
    except (RuntimeError, ValueError):
        return []


def _library_mounts():
    try:
        return library_mounts(DirectoryHelper().get_local_library_dirs())
    except (RuntimeError, ValueError):
        return ()


def _previous_history(history):
    # Confirm the current receipt, then take the next lower ID on this downloader.
    # Date order is not a reliable proxy for insertion order.
    filters = {"download_hash": history.download_hash}
    sort = {"field": "id", "direction": "desc"}
    number, total, found = 1, None, False
    while True:
        page = list_download_history(filters, {"page": number, "count": 200, "sort": sort})
        if total is not None and page.total != total:
            # This is a transient query failure, not a revoked binding. The
            # ticket gate returns 503 and rechecks ownership on the next read.
            raise RuntimeError("download history changed during pagination")
        total = page.total
        for row in page.items:
            if row.id == history.id:
                found = row.downloader == history.downloader
            elif row.id < history.id:
                if not found:
                    return None
                if row.downloader == history.downloader:
                    return row
        if not page.has_next or not page.items:
            return None
        number += 1


def _service(name):
    services = [
        item for item in DownloaderHelper().iterate_module_instances() if item.name == name and item.config
    ]
    if len(services) == 1 and services[0].type == "qbittorrent":
        return services[0]
    return None


def client(instance):
    # Constructing MP's Qbittorrent itself can sync global suffix settings. Use its
    # configured endpoint with a private HTTP session instead of reconnecting it.
    key = instance._apikey
    return qbittorrentapi.Client(
        host=instance._host,
        port=instance._port,
        username=instance._username if not key else None,
        password=instance._password if not key else None,
        EXTRA_HEADERS={"Authorization": f"Bearer {key}"} if key else None,
        REQUESTS_ARGS={"timeout": (1, 2), "allow_redirects": False},
        HTTPADAPTER_ARGS={"max_retries": 0},
        FORCE_SCHEME_FROM_HOST=True,
        DISABLE_LOGGING_DEBUG_OUTPUT=True,
    )


_LOGIN = Depends(verify_token)
_MIN_MP_VERSION = SpecifierSet(">=3.4.1")


def _supported_version(raw) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        return _MIN_MP_VERSION.contains(Version(raw), prereleases=True)
    except InvalidVersion:
        return False


class PanelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    config: dict | None = None
    refresh: bool = False


class Plugin:
    plugin_name = "边下边播"
    plugin_desc = "为已适配的客户端提供 qBittorrent 单集试看接口，支持下载中播放、缺块等待和跳过小缺口。"
    plugin_icon = "https://raw.githubusercontent.com/CHANTXU64/MoviePilot-Plugins/main/icons/trialstream.png"
    plugin_version = VERSION
    plugin_author = "CHANTXU64"
    author_url = "https://github.com/CHANTXU64"
    plugin_config_prefix = "trialstream_"
    plugin_order = 50
    auth_level = 2
    _control = None
    _enabled = False
    _requested = False
    _users = None
    _saved_config = None
    _name = ""
    _probe_lock = None
    _probe_cache = None
    _probe_client = None

    def init_plugin(self, config=None):
        self.stop_service()
        config = dict(config or {})
        name = config.get("downloader")
        if not isinstance(name, str):
            name = ""
        if "mapping_mode" not in config:
            # 0.1.0 trimmed the text input before matching an instance.
            name = config["downloader"] = name.strip()
        self._name = name
        self._saved_config = config
        self._probe_lock = threading.Lock()
        self._probe_cache = None
        self._probe_client = None

        def mounts(conf):
            return resolve_mounts(config, conf, _local_dirs)

        supported = _supported_version(get_app_version()) and not self.is_clone
        enabled = config.get("enabled") is True
        self._requested = bool(supported and enabled and name)
        self._incompatibility = "unsupported" if not supported else "configuration" if enabled else "disabled"

        def connection():
            service = _service(name)
            if service and not requirements(service.config):
                return service.instance, mounts(service.config)
            return None, ()

        def binding(actor, target):
            if not self._users or Actor.from_user(self._users.get_by_id(actor.user_id)) != actor:
                raise denied(403)
            return resolve(
                actor, target, get_download_history, self.chain.download_history_repository.get_owned_tasks,
                _previous_history,
            )

        # Anonymous ticket checks and playback locks must never trigger a Web API probe.
        self._control = Control(
            lambda: self._enabled,
            name,
            connection,
            binding,
            client,
            lambda infohash: self.chain.transfer_history_repository.list_by_hash(infohash),
            library_mounts=_library_mounts,
        )
        self.get_state()

    def _probe(self, name, *, refresh=False):
        # Retain only diagnostic values, never raw Web API preferences or credentials.
        try:
            service = _service(name)
            if not service:
                return {}
            with self._probe_lock:
                cached = self._probe_cache
                if not refresh and cached and cached[0] is service.instance and time.monotonic() < cached[1]:
                    return cached[2]
                reused = self._probe_client
                if reused and reused[0] is service.instance:
                    qb = reused[1]
                else:
                    if reused:
                        close_client(reused[1])
                    qb = client(service.instance)
                    self._probe_client = (service.instance, qb)
                try:
                    raw = qb.app_preferences()
                except Exception:  # noqa: BLE001 - qB errors can contain credentials
                    close_client(qb)
                    self._probe_client = None
                    raw = None
                prefs = {}
                if isinstance(raw, Mapping) and raw:
                    prefs = {
                        key: raw.get(key)
                        for key in ("incomplete_files_ext", "temp_path_enabled", "temp_path", "save_path")
                    }
                self._probe_cache = (service.instance, time.monotonic() + (30 if prefs else 5), prefs)
                return prefs
        except Exception:  # noqa: BLE001 - MP can be rebuilding its module catalog
            return {}

    def _check(self, conf, prefs) -> bool | None:
        configured = (
            self._requested
            and conf
            and not requirements(conf)
            and resolve_mounts(self._saved_config, conf, _local_dirs)
        )
        if configured and not prefs:
            # A failed diagnostic is not revocation. Keep the last verified gate only
            # for issued tickets, which still recheck ownership, instance and mounts.
            return None
        self._enabled = bool(configured)
        return self._enabled

    def _state(self) -> bool | None:
        if not self._requested:
            return False
        conf = _downloaders().get(self._name)
        prefs = self._probe(self._name) if conf and not requirements(conf) else {}
        return self._check(conf, prefs)

    def get_state(self):
        return self._state() is True

    def _superuser(self, request: Request, token):
        # Use a short-lived user session instead of Depends(get_current_active_superuser),
        # which holds a sync DB pool connection open across qB HTTP, demux and file I/O.
        if token.agent_authorization_id or token.sub is None:
            raise denied(403)
        users = get_host_runtime(request).authentication.standalone_user()
        user = users.get_by_id(token.sub)
        if not user or not user.is_active:
            raise HTTPException(
                status_code=401,
                detail="用户不存在或已禁用",
                headers={**PRIVATE, "WWW-Authenticate": "Bearer"},
            )
        if not user.is_superuser:
            raise denied(403)
        return users, user

    def _current(self, request: Request, token=_LOGIN):
        # verify_token also accepts static API credentials. Require a real bearer
        # header and a direct authentication token for this exact local account.
        headers = request.headers.getlist("authorization")
        if (
            len(headers) != 1
            or not headers[0].lower().startswith("bearer ")
            or not headers[0][7:].strip()
            or token.purpose != "authentication"
            or token.agent_authorization_id
            or token.sub is None
        ):
            raise denied(403)
        users, user = self._superuser(request, token)
        if user.id != token.sub:
            raise denied(403)
        actor = Actor.from_user(user)
        if self._state() is None:
            raise denied(503)
        self._users = users
        return actor

    def get_api(self):
        if self._control is None:
            self.init_plugin()
        return [
            *control_routes(self._control, self._current, self._incompatibility),
            *data_routes(self._control.tickets),
            {"path": "/check", "endpoint": self._panel, "methods": ["POST"], "auth": "bear"},
        ]

    @staticmethod
    def get_render_mode():
        return "vue", "ui"

    def get_form(self):
        return None, panel_model(_downloaders(), self._saved_config or {})

    def get_page(self):
        # MP loads the same Vue component for Page and Config. No second Vuetify screen.
        return []

    def _panel(self, body: PanelRequest, request: Request, token=_LOGIN):
        self._superuser(request, token)
        downloaders = _downloaders()
        saved = self._saved_config or {}
        model = panel_model(downloaders, saved if body.config is None else body.config)
        name = model["downloader"]
        conf = downloaders.get(name)
        # Only an enabled, server-configured qB can be checked. Never connect to a submitted host.
        prefs = self._probe(name, refresh=body.refresh) if conf else {}
        recent = []
        active = False
        if name == self._name:
            active = self._check(conf, prefs) is True
            if self._control and self._requested:
                recent = self._control.recent_scheduling()

        directories = None

        def local_dirs():
            nonlocal directories
            if directories is None:
                directories = _local_dirs()
            return directories

        mounts = resolve_mounts(model, conf, local_dirs)
        data = {
            "model": model,
            "active": active,
            **panel_options(downloaders, model, local_dirs),
            **panel_checks(name, downloaders, mounts, prefs, recent),
        }
        return JSONResponse(data, headers=PRIVATE)

    def stop_service(self):
        self._requested = False
        self._enabled = False
        lock = self._probe_lock
        if lock is not None:
            with lock:
                self._probe_cache = None
                reused, self._probe_client = self._probe_client, None
            if reused:
                close_client(reused[1])
        else:
            self._probe_cache = None
            reused, self._probe_client = self._probe_client, None
            if reused:
                close_client(reused[1])
        if self._control is not None:
            self._control.close()
        self._users = None
