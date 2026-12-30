"""Official DiceFrame Bot Bridge extension: deterministic rotating shop catalog.

Highlights built directly on the DiceFrame Bot Bridge base:
- Uses standardized ``before_message`` context (``game_key``, ``actor``,
  ``bound_groups``, ``_caller``) — never reads another plugin's private files.
- Emits host-rendered ``list_card`` outputs (branded DiceFrame PNGs with
  automatic plain-text fallback, zero Pillow dependency inside the plugin).
- Computes live stock directly from DiceFrame's authoritative economy ledger
  and submits purchases with native ``idempotency_key`` protection.
- Follows DiceFrame's locale fallback contract (``target -> en -> zh-CN``):
  ships ``locales/zh-CN.json`` and ``locales/en.json``; any other locale
  (e.g. ``ja``, ``de``, ``ru``) loads ``locales/<lang>.json`` if contributed
  and otherwise falls back cleanly to English.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Any

from src.plugin_sdk import BridgeExtensionRuntime

runtime = BridgeExtensionRuntime()
plugin_dir = Path(__file__).resolve().parent
data_dir = Path(os.environ.get("DICEFRAME_PLUGIN_DATA_DIR") or ".")
TZ = timezone(timedelta(hours=8))

_LIST_RE = re.compile(r"^(?:商店|价目表|商品|商品列表|价格|价格表|杂货铺|补给|shop|catalog|price|prices|store)$", re.I)
_BUY_RE = re.compile(r"^(?:我要买|我想买|购买|买|buy\b)\s*[:：]?\s*(.*)$", re.I)
_QUOTE_RE = re.compile(r"^(?:询价|报价|quote\b)\s*[:：]?\s*(.*)$", re.I)
_DM_CMD_RE = re.compile(r"^(?:商城管理|shop\s*manage)(?=$|[\s:：])\s*[:：]?\s*(.*)$", re.I)
_CHOICE_RE = re.compile(r"^[1-9][0-9]{0,2}$")
_PRICE_RE = re.compile(r"^([1-9][0-9]{0,7})\s*([^\s/|｜0-9]{1,8})(?:\s*/[^/|｜]{1,12})?$")
_MARKER_RE = re.compile(r"^\[SHOP:([A-Z0-9-]+)\]")
_MAX_CATALOG_BYTES = 1024 * 1024
_MAX_PENDING_CHOICES = 128

_UNIT_ALIASES: dict[str, tuple[str, ...]] = {
    "gp": ("金", "金币", "gp", "gold", "g"),
    "sp": ("银", "银币", "sp", "silver", "s"),
    "cp": ("铜", "铜币", "cp", "copper", "c"),
    "ep": ("银金", "银金币", "ep", "electrum"),
    "pp": ("铂", "铂金", "铂金币", "pp", "platinum"),
}

_GM_OP_MAP: dict[str, str] = {
    "查看": "view",
    "view": "view",
    "店址": "location",
    "location": "location",
    "上架": "add",
    "add": "add",
    "调价": "price",
    "price": "price",
    "下架": "hide",
    "hide": "hide",
}

_PENDING_CHOICES: dict[str, tuple[float, list[dict[str, Any]], str, list[str]]] = {}
_CHOICE_TTL_SEC = 180.0


def _normalize_locale(value: Any) -> str:
    raw = str(value or "").strip().replace("_", "-")
    if not raw:
        return "zh-CN"
    low = raw.lower()
    if low.startswith("zh"):
        return "zh-CN"
    if low.startswith("en"):
        return "en"
    return raw.split("-", 1)[0].lower()


@lru_cache(maxsize=8)
def _load_locale_pack(locale: str) -> dict[str, Any]:
    """Load plugin locale pack with ``target -> en -> zh-CN`` fallback."""
    locales_root = plugin_dir / "locales"
    candidates = [locale]
    if locale != "zh-CN" and "en" not in candidates:
        candidates.append("en")
    if "zh-CN" not in candidates:
        candidates.append("zh-CN")
    for tag in candidates:
        path = locales_root / f"{tag}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _msg(locale: str, key: str, **params: Any) -> str:
    pack = _load_locale_pack(locale)
    messages = pack.get("messages") if isinstance(pack.get("messages"), dict) else {}
    template = messages.get(key)
    if template is None:
        fallback_pack = _load_locale_pack("en" if locale != "zh-CN" else "zh-CN")
        fallback_messages = fallback_pack.get("messages") if isinstance(fallback_pack.get("messages"), dict) else {}
        template = fallback_messages.get(key, key)
    return str(template).format(**params) if params else str(template)


def _default_catalog_for(locale: str) -> dict[str, Any]:
    pack = _load_locale_pack(locale)
    raw = pack.get("default_catalog")
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return json.loads(json.dumps(raw))
    return {"shop_name": "General Store", "owner": "", "items": []}


def _rotation_pool_for(locale: str) -> list[dict[str, Any]]:
    pack = _load_locale_pack(locale)
    raw = pack.get("rotation_pool")
    if isinstance(raw, list):
        return json.loads(json.dumps(raw))
    return []


# Backward-compatible module constants (zh-CN baseline) for direct callers/tests.
DEFAULT_CATALOG: dict[str, Any] = _default_catalog_for("zh-CN")
ROTATION_POOL: list[dict[str, Any]] = _rotation_pool_for("zh-CN")


def _digest(text: str, length: int) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _reply(text: str) -> dict[str, Any]:
    return {"handled": True, "outputs": [{"type": "text", "text": text}]}


def catalog_data(locale: str = "zh-CN") -> dict[str, Any]:
    setting = (os.getenv("SHOP_CATALOG_PATH") or "").strip()
    if setting:
        custom_path = Path(setting)
        if custom_path.stat().st_size > _MAX_CATALOG_BYTES:
            raise ValueError("catalog file too large")
        loaded = json.loads(custom_path.read_text(encoding="utf-8"))
    else:
        path = data_dir / "catalog.json"
        if path.is_file():
            if path.stat().st_size > _MAX_CATALOG_BYTES:
                raise ValueError("catalog file too large")
            loaded = json.loads(path.read_text(encoding="utf-8"))
        else:
            loaded = _default_catalog_for(locale)
    if not isinstance(loaded, dict) or not isinstance(loaded.get("items"), list):
        raise ValueError("invalid catalog")
    return loaded


def _override_db() -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "overrides.sqlite3", timeout=3, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS overrides (game TEXT PRIMARY KEY, state TEXT NOT NULL)")
    return conn


def load_override(game_key: str) -> dict[str, Any]:
    if not game_key or not (data_dir / "overrides.sqlite3").is_file():
        return {}
    with closing(_override_db()) as conn:
        row = conn.execute("SELECT state FROM overrides WHERE game=?", (game_key,)).fetchone()
        return json.loads(row[0]) if row else {}


def _overlay(base: dict[str, Any], state: dict[str, Any], locale: str) -> dict[str, Any]:
    fixed = {
        str(row["name"]).strip(): dict(row)
        for row in base.get("items", [])
        if isinstance(row, dict) and str(row.get("name") or "").strip()
    }
    raw_rotation = base.get("rotation_items", _rotation_pool_for(locale))
    if not isinstance(raw_rotation, list):
        raise ValueError("rotation_items must be an array")
    rotation = {
        str(row["name"]).strip(): dict(row)
        for row in raw_rotation
        if isinstance(row, dict) and str(row.get("name") or "").strip() and str(row["name"]).strip() not in fixed
    }
    for name, fields in (state.get("items") or {}).items():
        if not isinstance(fields, dict):
            continue
        target = rotation if name in rotation else fixed
        target[name] = {**target.get(name, {}), **fields, "name": name}
    hidden = (set(base.get("hidden_items") or []) | set(state.get("hidden") or [])) - set(state.get("restored") or [])
    return {
        **base,
        "location": state.get("location", base.get("location", "")),
        "items": list(fixed.values()),
        "rotation_items": list(rotation.values()),
        "hidden_items": sorted(hidden),
    }


def build_shelf(catalog: dict[str, Any], game_key: str, day: str, *, locale: str = "zh-CN") -> list[dict[str, Any]]:
    hidden = set(catalog.get("hidden_items") or [])
    fixed = {
        str(row["name"]).strip(): row
        for row in catalog.get("items", [])
        if isinstance(row, dict) and str(row.get("name") or "").strip() and str(row["name"]).strip() not in hidden
    }
    pool = {
        str(row["name"]).strip(): row
        for row in catalog.get("rotation_items", _rotation_pool_for(locale))
        if isinstance(row, dict)
        and str(row.get("name") or "").strip()
        and str(row["name"]).strip() not in fixed
        and str(row["name"]).strip() not in hidden
    }
    count = catalog.get("rotation_count", 3)
    count = max(0, min(count, 8)) if type(count) is int else 3
    chosen = random.Random(f"{game_key}:{day}").sample(sorted(pool), min(count, len(pool))) if game_key else []
    default_grade = _msg(locale, "default_grade")
    default_tag = _msg(locale, "default_tag")
    rows: list[dict[str, Any]] = []
    seen_skus: set[str] = set()
    combined = [(name, row, False) for name, row in list(fixed.items())[:40]] + [(n, pool[n], True) for n in chosen]
    for name, row, rotated in combined:
        sku_seed = str(row.get("id") or name)
        base_sku = ("R" + day if rotated else "S") + _digest(sku_seed, 8).upper()
        sku = base_sku
        suffix = 2
        while sku in seen_skus:
            sku = f"{base_sku}-{suffix}"
            suffix += 1
        seen_skus.add(sku)
        grade = str(row.get("grade") or default_grade).strip()
        tag = str(row.get("tag") or default_tag).strip()
        rows.append({
            **row,
            "name": name,
            "sku": sku,
            "rotation": rotated,
            "badge": grade,
            "display": f"{name} · {tag}" if tag else name,
        })
    return rows


def find_item(rows: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    needle = query.casefold().strip()
    exact = [row for row in rows if needle in {row["sku"].casefold(), row["name"].casefold()}]
    if exact:
        return exact[0] if len(exact) == 1 else None
    aliased = [
        row
        for row in rows
        if isinstance(row.get("aliases"), list)
        and any(isinstance(alias, str) and alias.strip().casefold() == needle for alias in row["aliases"])
    ]
    return aliased[0] if len(aliased) == 1 else None


def _api(method: str, path: str, actor: str, body: dict[str, Any] | None = None, *, timeout: float = 8.0) -> dict[str, Any]:
    base = (os.environ.get("TRPG_API_BASE") or "").strip().rstrip("/")
    token = (os.environ.get("TRPG_BOT_TOKEN") or "").strip()
    if not base or not token or not actor:
        raise OSError("DiceFrame HTTP API unavailable")
    headers = {"X-Bot-Token": token, "X-Bot-Actor": actor, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            return {"ok": False, "rejected": True, "status": exc.code}
        raise


def _trusted_caller(payload: dict[str, Any]) -> bool:
    caller = payload.get("_caller")
    if not isinstance(caller, dict) or caller.get("managed") is not True:
        return False
    caller_type = str(caller.get("plugin_type") or "").strip()
    return not caller_type or caller_type == "channel-adapter"


def _room_detail(game_key: str, actor: str) -> tuple[str, dict[str, Any]]:
    path = "/api/games/" + urllib.parse.quote(game_key, safe="")
    detail = _api("GET", path, actor)
    if (
        detail.get("game_key") != game_key
        or not detail.get("run_id")
        or not isinstance(detail.get("economy_proposals"), list)
        or not isinstance(detail.get("economy_transactions"), list)
    ):
        raise OSError("Authoritative ledger unavailable")
    return path, detail


def _ledger_rows(detail: dict[str, Any]) -> list[tuple[str, dict[str, Any], bool]]:
    rows: list[tuple[str, dict[str, Any], bool]] = []
    for row in detail.get("economy_proposals") or []:
        match = _MARKER_RE.match(str(row.get("reason") or ""))
        if match and row.get("status") == "pending" and row.get("kind") == "purchase" and row.get("source") == "player_self":
            rows.append((match.group(1), row, True))
    for row in detail.get("economy_transactions") or []:
        match = _MARKER_RE.match(str(row.get("reason") or ""))
        if (
            match
            and row.get("status") == "committed"
            and row.get("kind") == "purchase"
            and row.get("settlement_stage") == "final"
            and (row.get("source") in (None, "", "player_self"))
        ):
            rows.append((match.group(1), row, False))
    return rows


def _sku_attempt_count(detail: dict[str, Any], sku: str, actor: str) -> int:
    """Count all historical shop proposals for (sku, actor) including declined/rejected/cancelled."""
    total = 0
    for row in detail.get("economy_proposals") or []:
        match = _MARKER_RE.match(str(row.get("reason") or ""))
        if match and match.group(1) == sku and str(row.get("payer_uid") or "") == actor:
            total += 1
    for row in detail.get("economy_transactions") or []:
        match = _MARKER_RE.match(str(row.get("reason") or ""))
        if match and match.group(1) == sku and str(row.get("payer_uid") or "") == actor:
            total += 1
    return total


def available_stock(item: dict[str, Any], ledger: list[tuple[str, dict[str, Any], bool]] | None) -> int | None:
    stock = item.get("stock")
    if type(stock) is not int or stock < 0:
        return None
    if ledger is None:
        return None
    reserved = sum(1 for sku, _, _ in ledger if sku == item["sku"])
    return max(0, stock - reserved)


def _normalize_unit(token: str) -> str:
    lowered = str(token or "").strip().casefold()
    for canonical, aliases in _UNIT_ALIASES.items():
        if lowered in aliases:
            return canonical
    return lowered


def amount_in_ledger(price: Any, rule_meta: dict[str, Any]) -> int | None:
    """Convert display price into exact positive integer ledger units without rounding."""
    match = _PRICE_RE.fullmatch(str(price or "").strip())
    if not match:
        return None
    qty = int(match.group(1))
    unit_token = _normalize_unit(match.group(2))
    spec = rule_meta.get("currency_system") if isinstance(rule_meta.get("currency_system"), dict) else {}
    units = spec.get("units") if isinstance(spec.get("units"), list) else []
    if units:
        unit_map: dict[str, int] = {}
        for unit in units:
            if not isinstance(unit, dict):
                continue
            rate = unit.get("rate")
            if type(rate) is not int or rate < 1:
                continue
            for key in (unit.get("id"), unit.get("name"), unit.get("symbol")):
                if key:
                    unit_map[_normalize_unit(str(key))] = rate
        rate = unit_map.get(unit_token)
        return qty * rate if rate else None
    legacy = str(rule_meta.get("currency") or "").strip()
    if legacy and _normalize_unit(legacy) == unit_token:
        return qty
    return None


def place_order(game_key: str, actor: str, item: dict[str, Any], *, locale: str = "zh-CN") -> str:
    path, detail = _room_detail(game_key, actor)
    run_id = str(detail["run_id"])
    sku = item["sku"]
    ledger = _ledger_rows(detail)
    for seen_sku, row, pending in ledger:
        if seen_sku == sku and pending and row.get("payer_uid") == actor:
            return _msg(locale, "already_pending")
    remaining = available_stock(item, ledger)
    if remaining is None:
        return _msg(locale, "stock_missing")
    if remaining == 0:
        return _msg(locale, "sold_out")
    if item.get("quote_only"):
        return _msg(locale, "quote_only")
    chars = _api("GET", path + "/characters", actor)
    rule_meta = chars.get("rule_meta") if isinstance(chars.get("rule_meta"), dict) else {}
    amount = amount_in_ledger(item.get("price"), rule_meta)
    if not amount:
        return _msg(locale, "currency_mismatch")
    attempt_seq = _sku_attempt_count(detail, sku, actor)
    idempotency_key = f"shop-{sku}-{attempt_seq}-{_digest(run_id + ':' + actor + ':' + sku, 10)}"
    reason = f"[SHOP:{sku}] {item['name']}"
    result = _api(
        "POST",
        path + "/payments",
        actor,
        {
            "payer_uid": actor,
            "recipient_uid": actor,
            "amount": amount,
            "reason": reason,
            "source": "player_self",
            "items": [item["name"]],
            "idempotency_key": idempotency_key,
        },
    )
    proposal = result.get("proposal") if isinstance(result.get("proposal"), dict) else {}
    if result.get("ok") and proposal.get("id"):
        if result.get("deduplicated") and proposal.get("status") == "pending":
            return _msg(locale, "order_deduplicated")
        if result.get("deduplicated"):
            return _msg(locale, "order_rejected")
        price_short = str(item.get("price") or "").split("/")[0]
        return _msg(locale, "order_created", name=item["name"], price=price_short)
    return _msg(locale, "order_rejected")


def _apply_gm_change(game_key: str, base: dict[str, Any], op_raw: str, op_code: str, details: str, locale: str) -> str:
    def _clean(val: str, limit: int) -> str:
        if not 1 <= len(val) <= limit or any(ord(ch) < 32 for ch in val):
            raise ValueError(_msg(locale, "err_field_invalid"))
        return val

    with closing(_override_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT state FROM overrides WHERE game=?", (game_key,)).fetchone()
            state: dict[str, Any] = json.loads(row[0]) if row else {}
            view = _overlay(base, state, locale)
            existing = {
                str(item["name"]).strip(): item
                for item in view.get("items", []) + view.get("rotation_items", [])
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            }
            if op_code == "location":
                state["location"] = _clean(details, 100)
            else:
                fields = [f.strip() for f in re.split(r"[|｜]", details)]
                name = _clean(fields[0], 40)
                if op_code == "hide" and len(fields) == 1 and name in existing:
                    state["hidden"] = sorted(set(state.get("hidden") or []) | {name})
                    state["restored"] = sorted(set(state.get("restored") or []) - {name})
                elif op_code in {"add", "price"}:
                    if op_code == "price" and (len(fields) != 2 or name not in existing):
                        raise ValueError(_msg(locale, "err_price_format"))
                    if op_code == "add" and not 3 <= len(fields) <= 7:
                        raise ValueError(_msg(locale, "err_add_format"))
                    if not _PRICE_RE.fullmatch(fields[1]):
                        raise ValueError(_msg(locale, "err_price_value"))
                    delta: dict[str, Any] = {"price": fields[1]}
                    if op_code == "add":
                        if not re.fullmatch(r"[0-9]{1,4}", fields[2]):
                            raise ValueError(_msg(locale, "err_stock_value"))
                        if name not in existing and len(view.get("items", [])) >= 40:
                            raise ValueError(_msg(locale, "err_item_limit"))
                        delta["stock"] = int(fields[2])
                        for idx, key, limit in ((3, "note", 100), (4, "grade", 12), (5, "tag", 16)):
                            if len(fields) > idx and fields[idx]:
                                delta[key] = _clean(fields[idx], limit)
                        if len(fields) == 7 and fields[6]:
                            mode = fields[6].casefold()
                            if mode not in {"仅报价", "可开单", "quote-only", "quote", "billable"}:
                                raise ValueError(_msg(locale, "err_delivery_mode"))
                            delta["quote_only"] = mode not in {"可开单", "billable"}
                        elif name not in existing:
                            delta["quote_only"] = True
                        state["hidden"] = sorted(set(state.get("hidden") or []) - {name})
                        state["restored"] = sorted(set(state.get("restored") or []) | {name})
                    items = state.setdefault("items", {})
                    items[name] = {**items.get(name, {}), **delta}
                else:
                    raise ValueError(_msg(locale, "err_unknown_op"))
            conn.execute(
                "INSERT INTO overrides VALUES (?, ?) ON CONFLICT(game) DO UPDATE SET state=excluded.state",
                (game_key, json.dumps(state, ensure_ascii=False)),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    target = details.split("｜")[0].split("|")[0].strip()
    return _msg(locale, "gm_updated", op=op_raw, target=target)


def _verify_gm_binding(candidate: dict[str, Any], locale: str) -> tuple[str, str]:
    gid = str(candidate.get("stream_id") or "")
    game_key = str(candidate.get("game_key") or "")
    gm_uid = str(candidate.get("gm_uid") or "")
    if not gid or not game_key or not gm_uid:
        raise PermissionError(_msg(locale, "gm_binding_missing"))
    result = _api("GET", "/api/games/" + urllib.parse.quote(game_key, safe="") + "/bot-binding", gm_uid)
    if result.get("ok") is not True or result.get("state") != "bound" or str(result.get("group_id")) != gid:
        raise PermissionError(_msg(locale, "gm_binding_unverified"))
    return game_key, gm_uid


@runtime.extension(
    name="shop-gm-manage",
    title="GM Private Shop Management",
    description="Per-game shop overrides via GM private chat using standardized bound_groups and bot-binding verification.",
    stages=["before_message"],
    kinds=["command"],
    priority=61,
    timeout_sec=20,
)
def shop_gm_manage(_stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    raw = str(payload.get("text") or "").strip().lstrip("/\uff0f").strip()
    user_id = str(payload.get("user_id") or "")
    locale = _normalize_locale(payload.get("language"))
    match = _DM_CMD_RE.fullmatch(raw)
    has_pending = bool(
        user_id
        and user_id in _PENDING_CHOICES
        and _PENDING_CHOICES[user_id][0] > monotonic()
        and payload.get("scope") == "private"
        and _trusted_caller(payload)
    )
    choice = int(raw) if _CHOICE_RE.fullmatch(raw) and has_pending else None
    if not match and choice is None:
        return {"handled": False}
    if payload.get("scope") != "private" or not _trusted_caller(payload):
        return _reply(_msg(locale, "gm_private_only"))
    gm_groups = [
        item for item in (payload.get("bound_groups") or [])
        if isinstance(item, dict) and item.get("is_gm") and item.get("game_key") and item.get("gm_uid")
    ]
    if choice is not None:
        entry = _PENDING_CHOICES.get(user_id)
        if not entry or entry[0] <= monotonic():
            return _reply(_msg(locale, "gm_choice_expired"))
        _, candidates, args, labels = entry
        if not 1 <= choice <= len(candidates):
            rendered = "\n".join(f"{i}. {lb}" for i, lb in enumerate(labels, 1))
            return _reply(_msg(locale, "gm_choice_invalid", list=rendered))
        selected = candidates[choice - 1]
        _PENDING_CHOICES.pop(user_id, None)
    else:
        assert match is not None
        args = match.group(1).strip()
        _PENDING_CHOICES.pop(user_id, None)
        if not args:
            return _reply(_msg(locale, "gm_help"))
        if not gm_groups:
            return _reply(_msg(locale, "gm_no_games"))
        if len(gm_groups) > 1:
            def _label(cand: dict[str, Any]) -> str:
                try:
                    detail = _api(
                        "GET",
                        "/api/games/" + urllib.parse.quote(str(cand["game_key"]), safe=""),
                        str(cand["gm_uid"]),
                        timeout=2.0,
                    )
                    return str(detail.get("world_name") or cand["game_key"])[:64]
                except Exception:
                    return str(cand["game_key"])[:64]

            now = monotonic()
            for stale_uid in [k for k, v in _PENDING_CHOICES.items() if v[0] <= now]:
                _PENDING_CHOICES.pop(stale_uid, None)
            if len(_PENDING_CHOICES) >= _MAX_PENDING_CHOICES:
                oldest = min(_PENDING_CHOICES, key=lambda k: _PENDING_CHOICES[k][0])
                _PENDING_CHOICES.pop(oldest, None)
            capped = gm_groups[:10]
            with ThreadPoolExecutor(max_workers=4) as pool:
                labels = list(pool.map(_label, capped))
            _PENDING_CHOICES[user_id] = (now + _CHOICE_TTL_SEC, capped, args, labels)
            rendered = "\n".join(f"{i}. {lb}" for i, lb in enumerate(labels, 1))
            return _reply(_msg(locale, "gm_pick_game", list=rendered))
        selected = gm_groups[0]
    effective_locale = _normalize_locale(selected.get("language") or locale)
    try:
        game_key, _gm_uid = _verify_gm_binding(selected, effective_locale)
        base = catalog_data(effective_locale)
        parts = re.split(r"\s+", args.strip(), maxsplit=1)
        op_raw = parts[0] if parts else ""
        details = parts[1] if len(parts) > 1 else ""
        op_code = _GM_OP_MAP.get(op_raw.strip().casefold(), "")
        if op_code == "view" and not details:
            view = _overlay(base, load_override(game_key), effective_locale)
            sep = "、" if effective_locale == "zh-CN" else ", "
            hidden = sep.join(view.get("hidden_items") or []) or _msg(effective_locale, "gm_none")
            return _reply(_msg(
                effective_locale,
                "gm_view",
                shop_name=view.get("shop_name") or _msg(effective_locale, "default_shop_name"),
                location=view.get("location") or _msg(effective_locale, "gm_unset"),
                hidden=hidden[:300],
            ))
        if op_code in {"location", "add", "price", "hide"}:
            return _reply(_apply_gm_change(game_key, base, op_raw, op_code, details.strip(), effective_locale))
        return _reply(_msg(effective_locale, "gm_help"))
    except PermissionError as exc:
        return _reply(str(exc))
    except ValueError as exc:
        return _reply(_msg(effective_locale, "gm_error", error=exc))
    except (OSError, sqlite3.Error):
        return _reply(_msg(effective_locale, "gm_unavailable"))


@runtime.extension(
    name="shop-catalog",
    title="Rotating Shop Catalog",
    description="Deterministic daily rotating shop shelves, live ledger stock, and idempotent orders (0 LLM calls).",
    stages=["before_message"],
    kinds=["command"],
    priority=60,
    timeout_sec=20,
)
def shop_catalog(_stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    stripped = re.sub(r"^(?:@\S+\s+)+", "", str(payload.get("text") or "").strip())
    has_slash = stripped.startswith(("/", "\uff0f"))
    raw = stripped.lstrip("/\uff0f").strip()
    buy = _BUY_RE.fullmatch(raw)
    quote = _QUOTE_RE.fullmatch(raw)
    listing = bool(_LIST_RE.fullmatch(raw))
    if not (buy or quote or listing):
        return {"handled": False}
    if payload.get("scope") == "group":
        if payload.get("mentioned_bot") is False:
            return {"handled": False}
        # In group chats, /buy and /quote require an explicit slash prefix so
        # natural roleplay ("买一杯麦酒打听消息", "buy the guard a drink") is never hijacked.
        if (buy or quote) and not has_slash:
            return {"handled": False}
    locale = _normalize_locale(payload.get("language"))
    trusted_group = payload.get("scope") == "group" and _trusted_caller(payload)
    game_key = str(payload.get("game_key") or "") if trusted_group else ""
    actor = str(payload.get("actor") or "") if trusted_group else ""
    try:
        catalog = catalog_data(locale)
        if game_key:
            catalog = _overlay(catalog, load_override(game_key), locale)
        day = datetime.now(TZ).strftime("%y%m%d")
        rows = build_shelf(catalog, game_key, day, locale=locale)
    except (OSError, ValueError, sqlite3.Error):
        return _reply(_msg(locale, "catalog_unavailable"))

    if not listing:
        query = (buy or quote).group(1).strip()  # type: ignore[union-attr]
        if not query:
            return _reply(_msg(locale, "query_required"))
        item = find_item(rows, query)
        if not item:
            return _reply(_msg(locale, "item_not_found"))
        if quote:
            ledger = None
            if game_key and actor:
                try:
                    ledger = _ledger_rows(_room_detail(game_key, actor)[1])
                except (OSError, ValueError):
                    ledger = None
            rem = available_stock(item, ledger)
            stock_txt = (
                _msg(locale, "stock_available", n=rem)
                if rem is not None else
                (_msg(locale, "stock_base", n=item["stock"]) if type(item.get("stock")) is int else _msg(locale, "stock_unverified"))
            )
            return _reply(f"{item['sku']}  [{item['badge']}] {item['display']} | {item.get('price') or _msg(locale, 'ask_price')} | {stock_txt}")
        if not game_key or not actor:
            return _reply(_msg(locale, "group_claim_required"))
        try:
            return _reply(place_order(game_key, actor, item, locale=locale))
        except (OSError, ValueError):
            return _reply(_msg(locale, "ledger_unavailable"))

    if not rows:
        return _reply(_msg(locale, "empty_shelf"))
    ledger = None
    if game_key and actor:
        try:
            ledger = _ledger_rows(_room_detail(game_key, actor)[1])
        except (OSError, ValueError):
            ledger = None
    title = (os.getenv("SHOP_NAME") or "").strip() or str(catalog.get("shop_name") or _msg(locale, "default_shop_name"))
    location = f"{catalog['location']} · " if catalog.get("location") else ""
    day_label = f"{day[:2]}/{day[2:4]}/{day[4:]}"
    subtitle = (
        _msg(locale, "subtitle_bound", location=location, owner=catalog.get("owner") or "", day=day_label)
        if game_key else
        _msg(locale, "subtitle_preview")
    )
    footer = _msg(locale, "footer_live") if ledger is not None else _msg(locale, "footer_preview")
    outputs: list[dict[str, Any]] = []
    for offset in range(0, min(len(rows), 48), 8):
        chunk = rows[offset:offset + 8]
        list_items = []
        fallback_lines = [title, subtitle]
        for item in chunk:
            rem = available_stock(item, ledger)
            stock_label = (
                _msg(locale, "stock_available", n=rem)
                if rem is not None else
                (_msg(locale, "stock_base", n=item["stock"]) if type(item.get("stock")) is int else _msg(locale, "stock_unverified"))
            )
            meta = (_msg(locale, "rotation_prefix") if item["rotation"] else "") + stock_label
            note = str(item.get("note") or "").strip()
            sub_line = f"{item['sku']}  |  {note}" if note else item["sku"]
            price_text = str(item.get("price") or _msg(locale, "ask_price"))
            list_items.append({
                "badge": item["badge"],
                "title": item["display"],
                "subtitle": sub_line,
                "value": price_text,
                "meta": meta,
            })
            fallback_lines.append(f"{item['sku']} {item['display']} | {price_text} | {meta}")
        fallback_lines.append(footer)
        outputs.append({
            "type": "list_card",
            "title": title,
            "subtitle": subtitle,
            "items": list_items,
            "footer": footer,
            "theme": "ledger",
            "language": locale,
            "fallback_text": "\n".join(fallback_lines),
        })
    return {"handled": True, "outputs": outputs}


if __name__ == "__main__":
    runtime.run()
