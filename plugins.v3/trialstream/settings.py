"""Project MoviePilot downloader settings into a local-only, server-validated directory list."""

import json
from pathlib import Path, PurePosixPath

from .source import Mount


def _absolute(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value.startswith("/") or value.startswith("//") or "\0" in value or "\\" in value:
        return None
    path = PurePosixPath(value)
    return path if ".." not in path.parts else None


def _local(value):
    if not isinstance(value, str):
        return None
    path = _absolute(value.strip().removeprefix("local:"))
    return Path(path) if path and len(path.parts) > 1 else None


def library_mounts(directories):
    """Only MP's registered local library roots can supply a moved edge."""
    return tuple(
        Mount(PurePosixPath(path), path)
        for item in directories
        if item.library_storage == "local" and (path := _local(item.library_path))
    )


def parse_mounts(text):
    """Keep the original manual syntax and reject ambiguous roots."""
    result = []
    if not isinstance(text, str):
        return ()
    for line in text.splitlines():
        if not line.strip():
            continue
        pair = line.split("=>")
        if len(pair) != 2:
            return ()
        remote, local = _absolute(pair[0]), _local(pair[1])
        if (
            not remote
            or len(remote.parts) < 2
            or not local
            or any(remote.is_relative_to(m.remote) or m.remote.is_relative_to(remote) for m in result)
        ):
            return ()
        result.append(Mount(remote, local))
    return tuple(result)


def _local_downloads(local_dirs):
    for directory in local_dirs():
        if (directory.storage or "local") == "local":
            path = _local(directory.download_path)
            if path:
                yield Mount(PurePosixPath(path), path)


def mp_mounts(conf, local_dirs):
    """MP stores (storage, downloader). Explicit qB prefixes take precedence."""
    rows = conf.path_mapping
    if not rows:
        return tuple(dict.fromkeys(_local_downloads(local_dirs)))

    # MP uses the first matching prefix. An unsupported or conflicting rule inside
    # a broader root must not let that root silently grant access to another tree.
    rules = []
    for storage, download in rows:
        remote = _absolute(download)
        if not remote:
            continue
        rules.append((remote, _local(storage)))
    result = []
    for remote, local in rules:
        if not local or len(remote.parts) < 2:
            continue
        for other, target in rules:
            if other.is_relative_to(remote):
                if local / other.relative_to(remote) != target:
                    break
            elif remote.is_relative_to(other) and (not target or target / remote.relative_to(other) != local):
                break
        else:
            result.append(Mount(remote, local))
    # Existing tasks can already use the MP-side path. Only add a same-path
    # root if MP registered it for local downloads under a verified mapping.
    # Never guess the whole destination tree or mask an explicit qB rule.
    if result and len(rules) == len(rows):
        targets = {mount.local for mount in result}
        for same in _local_downloads(local_dirs):
            if not any(same.local.is_relative_to(root) for root in targets):
                continue
            if any(same.remote.is_relative_to(r) or r.is_relative_to(same.remote) for r, _ in rules):
                continue
            result.append(same)
    return tuple(dict.fromkeys(result))


def mode_for(config):
    if "mapping_mode" in config:
        return config["mapping_mode"]
    # 0.1.0 saved literal rules without a mode. Upgrading cannot expand these grants.
    return "manual" if "mounts" in config else "auto"


def selection_key(name):
    # Distinct form fields keep selections scoped to a downloader even when switching back and forth.
    return "paths_" + name.encode("utf-8").hex()


def option_id(mount):
    return json.dumps([str(mount.remote), str(mount.local)], ensure_ascii=False, separators=(",", ":"))


def resolve_mounts(config, conf, local_dirs):
    mode = mode_for(config)
    if not conf or conf.name != config.get("downloader") or not conf.enabled or conf.type != "qbittorrent":
        return ()
    if mode == "manual":
        return parse_mounts(config.get("mounts"))
    if mode not in ("auto", "select"):
        return ()
    mounts = mp_mounts(conf, local_dirs)
    if mode == "select":
        selected = config.get(selection_key(conf.name))
        if not isinstance(selected, list) or not selected or not all(isinstance(s, str) for s in selected):
            return ()
        # Rebuild from current server choices. Never use saved strings as file paths.
        by_id = {option_id(m): m for m in mounts}
        if not set(selected).issubset(by_id):
            return ()
        mounts = tuple(m for key, m in by_id.items() if key in selected)
    # Equivalent nested roots can be individually selected. In auto mode expose
    # just the parent so each request has exactly one matching root.
    return tuple(m for m in mounts if not any(root.remote in m.remote.parents for root in mounts))


def panel_model(downloaders, config):
    """Only plugin-owned fields may round-trip through the editor and MP's save API."""
    default = next(iter(downloaders)) if len(downloaders) == 1 else ""
    name = config.get("downloader") or default
    mode = mode_for(config)
    model = {
        "enabled": config.get("enabled") is True,
        "downloader": name if isinstance(name, str) else "",
        "mapping_mode": mode if mode in ("auto", "select", "manual") else "manual",
        "mounts": config.get("mounts") if isinstance(config.get("mounts"), str) else "",
    }
    # Preserve explicit selections even while a service is disabled or renamed.
    for key, value in config.items():
        if (
            key.startswith("paths_")
            and isinstance(value, list)
            and all(isinstance(item, str) for item in value)
        ):
            model[key] = value
    return model


def panel_options(downloaders, model, local_dirs):
    """Use the same directory catalog as the reader, including when previewing unsaved changes."""
    conf = downloaders.get(model["downloader"])
    mounts = mp_mounts(conf, local_dirs) if conf else ()
    return {
        "downloaders": [
            {"title": name + ("（默认）" if item.default else ""), "value": name}
            for name, item in downloaders.items()
        ],
        "selection_key": selection_key(conf.name) if conf else "",
        "paths": [{"title": f"{m.remote} → {m.local}", "value": option_id(m)} for m in mounts],
        "same_path": bool(conf and not conf.path_mapping),
    }
