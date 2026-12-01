"""Unified <1s Native Localization Scanner & Slot Injector (External + Multi-Column + Ren'Py + Unity + Unreal)."""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import polib
from ruamel.yaml import YAML

from extractors.subtitle_filter import (
    LocEntry,
    classify_entry_category,
    filter_entries_by_scope,
    is_translatable_string,
)
from extractors.unity_loc_table import (
    _XML_TEXT_ATTRS,
    _infer_lang_from_sample_texts,
    _sniff_single_csv_column,
    apply_unity_translations,
    diagnose_unity_empty_scan,
    extract_unity_slot_entries,
    is_known_lang_code,
    normalize_lang_token,
    scan_unity_loc_tables,
    sniff_csv_headers_from_text,
)
from extractors.unreal_locres import (
    apply_unreal_translations,
    diagnose_unreal_empty_scan,
    extract_unreal_slot_entries,
    scan_unreal_localization,
    scan_unreal_localization_detailed,
)
from safety_shield.encoding_guard import detect_encoding_and_eol, write_preserving_encoding

from core import get_app_dir

logger = logging.getLogger("sakuga.hub")

APP_DIR = get_app_dir(__file__)
RPATOOL_PATH = APP_DIR / "tools" / "rpatool.py"

EXTERNAL_LOC_DIRS = {
    "localization", "localisation", "languages", "language", "locale", "locales",
    "i18n", "l10n", "text", "texts", "lang", "langs", "tl", "translation", "translations",
    "data",  # RPG Maker www/data or data
}

EXTERNAL_EXTS = {
    ".json", ".csv", ".tsv", ".po", ".pot", ".xml", ".yaml", ".yml",
    ".ini", ".txt", ".rpy", ".loc", ".lang", ".strings", ".bytes",
    ".properties", ".cfg",
}
MULTI_COL_NON_LANG_HEADERS = {
    "key", "keys", "id", "string_id", "msgid", "msgctxt", "source", "original",
    "comment", "notes", "note", "context", "description", "category", "speaker", "character",
}

_RPGM_SKIP_FILES = {"animations.json", "tilesets.json", "mapinfos.json", "plugins.json"}
_RPGM_DB_FILES = {
    "actors.json", "classes.json", "skills.json", "items.json",
    "weapons.json", "armors.json", "enemies.json", "states.json",
}
_RPGM_DB_TEXT_FIELDS = ("name", "nickname", "profile", "description", "message1", "message2", "message3", "message4")

_RPY_SKIP_FILES = {"options.rpy", "gui.rpy"}
_RPY_BLOCK_START_RE = re.compile(
    r"^(?:init(?:\s+-?\d+)?\s+python|python(?:\s+early|\s+hide)?|screen\s+|style\s+|transform\s+|layeredimage\s+|image\s+.*?:)",
    re.IGNORECASE,
)
_RPY_STMT_SKIP_RE = re.compile(
    r"^(?:define|default|image|play|stop|queue|scene|show|hide|jump|call|label|return|menu|if|elif|else|while|for|pass|with|\$|init|python|renpy|use|add|frame|vbox|hbox|fixed|window|key|timer|on|action|voice|nvl|pause)\b",
    re.IGNORECASE,
)
_RPATOOL_CLS_CACHE: Any = None

KNOWN_LANG_ALIASES = {
    "en", "eng", "english", "en-us", "en-gb",
    "vi", "vie", "vietnamese", "vn",
    "fr", "fre", "fra", "french",
    "es", "spa", "spanish",
    "de", "ger", "deu", "german",
    "pl", "pol", "polish",
    "pt", "pt-br", "ptbr", "por", "portuguese", "brazilian",
    "it", "ita", "italian",
    "ja", "jp", "jpn", "japanese",
    "ko", "kor", "korean",
    "ru", "rus", "russian",
    "zh", "zh-cn", "zh-tw", "zh-hans", "zh-hant", "schinese", "tchinese", "chinese",
    "tr", "tur", "turkish",
    "nl", "nld", "dutch",
    "uk", "ukr", "ukrainian",
    "sv", "swe", "swedish",
}

LANG_DISPLAY_NAMES = {
    "en": "English",
    "vi": "Tiếng Việt",
    "fr": "Français (French)",
    "pl": "Polski (Polish)",
    "pt-BR": "Português (Brasil)",
    "pt": "Português",
    "es": "Español (Spanish)",
    "de": "Deutsch (German)",
    "it": "Italiano (Italian)",
    "ja": "日本語 (Japanese)",
    "ko": "한국어 (Korean)",
    "ru": "Русский (Russian)",
    "zh": "简体中文 (Chinese)",
    "zh-TW": "繁體中文",
    "tr": "Türkçe",
    "uk": "Українська",
    "nl": "Nederlands",
    "sv": "Svenska",
}

yaml_rw = YAML()
yaml_rw.preserve_quotes = True


def _has_godot_pck(game_dir: Path) -> bool:
    for pck in game_dir.glob("*.pck"):
        try:
            with open(pck, "rb") as fh:
                if fh.read(4) == b"GDPC":
                    return True
        except OSError:
            continue
    return False


def detect_game_engine(game_dir: Path) -> str:
    if any(game_dir.glob("*_Data")) and (
        any(game_dir.glob("UnityPlayer.dll")) or any(game_dir.glob("GameAssembly.dll")) or (game_dir / "MonoBleedingEdge").exists()
    ):
        if (game_dir / "GameAssembly.dll").exists():
            return "Unity IL2CPP"
        return "Unity Mono"
    if (game_dir / "renpy").exists() and (game_dir / "game").exists():
        return "Ren'Py"
    if (game_dir / "www" / "data").exists() or (game_dir / "js" / "rmmz_core.js").exists() or (game_dir / "data" / "System.json").exists():
        return "RPG Maker MV/MZ"
    if any(game_dir.glob("*.rgss3a")) or any(game_dir.glob("*.rgss2a")) or any(game_dir.glob("*.rgssad")):
        return "RPG Maker VX/XP"
    if any(game_dir.rglob("*.uproject")) or (game_dir / "Engine").exists() or any((game_dir / p).exists() for p in ("Content/Paks",)):
        return "Unreal Engine"
    if list(game_dir.glob("*/Content/Paks")):
        return "Unreal Engine"
    if (game_dir / "project.godot").exists() or _has_godot_pck(game_dir):
        return "Godot Engine"
    if (game_dir / "data.win").exists() or (game_dir / "game.unx").exists():
        return "GameMaker"
    return "Generic Engine"


