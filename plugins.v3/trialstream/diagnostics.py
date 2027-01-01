"""Read-only diagnostics for the MoviePilot administrator. Only render allowlisted fields."""

from pathlib import PurePosixPath


def _flag(value):
    return value if type(value) is bool else None


def _state(value):
    return "未知" if value is None else "已开启" if value else "未开启"


def _defaults(conf):
    # MoviePilot 3.4.1 spells the sequential add option "sequentail".
    config = conf.config or {}
    return (
        _flag(config.get("sequentail", False)),
        _flag(config.get("first_last_piece", False)),
        _flag(config.get("incomplete_files_ext", True)),
    )


def _summary(seq, ends, suffix):
    return f"顺序下载{_state(seq)} · 优先首尾文件{_state(ends)} · .!qB 后缀{_state(suffix)}"


def requirements(conf, prefs=None):
    """One policy for MP's form, detail page, authentication and playback checks.

    None means the downloader is not the current selection; {} means a failed probe.
    """
    seq, ends, _ = _defaults(conf)
    fixes = []
    missing = [key for key, value in (("顺序下载", seq), ("优先首尾文件", ends)) if value is not True]
    if missing:
        fixes.append("请在 MP 下载器设置中开启" + "、".join(f"「{key}」" for key in missing) + "。")
    if prefs is not None and not prefs:
        fixes.append("无法读取 qB 设置，请检查 Web API 地址和登录权限。")
    return fixes


def form_check(conf, condition, prefs):
    fixes = requirements(conf, prefs)
    defaults = _defaults(conf)
    lines = [_summary(*defaults), *fixes]
    if fixes:
        lines.append("修改后请重新打开插件设置。已保存的启用选项会在检查通过后恢复生效。")
    elif prefs is None:
        lines.append("保存时将核对 qB 实际设置，检查通过后才能启用。")
    else:
        lines.append("qB 已连接。")
    if defaults[2] is False or (prefs and prefs.get("incomplete_files_ext") is False):
        lines.append("建议开启 .!qB 后缀以标记未完成文件，关闭也可读取。")
    return {
        "component": "VAlert",
        "props": {
            "show": condition,
            "title": "插件当前不可用" if fixes else "MP 下载器配置",
            "type": "error" if fixes else "info",
            "variant": "tonal",
            "class": "text-pre-wrap text-break mb-3",
        },
        "text": "\n".join(lines),
    }


def _note(text, level="info"):
    return {
        "component": "VAlert",
        "props": {"type": level, "variant": "tonal", "class": "mb-3 text-break"},
        "text": text,
    }


def _title(text):
    return {
        "component": "div",
        "props": {"class": "text-subtitle-1 font-weight-bold mb-2 mt-3 text-break"},
        "text": text,
    }


def _row(label, status, color, detail=""):
    children = [
        {
            "component": "div",
            "props": {"class": "d-flex align-center justify-space-between flex-wrap gap-2"},
            "content": [
                {"component": "span", "props": {"class": "font-weight-medium"}, "text": label},
                {
                    "component": "VChip",
                    "props": {"color": color, "variant": "tonal", "size": "small"},
                    "text": status,
                },
            ],
        }
    ]
    if detail:
        children.append(
            {
                "component": "div",
                "props": {"class": "text-body-2 text-medium-emphasis mt-1 text-break"},
                "text": detail,
            }
        )
    return {"component": "div", "props": {"class": "py-2 border-b"}, "content": children}


def _schedule(label, default, values, advice):
    count = len(values)
    unknown = values.count(None)
    if not count:
        actual = "暂未采集到任务状态"
    elif count == 1:
        actual = "最近任务" + _state(values[0])
    else:
        actual = f"近期任务中 {values.count(True)} 个开启，{values.count(False)} 个未开启，{unknown} 个未知"
    warning = default is not True or False in values
    detail = actual + "。" + advice
    return _row(label, "新任务" + _state(default), "warning" if warning else "success", detail)


