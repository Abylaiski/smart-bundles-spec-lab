"""Smart Bundles & Cart Upsell Engine - reference implementation (TZ v1.1).

Server-authoritative dynamic bundle pricing and atomic stock reservation engine.
Strictly follows requirements FR-01..FR-03, NFR-01..NFR-08, EC-01..EC-10.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple

from .models import BundleLineItem, BundleQuote, BundleRule, CartItem, Reservation, SKU


class BundleEngineError(Exception):
    """Domain error with machine-readable code for API responses."""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class SmartBundleEngine:
    """Thread-safe reference engine enforcing TZ v1.1 invariants."""

    MAX_DISCOUNT_PCT = 30
    DEFAULT_HOLD_TTL_SEC = 600  # 10 minutes
    MIN_COMPONENT_PRICE_KZT = 100
    MAX_QTY_PER_SKU = 10

    def __init__(
        self,
        catalog: Dict[str, SKU],
        rules: Dict[str, BundleRule],
        webhook_secret: str = "kaspi-demo-secret-key",
        hold_ttl_sec: int = DEFAULT_HOLD_TTL_SEC,
        clock=time.time,
    ):
        self._lock = threading.RLock()
        self.catalog: Dict[str, SKU] = catalog
        self.rules: Dict[str, BundleRule] = rules
        self._webhook_secret = webhook_secret.encode("utf-8")
        self.hold_ttl_sec = hold_ttl_sec
        self._clock = clock

        self.quotes: Dict[str, BundleQuote] = {}
        self.reservations: Dict[str, Reservation] = {}
        self._idempotency_index: Dict[str, str] = {}  # idempotency_key -> reservation_id
        self._rate_limit_buckets: Dict[str, List[float]] = {}
        self.audit_log: List[Dict[str, object]] = []

    def _log(self, event: str, **fields) -> None:
        # NFR-04: Never log secrets or raw tokens
        sanitized = {
            k: ("***REDACTED***" if "token" in k.lower() or "secret" in k.lower() else v)
            for k, v in fields.items()
        }
        sanitized["event"] = event
        sanitized["ts"] = round(self._clock(), 3)
        self.audit_log.append(sanitized)

    def _purge_expired_locked(self) -> int:
        """Release expired holds so stock never leaks (EC-04 / v1.1 Gap #1)."""
        now = self._clock()
        released = 0
        for res in self.reservations.values():
            if res.status == "RESERVED" and now >= res.expires_at_ts:
                for sku_id, qty in res.items.items():
                    sku = self.catalog.get(sku_id)
                    if sku:
                        sku.reserved = max(0, sku.reserved - qty)
                res.status = "EXPIRED"
                released += 1
                self._log("reservation_expired", reservation_id=res.reservation_id)
        return released

    def purge_expired(self) -> int:
        with self._lock:
            return self._purge_expired_locked()

    def check_rate_limit(self, user_id: str, max_per_minute: int = 60) -> None:
        """NFR-05: Sliding-window rate limit per user."""
        with self._lock:
            now = self._clock()
            cutoff = now - 60.0
            hits = [t for t in self._rate_limit_buckets.get(user_id, []) if t >= cutoff]
            if len(hits) >= max_per_minute:
                self._rate_limit_buckets[user_id] = hits
                raise BundleEngineError(
                    "RATE_LIMIT_EXCEEDED",
                    f"Too many requests for user {user_id}: limit {max_per_minute}/min",
                    http_status=429,
                )
            hits.append(now)
            self._rate_limit_buckets[user_id] = hits

    def get_recommendations(self, anchor_sku_id: str, limit: int = 3) -> List[Dict[str, object]]:
        """FR-01: Recommend active in-stock bundles for an anchor SKU."""
        t0 = time.perf_counter()
        with self._lock:
            self._purge_expired_locked()
            anchor = self.catalog.get(anchor_sku_id)
            if not anchor or not anchor.active or anchor.available <= 0:
                return []

            recs: List[Dict[str, object]] = []
            for rule in self.rules.values():
                if not rule.active or rule.anchor_sku_id != anchor_sku_id:
                    continue
                comp_skus = [self.catalog.get(cid) for cid in rule.component_sku_ids]
                # EC-01: Hide bundle offer if any required component is inactive or out of stock
                if any(s is None or not s.active or s.available <= 0 for s in comp_skus):
                    continue
                subtotal = anchor.price_kzt + sum(s.price_kzt for s in comp_skus if s)
                if subtotal < rule.min_cart_kzt:
                    continue
                discount = self._compute_discount_kzt(subtotal, rule)
                recs.append(
                    {
                        "rule_id": rule.rule_id,
                        "name": rule.name,
                        "component_ids": [s.sku_id for s in comp_skus if s],
                        "subtotal_kzt": subtotal,
                        "discount_kzt": discount,
                        "final_total_kzt": subtotal - discount,
                    }
                )
                if len(recs) >= limit:
                    break

            elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
            for r in recs:
                r["latency_ms"] = elapsed_ms
            return recs

    def _compute_discount_kzt(self, subtotal_kzt: int, rule: BundleRule) -> int:
        # Clamp discount percentage strictly within [0, MAX_DISCOUNT_PCT]
        pct = max(0, min(rule.discount_pct, self.MAX_DISCOUNT_PCT))
        raw_discount = (subtotal_kzt * pct) // 100
        capped = min(raw_discount, rule.max_discount_kzt)
        # Never allow total to drop below zero or below min floor
        return max(0, min(capped, subtotal_kzt - self.MIN_COMPONENT_PRICE_KZT))

    def calculate_quote(
        self,
        rule_id: str,
        cart_items: List[CartItem],
        promo_code_applied: bool = False,
    ) -> BundleQuote:
        """FR-02: Server-authoritative bundle quote calculation."""
        t0 = time.perf_counter()
        with self._lock:
            self._purge_expired_locked()
            rule = self.rules.get(rule_id)
            if not rule or not rule.active:
                raise BundleEngineError("RULE_NOT_FOUND", f"Bundle rule {rule_id} not found or inactive", 404)

            if not cart_items:
                raise BundleEngineError("EMPTY_CART", "Cart cannot be empty", 400)

            price_tamper = False
            warnings: List[str] = []
            items_by_sku: Dict[str, int] = {}
            for ci in cart_items:
                if ci.qty <= 0 or ci.qty > self.MAX_QTY_PER_SKU:
                    raise BundleEngineError(
                        "INVALID_QTY",
                        f"Quantity for {ci.sku_id} must be between 1 and {self.MAX_QTY_PER_SKU}",
                        400,
                    )
                sku = self.catalog.get(ci.sku_id)
                if not sku or not sku.active:
                    raise BundleEngineError("SKU_UNAVAILABLE", f"SKU {ci.sku_id} is unavailable", 409)
                # EC-02: Ignore client-claimed price, always use catalog price from server
                if ci.client_claimed_price_kzt is not None and ci.client_claimed_price_kzt != sku.price_kzt:
                    price_tamper = True
                    warnings.append(
                        f"Price mismatch ignored for {ci.sku_id}: client={ci.client_claimed_price_kzt}, server={sku.price_kzt}"
                    )
                    self._log(
                        "price_tamper_blocked",
                        sku_id=ci.sku_id,
                        client_price=ci.client_claimed_price_kzt,
                        server_price=sku.price_kzt,
                    )
                items_by_sku[ci.sku_id] = items_by_sku.get(ci.sku_id, 0) + ci.qty

            required_ids = [rule.anchor_sku_id] + list(rule.component_sku_ids)
            missing = [rid for rid in required_ids if rid not in items_by_sku]
            if missing:
                raise BundleEngineError(
                    "BUNDLE_INCOMPLETE",
                    f"Missing required bundle SKUs: {', '.join(missing)}",
                    400,
                )

            line_items: List[BundleLineItem] = []
            subtotal = 0
            for sku_id, qty in items_by_sku.items():
                sku = self.catalog[sku_id]
                in_stock = sku.available >= qty
                if not in_stock:
                    warnings.append(f"Insufficient stock for {sku_id}: need {qty}, available {sku.available}")
                line_items.append(
                    BundleLineItem(
                        sku_id=sku_id,
                        title=sku.title,
                        unit_price_kzt=sku.price_kzt,
                        qty=qty,
                        available_stock=sku.available,
                        in_stock=in_stock,
                    )
                )
                subtotal += sku.price_kzt * qty

            # EC-06 / v1.1 Gap #2: Promo stacking rule
            if promo_code_applied and not rule.stackable_with_promo:
                discount = 0
                warnings.append("Bundle discount does not stack with external promo code")
            else:
                discount = self._compute_discount_kzt(subtotal, rule)

            # Only one bundle discount applies even if qty > 1 (EC-07: min set count applies per rule)
            final_total = subtotal - discount
            eff_pct = round((discount / subtotal) * 100, 2) if subtotal > 0 else 0.0
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)

            quote = BundleQuote(
                quote_id=f"qt_{uuid.uuid4().hex[:10]}",
                rule_id=rule.rule_id,
                bundle_name=rule.name,
                items=line_items,
                subtotal_kzt=subtotal,
                discount_kzt=discount,
                final_total_kzt=final_total,
                discount_pct_effective=eff_pct,
                price_tamper_detected=price_tamper,
                warnings=warnings,
                latency_ms=latency_ms,
                created_at_ts=self._clock(),
                expires_in_sec=self.hold_ttl_sec,
            )
            self.quotes[quote.quote_id] = quote
            return quote

    def reserve_bundle(
        self,
        quote_id: str,
        user_id: str,
        idempotency_key: str,
        auth_token: Optional[str] = None,
    ) -> Tuple[Reservation, bool]:
        """FR-03: Atomically reserve stock for all bundle SKUs (all-or-nothing).

        Returns (reservation, is_replayed).
        """
        if not idempotency_key or len(idempotency_key) < 8:
            raise BundleEngineError("INVALID_IDEMPOTENCY_KEY", "Idempotency key must be at least 8 chars", 400)

        with self._lock:
            self._purge_expired_locked()

            # EC-03: Idempotency check prevents double reservation on retries
            existing_id = self._idempotency_index.get(idempotency_key)
            if existing_id:
                self._log("reservation_idempotent_replay", reservation_id=existing_id, token=auth_token)
                return self.reservations[existing_id], True

            quote = self.quotes.get(quote_id)
            if not quote:
                raise BundleEngineError("QUOTE_NOT_FOUND", f"Quote {quote_id} not found", 404)

            now = self._clock()
            if now >= quote.created_at_ts + quote.expires_in_sec:
                raise BundleEngineError("QUOTE_EXPIRED", f"Quote {quote_id} expired; recalculate price", 409)

            # All-or-nothing pre-check before mutating any SKU stock (EC-05)
            for li in quote.items:
                sku = self.catalog.get(li.sku_id)
                if not sku or not sku.active:
                    raise BundleEngineError("SKU_REMOVED", f"SKU {li.sku_id} was removed or disabled", 409)
                if sku.available < li.qty:
                    self._log(
                        "reservation_stock_conflict",
                        sku_id=li.sku_id,
                        needed=li.qty,
                        available=sku.available,
                        token=auth_token,
                    )
                    raise BundleEngineError(
                        "OUT_OF_STOCK",
                        f"Insufficient stock for {li.sku_id}: need {li.qty}, available {sku.available}",
                        409,
                    )

            # Atomic commit under RLock
            reserved_map: Dict[str, int] = {}
            for li in quote.items:
                sku = self.catalog[li.sku_id]
                sku.reserved += li.qty
                reserved_map[li.sku_id] = li.qty

            res = Reservation(
                reservation_id=f"rs_{uuid.uuid4().hex[:10]}",
                idempotency_key=idempotency_key,
                quote_id=quote_id,
                user_id=user_id,
                rule_id=quote.rule_id,
                items=reserved_map,
                locked_total_kzt=quote.final_total_kzt,
                status="RESERVED",
                created_at_ts=now,
                expires_at_ts=now + self.hold_ttl_sec,
            )
            self.reservations[res.reservation_id] = res
            self._idempotency_index[idempotency_key] = res.reservation_id
            self._log(
                "reservation_created",
                reservation_id=res.reservation_id,
                user_id=user_id,
                total_kzt=res.locked_total_kzt,
                token=auth_token,
            )
            return res, False

    def release_reservation(self, reservation_id: str, reason: str = "user_cancel") -> Reservation:
        """Release held stock cleanly back to catalog (EC-08: partial/full cancel)."""
        with self._lock:
            res = self.reservations.get(reservation_id)
            if not res:
                raise BundleEngineError("RESERVATION_NOT_FOUND", f"Reservation {reservation_id} not found", 404)
            if res.status == "RELEASED":
                return res
            if res.status == "CONFIRMED":
                raise BundleEngineError("ALREADY_CONFIRMED", "Cannot release a confirmed order via cancel hold", 409)
            if res.status == "RESERVED":
                for sku_id, qty in res.items.items():
                    self.catalog[sku_id].reserved = max(0, self.catalog[sku_id].reserved - qty)
            res.status = "RELEASED"
            self._log("reservation_released", reservation_id=reservation_id, reason=reason)
            return res

    def confirm_payment(self, reservation_id: str) -> Reservation:
        """Convert hold into permanent stock deduction."""
        with self._lock:
            self._purge_expired_locked()
            res = self.reservations.get(reservation_id)
            if not res:
                raise BundleEngineError("RESERVATION_NOT_FOUND", f"Reservation {reservation_id} not found", 404)
            if res.status == "CONFIRMED":
                return res
            if res.status != "RESERVED":
                raise BundleEngineError("INVALID_STATUS", f"Reservation status is {res.status}", 409)
            for sku_id, qty in res.items.items():
                sku = self.catalog[sku_id]
                sku.reserved = max(0, sku.reserved - qty)
                sku.stock = max(0, sku.stock - qty)
            res.status = "CONFIRMED"
            self._log("reservation_confirmed", reservation_id=reservation_id)
            return res

    def sign_webhook(self, payload: str, timestamp: int) -> str:
        msg = f"{timestamp}.{payload}".encode("utf-8")
        return hmac.new(self._webhook_secret, msg, hashlib.sha256).hexdigest()

    def verify_webhook(self, payload: str, timestamp: int, signature: str, max_skew_sec: int = 300) -> bool:
        """EC-09 / NFR-06: HMAC-SHA256 verification with replay-window protection."""
        now = int(self._clock())
        if abs(now - timestamp) > max_skew_sec:
            self._log("webhook_replay_rejected", skew_sec=abs(now - timestamp))
            return False
        expected = self.sign_webhook(payload, timestamp)
        ok = hmac.compare_digest(expected, signature)
        if not ok:
            self._log("webhook_bad_signature")
        return ok