def _guess_lang_from_path(fpath: Path, game_dir: Path) -> Optional[str]:
    try:
        rel_parts = list(fpath.relative_to(game_dir).parts)
    except ValueError:
        rel_parts = [fpath.name]
    stem = fpath.stem.lower().replace("_", "-")
    # Direct folder like Localization/en/strings.json, Localization/English (US)/ui.json, or game/tl/french/dialogue.rpy
    for part in reversed(rel_parts[:-1]):
        p_low = part.lower().replace("_", "-")
        if p_low in KNOWN_LANG_ALIASES:
            return normalize_lang_token(p_low)
        cand = normalize_lang_token(part)
        if is_known_lang_code(cand):
            return cand
    # Filename stem: strings_en.json, locale.fr.yaml, English (US).json, Chinese_Simplified.json, pt_BR.json
    if stem in KNOWN_LANG_ALIASES:
        return normalize_lang_token(stem)
    cand_stem = normalize_lang_token(fpath.stem)
    if is_known_lang_code(cand_stem):
        return cand_stem
    for tok in reversed(re.split(r"[-_.]", stem)):
        if tok in KNOWN_LANG_ALIASES:
            return normalize_lang_token(tok)
    return None


def _sniff_csv_columns(fpath: Path) -> Optional[Tuple[str, List[str]]]:
    """Detect whether a CSV/TSV has multiple language columns and which delimiter it uses."""
    default_delim = "\t" if fpath.suffix.lower() == ".tsv" else ","
    try:
        info = detect_encoding_and_eol(fpath.read_bytes()[:32768])
        return sniff_csv_headers_from_text(info["text"], default_delim=default_delim)
    except Exception:
        return None


def _load_rpatool_class() -> Any:
    """Dynamically load RenPyArchive from tools/rpatool.py (works in frozen PyInstaller builds too)."""
    global _RPATOOL_CLS_CACHE
    if _RPATOOL_CLS_CACHE is not None:
        return _RPATOOL_CLS_CACHE
    if not RPATOOL_PATH.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("sakuga_rpatool", str(RPATOOL_PATH))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls = getattr(mod, "RenPyArchive", None)
        if cls is not None:
            _RPATOOL_CLS_CACHE = cls
        return cls
    except Exception as exc:
        logger.warning("Cannot load rpatool.py: %s", exc)
        return None


def _scan_rpa_tl_archives(game_dir: Path) -> List[Dict[str, Any]]:
    """Inspect Ren'Py .rpa archives in-process via tools/rpatool.py for tl/<lang>/*.rpy files."""
    rpa_cls = _load_rpatool_class()
    if rpa_cls is None:
        return []
    tl_slots: Dict[str, Dict[str, Any]] = {}
    for rpa in game_dir.rglob("*.rpa"):
        archive = None
        try:
            archive = rpa_cls(str(rpa))
            members = archive.list()
            for raw_rel in members:
                rel = str(raw_rel).strip().replace("\\", "/")
                m = re.match(r"^(?:game/)?tl/([^/]+)/.+\.rpy$", rel, re.IGNORECASE)
                if m:
                    raw_lang = m.group(1)
                    if raw_lang.lower() == "none":
                        continue
                    code = normalize_lang_token(raw_lang)
                    slot = tl_slots.setdefault(
                        code,
                        {
                            "slot_id": code,
                            "raw_code": raw_lang,
                            "provider": "Ren'Py .rpa (rpatool)",
                            "files": [],
                            "rpa_files": [],
                            "count": 0,
                        },
                    )
                    slot["rpa_files"].append({"rpa_path": str(rpa), "internal_path": str(raw_rel)})
                    slot["count"] += 25
        except Exception:
            pass
        finally:
            if archive is not None and getattr(archive, "handle", None) is not None:
                try:
                    archive.handle.close()
                except Exception:
                    pass
    return list(tl_slots.values())


def _scan_renpy_loose_scripts(game_dir: Path) -> List[Dict[str, Any]]:
    """Fallback for vanilla single-language Ren'Py games that lack game/tl/<lang>/."""
    game_sub = game_dir / "game"
    if not game_sub.exists():
        return []
    loose_files: List[str] = []
    rpa_entries: List[Dict[str, str]] = []
    skip_dirs = {"tl", "cache", "saves", "__pycache__"}
    for dirpath, dirnames, filenames in os.walk(game_sub):
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs]
        for fname in filenames:
            if not fname.lower().endswith(".rpy"):
                continue
            if fname.lower() in _RPY_SKIP_FILES:
                continue
            loose_files.append(str(Path(dirpath) / fname))

    if not loose_files:
        rpa_cls = _load_rpatool_class()
        if rpa_cls is not None:
            for rpa in game_sub.glob("*.rpa"):
                archive = None
                try:
                    archive = rpa_cls(str(rpa))
                    for raw_rel in archive.list():
                        rel = str(raw_rel).strip().replace("\\", "/")
                        low = rel.lower()
                        if not low.endswith(".rpy"):
                            continue
                        if "/tl/" in f"/{low}" or Path(low).name in _RPY_SKIP_FILES:
                            continue
                        rpa_entries.append({"rpa_path": str(rpa), "internal_path": str(raw_rel)})
                except Exception:
                    pass
                finally:
                    if archive is not None and getattr(archive, "handle", None) is not None:
                        try:
                            archive.handle.close()
                        except Exception:
                            pass

    if not loose_files and not rpa_entries:
        return []
    return [
        {
            "slot_id": "en",
            "raw_code": "en",
            "provider": "Ren'Py Script (.rpy)",
            "files": loose_files,
            "rpa_files": rpa_entries,
            "raw_script": True,
            "count": (len(loose_files) + len(rpa_entries)) * 20,
        }
    ]


