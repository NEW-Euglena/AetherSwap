"""核对用户在应用外已完成的 BUFF 收货。"""
from collections import Counter
import math
import struct
from typing import Callable, Optional

from app.inventory_holdings import positive_price
from app.services.buff_auth import get_buff_auth_lock
from app.services.buff_checkout_guard import buff_activity_guard, get_unresolved_checkout


def _order_id(row: dict) -> str:
    return str(row.get("buff_order_id") or row.get("bill_order_id") or "").strip()


def receipt_price_matches(purchase: dict, order: dict) -> bool:
    if order.get("price") is None:
        return True
    expected = positive_price(purchase.get("price"))
    return expected is not None and expected == positive_price(order["price"])


def needs_receipt_sync(row: dict) -> bool:
    return bool(row.get("_db_id") and _order_id(row)
                and row.get("sale_price") is None and not row.get("listing")
                and (row.get("pending_receipt") or
                     (row.get("pending_receipt") is False and not row.get("assetid"))))


def _wear_identity(name: str, item: dict) -> Optional[tuple]:
    """按 CS2 原始 float32 磨损值比较，保留完整精度。"""
    try:
        wear = float(item["paintwear"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not name or not item.get("classid") or not math.isfinite(wear) or not 0 <= wear <= 1:
        return None
    return name.strip(), str(item["classid"]), struct.pack("!f", wear)


def sync_received_purchases(
    buff_client,
    get_purchases: Callable[[], list],
    update_purchase_by_id: Callable[[int, dict], bool],
    steam_id: str,
    *,
    game: str = "csgo",
    scan_inventory: Optional[Callable] = None,
    log_fn: Optional[Callable] = None,
    pipeline_checkpoint: bool = False,
) -> int:
    """只读核对当前 Steam 账号的已完成账单并关联库存。"""
    from app.pipeline import is_shutdown_pending
    from app.state import get_status

    if not steam_id or not callable(getattr(buff_client, "get_bill_orders", None)):
        return 0
    with get_buff_auth_lock():
        with buff_activity_guard():
            status = get_status() or {}
            if (is_shutdown_pending() or get_unresolved_checkout() is not None
                    or status.get("buff_auth_expired") or status.get("buff_verification_required")
                    or status.get("step") == "CHECKOUT_PENDING"
                    or (status.get("status") == "running" and
                        (not pipeline_checkpoint or status.get("step") != "SYNCING_RECEIPTS"))):
                return 0
            purchases = get_purchases()
            candidates = [row for row in purchases if needs_receipt_sync(row)]
            if not candidates:
                return 0
            # 重复账单需要先解决冲突。
            counts = Counter(_order_id(row) for row in purchases if _order_id(row))
            candidates = [row for row in candidates if counts[_order_id(row)] == 1]
            completed = {}
            # 分批查询，兼顾尚未完成的旧订单和新订单。
            candidates.sort(key=lambda row: (not bool(row.get("pending_receipt")), row.get("at") or 0))
            for offset in range(0, len(candidates), 50):
                batch = candidates[offset:offset + 50]
                expected = {_order_id(row): row for row in batch}
                orders = buff_client.get_bill_orders(list(expected), game)
                if orders is None:
                    if log_fn:
                        log_fn("[收货同步] BUFF 订单查询失败，保留本地状态", "warn")
                    return 0
                if not isinstance(orders, list):
                    return 0
                duplicates = Counter(str(order.get("id") or "") for order in orders if isinstance(order, dict))
                for order in orders:
                    if not isinstance(order, dict):
                        continue
                    bill = str(order.get("id") or "")
                    row = expected.get(bill)
                    if (row is None or duplicates[bill] != 1 or order.get("state") != "SUCCESS"
                            or str(order.get("progress")) in {"104", "105", "106"}
                            or str(order.get("buyer_steamid") or "") != str(steam_id)
                            or not row.get("goods_id")
                            or str(order.get("goods_id") or "") != str(row.get("goods_id") or "")
                            or not receipt_price_matches(row, order)):
                        continue
                    completed[bill] = order
            if not completed:
                return 0
            # 交付后 BUFF 可能保留卖家资产编号，核对本账号库存中的编号和名称。
            inventory = {}
            if scan_inventory and any(not row.get("assetid") for row in candidates
                                      if _order_id(row) in completed):
                try:
                    ok, items, _error = scan_inventory()
                    if ok:
                        inventory = {str(item.get("assetid")): item for item in items
                                     if item.get("assetid")}
                except Exception:
                    # 已完成账单仍可确认收货，库存等待下次匹配。
                    pass
            updated = linked = 0
            # Steam 改发资产编号时，用双方唯一的原始磨损、名称和类别匹配。
            order_identities = {}
            for row in candidates:
                order = completed.get(_order_id(row)) or {}
                asset = order.get("asset_info") or {}
                if isinstance(asset, dict):
                    identity = _wear_identity(row.get("name") or "", asset)
                    if identity:
                        order_identities[_order_id(row)] = identity
            identity_counts = Counter(order_identities.values())
            inventory_identities = {}
            for asset_id, item in inventory.items():
                identity = _wear_identity(item.get("market_hash_name") or "", item)
                if identity:
                    inventory_identities.setdefault(identity, []).append(asset_id)
            for candidate in candidates:
                bill = _order_id(candidate)
                order = completed.get(bill)
                if order is None:
                    continue
                # 使用主键重新读取，避免并发删除或编辑影响其他记录。
                current_rows = get_purchases()
                current = next((row for row in current_rows
                                if row.get("_db_id") == candidate["_db_id"]), None)
                if (current is None or not needs_receipt_sync(current) or _order_id(current) != bill
                        or str(current.get("goods_id")) != str(candidate.get("goods_id"))
                        or not receipt_price_matches(current, order)):
                    continue
                patch = {"pending_receipt": False} if current.get("pending_receipt") else {}
                asset = order.get("asset_info") or {}
                asset_id = str(asset.get("assetid") or "") if isinstance(asset, dict) else ""
                inv = inventory.get(asset_id)
                used = {str(row.get("assetid")) for row in current_rows if row.get("assetid")}
                if not inv and not current.get("assetid"):
                    identity = order_identities.get(bill)
                    matches = inventory_identities.get(identity, [])
                    if identity_counts.get(identity) == 1 and len(matches) == 1:
                        asset_id = matches[0]
                        inv = inventory[asset_id]
                if (not current.get("assetid") and inv and asset_id not in used
                        and (inv.get("market_hash_name") or "").strip() == current.get("name")):
                    patch["assetid"] = asset_id
                if patch and update_purchase_by_id(current["_db_id"], patch):
                    updated += 1
                    linked += int("assetid" in patch)
            if updated and log_fn:
                log_fn(f"[收货同步] 已核对并更新 {updated} 条记录，精确匹配库存 ID {linked} 条；未匹配的库存 ID 保留为空", "info")
            return updated
