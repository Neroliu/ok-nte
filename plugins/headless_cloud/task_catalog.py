"""Chinese i18n loader & dynamic task/global config schema introspection for OK-NTE (ok-nte / 异环).

Zero-invasion: reads upstream ``i18n/zh_CN/LC_MESSAGES/ok.mo`` and ``src/config.py``
dynamically so upstream tasks and options automatically appear in Chinese on both the
Web Console and HTTP API.
"""

from __future__ import annotations

import ast
import copy
import gettext
import importlib
import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.task_catalog")

_FALLBACK_ZH: dict[str, str] = {
    "DailyRoutineTask": "日常任务",
    "Daily Routine": "日常任务",
    "Routine Items": "日常执行项目",
    "DailyClaimTask": "日常领取",
    "AnomalyTask": "异象界域",
    "AnomalyHunter": "异象追猎",
    "AnomalyPilgrimage": "异象巡礼",
    "CoffeeTask": "一咖舍",
    "FountainTask": "喷泉签到",
    "FurnitureTask": "异象家具",
    "GiftTask": "羁遇赠礼",
    "CinemaDateTask": "影院约会",
    "StoreTask": "商店购买",
    "FishingTask": "自动钓鱼",
    "AutoHeistTask": "自动粉爪大劫案",
    "AutoRewindCoinTask": "自动倒带投币",
    "AutoShopExchangeTask": "自动商店兑换",
    "DSDFarmTask": "九百九十九夜",
    "LauncherTask": "启动游戏",
    "Start Game": "启动游戏",
    "Exit After Task": "任务完成后退出游戏",
    "Exit the Game and the App after Successfully Executing the Task": "成功执行任务后自动退出游戏和程序",
    "_enabled": "启用此触发器",
    "auto": "自动",
    "disabled": "禁用",
    "DefaultRenderDevice": "默认输出设备",
    "char": "角色",
    "is_current_char": "当前出场角色",
    "prefer_char_methods": "优先使用角色方法",
    "Game Hotkey Config": "游戏热键配置",
    "Monthly Card Config": "月卡配置",
    "Sound Trigger Config": "声音触发配置",
    "Background Audio Routing": "后台音频路由",
    "onetime": "单次任务",
    "trigger": "触发器任务",
    "No": "否",
    "Yes": "是",
}

_FALLBACK_FIELD_DESCRIPTIONS: dict[str, str] = {
    "Routine Items": "勾选日常任务中要依次执行的子项目（异象界域与异象追猎互斥）",
}

_ROUTINE_ITEM_FALLBACK_META: dict[str, dict[str, Any]] = {
    "anomaly_pilgrimage": {"label": "异象巡礼", "exclusive_group": None},
    "daily_anomaly": {"label": "异象界域", "exclusive_group": "daily_anomaly"},
    "daily_anomaly_hunter": {"label": "异象追猎", "exclusive_group": "daily_anomaly"},
    "coffee": {"label": "一咖舍", "exclusive_group": None},
    "daily_claim": {"label": "日常领取", "exclusive_group": None},
    "cinema_date": {"label": "影院约会", "exclusive_group": None},
    "fountain": {"label": "喷泉签到", "exclusive_group": None},
    "furniture": {"label": "异象家具", "exclusive_group": None},
    "gift": {"label": "羁遇赠礼", "exclusive_group": None},
    "store_purchase": {"label": "商店购买", "exclusive_group": None},
}

_ROUTINE_ITEM_DEFAULT_LIST: list[dict[str, Any]] = [
    {"id": "anomaly_pilgrimage", "enabled": False},
    {"id": "daily_anomaly", "enabled": True},
    {"id": "daily_anomaly_hunter", "enabled": False},
    {"id": "coffee", "enabled": False},
    {"id": "daily_claim", "enabled": True},
    {"id": "cinema_date", "enabled": False},
    {"id": "fountain", "enabled": False},
    {"id": "furniture", "enabled": False},
    {"id": "gift", "enabled": False},
    {"id": "store_purchase", "enabled": False},
]

_HIDDEN_TASKS = {"LauncherTask"}
_ALWAYS_VISIBLE_TASKS = {"DailyRoutineTask"}

_PILGRIMAGE_TASK_CLASS = "AnomalyPilgrimage"
_PILGRIMAGE_ROUTINE_ID = "anomaly_pilgrimage"
_DAILY_ROUTINE_CONFIGS_FILE = "DailyRoutineTaskConfigs.json"
_PILGRIMAGE_CONF_TARGET = "目标"
_PILGRIMAGE_CONF_START_DAY = "每周开始运行日"
_PILGRIMAGE_CONF_START_DATE = "轮换起始日期"
_PILGRIMAGE_DAILY_ONLY_KEYS = (_PILGRIMAGE_CONF_START_DAY, _PILGRIMAGE_CONF_START_DATE)
_PILGRIMAGE_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_PILGRIMAGE_DAILY_DEFAULTS: dict[str, Any] = {
    _PILGRIMAGE_CONF_START_DAY: "周五",
    _PILGRIMAGE_CONF_START_DATE: "",
}
_PILGRIMAGE_DAILY_DESCRIPTIONS: dict[str, str] = {
    _PILGRIMAGE_CONF_START_DAY: "仅在日常任务中启用异象巡礼时生效：每周从哪一天开始执行",
    _PILGRIMAGE_CONF_START_DATE: "仅在日常任务中启用异象巡礼时生效：YYYY-MM-DD 起始轮换日期，留空不偏移",
}
_PILGRIMAGE_DAILY_TYPES: dict[str, dict[str, Any]] = {
    _PILGRIMAGE_CONF_START_DAY: {"type": "drop_down", "options": list(_PILGRIMAGE_WEEKDAYS)},
}