def _scan_external_files(game_dir: Path, engine: str) -> List[Dict[str, Any]]:
    """Fast scan for external localization files and multi-column CSV/TSV tables."""
    slots: Dict[str, Dict[str, Any]] = {}
    root_depth = len(game_dir.parts)

    # Walk at most 7 levels deep, skipping heavy folders
    skip_dirs = {"__pycache__", ".git", "node_modules", "monobleedingedge", "d3d12", "backups", "engine"}

    for dirpath, dirnames, filenames in os.walk(game_dir):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_depth
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs]
        if depth >= 7:
            dirnames[:] = []

        # Quick relevance check: inside named loc folder, game/tl, or root config
        rel_parts_low = [p.lower() for p in cur.relative_to(game_dir).parts] if cur != game_dir else []
        in_loc_folder = any(p in EXTERNAL_LOC_DIRS for p in rel_parts_low)

        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in EXTERNAL_EXTS:
                continue
            fpath = cur / fname
            try:
                if fpath.stat().st_size > 15 * 1024 * 1024 or fpath.stat().st_size < 10:
                    continue
            except OSError:
                continue

            # Ignore random .txt/.ini/.xml/.loc/.lang/.strings/.bytes/.properties/.cfg unless inside a loc folder or clearly loc-related
            if ext in (".txt", ".ini", ".xml", ".loc", ".lang", ".strings", ".bytes", ".properties", ".cfg") and not in_loc_folder:
                if not any(h in fname.lower() for h in ("lang", "loc", "text", "string", "i18n", "sub", "dialog")):
                    continue
            if ext == ".bytes":
                try:
                    head = fpath.read_bytes()[:1024]
                    if b"\x00" in head:
                        continue
                except OSError:
                    continue

            if ext in (".csv", ".tsv"):
                csv_hit = _sniff_csv_columns(fpath)
                if csv_hit:
                    delim, cols = csv_hit
                    for col_hdr in cols:
                        code = normalize_lang_token(col_hdr)
                        slot = slots.setdefault(
                            code,
                            {
                                "slot_id": code,
                                "raw_code": col_hdr,
                                "provider": f"Multi-Column {ext.upper()}",
                                "files": [],
                                "csv_columns": {},
                                "csv_delimiters": {},
                                "count": 0,
                            },
                        )
                        if str(fpath) not in slot["files"]:
                            slot["files"].append(str(fpath))
                        slot.setdefault("csv_columns", {})[str(fpath)] = col_hdr
                        slot.setdefault("csv_delimiters", {})[str(fpath)] = delim
                        slot["count"] += 1
                    continue

                # Single-column CSV/TSV fallback (e.g. ID,Context,Text)
                try:
                    csv_enc = detect_encoding_and_eol(fpath.read_bytes()[:65536])
                    single_hit = _sniff_single_csv_column(csv_enc["text"])
                except Exception:
                    single_hit = None
                if single_hit:
                    delim, col_idx, valid_cnt, samples = single_hit
                    code = _guess_lang_from_path(fpath, game_dir) or _infer_lang_from_sample_texts(samples)
                    slot = slots.setdefault(
                        code,
                        {
                            "slot_id": code,
                            "raw_code": code,
                            "provider": f"Single-Column {ext.upper()}",
                            "files": [],
                            "csv_col_indices": {},
                            "csv_delimiters": {},
                            "count": 0,
                        },
                    )
                    if str(fpath) not in slot["files"]:
                        slot["files"].append(str(fpath))
                    slot.setdefault("csv_col_indices", {})[str(fpath)] = col_idx
                    slot.setdefault("csv_delimiters", {})[str(fpath)] = delim
                    slot["count"] += valid_cnt
                    continue

            # Ren'Py game/tl/<lang>/*.rpy
            if ext == ".rpy" and "tl" in rel_parts_low:
                idx = rel_parts_low.index("tl")
                if idx + 1 < len(rel_parts_low):
                    raw_lang = cur.relative_to(game_dir).parts[idx + 1]
                    if raw_lang.lower() == "none":
                        continue
                    code = normalize_lang_token(raw_lang)
                    slot = slots.setdefault(
                        code,
                        {
                            "slot_id": code,
                            "raw_code": raw_lang,
                            "provider": "Ren'Py tl/ Script",
                            "files": [],
                            "count": 0,
                        },
                    )
                    slot["files"].append(str(fpath))
                    slot["count"] += 1
                    continue

            # RPG Maker data/ System/Map/CommonEvents -> safe JSON filter (skip purely graphical/audio tables)
            if "rpg" in engine.lower() and ext == ".json" and "data" in rel_parts_low:
                if fname.lower() in _RPGM_SKIP_FILES:
                    continue
                code = _guess_lang_from_path(fpath, game_dir) or "en"
                slot = slots.setdefault(
                    code,
                    {
                        "slot_id": code,
                        "raw_code": code,
                        "provider": "RPG Maker JSON Data",
                        "files": [],
                        "count": 0,
                    },
                )
                slot["files"].append(str(fpath))
                slot["count"] += 1
                continue

            lang_code = _guess_lang_from_path(fpath, game_dir)
            if not lang_code and (in_loc_folder or any(h in fname.lower() for h in ("lang", "loc", "string", "dialog", "sub"))) and ext in (".json", ".po", ".xml", ".yaml", ".yml", ".loc", ".lang", ".strings", ".csv", ".tsv", ".txt", ".bytes", ".properties", ".cfg"):
                # Single-file localization file without explicit lang tag (e.g. only English) -> default to 'en'
                lang_code = "en"
            if lang_code:
                slot = slots.setdefault(
                    lang_code,
                    {
                        "slot_id": lang_code,
                        "raw_code": lang_code,
                        "provider": f"External ({ext})",
                        "files": [],
                        "count": 0,
                    },
                )
                slot["files"].append(str(fpath))
                slot["count"] += 1

    return list(slots.values())


