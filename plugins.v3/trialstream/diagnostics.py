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


def requirements(conf, prefs=None):
    """None checks MP alone. An empty mapping indicates an unsuccessful qB probe."""
    seq, ends, _ = _defaults(conf)
    fixes = []
    missing = [key for key, value in (("顺序下载", seq), ("优先首尾文件", ends)) if value is not True]
    if missing:
        fixes.append("请在 MP 下载器设置中开启" + "、".join(f"「{key}」" for key in missing) + "。")
    if prefs is not None and not prefs:
        fixes.append("无法读取 qB 设置，请检查 Web API 地址和登录权限。")
    return fixes


SAVE_HINT = (
    "修改 MP 下载器要保存两次，本插件只需保存一次。\n"
    "1. 先点 qB 配置弹窗里的「保存」。\n"
    "2. 再点「下载器」区域底部绿色 ＋ 旁的「保存」。\n"
    "看到「下载器设置保存成功」后，回到这里点「重新检查」。"
)


def _row(label, status, color, detail=""):
    return {"label": label, "status": status, "color": color, "detail": detail}


def _schedule(label, default, values, advice):
    count = len(values)
    unknown = values.count(None)
    if not count:
        actual = ""
    elif count == 1:
        actual = "最近任务" + _state(values[0])
    else:
        actual = f"近期任务中 {values.count(True)} 个开启，{values.count(False)} 个未开启，{unknown} 个未知"
    warning = default is not True or False in values
    detail = (actual + "。" if actual else "") + advice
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


def panel_checks(name, downloaders, mounts, prefs, recent):
    """Evaluate a preview without mutating MP, qB or the saved plugin configuration."""
    conf = downloaders.get(name)
    result = {"fixes": [], "save_hint": SAVE_HINT, "checks": [], "coverage": []}
    if conf is None:
        if name:
            message = "原下载器已停用或更名，请重新选择。"
        elif downloaders:
            message = "请选择试看使用的 qBittorrent 下载器。"
        else:
            message = "请先在 MP 添加并启用 qBittorrent 下载器。"
        result["fixes"].append(message)
        return result

    seq, ends, suffix = _defaults(conf)
    result["fixes"] = requirements(conf, prefs)
    result["needs_mp_change"] = bool(requirements(conf))
    result["sample_count"] = len(recent)
    if not mounts:
        result["fixes"].append("请检查目录映射，选择有效目录或手动填写映射。")
    checks = result["checks"]
    if prefs:
        checks.append(_row("qBittorrent Web API", "已连接", "success"))
    else:
        checks.append(_row("qBittorrent Web API", "检测失败", "error"))
    actual = _flag(prefs.get("incomplete_files_ext"))
    mismatch = actual is not None and suffix is not None and actual != suffix
    detail = f"MP 设置{_state(suffix)}。"
    if mismatch:
        detail += "与 qB 实际值不一致，请核对下载器配置。"
    if actual is False or suffix is False:
        detail += "建议开启，方便识别未完成文件。关闭后也能试看。"
    else:
        detail += "后缀不影响起播速度。"
    color = "warning" if mismatch else "success" if actual is True else "secondary"
    checks.append(_row("未完成文件后缀 .!qB", "qB " + _state(actual), color, detail))
    checks.append(
        _schedule("顺序下载", seq, [pair[0] for pair in recent], "优先下载靠前的分片，有助于更早起播。")
    )
    checks.append(_schedule("优先首尾文件", ends, [pair[1] for pair in recent], "便于读取文件末尾的索引。"))
    if any(False in pair for pair in recent):
        result["task_hint"] = "已有任务未同时开启两项优化。请在 qB 中核对该任务的顺序下载和首尾分片优先级。"
    coverage = result["coverage"]
    if not mounts:
        coverage.append(_row("目录映射", "不可用", "error"))
    else:
        temporary = _flag(prefs.get("temp_path_enabled"))
        if temporary is False:
            coverage.append(_row("独立未完成目录", "未开启", "info"))
        elif temporary is True:
            coverage.append(_coverage("未完成目录", prefs.get("temp_path"), mounts))
        else:
            coverage.append(_row("未完成目录", "未知", "secondary"))
        coverage.append(_coverage("默认保存目录", prefs.get("save_path"), mounts))
    return result