_ANOMALY_TASK_CLASS = "AnomalyTask"
_ANOMALY_ROUTINE_ID = "daily_anomaly"
_ANOMALY_CONF_STAMINA = "目标消耗体力"
_ANOMALY_CONF_TASK_TYPE = "任务类型"
_ANOMALY_CONF_EXP_TARGET = "具体奖励目标"
_ANOMALY_CONF_ABILITY_ID = "异能材料序号"
_ANOMALY_CONF_ARC_ID = "弧盘材料序号"
_ANOMALY_CONF_CONSOLE_ID = "空幕序号"
_ANOMALY_CONF_CYCLE_MODE = "循环模式"
_ANOMALY_CONF_CUSTOM_CYCLE = "循环序列"
_ANOMALY_CONF_REWARD_COUNT = "领取奖励次数"
_ANOMALY_DAILY_ONLY_KEYS = (
    _ANOMALY_CONF_STAMINA,
    _ANOMALY_CONF_CYCLE_MODE,
    _ANOMALY_CONF_CUSTOM_CYCLE,
)
_ANOMALY_STANDALONE_ONLY_KEYS = (_ANOMALY_CONF_REWARD_COUNT,)
_ANOMALY_SHARED_KEYS = (
    _ANOMALY_CONF_TASK_TYPE,
    _ANOMALY_CONF_EXP_TARGET,
    _ANOMALY_CONF_ABILITY_ID,
    _ANOMALY_CONF_ARC_ID,
    _ANOMALY_CONF_CONSOLE_ID,
)
_ANOMALY_TASK_TYPES = ("经验与甲硬币", "异能升级材料", "弧盘突破材料", "空幕")
_ANOMALY_EXP_TARGETS = ("角色经验", "弧盘经验", "甲硬币")
_ANOMALY_CYCLE_MODES = ("停用", "自动循环序号/目标", "自定义循环")
_ANOMALY_CUSTOM_CYCLE_OPTIONS = (
    "角色经验",
    "弧盘经验",
    "甲硬币",
    "异能升级材料: 1",
    "异能升级材料: 2",
    "异能升级材料: 3",
    "异能升级材料: 4",
    "异能升级材料: 5",
    "弧盘突破材料: 1",
    "弧盘突破材料: 2",
    "弧盘突破材料: 3",
    "弧盘突破材料: 4",
    "弧盘突破材料: 5",
    "空幕: 1",
    "空幕: 2",
    "空幕: 3",
    "空幕: 4",
    "空幕: 5",
    "空幕: 6",
)
_ANOMALY_TASK_DEFAULTS: dict[str, Any] = {
    _ANOMALY_CONF_STAMINA: 180,
    _ANOMALY_CONF_TASK_TYPE: "经验与甲硬币",
    _ANOMALY_CONF_EXP_TARGET: "角色经验",
    _ANOMALY_CONF_ABILITY_ID: 1,
    _ANOMALY_CONF_ARC_ID: 1,
    _ANOMALY_CONF_CONSOLE_ID: 1,
    _ANOMALY_CONF_CYCLE_MODE: "停用",
    _ANOMALY_CONF_CUSTOM_CYCLE: [],
    _ANOMALY_CONF_REWARD_COUNT: 0,
}
_ANOMALY_TASK_TYPES_SPEC: dict[str, dict[str, Any]] = {
    _ANOMALY_CONF_STAMINA: {"min": 0},
    _ANOMALY_CONF_TASK_TYPE: {
        "type": "drop_down",
        "options": list(_ANOMALY_TASK_TYPES),
        "sub_configs": {
            "经验与甲硬币": [_ANOMALY_CONF_EXP_TARGET],
            "异能升级材料": [_ANOMALY_CONF_ABILITY_ID],
            "弧盘突破材料": [_ANOMALY_CONF_ARC_ID],
            "空幕": [_ANOMALY_CONF_CONSOLE_ID],
        },
    },
    _ANOMALY_CONF_EXP_TARGET: {
        "type": "drop_down",
        "options": list(_ANOMALY_EXP_TARGETS),
    },
    _ANOMALY_CONF_ABILITY_ID: {"min": 1, "max": 5},
    _ANOMALY_CONF_ARC_ID: {"min": 1, "max": 5},
    _ANOMALY_CONF_CONSOLE_ID: {"min": 1, "max": 6},
    _ANOMALY_CONF_CYCLE_MODE: {
        "type": "drop_down",
        "options": list(_ANOMALY_CYCLE_MODES),
        "sub_configs": {"自定义循环": [_ANOMALY_CONF_CUSTOM_CYCLE]},
    },
    _ANOMALY_CONF_CUSTOM_CYCLE: {
        "options_available": list(_ANOMALY_CUSTOM_CYCLE_OPTIONS),
        "allow_duplication": False,
    },
    _ANOMALY_CONF_REWARD_COUNT: {"min": 0},
}
_ANOMALY_TASK_DESCRIPTIONS: dict[str, str] = {
    _ANOMALY_CONF_STAMINA: "仅在日常任务中启用异象界域时生效：今日累计消耗体力目标（每份奖励40体力，已达180体力或100活跃度跳过）",
    _ANOMALY_CONF_TASK_TYPE: "选择要进行的异象界域副本类型",
    _ANOMALY_CONF_EXP_TARGET: "选择经验与甲硬币的具体奖励目标",
    _ANOMALY_CONF_ABILITY_ID: "选择异能升级材料列表中的第几个项目 (1-5)",
    _ANOMALY_CONF_ARC_ID: "选择弧盘突破材料列表中的第几个项目 (1-5)",
    _ANOMALY_CONF_CONSOLE_ID: "选择空幕列表中的第几个项目 (1-6)",
    _ANOMALY_CONF_CYCLE_MODE: "仅在日常任务中生效：本次日常完成后是否自动切换下次目标",
    _ANOMALY_CONF_CUSTOM_CYCLE: "仅在日常任务中生效：自定义循环模式下按列表顺序轮换",
}

_HUNTER_TASK_CLASS = "AnomalyHunter"
_HUNTER_ROUTINE_ID = "daily_anomaly_hunter"
_HUNTER_CONF_TARGET = "追猎目标"
_HUNTER_CONF_KEEP_DUNGEON = "领奖失败时留在副本"
_HUNTER_DAILY_ONLY_KEYS = (_ANOMALY_CONF_STAMINA,)
_HUNTER_STANDALONE_ONLY_KEYS = (_ANOMALY_CONF_REWARD_COUNT, _HUNTER_CONF_KEEP_DUNGEON)
_HUNTER_DAILY_DEFAULTS: dict[str, Any] = {
    _ANOMALY_CONF_STAMINA: 180,
}
_HUNTER_DAILY_TYPES: dict[str, dict[str, Any]] = {
    _ANOMALY_CONF_STAMINA: {"min": 0},
}
_HUNTER_DAILY_DESCRIPTIONS: dict[str, str] = {
    _ANOMALY_CONF_STAMINA: "仅在日常任务中启用异象追猎时生效：今日累计消耗体力目标（每份奖励60体力，已达180体力或100活跃度跳过）",
}

_FALLBACK_CONFIG_TASKS: dict[str, list[tuple[str, str]]] = {
    "onetime": [
        ("src.tasks.onetime.LauncherTask", "LauncherTask"),
        ("src.tasks.daily.DailyRoutineTask", "DailyRoutineTask"),
        ("src.tasks.onetime.FishingTask", "FishingTask"),
        ("src.tasks.onetime.AnomalyTask", "AnomalyTask"),
        ("src.tasks.onetime.AnomalyHunter", "AnomalyHunter"),
        ("src.tasks.onetime.AnomalyPilgrimage", "AnomalyPilgrimage"),
        ("src.tasks.onetime.RhythmTask", "RhythmTask"),
        ("src.tasks.onetime.OwnerSelectionTask", "OwnerSelectionTask"),
        ("src.tasks.onetime.AutoHeistTask", "AutoHeistTask"),
        ("src.tasks.onetime.BagelAITools", "BagelAITools"),
        ("src.tasks.onetime.WhirlwindTask", "WhirlwindTask"),
        ("src.tasks.onetime.DSDFarmTask", "DSDFarmTask"),
        ("src.tasks.onetime.VolleyballTask", "VolleyballTask"),
        ("src.tasks.onetime.DartTask", "DartTask"),
        ("src.tasks.onetime.TracklessRealmTask", "TracklessRealmTask"),
        ("src.tasks.onetime.AutoRewindCoinTask", "AutoRewindCoinTask"),
        ("src.tasks.onetime.AutoShopExchangeTask", "AutoShopExchangeTask"),
        ("src.tasks.onetime.FishFrenzyTask", "FishFrenzyTask"),
        ("src.tasks.daily.DailyClaimTask", "DailyClaimTask"),
        ("src.tasks.daily.GiftTask", "GiftTask"),
        ("src.tasks.daily.CoffeeTask", "CoffeeTask"),
        ("src.tasks.daily.FountainTask", "FountainTask"),
        ("src.tasks.daily.FurnitureTask", "FurnitureTask"),
        ("src.tasks.daily.CinemaDateTask", "CinemaDateTask"),
        ("src.tasks.daily.StoreTask", "StoreTask"),
    ],
    "trigger": [
        ("src.tasks.trigger.AutoCombatTask", "AutoCombatTask"),
        ("src.tasks.trigger.SoundTriggerTask", "SoundTriggerTask"),
        ("src.tasks.trigger.SkipDialogTask", "SkipDialogTask"),
        ("src.tasks.trigger.FastTravelTask", "FastTravelTask"),
        ("src.tasks.trigger.HeistTask", "HeistTask"),
        ("src.tasks.trigger.AutoLoginTask", "AutoLoginTask"),
    ],
}


