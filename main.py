import os
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

app = FastAPI(title="Pro100 Ozon Analytics", version="3.0.0")

BASE = "https://api-seller.ozon.ru"
CLIENT_ID = os.getenv("OZON_CLIENT_ID", "")
API_KEY = os.getenv("OZON_API_KEY", "")
CONNECTION_TOKEN = os.getenv("OZON_CONNECTION_TOKEN", "")
connection_bearer = HTTPBearer(auto_error=False)


# =========================================================
# OZON API
# =========================================================

def headers():
    if not CLIENT_ID or not API_KEY:
        raise HTTPException(
            503,
            "OZON_CLIENT_ID/OZON_API_KEY are not configured"
        )

    return {
        "Client-Id": CLIENT_ID,
        "Api-Key": API_KEY,
        "Content-Type": "application/json",
    }


async def post(path: str, payload: Dict[str, Any], *, timeout: float = 120):
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            BASE + path,
            headers=headers(),
            json=payload,
        )

    if response.status_code >= 400:
        raise HTTPException(
            response.status_code,
            {
                "path": path,
                "response": response.text[:5000],
            },
        )

    return response.json()


def money(value):
    """
    Ozon money object:
    {"amount": "123.45", "currency": "RUB"}

    Also accepts ordinary int/float/string.
    """
    if value is None:
        return 0.0

    if isinstance(value, dict):
        value = value.get("amount", 0)

    if isinstance(value, (int, float)):
        return float(value)

    try:
        return float(
            str(value)
            .replace(" ", "")
            .replace(",", ".")
        )
    except Exception:
        return 0.0


# =========================================================
# BASIC
# =========================================================

@app.get("/")
def root():
    return {
        "service": "pro100-ozon-analytics",
        "version": "3.0.0",
        "status": "ok",
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": "3.0.0",
        "ozon_credentials_configured": bool(
            CLIENT_ID and API_KEY
        ),
    }


# =========================================================
# PRODUCTS
# =========================================================

@app.get("/connection-check", operation_id="ozon_check_connection")
async def ozon_check_connection(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(connection_bearer),
):
    if not CONNECTION_TOKEN:
        raise HTTPException(503, "Connection check is unavailable")
    if not credentials or not secrets.compare_digest(
        credentials.credentials.encode(), CONNECTION_TOKEN.encode()
    ):
        raise HTTPException(
            401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"}
        )

    try:
        data = await post(
            "/v3/product/list",
            {"filter": {"visibility": "ALL"}, "last_id": "", "limit": 1},
            timeout=10,
        )
    except HTTPException as exc:
        if not CLIENT_ID or not API_KEY:
            raise HTTPException(503, "Ozon credentials are not configured") from exc
        raise HTTPException(502, {"ozon_status": exc.status_code}) from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "Ozon did not respond in time") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise HTTPException(502, "Invalid or unavailable Ozon response") from exc

    result = data.get("result") if isinstance(data, dict) else None
    items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(items, list) or len(items) > 1 or (
        items and not isinstance(items[0], dict)
    ):
        raise HTTPException(502, "Unexpected Ozon catalog response")

    return {
        "ozon_status": 200,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "offer_id": items[0].get("offer_id") if items else None,
    }


async def get_products_all():
    """
    Load product_id / offer_id / sku mapping.
    """

    result = []
    last_id = ""

    for _ in range(1000):

        data = await post(
            "/v3/product/list",
            {
                "filter": {
                    "visibility": "ALL"
                },
                "last_id": last_id,
                "limit": 1000,
            },
        )

        block = data.get("result", {}) or {}

        items = block.get("items", []) or []

        result.extend(items)

        new_last_id = block.get("last_id", "")

        if not items or not new_last_id:
            break

        if new_last_id == last_id:
            break

        last_id = new_last_id

    return result


@app.get("/products")
async def products():
    items = await get_products_all()

    return {
        "total": len(items),
        "items": items,
    }


async def product_maps():

    products = await get_products_all()

    sku_map = {}
    offer_map = {}

    for product in products:

        offer_id = str(
            product.get("offer_id") or ""
        )

        sku = product.get("sku")

        if sku is not None:
            sku_map[str(sku)] = {
                "offer_id": offer_id,
                "product_id": product.get("product_id"),
            }

        if offer_id:
            offer_map[offer_id.lower()] = product

    return sku_map, offer_map


