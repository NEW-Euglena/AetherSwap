"""计算库存导入所用的买入时 Steam 市场参考价。"""
import math
import time

from app.inventory_holdings import positive_price
from utils.money import apply_currency
from utils.time import parse_steam_history_date


def verified_wallet_currency(credentials):
    """只使用同一 Steam 账号近期已验证的钱包币种。"""
    from app.accounts import get_current_account
    account = get_current_account() or {}
    if (not account.get("region_check_ok") or not credentials.get("steam_id")
            or str(account.get("steam_id") or "") != str(credentials["steam_id"])):
        return None
    try:
        age = time.time() - float(account.get("currency_checked_at") or 0)
    except (ValueError, TypeError, OverflowError):
        return None
    if not 0 <= age <= 86400:
        return None
    code = str(account.get("currency_code") or "").strip().upper()
    return code or None


def refresh_wallet_currency(credentials):
    """读取同一账号的钱包币种，处理无法区分的报价符号。"""
    from app.accounts import get_current_account
    from app.config_loader import get_steam_credentials
    from app.services.account_region import refresh_account_region_currency

    account = get_current_account() or {}
    current = get_steam_credentials()
    steam_id = str(credentials.get("steam_id") or "")
    if (not steam_id or not account.get("id")
            or str(account.get("steam_id") or "") != steam_id
            or str(current.get("steam_id") or "") != steam_id):
        return None
    try:
        result = refresh_account_region_currency(account["id"], credentials=current)
    except Exception:
        return None
    current = get_steam_credentials()
    if not result.get("ok") or str(current.get("steam_id") or "") != steam_id:
        return None
    return verified_wallet_currency(current)


def history_price_at(raw, purchased_at):
    """取购买前最近的历史成交档位，外币按当前汇率折算。"""
    if not isinstance(raw, dict) or not purchased_at:
        return {}
    currency = str(raw.get("currency") or "").strip().upper()
    if not currency:
        return {}
    found = None
    for row in raw.get("history") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        dt = parse_steam_history_date(row[0])
        try:
            price = float(row[1])
        except (ValueError, TypeError, OverflowError):
            continue
        if dt is None or not math.isfinite(price) or price <= 0:
            continue
        stamp = dt.timestamp()
        if 0 <= purchased_at - stamp <= 86400 and (found is None or stamp > found[0]):
            found = stamp, price
    if found is None:
        return {}
    prices, code = apply_currency([found[1]], currency)
    price = positive_price(prices[0]) if code == "CNY" else None
    if not price:
        return {}
    return {"market_price": price, "market_price_at": found[0],
            "market_price_note": "Steam 历史成交价参考" + ("（按当前汇率折算）" if currency != "CNY" else "")}


def enrich_purchase_market_prices(rows, names):
    """按商品复用价格历史，遵守现有缓存和冷却。"""
    from app.config_loader import get_steam_credentials
    from app.services.steam_client import SteamClient

    targets = []
    for row in rows:
        if row["exists"]:
            continue
        targets.extend((names[row["assetid"]], candidate)
                       for candidate in [row, *row.get("purchase_candidates", [])]
                       if candidate.get("purchased_at"))
    if not targets:
        return ""
    credentials = get_steam_credentials()
    if not credentials.get("cookies"):
        return "未配置 Steam 登录，购入市场价暂留空，可手动填写"
    client = SteamClient(timeout_sec=8)
    wallet_currency = verified_wallet_currency(credentials)
    currency_refresh_attempted = False
    histories = {}
    # 大批导入限制查询时间，同款共用一个结果。
    deadline = time.monotonic() + 20
    missing = False
    currency_missing = False
    for name, target in targets:
        if name not in histories:
            if time.monotonic() >= deadline:
                missing = True
                continue
            try:
                histories[name] = client.fetch_history(name, return_currency=True, verified_currency_only=True)
            except Exception:
                histories[name] = None
            if str(get_steam_credentials().get("steam_id") or "") != str(credentials.get("steam_id") or ""):
                return "Steam 账号已切换，剩余购入市场价暂留空，请重新同步"
            raw = histories[name]
            if isinstance(raw, dict) and raw.get("history") and not raw.get("currency"):
                if not wallet_currency and not currency_refresh_attempted:
                    currency_refresh_attempted = True
                    wallet_currency = refresh_wallet_currency(credentials)
                if wallet_currency:
                    # 钱包验证与行情缓存的有效期不同，保留原缓存。
                    histories[name] = {**raw, "currency": wallet_currency}
        raw = histories[name]
        currency_unavailable = isinstance(raw, dict) and bool(raw.get("history")) and not raw.get("currency")
        if currency_unavailable:
            currency_missing = True
            target["market_price_note"] = "无法确认 Steam 历史价格币种，请验证 Steam 登录后重试"
        reference = history_price_at(histories[name], target["purchased_at"])
        target.update(reference)
        missing = missing or (not reference and not currency_unavailable)
    return "；".join(filter(None, [
        "部分购入市场价因无法确认 Steam 钱包币种而留空，请验证 Steam 登录后重试或手动填写" if currency_missing else "",
        "部分购入市场价未查到购买前 24 小时内的历史数据或接口暂不可用，已留空，可手动填写或重试" if missing else "",
    ]))