def _coverage(label, path, mounts):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\x00" in path:
        return _row(label, "未知", "secondary")
    directory = PurePosixPath(path)
    if ".." in directory.parts:
        return _row(label, "未知", "secondary")
    if any(directory.is_relative_to(m.remote) for m in mounts):
        return _row(label, "映射已覆盖", "success")
    return _row(label, "映射未覆盖", "warning", "如任务使用此目录，请在插件配置中补充对应映射。")


def check_page(name, downloaders, enabled, mounts, prefs, recent):
    """Render saved settings even if qB is offline. Never include raw preferences, task IDs or errors."""
    conf = downloaders.get(name)
    if conf is None:
        if name:
            message = "原下载器已停用或更名，请在插件设置中重新选择。"
        elif downloaders:
            message = "请先在插件设置中选择下载器并保存，再打开本页检查 qB 实际状态。"
        else:
            message = "MP 中没有已启用的 qBittorrent 下载器。请先添加并启用下载器。"
        page = [_title("插件当前不可用"), _note(message, "error")]
        for item in downloaders.values():
            seq, ends, suffix = _defaults(item)
            page.extend([_title(item.name), _note(_summary(seq, ends, suffix))])
        return page

    seq, ends, suffix = _defaults(conf)
    fixes = requirements(conf, prefs)
    if not mounts:
        fixes.append("请在插件设置中选择或填写有效的目录映射。")
    if fixes:
        page = [_title("插件当前不可用"), _note("".join(fixes) + "修改后请重新打开本页检查。", "error")]
    elif not enabled:
        page = [_note("检查通过。请在插件设置中选择下载器，开启「启用边下边播」并保存。")]
    else:
        page = [_note("插件已启用，下载器检查通过。", "success")]
    page.append(_title(f"下载器检查 · {name}"))
    online = bool(prefs)
    if online:
        page.append(_row("qBittorrent Web API", "已连接", "success"))
    else:
        page.append(_row("qBittorrent Web API", "检测失败", "error"))
    actual = _flag(prefs.get("incomplete_files_ext"))
    mismatch = actual is not None and suffix is not None and actual != suffix
    detail = f"MP 设置{_state(suffix)}。"
    if mismatch:
        detail += "与 qB 实际值不一致，请核对下载器配置。"
    if actual is False or suffix is False:
        detail += "建议开启，方便目录监控区分未完成文件。关闭后也能试看。"
    else:
        detail += "后缀不影响起播速度。"
    color = "warning" if mismatch else "success" if actual is True else "secondary"
    page.append(_row("未完成文件后缀 .!qB", "qB " + _state(actual), color, detail))

    page.append(_title("起播优化"))
    page.append(
        _schedule("顺序下载", seq, [pair[0] for pair in recent], "优先下载靠前的分片，有助于更早起播。")
    )
    page.append(
        _schedule(
            "优先首尾文件", ends, [pair[1] for pair in recent], "优先下载首尾分片，便于读取文件末尾的索引。"
        )
    )
    if any(False in pair for pair in recent):
        page.append(
            _note(
                "已有任务未同时开启两项优化。请在 qB 中核对该任务的「按顺序下载」和「优先下载首尾分片」。",
                "warning",
            )
        )
    page.append(
        {
            "component": "div",
            "props": {"class": "text-caption text-medium-emphasis mt-2"},
            "text": "新任务显示 MP 配置。近期任务取自过去 60 秒内插件读取的未完成试看任务。插件只读检查，不修改 qB。",
        }
    )
    page.append(_title("下载目录"))
    if not mounts:
        page.append(_row("目录映射", "不可用", "error"))
    else:
        temporary = _flag(prefs.get("temp_path_enabled"))
        if temporary is False:
            page.append(_row("独立未完成目录", "未开启", "info"))
        elif temporary is True:
            page.append(_coverage("未完成目录", prefs.get("temp_path"), mounts))
        else:
            page.append(_row("未完成目录", "未知", "secondary"))
        page.append(_coverage("默认保存目录", prefs.get("save_path"), mounts))
        page.append(
            {
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis mt-2"},
                "text": "仅检查 qB 全局目录是否落在映射范围内。任务可能使用单独的保存路径，MP 还需具备实际读取权限。",
            }
        )
    return page
