# Rotating Shop Catalog (`shop-catalog`)

[中文说明](README_CN.md)

An official DiceFrame `bot-extension` plugin providing deterministic daily rotating shop shelves, live authoritative ledger stock, idempotent checkout proposals, and GM private shelf management.

## Highlights

- **Zero LLM calls**: browsing, quoting, and billing run purely locally against DiceFrame's authoritative economy ledger.
- **Host-rendered branded shelf cards**: emits declarative `list_card` outputs materialized by the DiceFrame host into DiceFrame-branded PNGs (with automatic plain-text fallback).
- **Native idempotency**: uses `idempotency_key` on `POST /api/games/{game_key}/payments` so retries never create duplicate pending bills, and declining a bill never blocks reordering.
- **Ruleset-neutral currency conversion**: converts prices strictly using the active ruleset's `currency_system` rates without rounding or hardcoding specific rulesets.
- **Scoped GM management**: uses standardized `bound_groups` context and verifies live GM bindings via `/api/games/{game_key}/bot-binding`.
- **Multi-language ready**: ships `locales/zh-CN.json` and `locales/en.json`; non-Chinese locales fall back cleanly to English until community translations are contributed.

## Commands

- Group chat (requires explicit `/` prefix for `/buy` and `/quote` so normal roleplay is never hijacked):
  - `@Bot /shop` (or `/商店`)
  - `@Bot /quote <SKU or name>` (or `/询价 <编号或名称>`)
  - `@Bot /buy <SKU or name>` (or `/买 <编号或名称>`)
- GM private chat:
  - `shop manage view` / `商城管理 查看`
  - `shop manage location <text>` / `商城管理 店址 <地点>`
  - `shop manage add Name | Price | Stock | Note | Grade | Tag | billable`
  - `shop manage price Name | New Price`
  - `shop manage hide Name`
