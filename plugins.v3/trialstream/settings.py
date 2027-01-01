"""Project MoviePilot downloader settings into a local-only, server-validated directory list."""

import json
from pathlib import Path, PurePosixPath

from .diagnostics import form_check, requirements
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


def mp_mounts(conf, local_dirs):
    """MP stores (storage, downloader). Never turn an unsupported mapping into an identity mapping."""
    rows = conf.path_mapping
    if not rows:
        # Only trust roots explicitly listed under MP's local download directories.
        paths = [_local(d.download_path) for d in local_dirs() if (d.storage or "local") == "local"]
        return tuple(dict.fromkeys(Mount(PurePosixPath(p), p) for p in paths if p))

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


def settings_form(downloaders, local_dirs, mode, previous, probes=None):
    names = list(downloaders)
    default = names[0] if len(names) == 1 else ""
    model = {"enabled": False, "downloader": default, "mapping_mode": mode, "mounts": ""}
    probes = probes or {}
    catalog = {name: mp_mounts(conf, local_dirs) for name, conf in downloaders.items()}
    # MP overlays the stored enabled value on the model. When prerequisites fail,
    # show an unchecked, disabled switch even for a formerly enabled installation.
    choices = []
    for name, conf in downloaders.items():
        if requirements(conf, probes.get(name)):
            continue
        key = selection_key(name)
        modes = ["(mapping_mode === 'manual' && typeof mounts === 'string' && mounts.includes('=>'))"]
        if catalog[name]:
            modes.extend(["mapping_mode === 'auto'", f"(mapping_mode === 'select' && {key}?.length > 0)"])
        choices.append(f"(downloader === {json.dumps(name)} && ({' || '.join(modes)}))")
    allowed = "(" + " || ".join(choices or ["false"]) + ")"
    fields = [
        {"component": "VSwitch", "props": {"model": "enabled", "label": "启用边下边播", "show": allowed}},
        {"component": "VSwitch", "props": {"disabled": True, "label": "启用边下边播", "show": "!" + allowed}},
        {
            "component": "VSelect",
            "props": {
                "model": "downloader",
                "label": "qBittorrent 下载器",
                "items": [
                    {"title": name + ("（默认）" if conf.default else ""), "value": name}
                    for name, conf in downloaders.items()
                ],
                "hint": "请选择单集试看任务实际使用的下载器。",
                "persistent-hint": len(names) > 1,
                "placeholder": "请选择已启用的下载器",
                "no-data-text": "没有可选的 qBittorrent 下载器",
            },
        },
    ]
    if not names or (previous and previous not in names):
        message = (
            "请先在 MP 中添加并启用 qBittorrent 下载器，再重新打开插件设置。"
            if not names
            else "原下载器已停用或更名，请重新选择。"
        )
        warning = {"type": "warning", "variant": "tonal"}
        if names:
            warning["show"] = "downloader === " + json.dumps(previous)
        fields.append({"component": "VAlert", "props": warning, "text": message})
    for name, conf in downloaders.items():
        fields.append(form_check(conf, "downloader === " + json.dumps(name), probes.get(name)))
    fields.append(
        {
            "component": "VSelect",
            "props": {
                "model": "mapping_mode",
                "label": "目录映射",
                "items": [
                    {"title": "自动使用 MP 配置", "value": "auto"},
                    {"title": "只使用选中的目录", "value": "select"},
                    {"title": "手动填写", "value": "manual"},
                ],
            },
        }
    )
    for name, conf in downloaders.items():
        mounts = catalog[name]
        key = selection_key(name)
        model[key] = []
        # FormRender evaluates show expressions. Quote names as JSON literals,
        # never interpolate paths, credentials or executable configuration.
        condition = "downloader === " + json.dumps(name)
        labels = [f"{m.remote} → {m.local}" for m in mounts]
        if not mounts:
            message = (
                "没有可用的本地目录映射。请检查 MP 中的目录和存储类型，或改为手动填写。"
                if conf.path_mapping
                else "请先在 MP 设置本地下载目录，或改为手动填写。"
            )
            fields.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "show": condition + " && mapping_mode !== 'manual'",
                    },
                    "text": message,
                }
            )
            continue
        origin = "下载器的路径映射" if conf.path_mapping else "MP 本地下载目录，按相同路径读取"
        fields.append(
            {
                "component": "VAlert",
                "props": {
                    "show": condition + " && mapping_mode === 'auto'",
                    "type": "info",
                    "variant": "tonal",
                    "class": "text-pre-wrap text-break mb-3",
                },
                "text": origin + "（qB → MP）\n" + "\n".join(labels),
            }
        )
        fields.append(
            {
                "component": "VSelect",
                "props": {
                    "show": condition + " && mapping_mode === 'select'",
                    "model": key,
                    "label": "允许读取的目录（qB → MP）",
                    "multiple": True,
                    "chips": True,
                    "closable-chips": True,
                    "items": [
                        {"title": label, "value": option_id(m)}
                        for label, m in zip(labels, mounts, strict=True)
                    ],
                    "hint": "可多选，需覆盖未完成和完成目录。未选择或有失效项时无法读取，请移除失效项并重新选择。",
                    "persistent-hint": True,
                },
            }
        )
    fields.append(
        {
            "component": "VTextarea",
            "props": {
                "show": "mapping_mode === 'manual'",
                "model": "mounts",
                "label": "自定义映射（qB → MP）",
                "placeholder": "/downloads => /mnt/downloads",
                "hint": "每行一组，手动规则会替代 MP 映射。",
                "persistent-hint": True,
            },
        }
    )
    return [{"component": "VForm", "content": fields}], model
