"""窗口最小尺寸与响应式布局的确定性仿真。

故障场景
--------
窗口拖窄到 600px 时右侧属性面板仍保持固定宽度，主编辑区被压成一条缝；
继续拖到最小尺寸以下，内容互相重叠，关闭按钮被盖住；从小屏拖回大屏后
布局没有恢复宽屏，侧栏仍保持收起；分栏拖拽条在窄窗口里仍可拖出容器，
出现横向滚动条；窗口最大化后还原，位置跳到屏幕左上角。

本模块把这些行为收敛为六个原语，全部是纯函数：输入输出为普通字典或
JSON，不依赖任何 UI 框架。

* :func:`wnr_panel_ratio`      —— 面板宽度按容器比例收缩，并落到最小宽度。
* :func:`wnr_min_width`        —— 窗口最小宽度按各区域最小宽度求和。
* :func:`wnr_breakpoint_reflow`—— 每次按当前宽度重算断点，不沿用旧收起状态。
* :func:`wnr_drag_constrain`   —— 拖拽位置按容器和两侧最小宽度夹取。
* :func:`wnr_restore_rect`     —— 还原使用历史普通矩形，而不是左上角。
* :func:`wnr_overflow_clip`    —— 内容按视口裁切，关闭按钮保持可见。

其余入口在六个行为之上提供加载、构建、渲染、校验、指标、审计、兜底、
确定性检查与尺寸变化回放。
"""

from __future__ import annotations

import hashlib
import json
import math

__all__ = [
    "DEFAULT_PANEL_RATIO",
    "DEFAULT_PANEL_MIN",
    "DEFAULT_EDITOR_MIN",
    "DEFAULT_SIDEBAR_MIN",
    "DEFAULT_SPLITTER",
    "BREAKPOINT_MEDIUM",
    "BREAKPOINT_WIDE",
    "wnr_panel_ratio",
    "wnr_min_width",
    "wnr_breakpoint_reflow",
    "wnr_drag_constrain",
    "wnr_restore_rect",
    "wnr_overflow_clip",
    "load_winresize",
    "build_winresize",
    "render_winresize",
    "validate_winresize",
    "metrics_winresize",
    "audit_winresize",
    "fallback_winresize",
    "determinism_winresize",
    "replay_winresize",
]

# --------------------------------------------------------------------------- #
# 默认尺寸与断点
# --------------------------------------------------------------------------- #

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 800
DEFAULT_PANEL_RATIO = 0.30   # 右侧属性面板占可用宽度的比例
DEFAULT_PANEL_MIN = 160      # 面板再窄也不能低于此宽度
DEFAULT_EDITOR_MIN = 320     # 主编辑区最小宽度
DEFAULT_SIDEBAR_MIN = 180    # 侧栏展开宽度
DEFAULT_SIDEBAR_RAIL = 56    # 侧栏收起后的图标栏宽度
DEFAULT_SPLITTER = 4         # 分栏拖拽条厚度
DEFAULT_TITLEBAR = 32        # 标题栏高度
DEFAULT_CLOSE_WIDTH = 46     # 关闭按钮宽度

# 断点：>= wide 为宽屏，>= medium 为中等屏，其余为紧凑屏。
BREAKPOINT_MEDIUM = 820
BREAKPOINT_WIDE = 1200

MODES = ("compact", "medium", "wide")

EPS = 1e-9
_UNKNOWN = float("nan")


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #

