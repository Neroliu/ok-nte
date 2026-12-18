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

_FALLBACK_CONFIG_TASKS: dict[str, list[tuple[str, str]]] = {
    "onetime": [
        ("src.tasks.LauncherTask", "LauncherTask"),
        ("src.tasks.daily.DailyRoutineTask", "DailyRoutineTask"),
        ("src.tasks.FishingTask", "FishingTask"),
        ("src.tasks.AnomalyTask", "AnomalyTask"),
        ("src.tasks.AnomalyHunter", "AnomalyHunter"),
        ("src.tasks.AnomalyPilgrimage", "AnomalyPilgrimage"),
        ("src.tasks.RhythmTask", "RhythmTask"),
        ("src.tasks.OwnerSelectionTask", "OwnerSelectionTask"),
        ("src.tasks.AutoHeistTask", "AutoHeistTask"),
        ("src.tasks.BagelAITools", "BagelAITools"),
        ("src.tasks.WhirlwindTask", "WhirlwindTask"),
        ("src.tasks.DSDFarmTask", "DSDFarmTask"),
        ("src.tasks.VolleyballTask", "VolleyballTask"),
        ("src.tasks.DartTask", "DartTask"),
        ("src.tasks.AutoRewindCoinTask", "AutoRewindCoinTask"),
        ("src.tasks.AutoShopExchangeTask", "AutoShopExchangeTask"),
        ("src.tasks.FishFrenzyTask", "FishFrenzyTask"),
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
    ) -> None:
        """Ensure boss-item options populate from repo_root even when process cwd != repo_root."""
        if class_name == "AnomalyPilgrimage":
            target_spec = cfg_type.get("目标")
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
                    cfg_type["目标"] = merged_spec
            if "目标" not in default_cfg:
                default_cfg["目标"] = []
        elif class_name == "AnomalyHunter":
            hunter_spec = cfg_type.get("追猎目标")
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
                    cfg_type["追猎目标"] = merged_spec
                    if not default_cfg.get("追猎目标"):
                        default_cfg["追猎目标"] = boss_opts[0]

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

        self._apply_asset_option_fallbacks(class_name, meta["default_config"], meta["config_type"])
        self._schema_cache[class_name] = meta
        return meta

    def _tr(self, text: str) -> str:
        return self.translator.tr(text)

    def _task_config_file(self, class_name: str) -> Path:
        return self.configs_dir / f"{class_name}.json"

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
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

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
            self._apply_asset_option_fallbacks(cls_name, default_cfg, cfg_type)
        disk_cfg = self._read_json(self._task_config_file(cls_name))
        merged = {
            **(default_cfg if isinstance(default_cfg, dict) else {}),
            **(live_cfg if isinstance(live_cfg, dict) else {}),
            **disk_cfg,
        }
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