def scan_game_languages(game_dir: str | Path, aes_key: Optional[str] = None) -> Dict[str, Any]:
    """Unified <1s scanner returning all detected language slots & native method."""
    root = Path(game_dir)
    if not root.exists():
        return {"ok": False, "engine": "Unknown", "slots": [], "method": "Not found", "error": "Thư mục không tồn tại"}

    engine = detect_game_engine(root)
    merged: Dict[str, Dict[str, Any]] = {}

    def _merge(slot_list: List[Dict[str, Any]]) -> None:
        for s in slot_list:
            sid = s["slot_id"]
            if sid not in merged:
                s.setdefault("label", LANG_DISPLAY_NAMES.get(sid, sid.upper()))
                merged[sid] = s
            else:
                cur = merged[sid]
                for f in s.get("files", []):
                    if f not in cur.setdefault("files", []):
                        cur["files"].append(f)
                cur["count"] = max(cur.get("count", 0), s.get("count", 0))
                if s.get("pak_entries"):
                    cur.setdefault("pak_entries", []).extend(s["pak_entries"])
                if s.get("utoc_entries"):
                    cur.setdefault("utoc_entries", []).extend(s["utoc_entries"])
                if s.get("rpa_files"):
                    cur.setdefault("rpa_files", []).extend(s["rpa_files"])
                if s.get("csv_columns"):
                    cur.setdefault("csv_columns", {}).update(s["csv_columns"])
                if s.get("csv_col_indices"):
                    cur.setdefault("csv_col_indices", {}).update(s["csv_col_indices"])
                if s.get("csv_delimiters"):
                    cur.setdefault("csv_delimiters", {}).update(s["csv_delimiters"])
                if s.get("text_assets"):
                    cur.setdefault("text_assets", []).extend(s["text_assets"])
                if s.get("raw_binary"):
                    cur["raw_binary"] = True
                if s.get("raw_script"):
                    cur["raw_script"] = True
                if s.get("aes_key"):
                    cur["aes_key"] = s["aes_key"]

    # Run native hunters according to detected engine first, plus external files
    if "unity" in engine.lower():
        _merge(scan_unity_loc_tables(root))
    unreal_detail: Dict[str, Any] = {
        "is_aes_encrypted": False,
        "is_iostore": False,
        "has_pak_signature": False,
        "shipping_exe_path": "",
        "discovered_aes_key": "",
        "error_code": None,
        "diagnostic": None,
    }
    if "unreal" in engine.lower() or any(root.rglob("*.locres")):
        unreal_detail = scan_unreal_localization_detailed(root, aes_key=aes_key, auto_dump=True)
        _merge(unreal_detail.get("slots", []))
    if "ren'py" in engine.lower():
        _merge(_scan_rpa_tl_archives(root))

    _merge(_scan_external_files(root, engine))

    if "ren'py" in engine.lower() and not merged:
        _merge(_scan_renpy_loose_scripts(root))

    slots_out = sorted(merged.values(), key=lambda x: (0 if x["slot_id"] == "en" else 1, -x.get("count", 0), x["slot_id"]))
    providers = sorted({s["provider"] for s in slots_out})
    if providers:
        method_label = " + ".join(providers)
    else:
        diag = None
        eng_low = engine.lower()
        if "unity" in eng_low:
            diag = diagnose_unity_empty_scan(root)
        elif "unreal" in eng_low:
            diag = unreal_detail.get("diagnostic") or diagnose_unreal_empty_scan(root, aes_key=aes_key)
        elif "godot" in eng_low:
            diag = "Game Godot đóng gói tài nguyên trong file .pck (GDPC) — cần giải nén file .csv/.po/.json rời bằng GDRE Tools để dịch."
        elif "gamemaker" in eng_low:
            diag = "GameMaker đóng gói toàn bộ chữ vào file nhị phân data.win — không đọc trực tiếp được nếu chưa xả bảng chuỗi ngoài."
        elif "vx/xp" in eng_low:
            diag = "RPG Maker VX/XP dùng gói mã hóa Ruby Marshal (.rgss3a/.rgss2a) — hiện hỗ trợ trực tiếp RPG Maker MV/MZ (JSON trong data/)."
        method_label = diag or "Không tìm thấy bảng ngôn ngữ gốc"

    return {
        "ok": True,
        "engine": engine,
        "method": method_label,
        "slots": slots_out,
        "slot_count": len(slots_out),
        "is_aes_encrypted": bool(unreal_detail.get("is_aes_encrypted")),
        "is_iostore": bool(unreal_detail.get("is_iostore")),
        "has_pak_signature": bool(unreal_detail.get("has_pak_signature")),
        "shipping_exe_path": unreal_detail.get("shipping_exe_path", ""),
        "discovered_aes_key": unreal_detail.get("discovered_aes_key", ""),
        "error_code": unreal_detail.get("error_code"),
        "unreal_loc_meta": unreal_detail.get("unreal_loc_meta"),
    }


def _walk_json_strings(obj: Any, path: str = "") -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            nxt = f"{path}.{k}" if path else str(k)
            found.extend(_walk_json_strings(v, nxt))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            nxt = f"{path}[{idx}]"
            found.extend(_walk_json_strings(v, nxt))
    elif isinstance(obj, str) and is_translatable_string(obj):
        found.append((path, obj))
    return found


def _set_json_path(obj: Any, path: str, value: str) -> None:
    tokens = re.findall(r"[^.\[\]]+|\[\d+\]", path)
    cur = obj
    for i, tok in enumerate(tokens):
        is_last = i == len(tokens) - 1
        if tok.startswith("[") and tok.endswith("]"):
            idx = int(tok[1:-1])
            if is_last:
                cur[idx] = value
            else:
                cur = cur[idx]
        else:
            if is_last:
                cur[tok] = value
            else:
                cur = cur[tok]


def _extract_rpgm_event_list(cmd_list: Any, base_path: str) -> List[Tuple[str, str]]:
    """Extract ONLY player-visible text commands (401/405 dialogue/scroll, 102 choices, 101 MZ speaker name)."""
    found: List[Tuple[str, str]] = []
    if not isinstance(cmd_list, list):
        return found
    for c_idx, cmd in enumerate(cmd_list):
        if not isinstance(cmd, dict):
            continue
        code = cmd.get("code")
        params = cmd.get("parameters")
        if not isinstance(params, list):
            continue
        if code in (401, 405) and len(params) >= 1 and isinstance(params[0], str):
            if is_translatable_string(params[0]):
                found.append((f"{base_path}[{c_idx}].parameters[0]", params[0]))
        elif code == 102 and len(params) >= 1 and isinstance(params[0], list):
            for ch_i, choice in enumerate(params[0]):
                if isinstance(choice, str) and is_translatable_string(choice):
                    found.append((f"{base_path}[{c_idx}].parameters[0][{ch_i}]", choice))
        elif code == 101 and len(params) > 4 and isinstance(params[4], str):
            if is_translatable_string(params[4]):
                found.append((f"{base_path}[{c_idx}].parameters[4]", params[4]))
    return found


def _walk_rpgmaker_json(fname: str, data: Any) -> List[Tuple[str, str]]:
    """Safely extract ONLY translatable RPG Maker MV/MZ strings without breaking sprites, BGM, or JS evals."""
    low = fname.lower()
    if low in _RPGM_SKIP_FILES:
        return []
    found: List[Tuple[str, str]] = []

    if low in _RPGM_DB_FILES and isinstance(data, list):
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                continue
            for field in _RPGM_DB_TEXT_FIELDS:
                val = item.get(field)
                if isinstance(val, str) and is_translatable_string(val):
                    found.append((f"[{idx}].{field}", val))
        return found

    if low == "system.json" and isinstance(data, dict):
        for scalar_key in ("gameTitle", "currencyUnit"):
            val = data.get(scalar_key)
            if isinstance(val, str) and is_translatable_string(val):
                found.append((scalar_key, val))
        for list_key in ("armorTypes", "elements", "equipTypes", "skillTypes", "weaponTypes"):
            arr = data.get(list_key)
            if isinstance(arr, list):
                for idx, val in enumerate(arr):
                    if isinstance(val, str) and is_translatable_string(val):
                        found.append((f"{list_key}[{idx}]", val))
        if isinstance(data.get("terms"), dict):
            found.extend(_walk_json_strings(data["terms"], "terms"))
        return found

    if re.match(r"^map\d+\.json$", low) and isinstance(data, dict):
        disp = data.get("displayName")
        if isinstance(disp, str) and is_translatable_string(disp):
            found.append(("displayName", disp))
        events = data.get("events")
        if isinstance(events, list):
            for e_idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                pages = ev.get("pages")
                if not isinstance(pages, list):
                    continue
                for p_idx, page in enumerate(pages):
                    if isinstance(page, dict):
                        found.extend(
                            _extract_rpgm_event_list(
                                page.get("list"),
                                f"events[{e_idx}].pages[{p_idx}].list",
                            )
                        )
        return found

    if low == "commonevents.json" and isinstance(data, list):
        for e_idx, ev in enumerate(data):
            if isinstance(ev, dict):
                found.extend(_extract_rpgm_event_list(ev.get("list"), f"[{e_idx}].list"))
        return found

    if low == "troops.json" and isinstance(data, list):
        for t_idx, troop in enumerate(data):
            if not isinstance(troop, dict):
                continue
            pages = troop.get("pages")
            if isinstance(pages, list):
                for p_idx, page in enumerate(pages):
                    if isinstance(page, dict):
                        found.extend(
                            _extract_rpgm_event_list(
                                page.get("list"),
                                f"[{t_idx}].pages[{p_idx}].list",
                            )
                        )
        return found

    # Unknown custom RPG Maker plugin JSON -> fall back to generic walker
    return _walk_json_strings(data)