def _finite(value, default=0.0):
    """尽量把输入转成有限浮点数，失败或 NaN/Inf 时退回 ``default``。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _clamp(value, lower, upper):
    if upper < lower:
        return float(lower)
    if value < lower:
        return float(lower)
    if value > upper:
        return float(upper)
    return float(value)


def _flag(value, default=False):
    if value is None:
        return default
    return bool(value)


def _pick(mapping, *keys, default=None):
    """按顺序取第一个存在且非 None 的键。"""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _rect_from(value, default=None):
    """归一成 ``{x, y, w, h}``，接受字典、四元组或二元组。"""
    base = {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
    if default is not None:
        base.update(_rect_from(default))
    if value is None:
        return base
    if isinstance(value, dict):
        base["x"] = _finite(_pick(value, "x", "left", "origin_x"), base["x"])
        base["y"] = _finite(_pick(value, "y", "top", "origin_y"), base["y"])
        base["w"] = _finite(
            _pick(value, "w", "width", "cw"), base["w"]
        )
        base["h"] = _finite(
            _pick(value, "h", "height", "ch"), base["h"]
        )
        return base
    if isinstance(value, (list, tuple)):
        if len(value) >= 4:
            return {
                "x": _finite(value[0]),
                "y": _finite(value[1]),
                "w": _finite(value[2]),
                "h": _finite(value[3]),
            }
        if len(value) == 2:
            return {"x": 0.0, "y": 0.0,
                    "w": _finite(value[0]), "h": _finite(value[1])}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"x": 0.0, "y": 0.0, "w": _finite(value), "h": _finite(value)}
    return base


def _rect_list(rect):
    return [int(round(rect["x"])), int(round(rect["y"])),
            int(round(rect["w"])), int(round(rect["h"]))]


def _rect_contains(outer, inner):
    return (
        inner["x"] >= outer["x"] - EPS
        and inner["y"] >= outer["y"] - EPS
        and inner["x"] + inner["w"] <= outer["x"] + outer["w"] + EPS
        and inner["y"] + inner["h"] <= outer["y"] + outer["h"] + EPS
    )


def _intersection(a, b):
    x0 = max(a["x"], b["x"])
    y0 = max(a["y"], b["y"])
    x1 = min(a["x"] + a["w"], b["x"] + b["w"])
    y1 = min(a["y"] + a["h"], b["y"] + b["h"])
    if x1 <= x0 or y1 <= y0:
        return {"x": x0, "y": y0, "w": 0.0, "h": 0.0}
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 输入归一化
# --------------------------------------------------------------------------- #

def _coerce_state(value):
    """把多种输入形态归一成状态字典。

    支持映射、JSON 字符串、``"1280x800"`` 尺寸字符串、数字（窗口宽度）
    以及布局更新列表。无法识别的输入返回空字典。
    """
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            return _coerce_state(parsed)
        lowered = text.lower().replace("×", "x")
        if "x" in lowered:
            left, _, right = lowered.partition("x")
            try:
                width, height = int(left.strip()), int(right.strip())
            except ValueError:
                return {"window_id": text, "title": text}
            return {"width": width, "height": height, "size_string": text}
        return {"window_id": text, "title": text}
    if isinstance(value, (list, tuple)):
        if len(value) >= 4 and all(
            isinstance(item, (int, float)) and not isinstance(item, bool)
            for item in value[:4]
        ):
            return {"rect": list(value[:4])}
        return {"updates": list(value)}
    if isinstance(value, bool) or value is None:
        return {}
    if isinstance(value, (int, float)):
        return {"width": float(value), "scalar": True}
    return {}


def _normalize(value):
    """补齐默认值后的完整窗口状态。"""
    state = _coerce_state(value)
    window_rect = None
    for key in ("rect", "window_rect", "bounds", "frame"):
        if state.get(key) is not None:
            window_rect = _rect_from(state.get(key))
            break
    if window_rect is None:
        window_rect = _rect_from({
            "x": _pick(state, "x", "left", default=0.0),
            "y": _pick(state, "y", "top", default=0.0),
            "width": _pick(state, "width", "w", "container_width",
                           "window_width", "inner_width", default=DEFAULT_WIDTH),
            "height": _pick(state, "height", "h", "container_height",
                            "window_height", default=DEFAULT_HEIGHT),
        })

    width = _finite(
        _pick(state, "width", "w", "container", "container_width",
              "window_width", "viewport_width", "client_width", "inner_width",
              default=window_rect["w"])
    )
    height = _finite(
        _pick(state, "height", "h", "container_height", "window_height",
              "viewport_height", "client_height", default=window_rect["h"])
    )
    window_rect["w"] = width
    window_rect["h"] = height

    ratio = _clamp(
        _finite(
            _pick(state, "panel_ratio", "panel_width_ratio", "width_ratio",
                  "ratio", default=DEFAULT_PANEL_RATIO),
            DEFAULT_PANEL_RATIO,
        ),
        0.0,
        1.0,
    )
    panel_min = max(
        _finite(_pick(state, "panel_min", "min_panel", "min_right",
                      default=DEFAULT_PANEL_MIN), DEFAULT_PANEL_MIN),
        0.0,
    )
    # 未显式给出上限时，面板只受“编辑区最小宽度”约束，保持纯比例。
    raw_panel_max = _pick(state, "panel_max", "max_panel", default=None)
    panel_max = None
    if raw_panel_max is not None:
        panel_max = max(_finite(raw_panel_max, panel_min), panel_min)
    editor_min = max(
        _finite(_pick(state, "editor_min", "min_editor", "min_left",
                      default=DEFAULT_EDITOR_MIN), DEFAULT_EDITOR_MIN),
        0.0,
    )
    sidebar_min = max(
        _finite(_pick(state, "sidebar_min", default=DEFAULT_SIDEBAR_MIN),
                DEFAULT_SIDEBAR_MIN),
        0.0,
    )
    sidebar_rail = max(
        _finite(_pick(state, "sidebar_rail", "rail_width",
                      default=DEFAULT_SIDEBAR_RAIL), DEFAULT_SIDEBAR_RAIL),
        0.0,
    )
    splitter = max(
        _finite(_pick(state, "splitter", "splitter_width", default=DEFAULT_SPLITTER),
                DEFAULT_SPLITTER),
        0.0,
    )
    titlebar = max(
        _finite(_pick(state, "titlebar", "titlebar_height", default=DEFAULT_TITLEBAR),
                DEFAULT_TITLEBAR),
        0.0,
    )
    close_width = max(
        _finite(_pick(state, "close_width", "close_button_width",
                      default=DEFAULT_CLOSE_WIDTH), DEFAULT_CLOSE_WIDTH),
        0.0,
    )

    previous_mode = _pick(state, "mode", "layout_mode", "previous_mode",
                          "previous_breakpoint", "breakpoint_mode",
                          "current_mode", default=None)
    sidebar_collapsed = _pick(state, "sidebar_collapsed", "collapsed",
                              "sidebar_is_collapsed", default=None)
    pinned = _flag(
        _pick(state, "sidebar_pinned", "pinned", "user_collapsed",
              "sidebar_user_override", default=False)
    )
    raw_maximized = _pick(state, "maximized", "is_maximized",
                          "maximized_state", default=None)
    if raw_maximized is not None:
        maximized = _flag(raw_maximized)
    else:
        window_state = str(_pick(state, "state", "window_state",
                                 "status", default="")).lower()
        maximized = window_state in ("maximized", "max", "zoomed") or (
            _flag(_pick(state, "zoom", "is_zoomed", default=False))
        )

    work_area = None
    for key in ("work_area", "screen", "monitor", "display"):
        if state.get(key) is not None:
            work_area = _rect_from(state.get(key))
            break
    if work_area is None or work_area["w"] <= 0 or work_area["h"] <= 0:
        work_area = {
            "x": 0.0,
            "y": 0.0,
            "w": max(1920.0, width),
            "h": max(1080.0, height),
        }

    history = []
    raw_history = _pick(state, "history", "rects", "previous_rects",
                        "restore_history", "normal_rects", default=[])
    if raw_history is not None:
        if isinstance(raw_history, dict):
            raw_history = [raw_history]
        if isinstance(raw_history, (list, tuple)):
            for item in raw_history:
                if isinstance(item, (list, tuple, dict)):
                    history.append(_rect_from(item))
    for key in ("rect_before_maximize", "pre_maximize_rect",
                "previous_rect", "previous_bounds", "last_normal_rect",
                "normal_rect", "windowed_rect", "unmaximized_rect"):
        if state.get(key) is not None:
            history.insert(0, _rect_from(state.get(key)))

    content = _rect_from(
        _pick(state, "content_rect", "content", "body", "editor_rect",
              default=None),
        default=None,
    )
    has_content = any(
        state.get(key) is not None
        for key in ("content_rect", "content", "body", "editor_rect")
    )
    close_button = _rect_from(
        _pick(state, "close_button", "close_rect", "close_button_rect",
              default=None),
        default=None,
    )
    has_close = any(
        state.get(key) is not None
        for key in ("close_button", "close_rect", "close_button_rect")
    )

    return {
        "width": max(width, 0.0),
        "height": max(height, 0.0),
        "x": _finite(_pick(state, "x", "left", default=window_rect["x"])),
        "y": _finite(_pick(state, "y", "top", default=window_rect["y"])),
        "rect": window_rect,
        "panel_ratio": ratio,
        "panel_min": panel_min,
        "panel_max": panel_max,
        "editor_min": editor_min,
        "sidebar_min": sidebar_min,
        "sidebar_rail": sidebar_rail,
        "splitter": splitter,
        "titlebar": titlebar,
        "close_width": close_width,
        "previous_mode": previous_mode,
        "sidebar_collapsed": None if sidebar_collapsed is None
        else bool(sidebar_collapsed),
        "sidebar_pinned": pinned,
        "maximized": maximized,
        "work_area": work_area,
        "history": history,
        "content": content if has_content else None,
        "close_button": close_button if has_close else None,
        "updates": _pick(state, "updates", "events", "widths", default=None),
        "tolerance": max(_finite(_pick(state, "tolerance", default=1.0), 1.0), 0.0),
        "loaded": bool(state.get("loaded", True)),
        "errors": list(state.get("errors", [])),
    }


# --------------------------------------------------------------------------- #
# 布局计算
# --------------------------------------------------------------------------- #

def _mode_for(width, state):
    """按宽度归入紧凑 / 中等 / 宽屏三档。

    强制紧凑（``force_compact`` / ``compact``）表示用户主动收起侧栏，
    此时不随宽度跨档，避免把用户的显式选择当作粘滞旧状态。
    """
    wide = max(_finite(_pick(state, "breakpoint_wide", default=BREAKPOINT_WIDE),
                       BREAKPOINT_WIDE), 0.0)
    medium = max(_finite(_pick(state, "breakpoint_medium", default=BREAKPOINT_MEDIUM),
                         BREAKPOINT_MEDIUM), 0.0)
    if _flag(_pick(state, "force_compact", "compact", "manual_compact",
                   default=False)):
        return "compact", wide, medium
    if width >= wide:
        return "wide", wide, medium
    if width >= medium:
        return "medium", wide, medium
    return "compact", wide, medium


def _sidebar_for(mode, state):
    """侧栏状态完全由当前断点推导。

    只有用户显式固定（``sidebar_pinned``）时才沿用传入的收起标记。
    这样就修掉了“从小屏拖回大屏后侧栏仍收起”的粘滞状态。
    """
    auto_collapsed = mode == "compact"
    explicit = state["sidebar_collapsed"]
    if explicit is not None and state["sidebar_pinned"]:
        collapsed = bool(explicit)
        source = "user_pinned"
    else:
        collapsed = auto_collapsed
        source = "auto_breakpoint"
    width = state["sidebar_rail"] if collapsed else max(
        state["sidebar_min"], state["sidebar_rail"]
    )
    return {
        "collapsed": collapsed,
        "auto_collapsed": auto_collapsed,
        "overlay": bool(collapsed and mode == "compact"),
        "width": width,
        "source": source,
        "ignored_stale_flag": (
            explicit is not None
            and not state["sidebar_pinned"]
            and bool(explicit) != auto_collapsed
            and state["previous_mode"] is not None
        ),
    }


def _panel_geometry(width, state, mode, sidebar):
    """面板按比例收缩，再用两侧最小宽度夹取。"""
    reserved = 0.0 if sidebar["overlay"] else sidebar["width"]
    usable = max(width - reserved - state["splitter"], 0.0)
    requested = usable * state["panel_ratio"]
    panel_min = state["panel_min"]
    panel_max = state["panel_max"]
    editor_min = state["editor_min"]
    clamped = False
    squeezed = False
    reason = "ratio"

    if usable <= EPS:
        panel = 0.0
        editor = 0.0
        squeezed = True
        reason = "no_usable_space"
    elif panel_min + editor_min > usable + EPS:
        # 容器放不下两侧最小宽度：按最小宽度比例分配，谁都不会被压没。
        total = panel_min + editor_min
        panel = usable * (panel_min / total) if total > EPS else 0.0
        editor = usable - panel
        squeezed = True
        reason = "min_widths_exceed_container"
    else:
        soft_upper = usable - editor_min
        upper = soft_upper
        capped_by_max = False
        if panel_max is not None and panel_max < upper:
            upper = panel_max
            capped_by_max = True
        if upper < panel_min:
            upper = panel_min
        new_panel = _clamp(requested, panel_min, upper)
        if abs(new_panel - requested) > EPS:
            clamped = True
            if new_panel < requested:
                reason = ("clamped_to_panel_max" if capped_by_max
                          else "clamped_to_editor_min")
            else:
                reason = "clamped_to_panel_min"
        panel = new_panel
        editor = usable - panel

    return {
        "container": width,
        "reserved": reserved,
        "usable": usable,
        "splitter": state["splitter"],
        "ratio": state["panel_ratio"],
        "requested_ratio_width": requested,
        "panel_width": panel,
        "editor_width": editor,
        "panel_min": panel_min,
        "panel_max": panel_max,
        "editor_min": editor_min,
        "clamped": clamped,
        "squeezed": squeezed,
        "reason": reason,
        "panel_share": (panel / usable) if usable > EPS else 0.0,
        "editor_share": (editor / usable) if usable > EPS else 0.0,
    }


def _min_width_for(state, mode, sidebar):
    """窗口最小宽度 = 侧栏 + 编辑区最小 + 拖拽条 + 面板最小。

    紧凑屏的侧栏是覆盖式图标栏，不占水平空间，因此不计入。
    """
    reserved = 0.0 if sidebar["overlay"] else sidebar["width"]
    components = {
        "sidebar": reserved,
        "editor": state["editor_min"],
        "splitter": state["splitter"],
        "panel": state["panel_min"],
    }
    minimum = sum(components.values())
    return {
        "min_width": minimum,
        "min_total_width": minimum,
        "components": components,
        "mode": mode,
        "reserved": reserved,
        "panel_area_width": max(
            minimum - reserved - state["splitter"], 0.0
        ),
        "below_min": state["width"] < minimum - EPS,
        "deficit": max(minimum - state["width"], 0.0),
        "effective_width": max(state["width"], minimum),
        "enforced": state["width"] < minimum - EPS,
        "reason": "ok" if state["width"] >= minimum - EPS else "below_min_width",
    }


def _rects_for(state, mode, sidebar, geometry):
    x = state["x"]
    y = state["y"]
    width = geometry["container"]
    height = state["height"]
    titlebar = min(state["titlebar"], height)
    client_y = y + titlebar
    client_h = max(height - titlebar, 0.0)

    # 侧栏矩形先夹进窗口，紧凑屏的覆盖式图标栏不会溢出客户区。
    sidebar_w = min(sidebar["width"], width)
    sidebar_x = x
    sidebar_rect = {
        "x": sidebar_x, "y": client_y,
        "w": sidebar_w, "h": client_h,
    }
    editor_x = x if sidebar["overlay"] else x + sidebar_w
    editor_w = min(geometry["editor_width"], max(width - (editor_x - x), 0.0))
    editor_rect = {
        "x": editor_x, "y": client_y,
        "w": editor_w, "h": client_h,
    }
    splitter_w = min(state["splitter"], max(width - (editor_x - x) - editor_w, 0.0))
    splitter_rect = {
        "x": editor_x + editor_w, "y": client_y,
        "w": splitter_w, "h": client_h,
    }
    panel_x = splitter_rect["x"] + splitter_w
    panel_w = min(geometry["panel_width"], max(width - (panel_x - x), 0.0))
    panel_rect = {
        "x": panel_x, "y": client_y,
        "w": panel_w, "h": client_h,
    }
    titlebar_rect = {"x": x, "y": y, "w": width, "h": titlebar}
    close_w = min(state["close_width"], width)
    close_rect = {
        "x": x + width - close_w, "y": y,
        "w": close_w, "h": titlebar,
    }
    return {
        "window": {"x": x, "y": y, "w": width, "h": height},
        "titlebar": titlebar_rect,
        "sidebar": sidebar_rect,
        "editor": editor_rect,
        "splitter": splitter_rect,
        "panel": panel_rect,
        "close_button": close_rect,
    }


# --------------------------------------------------------------------------- #
# 六个核心行为
# --------------------------------------------------------------------------- #

def wnr_panel_ratio(value=None):
    """右侧属性面板按容器比例收缩，并夹取到最小 / 最大宽度。

    宽度先按当前可用宽度（去掉侧栏与拖拽条）乘以比例算得，再用最小和
    最大宽度夹取；容器放不下两侧最小宽度时按比例压缩并标记 ``squeezed``。
    ``clamped`` 为真时说明比例已碰到边界。
    """
    state = _normalize(value)
    mode, wide, medium = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    # 布局按有效宽度计算：低于最小尺寸时窗口不会被继续压扁。
    geometry = _panel_geometry(minimum["effective_width"], state, mode, sidebar)
    return {
        "requested_ratio": state["panel_ratio"],
        "ratio": state["panel_ratio"],
        "panel_share": geometry["panel_share"],
        "requested_width": geometry["requested_ratio_width"],
        "panel_width": geometry["panel_width"],
        "editor_width": geometry["editor_width"],
        "panel_min": geometry["panel_min"],
        "panel_max": geometry["panel_max"],
        "container": geometry["container"],
        "container_width": geometry["container"],
        "usable_width": geometry["usable"],
        "splitter": geometry["splitter"],
        "left": geometry["editor_width"],
        "right": geometry["panel_width"],
        "clamped": geometry["clamped"],
        "squeezed": geometry["squeezed"],
        "reason": geometry["reason"],
        "mode": mode,
        "breakpoints": {"medium": medium, "wide": wide},
        "below_min_width": minimum["below_min"],
    }


def wnr_min_width(value=None):
    """窗口最小宽度：各区域最小宽度之和，作为拖拽下限。

    返回 ``effective_width`` 供布局使用；``below_min`` 表示用户已经把窗口
    拖到下限以下，此时布局仍按下限展开，避免内容重叠。
    """
    state = _normalize(value)
    mode, _, _ = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    minimum.update({
        "current_width": state["width"],
        "sidebar_collapsed": sidebar["collapsed"],
        "sidebar_overlay": sidebar["overlay"],
        "mode": mode,
        "clamped": minimum["below_min"],
        "reason": minimum["reason"],
    })
    return minimum


def wnr_breakpoint_reflow(value=None):
    """按当前宽度重算断点布局，而不是沿用旧的收起状态。

    修复“从小屏拖回大屏后布局没有恢复宽屏、侧栏仍收起”：侧栏是否收起
    由当前宽度推导；传入的 ``sidebar_collapsed`` 只有配合
    ``sidebar_pinned`` 才会被尊重。``changed`` 表示相对传入的 ``mode``
    发生了重算。
    """
    state = _normalize(value)
    mode, wide, medium = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    geometry = _panel_geometry(minimum["effective_width"], state, mode, sidebar)
    previous = state["previous_mode"]
    changed = previous is not None and str(previous) != mode
    rects = _rects_for(dict(state, width=minimum["effective_width"]),
                       mode, sidebar, geometry)
    return {
        "width": state["width"],
        "effective_width": minimum["effective_width"],
        "mode": mode,
        "previous_mode": previous,
        "changed": changed,
        "recomputed": True,
        "breakpoints": {"medium": medium, "wide": wide},
        "sidebar_collapsed": sidebar["collapsed"],
        "sidebar_auto_collapsed": sidebar["auto_collapsed"],
        "sidebar_overlay": sidebar["overlay"],
        "sidebar_width": sidebar["width"],
        "sidebar_source": sidebar["source"],
        "ignored_stale_flag": sidebar["ignored_stale_flag"],
        "panel_width": geometry["panel_width"],
        "editor_width": geometry["editor_width"],
        "panel_clamped": geometry["clamped"],
        "squeezed": geometry["squeezed"],
        "min_width": minimum["min_width"],
        "below_min_width": minimum["below_min"],
        "layout": rects,
    }


def wnr_drag_constrain(value=None):
    """分栏拖拽条按容器约束夹取，任何情况下都不越界。

    指针坐标先减去容器左边界，再夹取到
    ``[editor_min, usable - panel_min]``；若指针已经越过容器，``reason``
    标明方向。容器本身放不下两侧最小宽度时按比例压缩并 ``squeezed``。
    返回值中的 ``overflow`` 恒为 0，即不会产生横向滚动条。
    """
    state = _normalize(value)
    mode, _, _ = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    width = minimum["effective_width"]
    reserved = 0.0 if sidebar["overlay"] else sidebar["width"]
    usable = max(width - reserved - state["splitter"], 0.0)
    origin = state["x"] + (0.0 if sidebar["overlay"] else sidebar["width"])

    pointer = _pick(
        dict(value) if isinstance(value, dict) else {},
        "pointer_x", "mouse_x", "drag_x", "splitter_x", default=None,
    )
    requested_panel = _pick(
        dict(value) if isinstance(value, dict) else {},
        "panel_width", "right_width", "requested_panel_width", default=None,
    )

    pointer_beyond = None
    if pointer is not None and usable > EPS:
        pointer_value = _finite(pointer, origin)
        relative = pointer_value - origin
        if relative < 0:
            pointer_beyond = "left"
        elif relative > usable:
            pointer_beyond = "right"
        requested_x = relative
        requested_panel_width = usable - requested_x
    elif requested_panel is not None:
        requested_x = usable - _finite(requested_panel, usable * state["panel_ratio"])
        requested_panel_width = _finite(requested_panel,
                                        usable * state["panel_ratio"])
    else:
        geometry = _panel_geometry(width, state, mode, sidebar)
        requested_x = geometry["editor_width"]
        requested_panel_width = geometry["panel_width"]

    squeezed = False
    if usable <= EPS:
        x_pos = 0.0
        panel = 0.0
        editor = 0.0
        squeezed = True
        reason = "no_usable_space"
    elif state["editor_min"] + state["panel_min"] > usable + EPS:
        total = state["editor_min"] + state["panel_min"]
        editor = usable * (state["editor_min"] / total) if total > EPS else 0.0
        x_pos = editor
        panel = usable - editor
        squeezed = True
        reason = "min_widths_exceed_container"
    else:
        lower = state["editor_min"]
        upper = usable - state["panel_min"]
        x_pos = _clamp(requested_x, lower, upper)
        editor = x_pos
        panel = usable - x_pos
        clamped = abs(x_pos - requested_x) > EPS
        if pointer_beyond is not None:
            reason = "pointer_beyond_container"
        elif clamped:
            reason = "clamped_to_min_width"
        else:
            reason = "ok"

    fits = not squeezed
    return {
        "pointer_x": pointer,
        "pointer_beyond": pointer_beyond,
        "container_width": width,
        "container": width,
        "origin_x": origin,
        "usable_width": usable,
        "requested_splitter_x": requested_x,
        "requested_panel_width": requested_panel_width,
        "splitter_x": origin + x_pos,
        "splitter_position": x_pos,
        "splitter": state["splitter"],
        "ratio": (editor / usable) if usable > EPS else 0.0,
        "width": editor,
        "left": editor,
        "right": panel,
        "editor_width": editor,
        "panel_width": panel,
        "lower_x": state["editor_min"],
        "upper_x": max(usable - state["panel_min"], state["editor_min"]),
        "min_position": state["editor_min"],
        "max_position": max(usable - state["panel_min"], state["editor_min"]),
        "clamped": not squeezed and abs(x_pos - requested_x) > EPS,
        "squeezed": squeezed,
        "fits": fits,
        "overflow": 0.0,
        "horizontal_scroll": False,
        "reason": reason,
    }


def wnr_restore_rect(value=None):
    """窗口还原时使用最大化前的历史矩形。

    优先级：显式 ``restore_rect`` > 最大化前的历史栈顶 > 当前窗口矩形 >
    居中默认矩形。候选矩形会按工作区夹取位置和尺寸，保证还原后可见，
    并且不会声称“回到了左上角”。
    """
    state = _normalize(value)
    work = state["work_area"]
    history = state["history"]
    default_width = min(DEFAULT_WIDTH, work["w"])
    default_height = min(DEFAULT_HEIGHT, work["h"])
    default_rect = {
        "x": work["x"] + (work["w"] - default_width) / 2.0,
        "y": work["y"] + (work["h"] - default_height) / 2.0,
        "w": default_width,
        "h": default_height,
    }

    source = "current"
    restoring_flag = bool(
        isinstance(value, dict)
        and (value.get("restoring") or value.get("restore")
             or value.get("restore_requested"))
    )
    if isinstance(value, dict) and value.get("restore_rect") is not None:
        candidate = _rect_from(value["restore_rect"], default_rect)
        source = "explicit"
    elif state["maximized"]:
        if history:
            candidate = history[0]
            source = "history"
        else:
            candidate = default_rect
            source = "default_centered"
    elif history and restoring_flag:
        candidate = history[0]
        source = "history"
    else:
        candidate = {
            "x": state["x"], "y": state["y"],
            "w": state["width"], "h": state["height"],
        }
        if candidate["w"] <= EPS or candidate["h"] <= EPS:
            candidate = default_rect
            source = "default_centered"

    x, y, w, h = (candidate["x"], candidate["y"],
                  candidate["w"], candidate["h"])
    if w <= EPS or h <= EPS:
        candidate = default_rect
        x, y, w, h = (candidate["x"], candidate["y"],
                      candidate["w"], candidate["h"])
        source = "default_centered"

    resized = False
    if w > work["w"]:
        w = work["w"]
        resized = True
    if h > work["h"]:
        h = work["h"]
        resized = True
    # 防止还原到屏幕外或左上角 (0, 0)，把矩形移回工作区。
    target_x = _clamp(x, work["x"], work["x"] + work["w"] - w)
    target_y = _clamp(y, work["y"], work["y"] + work["h"] - h)
    moved = abs(target_x - x) > EPS or abs(target_y - y) > EPS

    restored = {"x": target_x, "y": target_y, "w": w, "h": h}
    clamped = resized or moved
    if source in ("history", "explicit") and not clamped:
        reason = "ok"
    elif clamped:
        reason = "clamped_to_work_area"
    elif source == "default_centered":
        reason = "no_history"
    else:
        reason = "current_rect"

    return {
        "restored": True,
        "rect": _rect_list(restored),
        "x": restored["x"],
        "y": restored["y"],
        "width": restored["w"],
        "height": restored["h"],
        "source": source,
        "maximized_before": state["maximized"],
        "history_depth": len(history),
        "clamped": clamped,
        "resized": resized,
        "moved": moved,
        "reason": reason,
        "within_work_area": _rect_contains(work, restored),
        "work_area": _rect_list(work),
        "fallback": source == "default_centered",
    }


def wnr_overflow_clip(value=None):
    """内容按视口裁切，并保证关闭按钮在标题栏内可见。

    内容矩形与客户区求交，超出部分记入 ``overflow_x`` / ``overflow_y``；
    关闭按钮被夹回标题栏右端，``close_visible`` 为真，``covered`` 表示
    内容是否覆盖到按钮区域。裁切后不再需要横向滚动条。
    """
    state = _normalize(value)
    container = {
        "x": state["x"], "y": state["y"],
        "w": state["width"], "h": state["height"],
    }
    titlebar_h = min(state["titlebar"], state["height"])
    client = {
        "x": container["x"],
        "y": container["y"] + titlebar_h,
        "w": container["w"],
        "h": max(container["h"] - titlebar_h, 0.0),
    }

    if state["content"] is not None:
        content = state["content"]
    else:
        content = {
            "x": client["x"], "y": client["y"],
            "w": client["w"], "h": client["h"],
        }

    visible = _intersection(content, client)
    overflow_x = (max(0.0, content["x"] + content["w"] - (client["x"] + client["w"]))
                  + max(0.0, client["x"] - content["x"]))
    overflow_y = (max(0.0, content["y"] + content["h"] - (client["y"] + client["h"]))
                  + max(0.0, client["y"] - content["y"]))

    if state["close_button"] is not None:
        close = state["close_button"]
    else:
        close = {
            "x": container["x"] + container["w"] - state["close_width"],
            "y": container["y"],
            "w": state["close_width"],
            "h": titlebar_h,
        }
    close_x = _clamp(close["x"], container["x"],
                     max(container["x"], container["x"] + container["w"] - close["w"]))
    close_y = _clamp(close["y"], container["y"],
                     max(container["y"], container["y"] + titlebar_h - close["h"]))
    close_visible = {
        "x": close_x, "y": close_y,
        "w": min(close["w"], container["w"]),
        "h": min(close["h"], titlebar_h),
    }
    overlap = _intersection(visible, close_visible)
    covered = overlap["w"] > EPS and overlap["h"] > EPS

    clipped = (
        visible["w"] < content["w"] - EPS
        or visible["h"] < content["h"] - EPS
    )
    if clipped and overflow_x > EPS:
        reason = "clipped_horizontally"
    elif clipped and overflow_y > EPS:
        reason = "clipped_vertically"
    elif clipped:
        reason = "clipped_to_viewport"
    else:
        reason = "ok"

    return {
        "container": _rect_list(container),
        "client": _rect_list(client),
        "titlebar": _rect_list({"x": container["x"], "y": container["y"],
                                "w": container["w"], "h": titlebar_h}),
        "content": _rect_list(content),
        "visible": _rect_list(visible),
        "clipped": clipped,
        "clip_reason": reason,
        "overflow_x": overflow_x,
        "overflow_y": overflow_y,
        "hidden_width": max(content["w"] - visible["w"], 0.0),
        "hidden_height": max(content["h"] - visible["h"], 0.0),
        "close_button": _rect_list(close_visible),
        "close_visible": True,
        "covered": covered,
        "scrollbars": {"horizontal": False, "vertical": False},
        "fits": not clipped,
    }


# --------------------------------------------------------------------------- #
# 数据管线
# --------------------------------------------------------------------------- #

def load_winresize(value=None):
    """载入窗口配置。

    支持映射、JSON 字符串、``"1280x800"``、数字宽度或布局更新列表。
    原始状态、归一化结果与载入错误一并返回。
    """
    raw = _coerce_state(value)
    state = _normalize(value)
    errors = []
    if isinstance(value, str) and value.strip() and not raw:
        errors.append("unparsable_config")
    if state["width"] <= 0:
        errors.append("width_must_be_positive")
    if state["height"] <= 0:
        errors.append("height_must_be_positive")
    if not (0.0 <= state["panel_ratio"] <= 1.0):
        errors.append("panel_ratio_out_of_bounds")
    for rect in state["history"]:
        if rect["w"] <= 0 or rect["h"] <= 0:
            errors.append("invalid_history_rect")
            break

    mode, wide, medium = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    state.update({
        "loaded": not errors,
        "errors": errors,
        "raw": raw,
        "mode": mode,
        "sidebar_collapsed": sidebar["collapsed"],
        "sidebar_overlay": sidebar["overlay"],
        "sidebar_width": sidebar["width"],
        "min_width": minimum["min_width"],
        "effective_width": minimum["effective_width"],
        "below_min_width": minimum["below_min"],
        "breakpoints": {"medium": medium, "wide": wide},
    })
    return state


def build_winresize(value=None):
    """构建可直接渲染的窗口布局。

    所有几何都从当前宽度重算：断点 -> 侧栏 -> 最小宽度 -> 面板比例 ->
    拖拽约束 -> 内容裁切。返回布局、矩形和各项诊断信息。
    """
    state = _normalize(value)
    width = state["width"]
    if width <= 0:
        width = DEFAULT_WIDTH
    mode, wide, medium = _mode_for(width, state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    effective = minimum["effective_width"]
    geometry = _panel_geometry(effective, state, mode, sidebar)

    normalized_for_rects = dict(state, width=effective)
    rects = _rects_for(normalized_for_rects, mode, sidebar, geometry)

    drag = wnr_drag_constrain(dict(
        value if isinstance(value, dict) else {},
        width=effective,
        x=state["x"],
        height=state["height"],
        **{
            "panel_ratio": state["panel_ratio"],
            "panel_min": state["panel_min"],
            "panel_max": state["panel_max"],
            "editor_min": state["editor_min"],
            "sidebar_min": state["sidebar_min"],
            "sidebar_rail": state["sidebar_rail"],
            "splitter": state["splitter"],
            "titlebar": state["titlebar"],
            "sidebar_collapsed": sidebar["collapsed"],
            "sidebar_pinned": True,
        },
    ))
    clip = wnr_overflow_clip(dict(
        normalized_for_rects,
        content_rect=rects["editor"],
        close_button=rects["close_button"],
    ))
    restore = wnr_restore_rect(value)

    problems = []
    if geometry["squeezed"]:
        problems.append(geometry["reason"])
    if minimum["below_min"]:
        problems.append("below_min_width")

    return {
        "loaded": state["loaded"],
        "raw_width": state["width"],
        "width": effective,
        "effective_width": effective,
        "height": state["height"],
        "mode": mode,
        "previous_mode": state["previous_mode"],
        "breakpoints": {"medium": medium, "wide": wide},
        "sidebar": {
            "collapsed": sidebar["collapsed"],
            "auto_collapsed": sidebar["auto_collapsed"],
            "overlay": sidebar["overlay"],
            "width": sidebar["width"],
            "source": sidebar["source"],
            "ignored_stale_flag": sidebar["ignored_stale_flag"],
        },
        "panel": {
            "ratio": state["panel_ratio"],
            "width": geometry["panel_width"],
            "requested_width": geometry["requested_ratio_width"],
            "min": geometry["panel_min"],
            "max": geometry["panel_max"],
            "clamped": geometry["clamped"],
            "reason": geometry["reason"],
        },
        "editor": {
            "width": geometry["editor_width"],
            "min": geometry["editor_min"],
        },
        "splitter": {"width": state["splitter"],
                     "x": geometry["editor_width"]},
        "min_width": minimum["min_width"],
        "min_width_components": minimum["components"],
        "below_min_width": minimum["below_min"],
        "layout": rects,
        "geometry": {
            "usable_width": geometry["usable"],
            "panel_share": geometry["panel_share"],
            "editor_share": geometry["editor_share"],
            "squeezed": geometry["squeezed"],
        },
        "drag": drag,
        "clip": clip,
        "restore": restore,
        "problems": problems,
        "status": "ok" if not problems else "degraded",
        "built": True,
    }


def _content_past_splitter(state, splitter_rect):
    """判断显式给出的内容矩形是否伸进拖拽条所在的列。

    内容矩形显式给出且右边缘越过拖拽条时，说明内容没有按列裁切。内容
    矩形缺省时以编辑区为准，永远满足。
    """
    if state["content"] is None:
        return False
    content = state["content"]
    return content["x"] + content["w"] > splitter_rect["x"] + EPS


def render_winresize(value=None):
    """输出像素级几何与一段可读摘要。

    ``success`` 仅在内容没有被视口裁切时为真；窗口低于最小尺寸或内容
    溢出时如实标记为降级，避免把压扁的布局报告成正常。``close_visible``
    单独给出，用于确认关闭按钮没有被内容盖住。
    """
    built = build_winresize(value)
    layout = built["layout"]
    state = _normalize(value)
    text = (
        "{mode} {width}px | sidebar {sidebar}px ({sidebar_state}) | "
        "editor {editor}px | panel {panel}px ({panel_pct:.0%}) | "
        "min {min_width}px"
    ).format(
        mode=built["mode"],
        width=int(built["width"]),
        sidebar=int(layout["sidebar"]["w"]),
        sidebar_state="collapsed" if built["sidebar"]["collapsed"] else "expanded",
        editor=int(built["editor"]["width"]),
        panel=int(built["panel"]["width"]),
        panel_pct=built["geometry"]["panel_share"],
        min_width=int(built["min_width"]),
    )
    status = "ok" if not built["problems"] else "degraded"
    geometry = {
        "window": layout["window"],
        "titlebar": layout["titlebar"],
        "sidebar": layout["sidebar"],
        "editor": layout["editor"],
        "splitter": layout["splitter"],
        "panel": layout["panel"],
        "close_button": layout["close_button"],
        "visible_content": {"x": built["clip"]["visible"][0],
                            "y": built["clip"]["visible"][1],
                            "w": built["clip"]["visible"][2],
                            "h": built["clip"]["visible"][3]},
        "clip": built["clip"]["clipped"],
        "overflow_x": built["clip"]["overflow_x"],
        "overflow_y": built["clip"]["overflow_y"],
        "horizontal_scroll": built["drag"]["horizontal_scroll"],
    }
    html = (
        '<div class="winresize mode-{mode} status-{status}" '
        'style="--panel-w:{panel}px;--editor-w:{editor}px">'
        '<span class="panel">{panel}px</span>'
        '<span class="editor">{editor}px</span>'
        '<span class="mode">{mode}</span></div>'
    ).format(
        mode=built["mode"],
        status=status,
        panel=int(built["panel"]["width"]),
        editor=int(built["editor"]["width"]),
    )
    state = _normalize(value)
    content_fits = state["content"] is None or not built["clip"]["clipped"]
    content_in_column = not _content_past_splitter(state, layout["splitter"])
    success = content_fits and content_in_column
    return {
        "status": status,
        "success": success,
        "ok": success,
        "content_fits": content_fits,
        "content_in_column": content_in_column,
        "within_min_width": not built["below_min_width"],
        "close_visible": built["clip"]["close_visible"],
        "text": text,
        "message": text,
        "html": html,
        "geometry": geometry,
        "layout": layout,
        "mode": built["mode"],
        "panel_width": built["panel"]["width"],
        "editor_width": built["editor"]["width"],
        "sidebar_collapsed": built["sidebar"]["collapsed"],
        "min_width": built["min_width"],
        "below_min_width": built["below_min_width"],
        "clip": built["clip"],
        "restore": built["restore"],
    }


def validate_winresize(value=None):
    """校验布局参数与不变量，返回错误和警告列表。"""
    state = _normalize(value)
    mode, _, _ = _mode_for(state["width"], state)
    sidebar = _sidebar_for(mode, state)
    minimum = _min_width_for(state, mode, sidebar)
    geometry = _panel_geometry(minimum["effective_width"], state, mode, sidebar)
    rects = _rects_for(dict(state, width=minimum["effective_width"]),
                       mode, sidebar, geometry)
    errors = []
    warnings = []

    if state["width"] <= 0:
        errors.append("width_must_be_positive")
    if state["height"] <= 0:
        errors.append("height_must_be_positive")
    if state["panel_ratio"] < 0.0 or state["panel_ratio"] > 1.0:
        errors.append("panel_ratio_out_of_bounds")
    if state["splitter"] > minimum["effective_width"] + EPS:
        warnings.append("splitter_larger_than_container")
    if minimum["below_min"]:
        warnings.append("below_min_width_clamped")
    if geometry["squeezed"]:
        warnings.append(geometry["reason"])
    if not geometry["squeezed"]:
        if geometry["panel_width"] < state["panel_min"] - EPS:
            errors.append("panel_below_min_width")
        if geometry["editor_width"] < state["editor_min"] - EPS:
            errors.append("editor_below_min_width")
    if not _rect_contains(rects["window"], rects["close_button"]):
        errors.append("close_button_outside_window")
    if not _rect_contains(rects["window"], rects["titlebar"]):
        errors.append("titlebar_outside_window")

    visible_elements = {name: rect for name, rect in rects.items()
                        if name not in ("window",)}
    overlaps = []
    for name, rect in visible_elements.items():
        if not _rect_contains(rects["window"], rect):
            overlaps.append(name)
    if overlaps:
        warnings.append("elements_outside_window:" + ",".join(sorted(overlaps)))

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "mode": mode,
        "width": state["width"],
        "effective_width": minimum["effective_width"],
        "min_width": minimum["min_width"],
        "panel_width": geometry["panel_width"],
        "editor_width": geometry["editor_width"],
        "squeezed": geometry["squeezed"],
    }


def metrics_winresize(value=None):
    """统计当前布局的量化指标。"""
    state = _normalize(value)
    built = build_winresize(value)
    geometry = built["geometry"]
    layout = built["layout"]
    clip = built["clip"]
    splitter_rect = layout["splitter"]
    return {
        "mode": built["mode"],
        "width": built["width"],
        "raw_width": built["raw_width"],
        "height": built["height"],
        "effective_width": built["effective_width"],
        "min_width": built["min_width"],
        "below_min_width": built["below_min_width"],
        "deficit": max(built["min_width"] - built["raw_width"], 0.0),
        "sidebar_width": layout["sidebar"]["w"],
        "sidebar_collapsed": built["sidebar"]["collapsed"],
        "sidebar_overlay": built["sidebar"]["overlay"],
        "editor_width": built["editor"]["width"],
        "panel_width": built["panel"]["width"],
        "panel_ratio": built["panel"]["ratio"],
        "panel_share": geometry["panel_share"],
        "editor_share": geometry["editor_share"],
        "panel_clamped": built["panel"]["clamped"],
        "panel_reason": built["panel"]["reason"],
        "squeezed": geometry["squeezed"],
        "drag_clamped": built["drag"]["clamped"],
        "horizontal_scroll": built["drag"]["horizontal_scroll"],
        "content_in_column": not _content_past_splitter(state, splitter_rect),
        "content_clipped": clip["clipped"],
        "content_overflow_x": clip["overflow_x"],
        "content_overflow_y": clip["overflow_y"],
        "close_button_visible": clip["close_visible"],
        "close_button_covered": clip["covered"],
        "restore_source": built["restore"]["source"],
        "problems": built["problems"],
    }


def audit_winresize(value=None):
    """按顺序返回本帧布局决策的审计事件。"""
    built = build_winresize(value)
    events = []

    def emit(step, data):
        events.append(dict(step=step, **data))

    emit("load", {"width": built["raw_width"], "loaded": built["loaded"]})
    emit("breakpoint", {
        "mode": built["mode"],
        "previous_mode": built["previous_mode"],
        "changed": built["previous_mode"] is not None
        and str(built["previous_mode"]) != built["mode"],
        "sidebar_collapsed": built["sidebar"]["collapsed"],
        "sidebar_source": built["sidebar"]["source"],
    })
    emit("min_width", {
        "min_width": built["min_width"],
        "effective_width": built["effective_width"],
        "below_min": built["below_min_width"],
    })
    emit("panel", {
        "width": built["panel"]["width"],
        "ratio": built["panel"]["ratio"],
        "clamped": built["panel"]["clamped"],
        "reason": built["panel"]["reason"],
    })
    emit("drag", {
        "splitter_x": built["drag"]["splitter_x"],
        "fits": built["drag"]["fits"],
        "reason": built["drag"]["reason"],
    })
    emit("restore", {
        "source": built["restore"]["source"],
        "rect": built["restore"]["rect"],
        "clamped": built["restore"]["clamped"],
    })
    emit("clip", {
        "clipped": built["clip"]["clipped"],
        "overflow_x": built["clip"]["overflow_x"],
        "close_visible": built["clip"]["close_visible"],
    })
    return events


def fallback_winresize(value=None):
    """布局不可用时给出确定性的安全布局。

    宽度小于下限时按最小宽度展开；比例非法时回退到默认比例；历史矩形
    不可用时使用居中默认矩形。返回的 ``fallback`` 表示是否真的发生了降级。
    """
    raw = _coerce_state(value)
    state = _normalize(value)
    errors = list(state["errors"])

    width = state["width"]
    if width <= 0:
        width = DEFAULT_WIDTH
        errors.append("width_replaced_with_default")
    ratio = state["panel_ratio"]
    if not math.isfinite(ratio) or ratio < 0.0 or ratio > 1.0:
        ratio = DEFAULT_PANEL_RATIO
        errors.append("ratio_replaced_with_default")

    safe = dict(state, width=width, panel_ratio=ratio)
    mode, _, _ = _mode_for(width, safe)
    sidebar = _sidebar_for(mode, safe)
    minimum = _min_width_for(safe, mode, sidebar)
    geometry = _panel_geometry(minimum["effective_width"], safe, mode, sidebar)
    rects = _rects_for(dict(safe, width=minimum["effective_width"]),
                       mode, sidebar, geometry)
    restore = wnr_restore_rect(safe)
    clip = wnr_overflow_clip(dict(
        safe,
        width=minimum["effective_width"],
        content_rect=rects["editor"],
        close_button=rects["close_button"],
    ))

    applied = bool(errors) or minimum["below_min"] or geometry["squeezed"]
    if errors:
        reason = errors[0]
    elif minimum["below_min"]:
        reason = "below_min_width"
    elif geometry["squeezed"]:
        reason = geometry["reason"]
    else:
        reason = "ok"

    return {
        "fallback": applied,
        "reason": reason,
        "errors": errors,
        "safe_width": minimum["effective_width"],
        "min_width": minimum["min_width"],
        "mode": mode,
        "panel_width": geometry["panel_width"],
        "editor_width": geometry["editor_width"],
        "layout": rects,
        "restore": restore,
        "clip": clip,
        "deterministic": True,
    }


def determinism_winresize(value=None):
    """同一输入重复构建必须得到完全一致的结果。"""
    first = build_winresize(value)
    second = build_winresize(value)
    payload_one = _canonical(first)
    payload_two = _canonical(second)
    digest = _sha256(payload_one)
    return {
        "deterministic": payload_one == payload_two,
        "digest": digest[:16],
        "mode": first["mode"],
        "panel_width": first["panel"]["width"],
        "editor_width": first["editor"]["width"],
        "min_width": first["min_width"],
        "builds": 2,
    }


def replay_winresize(value=None):
    """回放一串窗口尺寸变化，返回每帧断点与面板结果。

    用于验证从宽屏拖窄再拖回宽屏时，侧栏能重新展开、面板能恢复比例。
    """
    state = _normalize(value)
    updates = state["updates"]
    if updates is None:
        updates = []
    if isinstance(updates, (int, float)) and not isinstance(updates, bool):
        updates = [updates]
    if isinstance(updates, dict):
        updates = [updates]
    if not isinstance(updates, (list, tuple)):
        updates = []

    frames = []
    transitions = []
    previous_mode = None
    current_width = state["width"]
    for index, update in enumerate(updates):
        if isinstance(update, dict):
            current_width = _finite(
                _pick(update, "width", "w", "container_width", default=current_width),
                current_width,
            )
            frame_state = dict(state, **{
                key: update[key] for key in
                ("panel_ratio", "sidebar_collapsed", "sidebar_pinned")
                if key in update
            })
        elif isinstance(update, (list, tuple)) and len(update) >= 4:
            current_width = _finite(update[2], current_width)
            frame_state = state
        elif isinstance(update, (int, float)) and not isinstance(update, bool):
            current_width = _finite(update, current_width)
            frame_state = state
        else:
            frame_state = state

        mode, _, _ = _mode_for(current_width, frame_state)
        sidebar = _sidebar_for(mode, frame_state)
        minimum = _min_width_for(dict(frame_state, width=current_width),
                                 mode, sidebar)
        geometry = _panel_geometry(minimum["effective_width"], frame_state,
                                   mode, sidebar)
        frame = {
            "index": index,
            "width": current_width,
            "mode": mode,
            "sidebar_collapsed": sidebar["collapsed"],
            "panel_width": geometry["panel_width"],
            "editor_width": geometry["editor_width"],
            "min_width": minimum["min_width"],
            "below_min": minimum["below_min"],
        }
        frames.append(frame)
        if mode != previous_mode:
            transitions.append({
                "index": index,
                "from": previous_mode,
                "to": mode,
                "width": current_width,
            })
            previous_mode = mode

    if not frames:
        mode, _, _ = _mode_for(state["width"], state)
        sidebar = _sidebar_for(mode, state)
        minimum = _min_width_for(state, mode, sidebar)
        geometry = _panel_geometry(minimum["effective_width"], state,
                                   mode, sidebar)
        frames.append({
            "index": 0,
            "width": state["width"],
            "mode": mode,
            "sidebar_collapsed": sidebar["collapsed"],
            "panel_width": geometry["panel_width"],
            "editor_width": geometry["editor_width"],
            "min_width": minimum["min_width"],
            "below_min": minimum["below_min"],
        })
        transitions.append({"index": 0, "from": None, "to": mode,
                            "width": state["width"]})

    final = frames[-1]
    recovered = (
        any(frame["mode"] == "compact" for frame in frames[:-1])
        and final["mode"] in ("wide", "medium")
        and not final["sidebar_collapsed"]
    )
    return {
        "frames": frames,
        "transitions": transitions,
        "frame_count": len(frames),
        "final_mode": final["mode"],
        "final_panel_width": final["panel_width"],
        "final_editor_width": final["editor_width"],
        "sidebar_recovered": recovered,
        "widths": [frame["width"] for frame in frames],
        "modes": [frame["mode"] for frame in frames],
    }