# =========================================================
# FINANCE
# =========================================================

async def finance_day(day: str):

    rows = []
    last_id = ""

    for _ in range(1000):

        payload = {
            "date": day,
            "limit": 1000,
            "last_id": last_id,
        }

        data = await post(
            "/v1/finance/accrual/by-day",
            payload,
        )

        result = data.get("result", data) or {}

        batch = (
            result.get("accruals")
            or result.get("items")
            or result.get("operations")
            or []
        )

        if not batch:
            break

        for row in batch:

            if isinstance(row, dict):
                row["_finance_date"] = day
                rows.append(row)

        new_last_id = (
            result.get("last_id")
            or data.get("last_id")
            or ""
        )

        if not new_last_id:
            break

        if new_last_id == last_id:
            break

        last_id = new_last_id

    return rows


async def finance_period(
    date_from: str,
    date_to: str,
):

    start = datetime.strptime(
        date_from,
        "%Y-%m-%d",
    ).date()

    finish = datetime.strptime(
        date_to,
        "%Y-%m-%d",
    ).date()

    if finish < start:
        raise HTTPException(
            400,
            "date_to must be >= date_from",
        )

    if (finish - start).days > 366:
        raise HTTPException(
            400,
            "Maximum period is 366 days",
        )

    rows = []

    current = start

    while current <= finish:

        rows.extend(
            await finance_day(
                current.isoformat()
            )
        )

        current += timedelta(days=1)

    return rows


# =========================================================
# AGGREGATION
# =========================================================

def empty_sku(sku):

    return {
        "sku": str(sku),
        "offer_id": "",
        "product_id": None,

        "quantity": 0,

        # Sale price / turnover
        "sales": 0.0,

        # Ozon commission
        "commission": 0.0,

        # Delivery / logistics
        "logistics": 0.0,

        # ITEM fees
        "item_fees": 0.0,

        # Other charges
        "other": 0.0,

        # Total Ozon deductions
        "ozon_total": 0.0,

        # Remaining after Ozon
        "after_ozon": 0.0,

        # Effective Ozon %
        "ozon_pct": None,

        "posting_operations": 0,
        "item_operations": 0,
    }


from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from collections import Counter, defaultdict


def finance_decimal(value):
    """None means absent; zero is a valid amount. Reject malformed money."""
    if isinstance(value, dict):
        if value.get('currency') not in (None, '', 'RUB'):
            raise ValueError('Unexpected finance currency')
        value = value.get('amount')
    if value is None:
        return None
    try:
        amount = Decimal(str(value).replace(' ', '').replace(',', '.'))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError('Invalid finance amount') from exc
    if not amount.is_finite():
        raise ValueError('Non-finite finance amount')
    return amount


def finance_zero(value):
    amount = finance_decimal(value)
    return Decimal(0) if amount is None else amount