def _decode_properties_value(val: str) -> str:
    """Decode Java .properties \\uXXXX escapes when present while keeping plain UTF-8 intact."""
    if "\\u" not in val:
        return val
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), val)


def _parse_rpy_file(
    fpath: Path,
    text: str,
    slot_code: str,
    raw_script_mode: bool = False,
    file_path_override: str = "",
    location_extra: Optional[Dict[str, Any]] = None,
) -> List[LocEntry]:
    entries: List[LocEntry] = []
    lines = text.splitlines()
    # Pattern A: old "..." followed by new "..."
    old_re = re.compile(r'^\s*old\s+"((?:\\.|[^"\\])*)"')
    new_re = re.compile(r'^\s*new\s+"((?:\\.|[^"\\])*)"')
    # Pattern B: dialogue inside translate block or label: character "dialogue" or "dialogue"
    dlg_re = re.compile(r'^\s+(?:[A-Za-z0-9_.]+\s+)?"((?:\\.|[^"\\])*)"\s*(?:#.*)?$')

    eff_file_path = file_path_override or str(fpath)
    extra_meta = dict(location_extra or {})
    in_strings_block = False
    skip_block_indent: Optional[int] = None
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())

        if skip_block_indent is not None:
            if not stripped or indent > skip_block_indent:
                i += 1
                continue
            skip_block_indent = None

        if stripped.startswith("translate ") and stripped.endswith("strings:"):
            in_strings_block = True
            i += 1
            continue
        if stripped.startswith("translate ") and not stripped.endswith("strings:"):
            in_strings_block = False
            i += 1
            continue

        if raw_script_mode and stripped and not stripped.startswith("#"):
            if _RPY_BLOCK_START_RE.match(stripped) and stripped.endswith(":"):
                skip_block_indent = indent
                i += 1
                continue

        m_old = old_re.match(line)
        if m_old and i + 1 < len(lines):
            m_new = new_re.match(lines[i + 1])
            if m_new:
                raw_val = m_new.group(1) or m_old.group(1)
                if is_translatable_string(raw_val):
                    meta = {"line_idx": i + 1, "mode": "new_quote", "old_val": m_old.group(1), **extra_meta}
                    entries.append(
                        LocEntry(
                            entry_id=f"rpy::{fpath.name}::L{i+1}",
                            key=f"UI_RPY_{i+1}",
                            text=raw_val,
                            file_path=eff_file_path,
                            lang=slot_code,
                            fmt=".rpy",
                            category="UI" if in_strings_block else "SUBTITLE",
                            location_meta=meta,
                        )
                    )
                i += 2
                continue

        if not stripped.startswith("#") and not in_strings_block:
            if raw_script_mode and _RPY_STMT_SKIP_RE.match(stripped):
                i += 1
                continue
            m_dlg = dlg_re.match(line)
            if m_dlg:
                raw_val = m_dlg.group(1)
                if is_translatable_string(raw_val):
                    meta = {"line_idx": i, "mode": "dlg_quote", **extra_meta}
                    entries.append(
                        LocEntry(
                            entry_id=f"rpy::{fpath.name}::L{i}",
                            key=f"SUB_RPY_{i}",
                            text=raw_val,
                            file_path=eff_file_path,
                            lang=slot_code,
                            fmt=".rpy",
                            category="SUBTITLE",
                            location_meta=meta,
                        )
                    )
        i += 1
    return entries


def _patch_rpy_lines(
    lines: List[str],
    tf_key: str,
    source_entries: List[LocEntry],
    translations: Dict[str, str],
    by_src_text: Dict[str, str],
) -> Tuple[List[str], int]:
    """Patch Ren'Py .rpy lines by exact line index first, then cross-slot old/dialogue text fallback."""
    out = list(lines)
    updated = 0
    src_entries_same = [e for e in source_entries if e.file_path == tf_key]
    if src_entries_same:
        for e in src_entries_same:
            tr = translations.get(e.text) or translations.get(e.entry_id)
            if not tr:
                continue
            li = e.location_meta.get("line_idx")
            if li is None or li >= len(out):
                continue
            safe_tr = tr.replace('"', '\\"')
            old_line = out[li]
            new_line = re.sub(r'"(?:\\.|[^"\\])*"', f'"{safe_tr}"', old_line, count=1)
            if new_line != old_line:
                out[li] = new_line
                updated += 1
        return out, updated

    # Cross-slot fallback (secondary_slot or different .rpy file)
    old_re = re.compile(r'^\s*old\s+"((?:\\.|[^"\\])*)"')
    new_re = re.compile(r'^\s*new\s+"((?:\\.|[^"\\])*)"')
    dlg_re = re.compile(r'^\s+(?:[A-Za-z0-9_.]+\s+)?"((?:\\.|[^"\\])*)"\s*(?:#.*)?$')
    i = 0
    while i < len(out):
        m_old = old_re.match(out[i])
        if m_old and i + 1 < len(out) and new_re.match(out[i + 1]):
            m_new = new_re.match(out[i + 1])
            tr = by_src_text.get(m_old.group(1)) or (m_new and by_src_text.get(m_new.group(1)))
            if tr:
                safe_tr = tr.replace('"', '\\"')
                out[i + 1] = re.sub(r'"(?:\\.|[^"\\])*"', f'"{safe_tr}"', out[i + 1], count=1)
                updated += 1
            i += 2
            continue
        m_dlg = dlg_re.match(out[i])
        if m_dlg:
            tr = by_src_text.get(m_dlg.group(1))
            if tr:
                safe_tr = tr.replace('"', '\\"')
                out[i] = re.sub(r'"(?:\\.|[^"\\])*"', f'"{safe_tr}"', out[i], count=1)
                updated += 1
        i += 1
    return out, updated


