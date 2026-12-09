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
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.task_catalog")

_FALLBACK_ZH: dict[str, str] = {
    "DailyRoutineTask": "日常一条龙",
    "Daily Routine": "日常一条龙",
    "DailyClaimTask": "日常领取",
    "AnomalyTask": "异象委托",
    "AnomalyHunter": "异象狩猎",
    "AnomalyPilgrimage": "异象巡礼",
    "CoffeeTask": "咖啡店",
    "FountainTask": "许愿池",
    "FurnitureTask": "家具店",
    "GiftTask": "赠送礼物",
    "CinemaDateTask": "影院约会",
    "StoreTask": "商店采购",
    "FishingTask": "自动钓鱼",
    "AutoHeistTask": "自动劫案",
    "AutoRewindCoinTask": "自动刷回溯币",
    "AutoShopExchangeTask": "自动商店兑换",
    "DSDFarmTask": "DSD 刷取",
    "LauncherTask": "启动游戏",
    "Start Game": "启动游戏",
    "Game Hotkey Config": "游戏快捷键配置",
    "Monthly Card Config": "月卡检测配置",
    "Sound Trigger Config": "声音触发配置",
    "Background Audio Routing": "后台音频路由",
    "onetime": "单次任务",
    "trigger": "触发器任务",
    "No": "否",
    "Yes": "是",
}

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
    """Loads ok-nte's compiled Simplified Chinese gettext catalog (ok.mo) using stdlib only."""

    def __init__(self, repo_root: Path):
        self._catalog: gettext.NullTranslations = gettext.NullTranslations()
        mo_path = repo_root / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo"
        if mo_path.is_file():
            try:
                with mo_path.open("rb") as fp:
                    self._catalog = gettext.GNUTranslations(fp)
            except Exception as e:
                logger.debug("Failed loading %s: %s", mo_path, e)

    def tr(self, text: str) -> str:
        if not text:
            return ""
        val = self._catalog.gettext(text)
        if val and val != text:
            return val
        return _FALLBACK_ZH.get(text, text)


def _safe_literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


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


def _infer_field_type(default_val: Any, cfg_type: dict[str, Any] | None) -> tuple[str, str]:
    """Return (legacy_type, ui_kind) for both API compatibility and dynamic Web Console rendering."""
    if isinstance(cfg_type, dict):
        t = str(cfg_type.get("type") or "").strip().lower()
        if t in ("drop_down", "dropdown"):
            return "drop_down", "select"
        if t in ("multi_selection", "multiselection"):
            return "multi_selection", "multi_selection"
        if t in ("text_edit", "textarea"):
            return "text_edit", "multiline"
        if t == "list":
            return "list", "list"
        if t == "button":
            return "button", "button"
    if isinstance(default_val, bool):
        return "bool", "boolean"
    if isinstance(default_val, int):
        return "int", "integer"
    if isinstance(default_val, float):
        return "float", "number"
    if isinstance(default_val, list):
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
    return meta


class TaskCatalog:
    """Provides Chinese task list, config schemas, and global config read/write for OK-NTE."""

    def __init__(self, repo_root: Path, configs_dir: Path):
        self.repo_root = Path(repo_root)
        self.configs_dir = Path(configs_dir)
        self.translator = ZhTranslator(self.repo_root)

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
                    ast_meta = _introspect_task_ast(self.repo_root, mod_path, cls_name)
                    raw_name = ast_meta["name"]
                    raw_desc = ast_meta["description"]
                    raw_group = ast_meta["group_name"]
                    visible = (
                        True
                        if cls_name in _ALWAYS_VISIBLE_TASKS
                        else bool(ast_meta.get("visible", cls_name not in _HIDDEN_TASKS))
                    )
                    default_cfg = dict(ast_meta["default_config"])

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
            ftype, ui_kind = _infer_field_type(default_val if default_val is not None else val, raw_type)
            if ftype == "button":
                continue
            options: list[Any] = []
            if isinstance(raw_type, dict) and isinstance(raw_type.get("options"), list):
                options = [{"value": opt, "label": self._tr(str(opt))} for opt in raw_type["options"]]
            fields.append(
                {
                    "key": key,
                    "label": self._tr(key),
                    "description": self._tr(str(cfg_desc.get(key, "") or "")) if isinstance(cfg_desc, dict) else "",
                    "type": ftype,
                    "kind": ui_kind,
                    "value": val,
                    "default": default_val,
                    "options": options,
                }
            )
        return fields

    def get_task_config_detail(self, task_id: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        entry = self.resolve_task_entry(task_id, ok_inst=ok_inst)
        cls_name = entry["class_name"]
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None:
            default_cfg = copy.deepcopy(dict(getattr(live, "default_config", {}) or {}))
            cfg_desc = dict(getattr(live, "config_description", {}) or {})
            cfg_type = dict(getattr(live, "config_type", {}) or {})
            live_cfg = dict(getattr(live, "config", {}) or {})
        else:
            ast_meta = _introspect_task_ast(self.repo_root, entry["module"], cls_name)
            default_cfg = dict(ast_meta["default_config"])
            cfg_desc = dict(ast_meta["config_description"])
            cfg_type = dict(ast_meta["config_type"])
            live_cfg = {}

        disk_cfg = self._read_json(self._task_config_file(cls_name))
        merged = {**default_cfg, **live_cfg, **disk_cfg}
        fields = self._build_fields(default_cfg, merged, cfg_desc, cfg_type)
        config_zh = {f["label"]: f["value"] for f in fields}
        return {
            **entry,
            "config": merged,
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
        defaults = {f["key"]: f["default"] for f in detail["fields"] if f["default"] is not None}
        self._write_json(self._task_config_file(cls_name), defaults)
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
                            "default_config": dict(getattr(opt, "default_config", {}) or {}),
                            "config_description": dict(getattr(opt, "config_description", {}) or {}),
                            "config_type": dict(getattr(opt, "config_type", {}) or {}),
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
