"""Narrow adapter for MoviePilot standard v3.4.1. No direct SQL, user-supplied paths or qB mutations."""

from pathlib import Path, PurePosixPath

import qbittorrentapi
from app.adapters.web.security.access import verify_token
from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_superuser
from app.application.downloader import DownloaderHelper
from app.runtime.version import get_app_version
from app.sdk.queries import get_download_history
from fastapi import Depends, Request

from .control import Actor, Control, control_routes, resolve
from .source import Mount
from .stream import data_routes, denied


def parse_mounts(text):
    result = []
    for line in text.splitlines():
        if not line.strip():
            continue
        pair = line.split("=>")
        if len(pair) != 2:
            return ()
        remote, local = PurePosixPath(pair[0].strip()), Path(pair[1].strip())
        if (
            not remote.is_absolute()
            or not local.is_absolute()
            or len(remote.parts) < 2
            or len(local.parts) < 2
            or ".." in remote.parts
            or ".." in local.parts
            or any(remote.is_relative_to(m.remote) or m.remote.is_relative_to(remote) for m in result)
        ):
            return ()
        result.append(Mount(remote, local))
    return tuple(result)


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
    plugin_name = "TV 边下边播"
    plugin_desc = "仅允许管理员本人试看新建的单文件 qB 任务。"
    plugin_icon = ""
    plugin_version = "0.1.0"
    plugin_author = "MoviePilot-TV"
    author_url = ""
    plugin_config_prefix = "trialstream_"
    plugin_order = 50
    auth_level = 2
    _control = None
    _enabled = False
    _users = None

    def init_plugin(self, config=None):
        self.stop_service()
        config = config or {}
        name = (config.get("downloader") or "").strip()
        mounts = parse_mounts(config.get("mounts") or "")
        self._enabled = bool(
            config.get("enabled") is True
            and mounts
            and name
            and get_app_version() == "v3.4.1"
            and not self.is_clone
        )

        def instance():
            services = [
                item
                for item in DownloaderHelper().iterate_module_instances()
                if item.name == name and item.config
            ]
            if len(services) == 1 and services[0].type == "qbittorrent":
                return services[0].instance
            return None

        def binding(actor, target):
            if not self._users or Actor.from_user(self._users.get_by_id(actor.user_id)) != actor:
                raise denied(403)
            return resolve(
                actor, target, get_download_history, self.chain.download_history_repository.get_owned_tasks
            )

        self._control = Control(self.get_state, name, mounts, binding, instance, client)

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
        fields = [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用 TV 边下边播"}},
            {"component": "VTextField", "props": {"model": "downloader", "label": "qB 下载器名称"}},
            {
                "component": "VTextarea",
                "props": {
                    "model": "mounts",
                    "label": "目录映射，每行 qB 目录 => MP 只读目录",
                    "placeholder": "/downloads => /mnt/downloads",
                },
            },
        ]
        return [{"component": "VForm", "content": fields}], {"enabled": False, "downloader": "", "mounts": ""}

    def get_page(self):
        return None

    def stop_service(self):
        self._enabled = False
        if self._control is not None:
            self._control.close()
        self._users = None