def extract_slot_entries(
    game_dir: str | Path,
    slot_info: Dict[str, Any],
    scope: str = "FULL_PATCH",
    translate_choices: bool = True,
) -> Dict[str, Any]:
    """Extract & scope-filter all entries from the selected Input Language Slot."""
    provider = slot_info.get("provider", "")
    raw_entries: List[LocEntry] = []

    if "Unity" in provider:
        raw_entries.extend(extract_unity_slot_entries(game_dir, slot_info))
    if "Unreal" in provider:
        raw_entries.extend(extract_unreal_slot_entries(game_dir, slot_info))

    code = slot_info["slot_id"]
    csv_columns = slot_info.get("csv_columns", {})
    csv_col_indices = slot_info.get("csv_col_indices", {})
    csv_delimiters = slot_info.get("csv_delimiters", {})
    raw_script_mode = bool(slot_info.get("raw_script"))
    is_rpgm = "rpg maker" in provider.lower()

    # Ren'Py .rpa archived scripts
    rpa_items = slot_info.get("rpa_files", [])
    if rpa_items:
        rpa_cls = _load_rpatool_class()
        if rpa_cls is not None:
            by_rpa: Dict[str, List[str]] = {}
            for item in rpa_items:
                rp = item.get("rpa_path")
                ip = item.get("internal_path")
                if rp and ip:
                    by_rpa.setdefault(rp, []).append(ip)
            for rp, internal_paths in by_rpa.items():
                archive = None
                try:
                    archive = rpa_cls(rp)
                    for ip in internal_paths:
                        try:
                            raw_bytes = archive.read(ip)
                            enc_info = detect_encoding_and_eol(raw_bytes)
                            raw_entries.extend(
                                _parse_rpy_file(
                                    Path(ip),
                                    enc_info["text"],
                                    code,
                                    raw_script_mode=raw_script_mode,
                                    file_path_override=f"{rp}::{ip}",
                                    location_extra={"rpa_path": rp, "internal_path": ip},
                                )
                            )
                        except Exception:
                            continue
                except Exception:
                    pass
                finally:
                    if archive is not None and getattr(archive, "handle", None) is not None:
                        try:
                            archive.handle.close()
                        except Exception:
                            pass

    for fp in slot_info.get("files", []):
        p = Path(fp)
        if not p.exists():
            continue
        ext = p.suffix.lower()
        if ext not in EXTERNAL_EXTS:
            continue

        if ext in (".po", ".pot"):
            po = polib.pofile(str(p))
            for idx, entry in enumerate(po):
                src_text = entry.msgstr if entry.msgstr.strip() else entry.msgid
                if not is_translatable_string(src_text):
                    continue
                k = entry.msgctxt or f"PO_{idx}"
                raw_entries.append(
                    LocEntry(
                        entry_id=f"po::{p.name}::{idx}",
                        key=k,
                        text=src_text,
                        file_path=str(p),
                        lang=code,
                        fmt=".po",
                        category=classify_entry_category(k, src_text),
                        location_meta={"po_index": idx, "msgid": entry.msgid},
                    )
                )
            continue

        enc_info = detect_encoding_and_eol(p.read_bytes())
        text = enc_info["text"]
        if ext in (".loc", ".lang", ".strings", ".bytes"):
            trimmed = text.lstrip()
            if trimmed.startswith("{") or trimmed.startswith("["):
                effective_ext = ".json"
            elif trimmed.startswith("<"):
                effective_ext = ".xml"
            elif sniff_csv_headers_from_text(text) is not None or _sniff_single_csv_column(text) is not None:
                effective_ext = ".csv"
            else:
                effective_ext = ext
        else:
            effective_ext = ext

        if effective_ext == ".json":
            data = json.loads(text)
            walker = _walk_rpgmaker_json(p.name, data) if is_rpgm else _walk_json_strings(data)
            for jpath, val in walker:
                raw_entries.append(
                    LocEntry(
                        entry_id=f"json::{p.name}::{jpath}",
                        key=jpath,
                        text=val,
                        file_path=str(p),
                        lang=code,
                        fmt=".json",
                        category=classify_entry_category(jpath, val),
                        location_meta={"json_path": jpath},
                    )
                )
        elif effective_ext in (".yaml", ".yml"):
            data = yaml_rw.load(io.StringIO(text))
            for ypath, val in _walk_json_strings(data):
                raw_entries.append(
                    LocEntry(
                        entry_id=f"yaml::{p.name}::{ypath}",
                        key=ypath,
                        text=val,
                        file_path=str(p),
                        lang=code,
                        fmt=".yaml",
                        category=classify_entry_category(ypath, val),
                        location_meta={"yaml_path": ypath},
                    )
                )
        elif effective_ext in (".csv", ".tsv"):
            delim = csv_delimiters.get(str(p), "\t" if ext == ".tsv" else ",")
            rows = list(csv.reader(io.StringIO(text), delimiter=delim))
            if not rows:
                continue
            headers = rows[0]
            target_col_name = csv_columns.get(str(p))
            if target_col_name and target_col_name in headers:
                col_idx = headers.index(target_col_name)
            elif str(p) in csv_col_indices:
                col_idx = int(csv_col_indices[str(p)])
            else:
                col_idx = 1 if len(headers) > 1 else 0
            key_idx = 0
            for r_i in range(1, len(rows)):
                row = rows[r_i]
                if col_idx >= len(row):
                    continue
                val = row[col_idx]
                k = row[key_idx] if key_idx < len(row) else f"ROW_{r_i}"
                if not is_translatable_string(val):
                    continue
                raw_entries.append(
                    LocEntry(
                        entry_id=f"csv::{p.name}::{r_i}::{col_idx}",
                        key=k,
                        text=val,
                        file_path=str(p),
                        lang=code,
                        fmt=ext,
                        category=classify_entry_category(k, val),
                        location_meta={"row_idx": r_i, "col_idx": col_idx, "key_val": k},
                    )
                )
        elif effective_ext == ".xml":
            tree_xml = ET.fromstring(text)
            for idx, elem in enumerate(tree_xml.iter()):
                base_k = elem.attrib.get("name") or elem.attrib.get("id") or f"{elem.tag}_{idx}"
                if elem.text and is_translatable_string(elem.text):
                    raw_entries.append(
                        LocEntry(
                            entry_id=f"xml::{p.name}::{idx}",
                            key=base_k,
                            text=elem.text,
                            file_path=str(p),
                            lang=code,
                            fmt=".xml",
                            category=classify_entry_category(base_k, elem.text),
                            location_meta={"xml_idx": idx, "tag": elem.tag, "key": base_k},
                        )
                    )
                else:
                    for attr_name in _XML_TEXT_ATTRS:
                        attr_val = elem.attrib.get(attr_name)
                        if attr_val and is_translatable_string(attr_val):
                            attr_key = f"{base_k}@{attr_name}"
                            raw_entries.append(
                                LocEntry(
                                    entry_id=f"xml::{p.name}::{idx}@{attr_name}",
                                    key=attr_key,
                                    text=attr_val,
                                    file_path=str(p),
                                    lang=code,
                                    fmt=".xml",
                                    category=classify_entry_category(attr_key, attr_val),
                                    location_meta={
                                        "xml_idx": idx,
                                        "xml_attr": attr_name,
                                        "tag": elem.tag,
                                        "key": attr_key,
                                    },
                                )
                            )
        elif effective_ext in (".ini", ".txt", ".loc", ".lang", ".strings", ".bytes", ".properties", ".cfg"):
            for l_i, line in enumerate(text.splitlines()):
                sep = "=" if "=" in line else ("\t" if "\t" in line else None)
                if not sep or line.lstrip().startswith(("#", ";", "[")):
                    continue
                k, v = line.split(sep, 1)
                if effective_ext == ".properties":
                    v = _decode_properties_value(v)
                if not is_translatable_string(v):
                    continue
                raw_entries.append(
                    LocEntry(
                        entry_id=f"kv::{p.name}::{l_i}",
                        key=k.strip(),
                        text=v,
                        file_path=str(p),
                        lang=code,
                        fmt=ext,
                        category=classify_entry_category(k.strip(), v),
                        location_meta={"line_idx": l_i, "sep": sep, "kv_key": k.strip()},
                    )
                )
        elif ext == ".rpy":
            raw_entries.extend(_parse_rpy_file(p, text, code, raw_script_mode=raw_script_mode))

    filtered = filter_entries_by_scope(raw_entries, scope=scope, translate_choices=translate_choices)
    ui_count = sum(1 for e in raw_entries if e.category == "UI")
    sub_count = sum(1 for e in raw_entries if e.category in ("SUBTITLE", "CHOICE"))

    return {
        "total_raw": len(raw_entries),
        "filtered_count": len(filtered),
        "ui_count": ui_count,
        "sub_count": sub_count,
        "entries": filtered,
        "all_entries": raw_entries,
    }


