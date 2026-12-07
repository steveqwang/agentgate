"""A toy orders API to put behind agentgate.

    pip install -e ".[example]"
    uvicorn examples.orders_api:app --port 8000

Export its OpenAPI spec with:

    python examples/orders_api.py > examples/orders.openapi.json
"""

from __future__ import annotations

import json
import os

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Orders API", version="1.0.0")

ORDERS: dict[int, dict] = {
    1001: {"id": 1001, "customer": "acme", "amount": 120.0, "status": "paid"},
    1002: {"id": 1002, "customer": "globex", "amount": 75.5, "status": "paid"},
    1003: {"id": 1003, "customer": "acme", "amount": 980.0, "status": "shipped"},
}
REFUNDS: list[dict] = []


def _check_auth(authorization: str | None) -> None:
    expected = os.environ.get("ORDERS_API_TOKEN", "dev-token")
    if authorization != f"Bearer {expected}":
        raise HTTPException(status_code=401, detail="unauthorized")


class RefundIn(BaseModel):
    order_id: int
    amount: float = Field(gt=0)
    reason: str


@app.get("/orders", operation_id="listOrders", summary="List orders")
def list_orders(customer: str | None = None, authorization: str | None = Header(None)):
    _check_auth(authorization)
    return [o for o in ORDERS.values() if customer is None or o["customer"] == customer]


@app.get("/orders/{order_id}", operation_id="getOrder", summary="Get one order")
def get_order(order_id: int, authorization: str | None = Header(None)):
    _check_auth(authorization)
    if order_id not in ORDERS:
        raise HTTPException(status_code=404, detail="order not found")
    return ORDERS[order_id]


@app.post("/refunds", operation_id="createRefund", summary="Refund part or all of an order")
def create_refund(refund: RefundIn, authorization: str | None = Header(None)):
    _check_auth(authorization)
    order = ORDERS.get(refund.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    if refund.amount > order["amount"]:
        raise HTTPException(status_code=422, detail="refund exceeds order amount")
    record = {"id": len(REFUNDS) + 1, **refund.model_dump()}
    REFUNDS.append(record)
    return record


@app.delete("/orders/{order_id}", operation_id="cancelOrder", summary="Cancel an order")
def cancel_order(order_id: int, authorization: str | None = Header(None)):
    _check_auth(authorization)
    if order_id not in ORDERS:
        raise HTTPException(status_code=404, detail="order not found")
    ORDERS[order_id]["status"] = "cancelled"
    return ORDERS[order_id]


if __name__ == "__main__":
    print(json.dumps(app.openapi(), indent=2))