def finance_round(value):
    return float(value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def finance_commission(block):
    # Actual commission is stored as a signed amount in the current API schema.
    # Legacy fallback is retained for compatibility; if both differ, flag for review.
    current = finance_decimal(block.get('commission'))
    return finance_zero(block.get('sale_commission')) if current is None else current


def aggregate_finance(rows):
    result = {}
    fields = ('sales', 'commission', 'logistics', 'item_fees', 'other')

    def item_for(sku):
        sku = str(sku)
        if sku not in result:
            result[sku] = empty_sku(sku)
            result[sku].update({k: Decimal(0) for k in (*fields, 'bonus')})
            result[sku]['net_quantity'] = 0
        return result[sku]

    for row in rows:
        category = str(row.get('accrued_category') or '').upper()
        if category == 'POSTING':
            posting = row.get('posting')
            if not isinstance(posting, dict):
                continue
            for product in posting.get('products') or []:
                if not isinstance(product, dict) or product.get('sku') is None:
                    continue
                item = item_for(product['sku'])
                item['posting_operations'] += 1
                # Preserve the old quantity contract (not net units sold).
                item['quantity'] += int(product.get('quantity') or 1)
                block = product.get('commission') or {}
                # Never turn a reference price into a financial transaction.
                sale = finance_zero(block.get('sale_amount'))
                item['sales'] += sale
                # POSTING quantities include logistics-only rows. Keep legacy quantity
                # unchanged but expose signed realization units separately.
                raw_qty = product.get('quantity')
                if sale and raw_qty is not None:
                    q = int(raw_qty)
                    if q < 0:
                        raise ValueError('Unexpected negative quantity; validate API schema')
                    item['net_quantity'] += q if sale > 0 else -q
                # bonus is in addition to sale_amount; coinvestment is already in it.
                # Carry bonus in other (expense-positive convention) to retain
                # after_ozon = sales - ozon_total, and expose its own signed field.
                bonus = finance_zero(block.get('bonus'))
                item['bonus'] += bonus
                item['other'] -= bonus
                # Keep the existing expense-positive output convention.
                item['commission'] -= finance_commission(block)
                delivery = product.get('delivery') or {}
                item['logistics'] -= finance_zero(delivery.get('total_accrued'))
        elif category == 'ITEM':
            fees = row.get('item_fees')
            if not isinstance(fees, dict):
                continue
            for group in fees.get('fees') or []:
                if not isinstance(group, dict) or group.get('sku') is None:
                    continue
                item = item_for(group['sku'])
                item['item_operations'] += 1
                for fee in group.get('fees') or []:
                    if isinstance(fee, dict):
                        item['item_fees'] -= finance_zero(fee.get('accrued'))
    for item in result.values():
        item['ozon_total'] = sum((item[k] for k in fields[1:]), Decimal(0))
        item['after_ozon'] = item['sales'] - item['ozon_total']
        if item['sales'] > 0:
            item['ozon_pct'] = finance_round(item['ozon_total'] / item['sales'] * 100)
        for k in (*fields, 'bonus', 'ozon_total', 'after_ozon'):
            item[k] = finance_round(item[k])
    return sorted(result.values(), key=lambda x: x['sales'], reverse=True)


def reconcile_finance(rows, aggregated):
    """Read-only diagnostic: a gap is never automatically allocated to SKU."""
    totals = defaultdict(Decimal)
    missing = Counter()
    ids = Counter()
    differing_commission_fields = 0
    missing_sale_amount_with_price = 0
    missing_realization_quantity = 0
    sale_amount_component_mismatch = 0
    posting_rows_with_gap = 0
    item_rows_with_gap = 0
    for row in rows:
        category = str(row.get('accrued_category') or 'UNKNOWN').upper()
        amount = finance_decimal(row.get('total_amount'))
        if amount is None:
            missing[category] += 1
        else:
            totals[category] += amount
        if row.get('accrual_id') not in (None, ''):
            ids[str(row['accrual_id'])] += 1
        else:
            missing['accrual_id'] += 1
        if category == 'POSTING':
            components = Decimal(0)
            for product in (row.get('posting') or {}).get('products') or []:
                if not isinstance(product, dict):
                    continue
                block = product.get('commission') or {}
                actual = finance_decimal(block.get('commission'))
                legacy = finance_decimal(block.get('sale_commission'))
                if actual is not None and legacy is not None and actual != legacy:
                    differing_commission_fields += 1
                sale = finance_decimal(block.get('sale_amount'))
                if sale is None and (finance_zero(block.get('sale_price')) or finance_zero(block.get('seller_price'))):
                    missing_sale_amount_with_price += 1
                if sale and product.get('quantity') is None:
                    missing_realization_quantity += 1
                if sale is not None and block.get('sale_price') is not None and sale != finance_zero(block.get('sale_price')) + finance_zero(block.get('coinvestment')):
                    sale_amount_component_mismatch += 1
                if product.get('sku') is not None:
                    components += (sale or Decimal(0)) + finance_commission(block) + finance_zero(block.get('bonus'))
                    components += finance_zero((product.get('delivery') or {}).get('total_accrued'))
            if amount is not None and amount != components:
                posting_rows_with_gap += 1
        elif category == 'ITEM':
            components = sum((finance_zero(fee.get('accrued'))
                for group in (row.get('item_fees') or {}).get('fees') or []
                if isinstance(group, dict) and group.get('sku') is not None
                for fee in group.get('fees') or [] if isinstance(fee, dict)), Decimal(0))
            if amount is not None and amount != components:
                item_rows_with_gap += 1
    ledger = sum(totals.values(), Decimal(0))
    sku_total = sum((Decimal(str(x['after_ozon'])) for x in aggregated), Decimal(0))
    sku_categories = totals['POSTING'] + totals['ITEM']
    duplicates = sum(n - 1 for n in ids.values() if n > 1)
    return {
        'ledger_total_known': finance_round(ledger),
        'ledger_by_category': {k: finance_round(v) for k, v in sorted(totals.items())},
        'sku_after_ozon': finance_round(sku_total),
        'unallocated_category_total': finance_round(ledger - sku_categories),
        'posting_item_gap': finance_round(sku_categories - sku_total),
        'ledger_minus_sku': finance_round(ledger - sku_total),
        'missing_fields': dict(missing),
        'duplicate_accrual_ids': duplicates,
        'differing_commission_fields': differing_commission_fields,
        'missing_sale_amount_with_price': missing_sale_amount_with_price,
        'missing_realization_quantity': missing_realization_quantity,
        'sale_amount_component_mismatch': sale_amount_component_mismatch,
        'posting_rows_with_gap': posting_rows_with_gap,
        'item_rows_with_gap': item_rows_with_gap,
        'release_verified': False,  # Requires independent raw December reconciliation.
    }



# =========================================================
# ADD OFFER IDS
# =========================================================

async def attach_offer_ids(rows):

    sku_map, _ = await product_maps()

    for row in rows:

        data = sku_map.get(
            str(row["sku"])
        )

        if data:

            row["offer_id"] = data.get(
                "offer_id",
                "",
            )

            row["product_id"] = data.get(
                "product_id"
            )

    return rows


# =========================================================
# FINANCE ENDPOINT
# =========================================================

@app.get("/finance")
async def finance(
    date_from: str,
    date_to: str,
    raw: bool = False,
):

    try:

        datetime.strptime(
            date_from,
            "%Y-%m-%d",
        )

        datetime.strptime(
            date_to,
            "%Y-%m-%d",
        )

    except ValueError:

        raise HTTPException(
            400,
            "Dates must be YYYY-MM-DD",
        )

    rows = await finance_period(
        date_from,
        date_to,
    )

    if raw:

        return {
            "date_from": date_from,
            "date_to": date_to,
            "operations_count": len(rows),
            "data": rows,
        }

    aggregated = aggregate_finance(
        rows
    )

    aggregated = await attach_offer_ids(
        aggregated
    )

    totals = {
        "bonus": round(sum(x["bonus"] for x in aggregated), 2),
        "other": round(sum(x["other"] for x in aggregated), 2),
        "net_quantity": sum(x["net_quantity"] for x in aggregated),
        "sales": round(
            sum(x["sales"] for x in aggregated),
            2,
        ),
        "commission": round(
            sum(x["commission"] for x in aggregated),
            2,
        ),
        "logistics": round(
            sum(x["logistics"] for x in aggregated),
            2,
        ),
        "item_fees": round(
            sum(x["item_fees"] for x in aggregated),
            2,
        ),
        "ozon_total": round(
            sum(x["ozon_total"] for x in aggregated),
            2,
        ),
        "after_ozon": round(
            sum(x["after_ozon"] for x in aggregated),
            2,
        ),
    }

    if totals["sales"] > 0:

        totals["ozon_pct"] = round(
            totals["ozon_total"]
            / totals["sales"]
            * 100,
            2,
        )

    else:

        totals["ozon_pct"] = None

    return {
        "date_from": date_from,
        "date_to": date_to,
        "operations_count": len(rows),
        "sku_count": len(aggregated),
        "totals": totals,
        "reconciliation": reconcile_finance(rows, aggregated),
        "data": aggregated,
    }


# =========================================================
# SEARCH BY OFFER ID
# =========================================================

@app.get("/offer/{offer_id}")
async def offer(
    offer_id: str,
    date_from: str = "2026-09-01",
    date_to: Optional[str] = None,
):

    if date_to is None:
        date_to = date.today().isoformat()

    result = await finance(
        date_from,
        date_to,
        False,
    )

    needle = offer_id.strip().lower()

    matches = []

    for row in result["data"]:

        current = str(
            row.get("offer_id") or ""
        ).lower()

        if needle in current:
            matches.append(row)

    return {
        "query": offer_id,
        "date_from": date_from,
        "date_to": date_to,
        "matches": matches,
    }


# =========================================================
# SEPTEMBER
# =========================================================

@app.get("/finance/september")
async def september():

    end = min(
        date.today(),
        date(2026, 9, 30),
    )

    return await finance(
        "2026-09-01",
        end.isoformat(),
        False,
    )