def apply_slot_translations(
    game_dir: str | Path,
    source_entries: List[LocEntry],
    translations: Dict[str, str],
    inject_slot_info: Dict[str, Any],
    backup_cb=None,
    target_lang: str = "vi",
    source_slot_code: str = "",
    inject_mode: str = "direct_override",
    unreal_loc_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write translations into the chosen Inject Slot (direct overwrite or cross-slot piggyback)."""
    provider = inject_slot_info.get("provider", "")
    if "Unity" in provider:
        return apply_unity_translations(
            game_dir,
            source_entries,
            translations,
            inject_slot_info,
            backup_cb=backup_cb,
            target_lang=target_lang,
            source_slot_code=source_slot_code,
            inject_mode=inject_mode,
        )
    if "Unreal" in provider:
        return apply_unreal_translations(
            game_dir,
            source_entries,
            translations,
            inject_slot_info,
            backup_cb=backup_cb,
            inject_mode=inject_mode,
            target_lang=target_lang,
            source_slot_code=source_slot_code,
            unreal_loc_meta=unreal_loc_meta,
        )

    # External files & Ren'Py .rpa loose overrides
    target_files = [Path(p) for p in inject_slot_info.get("files", [])]
    rpa_items = inject_slot_info.get("rpa_files", [])
    if not target_files and not rpa_items:
        return {"ok": False, "updated": 0, "error": "Slot đích không có file khả dụng."}

    if backup_cb and target_files:
        backup_cb([str(p) for p in target_files], [])

    by_file_key: Dict[Tuple[str, str], str] = {}
    by_key: Dict[str, str] = {}
    by_src_text: Dict[str, str] = {}
    for e in source_entries:
        tr = translations.get(e.text) or translations.get(e.entry_id)
        if not tr:
            continue
        by_key[e.key] = tr
        by_src_text[e.text] = tr
        fp_name = e.file_path.split("::")[-1] if "::" in e.file_path else Path(e.file_path).name
        by_file_key[(Path(fp_name).name, e.key)] = tr

    csv_columns = inject_slot_info.get("csv_columns", {})
    csv_col_indices = inject_slot_info.get("csv_col_indices", {})
    csv_delimiters = inject_slot_info.get("csv_delimiters", {})
    is_rpgm = "rpg maker" in provider.lower()
    updated = 0
    created_files: List[str] = []

    # 1. Ren'Py .rpa archive entries -> write clean loose override .rpy into game/
    if rpa_items:
        rpa_cls = _load_rpatool_class()
        if rpa_cls is not None:
            game_root = Path(game_dir)
            by_rpa: Dict[str, List[str]] = {}
            for item in rpa_items:
                rp = item.get("rpa_path")
                ip = item.get("internal_path")
                if rp and ip:
                    by_rpa.setdefault(rp, []).append(ip)
            rpa_existing_to_backup: List[str] = []
            rpa_created: List[str] = []
            pending_writes: List[Tuple[Path, str, Dict[str, Any]]] = []
            for rp, internal_paths in by_rpa.items():
                archive = None
                try:
                    archive = rpa_cls(rp)
                    for ip in internal_paths:
                        norm_ip = ip.replace("\\", "/").lstrip("/")
                        rel_dest = norm_ip if norm_ip.lower().startswith("game/") else f"game/{norm_ip}"
                        dest_path = game_root / rel_dest
                        try:
                            raw_bytes = archive.read(ip)
                        except Exception:
                            continue
                        enc = detect_encoding_and_eol(raw_bytes)
                        patched_lines, cnt = _patch_rpy_lines(
                            enc["text"].splitlines(),
                            f"{rp}::{ip}",
                            source_entries,
                            translations,
                            by_src_text,
                        )
                        if cnt > 0:
                            if dest_path.exists():
                                rpa_existing_to_backup.append(str(dest_path))
                            else:
                                rpa_created.append(str(dest_path))
                            pending_writes.append((dest_path, "\n".join(patched_lines), enc))
                            updated += cnt
                except Exception:
                    pass
                finally:
                    if archive is not None and getattr(archive, "handle", None) is not None:
                        try:
                            archive.handle.close()
                        except Exception:
                            pass
            if backup_cb and (rpa_existing_to_backup or rpa_created):
                backup_cb(rpa_existing_to_backup, rpa_created)
            for dest_path, content_str, enc in pending_writes:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                write_preserving_encoding(dest_path, content_str, enc["encoding"], enc["bom"], enc["newline"])
            created_files.extend(rpa_created)

    # 2. Loose external files
    for tf in target_files:
        if not tf.exists():
            continue
        ext = tf.suffix.lower()

        if ext in (".po", ".pot"):
            po = polib.pofile(str(tf))
            for entry in po:
                k = entry.msgctxt or ""
                tr = (
                    (k and (by_file_key.get((tf.name, k)) or by_key.get(k)))
                    or by_src_text.get(entry.msgid)
                    or by_src_text.get(entry.msgstr)
                )
                if tr:
                    entry.msgstr = tr
                    updated += 1
            po.save(str(tf))
            continue

        enc = detect_encoding_and_eol(tf.read_bytes())
        text = enc["text"]
        if ext in (".loc", ".lang", ".strings", ".bytes"):
            trimmed = text.lstrip()
            if trimmed.startswith("{") or trimmed.startswith("["):
                effective_ext = ".json"
            elif trimmed.startswith("<"):
                effective_ext = ".xml"
            elif sniff_csv_headers_from_text(text) is not None or _sniff_single_csv_column(text) is not None:
                effective_ext = ".csv"
            else:
                effective_ext = ext
        else:
            effective_ext = ext

        if effective_ext == ".json":
            data = json.loads(text)
            walker = _walk_rpgmaker_json(tf.name, data) if is_rpgm else _walk_json_strings(data)
            for jpath, val in walker:
                tr = by_file_key.get((tf.name, jpath)) or by_key.get(jpath) or by_src_text.get(val)
                if tr:
                    _set_json_path(data, jpath, tr)
                    updated += 1
            out_str = json.dumps(data, indent=2, ensure_ascii=False)
            write_preserving_encoding(tf, out_str, enc["encoding"], enc["bom"], enc["newline"])

        elif effective_ext in (".yaml", ".yml"):
            data = yaml_rw.load(io.StringIO(text))
            for ypath, val in _walk_json_strings(data):
                tr = by_file_key.get((tf.name, ypath)) or by_key.get(ypath) or by_src_text.get(val)
                if tr:
                    _set_json_path(data, ypath, tr)
                    updated += 1
            buf = io.StringIO()
            yaml_rw.dump(data, buf)
            write_preserving_encoding(tf, buf.getvalue(), enc["encoding"], enc["bom"], enc["newline"])

        elif effective_ext in (".csv", ".tsv"):
            delim = csv_delimiters.get(str(tf), "\t" if ext == ".tsv" else ",")
            rows = list(csv.reader(io.StringIO(text), delimiter=delim))
            if not rows:
                continue
            headers = rows[0]
            col_name = csv_columns.get(str(tf))
            if col_name and col_name in headers:
                col_idx = headers.index(col_name)
            elif str(tf) in csv_col_indices:
                col_idx = int(csv_col_indices[str(tf)])
            else:
                col_idx = 1 if len(headers) > 1 else 0
            # Match by Key in col 0 or by source row entries matching exact file + row index
            src_by_row = {
                e.location_meta.get("row_idx"): (translations.get(e.text) or translations.get(e.entry_id))
                for e in source_entries
                if e.fmt in (".csv", ".tsv") and Path(e.file_path).name == tf.name
            }
            for r_i in range(1, len(rows)):
                row = rows[r_i]
                while len(row) <= col_idx:
                    row.append("")
                k_val = row[0] if row else ""
                tr = (
                    src_by_row.get(r_i)
                    or by_file_key.get((tf.name, k_val))
                    or by_key.get(k_val)
                    or by_src_text.get(row[col_idx])
                )
                if tr:
                    row[col_idx] = tr
                    updated += 1
            buf = io.StringIO()
            writer = csv.writer(buf, delimiter=delim, lineterminator=enc["newline"])
            writer.writerows(rows)
            write_preserving_encoding(tf, buf.getvalue(), enc["encoding"], enc["bom"], enc["newline"])

        elif effective_ext == ".xml":
            tree = ET.ElementTree(ET.fromstring(text))
            for idx, elem in enumerate(tree.getroot().iter()):
                base_k = elem.attrib.get("name") or elem.attrib.get("id") or f"{elem.tag}_{idx}"
                if elem.text and is_translatable_string(elem.text):
                    tr = by_file_key.get((tf.name, base_k)) or by_key.get(base_k) or by_src_text.get(elem.text)
                    if tr:
                        elem.text = tr
                        updated += 1
                else:
                    for attr_name in _XML_TEXT_ATTRS:
                        attr_val = elem.attrib.get(attr_name)
                        if attr_val and is_translatable_string(attr_val):
                            attr_key = f"{base_k}@{attr_name}"
                            tr = (
                                by_file_key.get((tf.name, attr_key))
                                or by_key.get(attr_key)
                                or by_src_text.get(attr_val)
                            )
                            if tr:
                                elem.attrib[attr_name] = tr
                                updated += 1
            xml_bytes = ET.tostring(tree.getroot(), encoding="unicode")
            write_preserving_encoding(tf, xml_bytes, enc["encoding"], enc["bom"], enc["newline"])

        elif effective_ext in (".ini", ".txt", ".loc", ".lang", ".strings", ".bytes", ".properties", ".cfg"):
            out_lines = []
            for line in text.splitlines():
                sep = "=" if "=" in line else ("\t" if "\t" in line else None)
                if sep and not line.lstrip().startswith(("#", ";", "[")):
                    k, v = line.split(sep, 1)
                    k_clean = k.strip()
                    v_cmp = _decode_properties_value(v) if effective_ext == ".properties" else v
                    tr = (
                        by_file_key.get((tf.name, k_clean))
                        or by_key.get(k_clean)
                        or by_src_text.get(v_cmp)
                        or by_src_text.get(v)
                    )
                    if tr:
                        out_lines.append(f"{k}{sep}{tr}")
                        updated += 1
                        continue
                out_lines.append(line)
            write_preserving_encoding(tf, "\n".join(out_lines), enc["encoding"], enc["bom"], enc["newline"])

        elif ext == ".rpy":
            patched_lines, cnt = _patch_rpy_lines(
                text.splitlines(),
                str(tf),
                source_entries,
                translations,
                by_src_text,
            )
            if cnt > 0:
                updated += cnt
                write_preserving_encoding(tf, "\n".join(patched_lines), enc["encoding"], enc["bom"], enc["newline"])

    return {"ok": True, "updated": updated, "created_files": created_files, "mode": "external_files"}
