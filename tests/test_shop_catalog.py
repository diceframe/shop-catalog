"""Offline regression tests for the official DiceFrame shop-catalog plugin."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_shop():
    spec = importlib.util.spec_from_file_location("shop_catalog_main", ROOT / "main.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_manifest_and_schema_basics():
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "shop-catalog"
    assert manifest["plugin_type"] == "bot-extension"
    assert manifest["license"] == "MIT"
    assert manifest["supported_locales"] == ["zh-CN", "en"]
    schema = json.loads((ROOT / "config.schema.json").read_text(encoding="utf-8"))
    assert schema["properties"]["shop_name"]["default"] == ""


def test_stdio_initialize_and_shelf_list_card(tmp_path):
    env = os.environ.copy()
    env.update(
        PYTHONUTF8="1",
        DICEFRAME_PLUGIN_DATA_DIR=str(tmp_path),
        TRPG_API_BASE="",
        TRPG_BOT_TOKEN="",
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocol_version": 1}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "bridge.apply",
            "params": {
                "name": "shop-catalog",
                "stage": "before_message",
                "payload": {"scope": "private", "text": "/shop", "language": "ja"},
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, str(ROOT / "main.py")],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
        cwd=ROOT,
        env=env,
    )
    responses = {row["id"]: row for row in map(json.loads, proc.stdout.splitlines())}
    extensions = responses[1]["result"]["bridge_extensions"]
    assert {ext["name"] for ext in extensions} == {"shop-catalog", "shop-gm-manage"}
    assert all(1 <= float(ext["timeout_sec"]) <= 30 for ext in extensions)

    shelf = responses[2]["result"]
    assert shelf["handled"] is True
    card = shelf["outputs"][0]
    assert card["type"] == "list_card"
    assert card["theme"] == "ledger"
    assert card["title"] == "Waystone Supply"
    assert "Healing Potion" in card["fallback_text"]
    assert "治疗药水" not in card["fallback_text"]


def test_group_roleplay_not_hijacked_and_order_reorders_after_decline(tmp_path):
    shop = _load_shop()
    with patch.object(shop, "data_dir", tmp_path):
        # Natural RP without slash prefix passes through untouched
        assert shop.shop_catalog(
            "before_message",
            {"scope": "group", "mentioned_bot": True, "text": "买一杯麦酒并打听消息"},
        ) == {"handled": False}
        assert shop.shop_catalog(
            "before_message",
            {"scope": "group", "mentioned_bot": True, "text": "buy the guard a drink"},
        ) == {"handled": False}
        # Bare /quote returns guidance
        bare = shop.shop_catalog(
            "before_message",
            {"scope": "group", "mentioned_bot": True, "text": "/quote", "language": "en"},
        )
        assert bare["handled"] is True and "/shop" in bare["outputs"][0]["text"]

        # Declining a previous order advances attempt_seq so reordering never deadlocks
        item = shop.find_item(shop.build_shelf(shop.DEFAULT_CATALOG, "web|g|1", "261230"), "口粮")
        assert item is not None
        detail = {
            "game_key": "web|g|1",
            "run_id": "run-1",
            "economy_proposals": [
                {"id": "old", "status": "declined", "kind": "purchase", "source": "player_self",
                 "payer_uid": "p1", "reason": f"[SHOP:{item['sku']}] {item['name']}"},
            ],
            "economy_transactions": [],
        }
        posted = []

        def fake_api(method, path, actor, body=None, **_kwargs):
            if method == "GET" and path.endswith("/characters"):
                return {"rule_meta": {"currency_system": {"units": [{"id": "gp", "name": "金币", "rate": 100}, {"id": "sp", "name": "银币", "rate": 10}]}}}
            if method == "GET":
                return detail
            posted.append(body)
            return {"ok": True, "proposal": {"id": "eco_2", "status": "pending", "reason": body["reason"]}, "deduplicated": False}

        with patch.object(shop, "_api", side_effect=fake_api):
            msg = shop.place_order("web|g|1", "p1", item, locale="zh-CN")
            assert "待付款账单" in msg
            assert posted[0]["amount"] == 50
            assert f"shop-{item['sku']}-1-" in posted[0]["idempotency_key"]


def test_gm_management_overrides_and_isolation(tmp_path):
    shop = _load_shop()
    with patch.object(shop, "data_dir", tmp_path):
        def fake_api(method, path, actor, body=None, **_kwargs):
            if path.endswith("/bot-binding"):
                return {"ok": True, "state": "bound", "group_id": "100"}
            return {"world_name": "Starlight"}

        payload = {
            "scope": "private",
            "user_id": "gm_1",
            "language": "en",
            "_caller": {"plugin_id": "qq-napcat", "plugin_type": "channel-adapter", "managed": True},
            "bound_groups": [{"stream_id": "100", "game_key": "web|g|1", "is_gm": True, "gm_uid": "gm_uid", "language": "en"}],
        }
        with patch.object(shop, "_api", side_effect=fake_api):
            res = shop.shop_gm_manage("before_message", {**payload, "text": "shop manage location Harbor Pier"})
            assert res["handled"] is True
            assert "Harbor Pier" in res["outputs"][0]["text"]
            assert shop.load_override("web|g|1")["location"] == "Harbor Pier"
            assert shop.load_override("web|g|2") == {}

        # Non-channel-adapter caller is rejected
        evil = {**payload, "_caller": {"plugin_id": "evil", "plugin_type": "bot-extension", "managed": False}}
        denied = shop.shop_gm_manage("before_message", {**evil, "text": "shop manage view"})
        assert "only available" in denied["outputs"][0]["text"]