class ZhTranslator:
    """Loads ok-nte's zh_CN gettext catalog (ok.mo) and boss_names.json overrides using stdlib only."""

    def __init__(self, repo_root: Path):
        self._catalogs: list[gettext.GNUTranslations] = []
        self._boss_names_zh: dict[str, str] = {}

        candidates: list[Path] = [repo_root / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo"]
        try:
            import ok as _ok_mod

            ok_dir = Path(_ok_mod.__file__).resolve().parent
            candidates.append(ok_dir / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo")
        except Exception:
            pass

        seen: set[Path] = set()
        for mo_path in candidates:
            try:
                resolved = mo_path.resolve()
            except OSError:
                continue
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            try:
                with resolved.open("rb") as fp:
                    self._catalogs.append(gettext.GNUTranslations(fp))
            except Exception as e:
                logger.debug("Failed loading %s: %s", resolved, e)

        for folder in ("weeklyboss_item", "worldboss_item"):
            boss_path = repo_root / "assets" / "game" / folder / "boss_names.json"
            if not boss_path.is_file():
                continue
            try:
                raw = json.loads(boss_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for key, locales in raw.items():
                        if isinstance(key, str) and isinstance(locales, dict):
                            zh = locales.get("zh_CN")
                            if isinstance(zh, str) and zh.strip():
                                self._boss_names_zh[key] = zh.strip()
            except Exception as e:
                logger.debug("Failed loading %s: %s", boss_path, e)

    def tr(self, text: Any) -> str:
        if text is None:
            return ""
        s = str(text)
        if not s:
            return ""
        if s in self._boss_names_zh:
            return self._boss_names_zh[s]
        for cat in self._catalogs:
            val = cat.gettext(s)
            if val and val != s:
                return val
        return _FALLBACK_ZH.get(s, s)


def _list_boss_template_names(repo_root: Path, folder: str) -> list[str]:
    directory = repo_root / "assets" / "game" / folder
    if not directory.is_dir():
        return []
    try:
        paths = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        return [p.stem for p in paths if p.suffix.lower() == ".png" and p.is_file()]
    except OSError:
        return []


def _safe_literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def _is_lock_like(value: Any) -> bool:
    return hasattr(value, "acquire") and hasattr(value, "release") and not isinstance(value, type)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if callable(value) or _is_lock_like(value):
        return None
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items() if not callable(v) and not _is_lock_like(v)}
    return str(value)


def _safe_clone_meta(value: Any, _seen: set[int] | None = None) -> Any:
    """Deep-clone task/global config metadata without crashing on bound methods, locks, or ok.Config objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if callable(value) or _is_lock_like(value):
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return None
    if isinstance(value, Mapping):
        _seen.add(obj_id)
        try:
            return {k: _safe_clone_meta(v, _seen) for k, v in value.items()}
        finally:
            _seen.discard(obj_id)
    if isinstance(value, list):
        _seen.add(obj_id)
        try:
            return [_safe_clone_meta(v, _seen) for v in value]
        finally:
            _seen.discard(obj_id)
    if isinstance(value, tuple):
        _seen.add(obj_id)
        try:
            return tuple(_safe_clone_meta(v, _seen) for v in value)
        finally:
            _seen.discard(obj_id)
    if isinstance(value, set):
        _seen.add(obj_id)
        try:
            cloned = [_safe_clone_meta(v, _seen) for v in value]
            try:
                return set(cloned)
            except TypeError:
                return cloned
        finally:
            _seen.discard(obj_id)
    try:
        return copy.deepcopy(value)
    except Exception:
        return str(value)


def _parse_task_specs_from_config(repo_root: Path) -> dict[str, list[tuple[str, str]]]:
    cfg_file = repo_root / "src" / "config.py"
    if not cfg_file.is_file():
        return copy.deepcopy(_FALLBACK_CONFIG_TASKS)
    try:
        tree = ast.parse(cfg_file.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "config" and isinstance(node.value, ast.Dict):
                        out: dict[str, list[tuple[str, str]]] = {"onetime": [], "trigger": []}
                        for k_node, v_node in zip(node.value.keys, node.value.values):
                            if not isinstance(k_node, ast.Constant):
                                continue
                            if k_node.value == "onetime_tasks" and isinstance(v_node, ast.List):
                                for elt in v_node.elts:
                                    pair = _safe_literal(elt)
                                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                                        out["onetime"].append((str(pair[0]), str(pair[1])))
                            elif k_node.value == "trigger_tasks" and isinstance(v_node, ast.List):
                                for elt in v_node.elts:
                                    pair = _safe_literal(elt)
                                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                                        out["trigger"].append((str(pair[0]), str(pair[1])))
                        if out["onetime"] or out["trigger"]:
                            return out
    except Exception as e:
        logger.debug("AST parse of src/config.py failed: %s", e)
    return copy.deepcopy(_FALLBACK_CONFIG_TASKS)


def _is_routine_items_value(val: Any) -> bool:
    return (
        isinstance(val, list)
        and len(val) > 0
        and all(isinstance(x, dict) and "id" in x and "enabled" in x for x in val)
    )


def _infer_field_type(
    default_val: Any,
    cfg_type: dict[str, Any] | None,
    *,
    key: str = "",
) -> tuple[str, str]:
    """Return (legacy_type, ui_kind) for both API compatibility and dynamic Web Console rendering."""
    if key == "Routine Items" or _is_routine_items_value(default_val):
        return "routine_items", "routine_items"
    if isinstance(cfg_type, dict):
        t = str(cfg_type.get("type") or "").strip().lower()
        if t in ("drop_down", "dropdown"):
            return "drop_down", "select"
        if t in ("multi_selection", "multiselection"):
            return "multi_selection", "multi_selection"
        if t in ("text_edit", "textarea"):
            return "text_edit", "multiline"
        if t == "button":
            return "button", "button"
        if isinstance(cfg_type.get("options_available"), (list, tuple)):
            return "multi_selection", "multi_selection"
        if t == "list":
            if isinstance(default_val, list) and any(isinstance(x, (dict, list)) for x in default_val):
                return "json", "json"
            return "list", "list"
    if isinstance(default_val, bool):
        return "bool", "boolean"
    if isinstance(default_val, int):
        return "int", "integer"
    if isinstance(default_val, float):
        return "float", "number"
    if isinstance(default_val, dict):
        return "json", "json"
    if isinstance(default_val, list):
        if any(isinstance(x, (dict, list)) for x in default_val):
            return "json", "json"
        return "list", "list"
    return "str", "string"


def _introspect_task_ast(repo_root: Path, module_path: str, class_name: str) -> dict[str, Any]:
    rel = Path(*module_path.split(".")).with_suffix(".py")
    src_path = repo_root / rel
    meta: dict[str, Any] = {
        "name": class_name,
        "description": "",
        "group_name": "",
        "visible": class_name not in _HIDDEN_TASKS,
        "default_config": {},
        "config_description": {},
        "config_type": {},
    }
    if not src_path.is_file():
        return meta
    try:
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                doc = ast.get_docstring(node)
                if doc:
                    meta["description"] = doc.splitlines()[0].strip()
                cls_consts: dict[str, Any] = {}
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                        val = _safe_literal(stmt.value)
                        if val is not None:
                            cls_consts[stmt.target.id] = val
                    elif isinstance(stmt, ast.Assign):
                        val = _safe_literal(stmt.value)
                        if val is not None:
                            for t in stmt.targets:
                                if isinstance(t, ast.Name):
                                    cls_consts[t.id] = val
                for stmt in node.body:
                    if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
                        for sub in ast.walk(stmt):
                            if isinstance(sub, ast.Assign) and len(sub.targets) == 1:
                                tgt = sub.targets[0]
                                if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                                    if tgt.attr in ("name", "description", "group_name"):
                                        v = _safe_literal(sub.value)
                                        if isinstance(v, str) and v:
                                            meta[tgt.attr] = v
                                    elif tgt.attr == "visible":
                                        v = _safe_literal(sub.value)
                                        if isinstance(v, bool):
                                            meta["visible"] = v
                                    elif tgt.attr in ("default_config", "config_description", "config_type"):
                                        v = _safe_literal(sub.value)
                                        if isinstance(v, dict):
                                            meta[tgt.attr].update(v)
                            elif (
                                isinstance(sub, ast.Call)
                                and isinstance(sub.func, ast.Attribute)
                                and sub.func.attr == "update"
                                and isinstance(sub.func.value, ast.Attribute)
                                and isinstance(sub.func.value.value, ast.Name)
                                and sub.func.value.value.id == "self"
                                and sub.func.value.attr in ("default_config", "config_description", "config_type")
                                and sub.args
                            ):
                                arg = sub.args[0]
                                if isinstance(arg, ast.Dict):
                                    for kn, vn in zip(arg.keys, arg.values):
                                        if kn is None:
                                            continue
                                        k = _safe_literal(kn)
                                        if k is None and isinstance(kn, ast.Attribute) and kn.attr in cls_consts:
                                            k = cls_consts[kn.attr]
                                        v = _safe_literal(vn)
                                        if v is None and isinstance(vn, ast.Attribute) and vn.attr in cls_consts:
                                            v = cls_consts[vn.attr]
                                        if isinstance(k, str) and v is not None:
                                            meta[sub.func.value.attr][k] = v
                break
    except Exception as e:
        logger.debug("AST introspect failed for %s.%s: %s", module_path, class_name, e)
    if class_name == "DailyRoutineTask" and "Routine Items" not in meta["default_config"]:
        meta["default_config"]["Routine Items"] = copy.deepcopy(_ROUTINE_ITEM_DEFAULT_LIST)
    return meta


class _StubLocale:
    def name(self) -> str:
        return "zh_CN"


class _StubGlobalConfig:
    def get_config(self, _name: str) -> dict[str, Any]:
        return {}


class _StubExecutor:
    """Minimal non-GUI stub for lightweight task schema introspection without booting OK/OCR."""

    def __init__(self, config_folder: str):
        self.config_folder = config_folder
        self.debug = False
        self.debug_mode = False
        self.config: dict[str, Any] = {}
        self.global_config = _StubGlobalConfig()
        self.locale = _StubLocale()

    def __getattr__(self, _name: str) -> Any:
        return self

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        return None


class TaskCatalog:
    """Provides Chinese task list, config schemas, and global config read/write for OK-NTE."""

    def __init__(self, repo_root: Path, configs_dir: Path):
        self.repo_root = Path(repo_root)
        self.configs_dir = Path(configs_dir)
        self.translator = ZhTranslator(self.repo_root)
        self._schema_cache: dict[str, dict[str, Any]] = {}
        self._routine_meta_cache: dict[str, dict[str, Any]] | None = None
        self._patches_applied = False

    def _get_routine_meta(self) -> dict[str, dict[str, Any]]:
        if self._routine_meta_cache is not None:
            return self._routine_meta_cache
        fallback_meta = copy.deepcopy(_ROUTINE_ITEM_FALLBACK_META)
        meta: dict[str, dict[str, Any]] = {}
        try:
            mod = importlib.import_module("src.tasks.daily.DailyRoutineTask")
            entries = getattr(mod, "DAILY_ROUTINE_ENTRIES", ()) or ()
            for entry in entries:
                tid = str(getattr(entry, "task_id", "") or "")
                if not tid:
                    continue
                task_cls = getattr(entry, "task_class", None)
                cls_name = getattr(task_cls, "__name__", "")
                task_const_name = getattr(task_cls, "TASK_NAME", "") if task_cls is not None else ""
                fallback_label = (
                    fallback_meta.get(tid, {}).get("label")
                    or (self._tr(str(task_const_name)) if task_const_name else "")
                    or self._tr(cls_name or tid)
                )
                meta[tid] = {
                    "label": fallback_label,
                    "exclusive_group": getattr(entry, "exclusive_group", None),
                }
        except Exception as e:
            logger.debug("Using fallback routine item labels: %s", e)
        if not meta:
            meta = fallback_meta
        self._routine_meta_cache = meta
        return meta

    def _apply_asset_option_fallbacks(
        self,
        class_name: str,
        default_cfg: dict[str, Any],
        cfg_type: dict[str, Any],
        cfg_desc: dict[str, Any] | None = None,
    ) -> None:
        """Ensure boss-item options populate from repo_root even when process cwd != repo_root."""
        if class_name == _PILGRIMAGE_TASK_CLASS:
            target_spec = cfg_type.get(_PILGRIMAGE_CONF_TARGET)
            existing = (
                target_spec.get("options_available")
                if isinstance(target_spec, dict)
                else None
            )
            if not existing:
                boss_opts = _list_boss_template_names(self.repo_root, "weeklyboss_item")
                if boss_opts:
                    merged_spec = dict(target_spec) if isinstance(target_spec, dict) else {"allow_duplication": True}
                    merged_spec["options_available"] = boss_opts
                    cfg_type[_PILGRIMAGE_CONF_TARGET] = merged_spec
            if _PILGRIMAGE_CONF_TARGET not in default_cfg:
                default_cfg[_PILGRIMAGE_CONF_TARGET] = []
            for key, default_val in _PILGRIMAGE_DAILY_DEFAULTS.items():
                default_cfg.setdefault(key, default_val)
            for key, type_spec in _PILGRIMAGE_DAILY_TYPES.items():
                cfg_type.setdefault(key, copy.deepcopy(type_spec))
            if isinstance(cfg_desc, dict):
                for key, desc_text in _PILGRIMAGE_DAILY_DESCRIPTIONS.items():
                    cfg_desc.setdefault(key, desc_text)
        elif class_name == _ANOMALY_TASK_CLASS:
            for key, default_val in _ANOMALY_TASK_DEFAULTS.items():
                default_cfg.setdefault(key, copy.deepcopy(default_val))
            for key, type_spec in _ANOMALY_TASK_TYPES_SPEC.items():
                existing_spec = cfg_type.get(key)
                if not isinstance(existing_spec, dict) or not existing_spec:
                    cfg_type[key] = copy.deepcopy(type_spec)
                else:
                    for sk, sv in type_spec.items():
                        if sk not in existing_spec or not existing_spec.get(sk):
                            existing_spec[sk] = copy.deepcopy(sv)
            if isinstance(cfg_desc, dict):
                for key, desc_text in _ANOMALY_TASK_DESCRIPTIONS.items():
                    cfg_desc.setdefault(key, desc_text)
        elif class_name == _HUNTER_TASK_CLASS:
            hunter_spec = cfg_type.get(_HUNTER_CONF_TARGET)
            existing = (
                hunter_spec.get("options")
                if isinstance(hunter_spec, dict)
                else None
            )
            if not existing:
                boss_opts = _list_boss_template_names(self.repo_root, "worldboss_item")
                if boss_opts:
                    merged_spec = dict(hunter_spec) if isinstance(hunter_spec, dict) else {"type": "drop_down"}
                    merged_spec.setdefault("type", "drop_down")
                    merged_spec["options"] = boss_opts
                    cfg_type[_HUNTER_CONF_TARGET] = merged_spec
                    if not default_cfg.get(_HUNTER_CONF_TARGET):
                        default_cfg[_HUNTER_CONF_TARGET] = boss_opts[0]
            for key, default_val in _HUNTER_DAILY_DEFAULTS.items():
                default_cfg.setdefault(key, copy.deepcopy(default_val))
            for key, type_spec in _HUNTER_DAILY_TYPES.items():
                cfg_type.setdefault(key, copy.deepcopy(type_spec))
            if isinstance(cfg_desc, dict):
                for key, desc_text in _HUNTER_DAILY_DESCRIPTIONS.items():
                    cfg_desc.setdefault(key, desc_text)

    def _normalize_routine_items_value(self, raw_value: Any) -> list[dict[str, Any]]:
        """Normalize Routine Items into DailyRoutineTask's list[{id, enabled}] format."""
        routine_meta = self._get_routine_meta()
        if isinstance(raw_value, list):
            if not raw_value:
                return [{"id": tid, "enabled": False} for tid in routine_meta]
            if all(isinstance(x, dict) and "id" in x for x in raw_value):
                normalized: list[dict[str, Any]] = []
                seen: set[str] = set()
                enabled_groups: set[str] = set()
                for item in raw_value:
                    tid = str(item.get("id") or "").strip()
                    if not tid or tid in seen:
                        continue
                    group = (routine_meta.get(tid) or {}).get("exclusive_group")
                    enabled = bool(item.get("enabled", False))
                    if enabled and group:
                        if group in enabled_groups:
                            enabled = False
                        else:
                            enabled_groups.add(str(group))
                    normalized.append({"id": tid, "enabled": enabled})
                    seen.add(tid)
                return normalized
            if all(isinstance(x, str) for x in raw_value):
                selected = {x.strip() for x in raw_value if x.strip()}
                normalized = []
                enabled_groups = set()
                for tid, info in routine_meta.items():
                    group = info.get("exclusive_group")
                    enabled = tid in selected
                    if enabled and group:
                        if group in enabled_groups:
                            enabled = False
                        else:
                            enabled_groups.add(str(group))
                    normalized.append({"id": tid, "enabled": enabled})
                return normalized
        return copy.deepcopy(_ROUTINE_ITEM_DEFAULT_LIST)

    def _introspect_task_schema(self, module_path: str, class_name: str) -> dict[str, Any]:
        cached = self._schema_cache.get(class_name)
        if cached is not None:
            return cached

        meta: dict[str, Any] | None = None
        try:
            if not self._patches_applied:
                from plugins.headless_cloud.hooks import install_non_gui_upstream_patches

                install_non_gui_upstream_patches()
                self._patches_applied = True
            mod = importlib.import_module(module_path)
            cls = getattr(mod, class_name)
            stub = _StubExecutor(str(self.configs_dir))
            inst = cls(stub, stub)
            raw_vis = getattr(inst, "visible", class_name not in _HIDDEN_TASKS)
            vis = bool(raw_vis) if isinstance(raw_vis, bool) else (class_name not in _HIDDEN_TASKS)
            meta = {
                "name": str(getattr(inst, "name", class_name) or class_name),
                "description": str(getattr(inst, "description", "") or ""),
                "group_name": str(getattr(inst, "group_name", "") or ""),
                "visible": vis,
                "default_config": _safe_clone_meta(getattr(inst, "default_config", {}) or {}),
                "config_description": _safe_clone_meta(getattr(inst, "config_description", {}) or {}),
                "config_type": _safe_clone_meta(getattr(inst, "config_type", {}) or {}),
            }
        except Exception as e:
            logger.debug("Lightweight stub introspect failed for %s.%s, falling back to AST: %s", module_path, class_name, e)
            meta = _introspect_task_ast(self.repo_root, module_path, class_name)

        self._apply_asset_option_fallbacks(
            class_name, meta["default_config"], meta["config_type"], meta["config_description"]
        )
        self._schema_cache[class_name] = meta
        return meta

    def _tr(self, text: str) -> str:
        return self.translator.tr(text)

    def _task_config_file(self, class_name: str) -> Path:
        return self.configs_dir / f"{class_name}.json"

    def _daily_routine_configs_file(self) -> Path:
        return self.configs_dir / _DAILY_ROUTINE_CONFIGS_FILE

    def _read_json(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _read_daily_routine_entry(self, routine_id: str, *, ok_inst: Any = None) -> dict[str, Any]:
        disk_all = self._read_json(self._daily_routine_configs_file())
        disk_entry = disk_all.get(routine_id)
        merged: dict[str, Any] = dict(disk_entry) if isinstance(disk_entry, dict) else {}
        live_daily = self._live_task_map(ok_inst).get("DailyRoutineTask")
        live_store = getattr(live_daily, "routine_task_configs", None)
        if isinstance(live_store, Mapping):
            live_entry = live_store.get(routine_id)
            if isinstance(live_entry, Mapping):
                for k, v in live_entry.items():
                    if k not in merged:
                        merged[k] = _safe_clone_meta(v)
        return merged

    def _sync_daily_routine_entry(
        self,
        routine_id: str,
        updates: dict[str, Any],
        *,
        ok_inst: Any = None,
    ) -> dict[str, Any]:
        """Atomically sync a subtask entry into DailyRoutineTaskConfigs.json & live DailyRoutineTask."""
        daily_path = self._daily_routine_configs_file()
        existing_all = self._read_json(daily_path)
        if not isinstance(existing_all, dict):
            existing_all = {}
        existing_entry = existing_all.get(routine_id)
        updated_entry: dict[str, Any] = dict(existing_entry) if isinstance(existing_entry, dict) else {}
        for k, v in updates.items():
            updated_entry[k] = copy.deepcopy(v)
        existing_all[routine_id] = updated_entry
        self._write_json(daily_path, existing_all)

        live_daily = self._live_task_map(ok_inst).get("DailyRoutineTask")
        live_store = getattr(live_daily, "routine_task_configs", None)
        if isinstance(live_store, dict):
            try:
                live_store[routine_id] = copy.deepcopy(updated_entry)
            except Exception as exc:
                logger.debug("Failed syncing live DailyRoutineTask.routine_task_configs[%s]: %s", routine_id, exc)
        return updated_entry

    def _read_daily_pilgrimage_entry(self, *, ok_inst: Any = None) -> dict[str, Any]:
        return self._read_daily_routine_entry(_PILGRIMAGE_ROUTINE_ID, ok_inst=ok_inst)

    def _sync_daily_pilgrimage_config(
        self,
        *,
        targets: list[str],
        start_day: str,
        start_date: str,
        ok_inst: Any = None,
    ) -> dict[str, Any]:
        """Atomically sync anomaly_pilgrimage fields into DailyRoutineTaskConfigs.json & live DailyRoutineTask."""
        return self._sync_daily_routine_entry(
            _PILGRIMAGE_ROUTINE_ID,
            {
                _PILGRIMAGE_CONF_TARGET: list(targets),
                _PILGRIMAGE_CONF_START_DAY: (
                    start_day
                    if start_day in _PILGRIMAGE_WEEKDAYS
                    else _PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DAY]
                ),
                _PILGRIMAGE_CONF_START_DATE: str(start_date or "").strip(),
            },
            ok_inst=ok_inst,
        )

    def ensure_daily_pilgrimage_config_synced(self, *, ok_inst: Any = None) -> bool:
        """Backfill DailyRoutineTaskConfigs['anomaly_pilgrimage']['目标'] from AnomalyPilgrimage.json if empty."""
        standalone_cfg = self._read_json(self._task_config_file(_PILGRIMAGE_TASK_CLASS))
        standalone_targets = standalone_cfg.get(_PILGRIMAGE_CONF_TARGET)
        if not isinstance(standalone_targets, list) or not standalone_targets:
            return False

        daily_entry = self._read_daily_pilgrimage_entry(ok_inst=ok_inst)
        daily_targets = daily_entry.get(_PILGRIMAGE_CONF_TARGET)
        if isinstance(daily_targets, list) and len(daily_targets) > 0:
            return False

        start_day = str(
            daily_entry.get(_PILGRIMAGE_CONF_START_DAY) or _PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DAY]
        )
        start_date = str(
            daily_entry.get(_PILGRIMAGE_CONF_START_DATE, _PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DATE])
            or ""
        ).strip()
        self._sync_daily_pilgrimage_config(
            targets=[str(x) for x in standalone_targets if x is not None and str(x).strip()],
            start_day=start_day,
            start_date=start_date,
            ok_inst=ok_inst,
        )
        logger.info(
            "Backfilled DailyRoutineTaskConfigs['anomaly_pilgrimage']['目标'] from AnomalyPilgrimage.json (%d target(s)).",
            len(standalone_targets),
        )
        return True

    def ensure_daily_routine_configs_synced(self, *, ok_inst: Any = None) -> bool:
        """Backfill missing daily_anomaly / daily_anomaly_hunter / anomaly_pilgrimage entries from standalone JSONs."""
        changed = self.ensure_daily_pilgrimage_config_synced(ok_inst=ok_inst)

        anomaly_standalone = self._read_json(self._task_config_file(_ANOMALY_TASK_CLASS))
        if anomaly_standalone:
            daily_anomaly = self._read_daily_routine_entry(_ANOMALY_ROUTINE_ID, ok_inst=ok_inst)
            missing_anomaly = {
                k: anomaly_standalone[k]
                for k in _ANOMALY_SHARED_KEYS
                if k in anomaly_standalone and k not in daily_anomaly
            }
            if missing_anomaly:
                self._sync_daily_routine_entry(_ANOMALY_ROUTINE_ID, missing_anomaly, ok_inst=ok_inst)
                changed = True

        hunter_standalone = self._read_json(self._task_config_file(_HUNTER_TASK_CLASS))
        hunter_target = str(hunter_standalone.get(_HUNTER_CONF_TARGET) or "").strip()
        if hunter_target:
            daily_hunter = self._read_daily_routine_entry(_HUNTER_ROUTINE_ID, ok_inst=ok_inst)
            if not str(daily_hunter.get(_HUNTER_CONF_TARGET) or "").strip():
                self._sync_daily_routine_entry(
                    _HUNTER_ROUTINE_ID,
                    {_HUNTER_CONF_TARGET: hunter_target},
                    ok_inst=ok_inst,
                )
                changed = True

        return changed

    def _live_task_map(self, ok_inst: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if ok_inst is None:
            return out
        executor = getattr(ok_inst, "task_executor", None) or getattr(ok_inst, "executor", None)
        if executor is None:
            return out
        for t in list(getattr(executor, "onetime_tasks", []) or []) + list(getattr(executor, "trigger_tasks", []) or []):
            out[type(t).__name__] = t
        return out

    def list_tasks(self, *, ok_inst: Any = None) -> list[dict[str, Any]]:
        specs = _parse_task_specs_from_config(self.repo_root)
        live = self._live_task_map(ok_inst)
        entries: list[dict[str, Any]] = []
        idx = 0
        for kind in ("onetime", "trigger"):
            for mod_path, cls_name in specs.get(kind, []):
                live_obj = live.get(cls_name)
                if live_obj is not None:
                    raw_name = str(getattr(live_obj, "name", cls_name) or cls_name)
                    raw_desc = str(getattr(live_obj, "description", "") or "")
                    raw_group = str(getattr(live_obj, "group_name", "") or "")
                    visible = (
                        True
                        if cls_name in _ALWAYS_VISIBLE_TASKS
                        else bool(getattr(live_obj, "visible", cls_name not in _HIDDEN_TASKS))
                    )
                    default_cfg = dict(getattr(live_obj, "default_config", {}) or {})
                    if cls_name == _PILGRIMAGE_TASK_CLASS:
                        for dk, dv in _PILGRIMAGE_DAILY_DEFAULTS.items():
                            default_cfg.setdefault(dk, dv)
                    elif cls_name == _ANOMALY_TASK_CLASS:
                        for dk, dv in _ANOMALY_TASK_DEFAULTS.items():
                            default_cfg.setdefault(dk, copy.deepcopy(dv))
                    elif cls_name == _HUNTER_TASK_CLASS:
                        for dk, dv in _HUNTER_DAILY_DEFAULTS.items():
                            default_cfg.setdefault(dk, copy.deepcopy(dv))
                else:
                    schema = self._introspect_task_schema(mod_path, cls_name)
                    raw_name = schema["name"]
                    raw_desc = schema["description"]
                    raw_group = schema["group_name"]
                    visible = (
                        True
                        if cls_name in _ALWAYS_VISIBLE_TASKS
                        else bool(schema.get("visible", cls_name not in _HIDDEN_TASKS))
                    )
                    default_cfg = dict(schema["default_config"])

                disk_cfg = self._read_json(self._task_config_file(cls_name))
                cfg_count = len(set(default_cfg.keys()) | set(disk_cfg.keys()))
                zh_name = self._tr(raw_name)
                entries.append(
                    {
                        "index": idx,
                        "class_name": cls_name,
                        "module": mod_path,
                        "kind": kind,
                        "kind_zh": self._tr(kind),
                        "name": zh_name,
                        "raw_name": raw_name,
                        "description": self._tr(raw_desc),
                        "group": self._tr(raw_group) if raw_group else ("日常与业务" if kind == "onetime" else "触发器"),
                        "visible": visible,
                        "has_config": cfg_count > 0,
                        "config_count": cfg_count,
                    }
                )
                idx += 1
        return entries

    def resolve_task_entry(self, selector: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        tasks = self.list_tasks(ok_inst=ok_inst)
        if isinstance(selector, int) or (isinstance(selector, str) and selector.isdigit()):
            i = int(selector)
            if 0 <= i < len(tasks):
                return tasks[i]
        needle = str(selector or "").strip().lower()
        for t in tasks:
            if needle in (t["class_name"].lower(), t["name"].lower(), t["raw_name"].lower()):
                return t
        for t in tasks:
            if needle and (needle in t["class_name"].lower() or needle in t["name"].lower()):
                return t
        raise ValueError(f"未找到任务: {selector}")

    def _build_fields(
        self,
        default_cfg: dict[str, Any],
        current_cfg: dict[str, Any],
        cfg_desc: dict[str, Any],
        cfg_type: dict[str, Any],
    ) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        all_keys = list(dict.fromkeys(list(default_cfg.keys()) + list(current_cfg.keys())))
        for key in all_keys:
            raw_type = cfg_type.get(key) if isinstance(cfg_type, dict) else None
            default_val = default_cfg.get(key)
            val = current_cfg.get(key, default_val)
            ftype, ui_kind = _infer_field_type(default_val if default_val is not None else val, raw_type, key=key)
            if ftype == "button":
                continue
            if isinstance(raw_type, dict) and raw_type.get("hidden") and ui_kind != "routine_items":
                continue
            options: list[Any] = []
            option_labels: dict[str, str] = {}
            raw_opts = None
            if isinstance(raw_type, dict):
                if isinstance(raw_type.get("options"), (list, tuple)):
                    raw_opts = raw_type["options"]
                elif isinstance(raw_type.get("options_available"), (list, tuple)):
                    raw_opts = raw_type["options_available"]
            if raw_opts is not None:
                for opt in raw_opts:
                    safe_opt = _json_safe(opt)
                    opt_label = self._tr(str(safe_opt))
                    options.append({"value": safe_opt, "label": opt_label})
                    option_labels[str(safe_opt)] = opt_label

            sub_configs: dict[str, list[str]] | None = None
            if isinstance(raw_type, dict) and isinstance(raw_type.get("sub_configs"), dict):
                sub_configs = {}
                for sk, sv in raw_type["sub_configs"].items():
                    if isinstance(sv, (list, tuple)):
                        sub_configs[str(sk)] = [str(x) for x in sv]
                    elif sv is not None:
                        sub_configs[str(sk)] = [str(sv)]

            raw_desc = str(cfg_desc.get(key, "") or "") if isinstance(cfg_desc, dict) else ""
            translated_desc = self._tr(raw_desc) if raw_desc else _FALLBACK_FIELD_DESCRIPTIONS.get(key, "")

            if ui_kind == "routine_items":
                routine_meta = self._get_routine_meta()
                if isinstance(val, list) and val and all(isinstance(x, str) for x in val):
                    val = self._normalize_routine_items_value(val)
                options = [{"value": tid, "label": info["label"]} for tid, info in routine_meta.items()]
                option_labels = {tid: info["label"] for tid, info in routine_meta.items()}

            field_entry: dict[str, Any] = {
                "key": key,
                "label": self._tr(key),
                "description": translated_desc,
                "type": ftype,
                "kind": ui_kind,
                "value": _json_safe(val),
                "default": _json_safe(default_val),
                "options": options,
            }
            if option_labels:
                field_entry["option_labels"] = option_labels
            if isinstance(raw_type, dict):
                if raw_type.get("min") is not None:
                    field_entry["minimum"] = raw_type["min"]
                if raw_type.get("max") is not None:
                    field_entry["maximum"] = raw_type["max"]
                if raw_type.get("allow_duplication"):
                    field_entry["allow_duplication"] = True
            if sub_configs:
                field_entry["sub_configs"] = sub_configs
            if ui_kind == "routine_items":
                field_entry["routine_meta"] = copy.deepcopy(self._get_routine_meta())
            fields.append(field_entry)
        return fields

    def get_task_config_detail(self, task_id: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        entry = self.resolve_task_entry(task_id, ok_inst=ok_inst)
        cls_name = entry["class_name"]
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None:
            default_cfg = _safe_clone_meta(getattr(live, "default_config", {}) or {})
            cfg_desc = _safe_clone_meta(getattr(live, "config_description", {}) or {})
            cfg_type = _safe_clone_meta(getattr(live, "config_type", {}) or {})
            live_cfg = _safe_clone_meta(getattr(live, "config", {}) or {})
        else:
            schema = self._introspect_task_schema(entry["module"], cls_name)
            default_cfg = _safe_clone_meta(schema["default_config"])
            cfg_desc = _safe_clone_meta(schema["config_description"])
            cfg_type = _safe_clone_meta(schema["config_type"])
            live_cfg = {}

        if isinstance(default_cfg, dict) and isinstance(cfg_type, dict):
            self._apply_asset_option_fallbacks(
                cls_name,
                default_cfg,
                cfg_type,
                cfg_desc if isinstance(cfg_desc, dict) else None,
            )
        disk_cfg = self._read_json(self._task_config_file(cls_name))
        merged = {
            **(default_cfg if isinstance(default_cfg, dict) else {}),
            **(live_cfg if isinstance(live_cfg, dict) else {}),
            **disk_cfg,
        }
        if cls_name == _PILGRIMAGE_TASK_CLASS:
            daily_entry = self._read_daily_pilgrimage_entry(ok_inst=ok_inst)
            for dk in _PILGRIMAGE_DAILY_ONLY_KEYS:
                if dk in daily_entry and daily_entry[dk] is not None:
                    merged[dk] = _safe_clone_meta(daily_entry[dk])
            if _PILGRIMAGE_CONF_TARGET not in disk_cfg and isinstance(daily_entry.get(_PILGRIMAGE_CONF_TARGET), list):
                merged[_PILGRIMAGE_CONF_TARGET] = list(daily_entry[_PILGRIMAGE_CONF_TARGET])
        elif cls_name == _ANOMALY_TASK_CLASS:
            daily_entry = self._read_daily_routine_entry(_ANOMALY_ROUTINE_ID, ok_inst=ok_inst)
            for dk in _ANOMALY_DAILY_ONLY_KEYS:
                if dk in daily_entry and daily_entry[dk] is not None:
                    merged[dk] = _safe_clone_meta(daily_entry[dk])
            for sk in _ANOMALY_SHARED_KEYS:
                if sk not in disk_cfg and sk in daily_entry and daily_entry[sk] is not None:
                    merged[sk] = _safe_clone_meta(daily_entry[sk])
        elif cls_name == _HUNTER_TASK_CLASS:
            daily_entry = self._read_daily_routine_entry(_HUNTER_ROUTINE_ID, ok_inst=ok_inst)
            for dk in _HUNTER_DAILY_ONLY_KEYS:
                if dk in daily_entry and daily_entry[dk] is not None:
                    merged[dk] = _safe_clone_meta(daily_entry[dk])
            if _HUNTER_CONF_TARGET not in disk_cfg and daily_entry.get(_HUNTER_CONF_TARGET):
                merged[_HUNTER_CONF_TARGET] = _safe_clone_meta(daily_entry[_HUNTER_CONF_TARGET])
        fields = self._build_fields(
            default_cfg if isinstance(default_cfg, dict) else {},
            merged,
            cfg_desc if isinstance(cfg_desc, dict) else {},
            cfg_type if isinstance(cfg_type, dict) else {},
        )
        config_zh = {f["label"]: f["value"] for f in fields}
        return {
            **entry,
            "config": _json_safe(merged),
            "config_zh": config_zh,
            "fields": fields,
        }

    def update_task_config(self, task_id: str | int, patch: dict[str, Any], *, ok_inst: Any = None) -> dict[str, Any]:
        detail = self.get_task_config_detail(task_id, ok_inst=ok_inst)
        cls_name = detail["class_name"]
        label_to_key = {f["label"]: f["key"] for f in detail["fields"]}
        current = dict(detail["config"])
        for k, v in (patch or {}).items():
            real_key = label_to_key.get(k, k)
            if real_key == "Routine Items":
                v = self._normalize_routine_items_value(v)
            current[real_key] = v

        if cls_name == _PILGRIMAGE_TASK_CLASS:
            raw_targets = current.get(_PILGRIMAGE_CONF_TARGET)
            targets = [str(x) for x in raw_targets if x is not None and str(x).strip()] if isinstance(raw_targets, list) else []
            start_day = str(
                current.get(_PILGRIMAGE_CONF_START_DAY) or _PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DAY]
            )
            if start_day not in _PILGRIMAGE_WEEKDAYS:
                start_day = _PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DAY]
            start_date = str(current.get(_PILGRIMAGE_CONF_START_DATE, "") or "").strip()

            standalone_cfg = {
                k: v for k, v in current.items() if k not in _PILGRIMAGE_DAILY_ONLY_KEYS
            }
            standalone_cfg[_PILGRIMAGE_CONF_TARGET] = list(targets)
            self._write_json(self._task_config_file(cls_name), standalone_cfg)
            self._sync_daily_pilgrimage_config(
                targets=targets,
                start_day=start_day,
                start_date=start_date,
                ok_inst=ok_inst,
            )
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_cfg.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

        if cls_name == _ANOMALY_TASK_CLASS:
            standalone_cfg = {
                k: v for k, v in current.items() if k not in _ANOMALY_DAILY_ONLY_KEYS
            }
            daily_updates = {
                k: v for k, v in current.items() if k not in _ANOMALY_STANDALONE_ONLY_KEYS
            }
            self._write_json(self._task_config_file(cls_name), standalone_cfg)
            self._sync_daily_routine_entry(_ANOMALY_ROUTINE_ID, daily_updates, ok_inst=ok_inst)
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_cfg.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

        if cls_name == _HUNTER_TASK_CLASS:
            standalone_cfg = {
                k: v for k, v in current.items() if k not in _HUNTER_DAILY_ONLY_KEYS
            }
            daily_updates = {
                k: v for k, v in current.items() if k not in _HUNTER_STANDALONE_ONLY_KEYS
            }
            self._write_json(self._task_config_file(cls_name), standalone_cfg)
            self._sync_daily_routine_entry(_HUNTER_ROUTINE_ID, daily_updates, ok_inst=ok_inst)
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_cfg.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

        self._write_json(self._task_config_file(cls_name), current)
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None and hasattr(live, "config"):
            try:
                for k, v in current.items():
                    live.config[k] = v
            except Exception:
                pass
        return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

    def reset_task_config(self, task_id: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        detail = self.get_task_config_detail(task_id, ok_inst=ok_inst)
        cls_name = detail["class_name"]
        defaults = {f["key"]: _safe_clone_meta(f["default"]) for f in detail["fields"] if f["default"] is not None}
        if cls_name == _PILGRIMAGE_TASK_CLASS:
            standalone_defaults = {
                k: v for k, v in defaults.items() if k not in _PILGRIMAGE_DAILY_ONLY_KEYS
            }
            standalone_defaults.setdefault(_PILGRIMAGE_CONF_TARGET, [])
            self._write_json(self._task_config_file(cls_name), standalone_defaults)
            self._sync_daily_pilgrimage_config(
                targets=[],
                start_day=_PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DAY],
                start_date=_PILGRIMAGE_DAILY_DEFAULTS[_PILGRIMAGE_CONF_START_DATE],
                ok_inst=ok_inst,
            )
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_defaults.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)
        if cls_name == _ANOMALY_TASK_CLASS:
            standalone_defaults = {
                k: v for k, v in defaults.items() if k not in _ANOMALY_DAILY_ONLY_KEYS
            }
            daily_defaults = {
                k: v for k, v in defaults.items() if k not in _ANOMALY_STANDALONE_ONLY_KEYS
            }
            self._write_json(self._task_config_file(cls_name), standalone_defaults)
            self._sync_daily_routine_entry(_ANOMALY_ROUTINE_ID, daily_defaults, ok_inst=ok_inst)
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_defaults.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)
        if cls_name == _HUNTER_TASK_CLASS:
            standalone_defaults = {
                k: v for k, v in defaults.items() if k not in _HUNTER_DAILY_ONLY_KEYS
            }
            daily_defaults = {
                k: v for k, v in defaults.items() if k not in _HUNTER_STANDALONE_ONLY_KEYS
            }
            self._write_json(self._task_config_file(cls_name), standalone_defaults)
            self._sync_daily_routine_entry(_HUNTER_ROUTINE_ID, daily_defaults, ok_inst=ok_inst)
            live = self._live_task_map(ok_inst).get(cls_name)
            if live is not None and hasattr(live, "config"):
                try:
                    for k, v in standalone_defaults.items():
                        live.config[k] = v
                except Exception:
                    pass
            return self.get_task_config_detail(cls_name, ok_inst=ok_inst)
        self._write_json(self._task_config_file(cls_name), defaults)
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None and hasattr(live, "config"):
            try:
                for k, v in defaults.items():
                    live.config[k] = v
            except Exception:
                pass
        return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

    def _collect_global_config_defs(self) -> list[dict[str, Any]]:
        defs: list[dict[str, Any]] = []
        try:
            cmod = importlib.import_module("src.config")
            cfg_dict = getattr(cmod, "config", {}) or {}
            for opt in cfg_dict.get("global_configs", []) or []:
                if hasattr(opt, "name"):
                    defs.append(
                        {
                            "name": str(opt.name),
                            "description": str(getattr(opt, "description", "") or ""),
                            "default_config": _safe_clone_meta(getattr(opt, "default_config", {}) or {}),
                            "config_description": _safe_clone_meta(getattr(opt, "config_description", {}) or {}),
                            "config_type": _safe_clone_meta(getattr(opt, "config_type", {}) or {}),
                        }
                    )
        except Exception as e:
            logger.debug("Global config introspection fallback: %s", e)

        if not defs:
            defs.extend(
                [
                    {
                        "name": "Game Hotkey Config",
                        "description": "游戏技能快捷键配置",
                        "default_config": {"Skill Key": "e", "Ultimate Key": "q", "Arc Key": "r", "Use QWERTY Physical Keys": False},
                        "config_description": {},
                        "config_type": {},
                    },
                    {
                        "name": "Monthly Card Config",
                        "description": "月卡弹窗检测配置",
                        "default_config": {"Check Monthly Card": True, "Monthly Card Time": 5},
                        "config_description": {},
                        "config_type": {},
                    },
                ]
            )
        return defs

    def list_global_configs(self, *, ok_inst: Any = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in self._collect_global_config_defs():
            name = item["name"]
            disk = self._read_json(self.configs_dir / f"{name}.json")
            merged = {**item["default_config"], **disk}
            fields = self._build_fields(item["default_config"], merged, item["config_description"], item["config_type"])
            out.append(
                {
                    "key": name,
                    "name": self._tr(name),
                    "description": self._tr(item["description"]),
                    "config": merged,
                    "fields": fields,
                }
            )
        return out

    def update_global_config(self, name: str, patch: dict[str, Any], *, ok_inst: Any = None) -> dict[str, Any]:
        target = None
        for item in self.list_global_configs(ok_inst=ok_inst):
            if name in (item["key"], item["name"]):
                target = item
                break
        if target is None:
            raise ValueError(f"未找到全局配置: {name}")
        label_to_key = {f["label"]: f["key"] for f in target["fields"]}
        merged = dict(target["config"])
        for k, v in (patch or {}).items():
            merged[label_to_key.get(k, k)] = v
        self._write_json(self.configs_dir / f"{target['key']}.json", merged)
        for item in self.list_global_configs(ok_inst=ok_inst):
            if item["key"] == target["key"]:
                return item
        return target
