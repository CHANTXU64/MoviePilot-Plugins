"""Narrow adapter for MoviePilot standard v3.4.1. No direct SQL, user-supplied paths or qB mutations."""

import qbittorrentapi
from app.adapters.web.security.access import verify_token
from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_superuser
from app.application.directory import DirectoryHelper
from app.application.downloader import DownloaderHelper
from app.runtime.version import get_app_version
from app.sdk.queries import get_download_history
from fastapi import Depends, Request

from .control import Actor, Control, control_routes, resolve
from .settings import mode_for, resolve_mounts, settings_form
from .stream import data_routes, denied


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


_ADMIN = Depends(get_current_active_superuser)
_LOGIN = Depends(verify_token)


class Plugin:
    plugin_name = "边下边播"
    plugin_desc = "为已适配的客户端提供 qBittorrent 单集试看接口，支持下载中播放、缺块等待和跳过小缺口。"
    plugin_icon = ""
    plugin_version = "0.1.2"
    plugin_author = "CHANTXU64"
    author_url = "https://github.com/CHANTXU64"
    plugin_config_prefix = "trialstream_"
    plugin_order = 50
    auth_level = 2
    _control = None
    _enabled = False
    _users = None
    _mode = "auto"
    _name = ""

    def init_plugin(self, config=None):
        self.stop_service()
        config = dict(config or {})
        name = config.get("downloader")
        if not isinstance(name, str):
            name = ""
        if "mapping_mode" not in config:
            # 0.1.0 trimmed the text input before matching an instance.
            name = config["downloader"] = name.strip()
        self._name, self._mode = name, mode_for(config)

        def mounts(conf):
            return resolve_mounts(config, conf, _local_dirs)

        self._enabled = bool(
            config.get("enabled") is True
            and name
            and get_app_version() == "v3.4.1"
            and not self.is_clone
            and mounts(_downloaders().get(name))
        )

        def connection():
            services = [
                item
                for item in DownloaderHelper().iterate_module_instances()
                if item.name == name and item.config
            ]
            if len(services) == 1 and services[0].type == "qbittorrent":
                return services[0].instance, mounts(services[0].config)
            return None, ()

        def binding(actor, target):
            if not self._users or Actor.from_user(self._users.get_by_id(actor.user_id)) != actor:
                raise denied(403)
            return resolve(
                actor, target, get_download_history, self.chain.download_history_repository.get_owned_tasks
            )

        self._control = Control(self.get_state, name, connection, binding, client)

    def get_state(self):
        return self._enabled

    def _current(self, request: Request, user=_ADMIN, token=_LOGIN):
        # verify_token also accepts static API credentials. Require a real bearer
        # header and a direct authentication token for this exact local account.
        headers = request.headers.getlist("authorization")
        if (
            len(headers) != 1
            or not headers[0].lower().startswith("bearer ")
            or not headers[0][7:].strip()
            or token.purpose != "authentication"
            or token.agent_authorization_id
            or token.sub != user.id
        ):
            raise denied(403)
        actor = Actor.from_user(user)
        self._users = get_host_runtime(request).authentication.standalone_user()
        return actor

    def get_api(self):
        if self._control is None:
            self.init_plugin()
        return control_routes(self._control, self._current) + data_routes(self._control.tickets)

    def get_form(self):
        downloaders = _downloaders()
        # Only get the directory catalog once, and only for downloaders without explicit mappings.
        directories = None

        def local_dirs():
            nonlocal directories
            if directories is None:
                directories = _local_dirs()
            return directories

        return settings_form(downloaders, local_dirs, self._mode, self._name)

    def get_page(self):
        return None

    def stop_service(self):
        self._enabled = False
        if self._control is not None:
            self._control.close()
        self._users = None
