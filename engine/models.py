"""Smart Bundles & Cart Upsell Engine - domain models.

All money values are integer KZT (tenge) to avoid floating-point rounding drift.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional
import time


@dataclass
class SKU:
    sku_id: str
    title: str
    category: str
    price_kzt: int
    stock: int
    active: bool = True
    reserved: int = 0

    @property
    def available(self) -> int:
        return max(0, self.stock - self.reserved)


@dataclass
class BundleRule:
    rule_id: str
    name: str
    anchor_sku_id: str
    component_sku_ids: List[str]
    discount_pct: int  # 0..30 max per business rule BR-01
    max_discount_kzt: int
    active: bool = True
    min_cart_kzt: int = 0
    stackable_with_promo: bool = False  # Added in v1.1 (Gap #2)


@dataclass
class CartItem:
    sku_id: str
    qty: int = 1
    client_claimed_price_kzt: Optional[int] = None


@dataclass
class BundleLineItem:
    sku_id: str
    title: str
    unit_price_kzt: int
    qty: int
    available_stock: int
    in_stock: bool


@dataclass
class BundleQuote:
    quote_id: str
    rule_id: str
    bundle_name: str
    items: List[BundleLineItem]
    subtotal_kzt: int
    discount_kzt: int
    final_total_kzt: int
    discount_pct_effective: float
    price_tamper_detected: bool
    warnings: List[str]
    latency_ms: float
    created_at_ts: float = field(default_factory=time.time)
    expires_in_sec: int = 600  # 10 min TTL (v1.1 Gap #1)


@dataclass
class Reservation:
    reservation_id: str
    idempotency_key: str
    quote_id: str
    user_id: str
    rule_id: str
    items: Dict[str, int]  # sku_id -> qty
    locked_total_kzt: int
    status: str  # RESERVED | CONFIRMED | RELEASED | EXPIRED
    created_at_ts: float
    expires_at_ts: float
