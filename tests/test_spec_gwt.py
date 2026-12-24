"""18 executable specification tests mapped 1-to-1 to TZ v1.1 (Given / When / Then).

Run:
    python -m pytest -v
"""

from concurrent.futures import ThreadPoolExecutor
import time
import pytest

from engine import BundleEngineError, BundleRule, CartItem, SKU, SmartBundleEngine


def make_engine(clock=time.time, stock_phone=5, stock_case=1, stock_glass=3, stock_charger=4):
    catalog = {
        "PHONE-16": SKU("PHONE-16", "Smartphone X16 256GB", "smartphones", 499990, stock=stock_phone),
        "CASE-CLR": SKU("CASE-CLR", "Protective Clear Case", "accessories", 9990, stock=stock_case),
        "GLASS-3D": SKU("GLASS-3D", "Tempered Glass 3D", "accessories", 4990, stock=stock_glass),
        "CHRG-20W": SKU("CHRG-20W", "USB-C Fast Charger 20W", "accessories", 14990, stock=stock_charger),
    }
    rules = {
        "BND-STARTER": BundleRule(
            rule_id="BND-STARTER",
            name="Starter Protection Pack",
            anchor_sku_id="PHONE-16",
            component_sku_ids=["CASE-CLR", "GLASS-3D"],
            discount_pct=10,
            max_discount_kzt=55000,
            active=True,
            min_cart_kzt=50000,
            stackable_with_promo=False,
        ),
        "BND-POWER": BundleRule(
            rule_id="BND-POWER",
            name="Power & Charge Pack",
            anchor_sku_id="PHONE-16",
            component_sku_ids=["CHRG-20W"],
            discount_pct=8,
            max_discount_kzt=50000,
            active=True,
            min_cart_kzt=50000,
            stackable_with_promo=True,
        ),
    }
    return SmartBundleEngine(catalog=catalog, rules=rules, hold_ttl_sec=600, clock=clock)


def starter_cart(case_claimed_price=None):
    return [
        CartItem("PHONE-16", qty=1),
        CartItem("CASE-CLR", qty=1, client_claimed_price_kzt=case_claimed_price),
        CartItem("GLASS-3D", qty=1),
    ]


# ---- FR-01: Bundle Recommendations ----

def test_01_fr01_recommends_active_in_stock_bundles():
    """FR-01: Given in-stock anchor SKU, When requesting upsells, Then active bundles return."""
    eng = make_engine()
    recs = eng.get_recommendations("PHONE-16")
    assert len(recs) == 2
    assert {r["rule_id"] for r in recs} == {"BND-STARTER", "BND-POWER"}
    assert recs[0]["final_total_kzt"] < recs[0]["subtotal_kzt"]


def test_02_ec01_hides_bundle_when_component_out_of_stock():
    """EC-01: Given CASE-CLR stock=0, When requesting upsells, Then BND-STARTER is hidden."""
    eng = make_engine(stock_case=0)
    recs = eng.get_recommendations("PHONE-16")
    assert [r["rule_id"] for r in recs] == ["BND-POWER"]


def test_03_fr01_returns_empty_for_inactive_or_unknown_anchor():
    """FR-01: Given inactive anchor SKU, When requesting upsells, Then empty list returns."""
    eng = make_engine()
    eng.catalog["PHONE-16"].active = False
    assert eng.get_recommendations("PHONE-16") == []
    assert eng.get_recommendations("NO-SUCH-SKU") == []


# ---- FR-02: Server-Authoritative Pricing ----

def test_04_fr02_calculates_exact_server_discount():
    """FR-02: Given valid starter cart, When quoting, Then server computes exact 10% capped discount."""
    eng = make_engine()
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    expected_sub = 499990 + 9990 + 4990
    expected_disc = (expected_sub * 10) // 100
    assert q.subtotal_kzt == expected_sub
    assert q.discount_kzt == expected_disc
    assert q.final_total_kzt == expected_sub - expected_disc
    assert q.price_tamper_detected is False


def test_05_ec02_ignores_client_tampered_price():
    """EC-02: Given client claims CASE-CLR costs 1 KZT, When quoting, Then server price wins."""
    eng = make_engine()
    q = eng.calculate_quote("BND-STARTER", starter_cart(case_claimed_price=1))
    assert q.price_tamper_detected is True
    assert q.subtotal_kzt == 499990 + 9990 + 4990
    assert any("Price mismatch" in w for w in q.warnings)


def test_06_fr02_caps_discount_at_max_limit():
    """FR-02 / BR-01: Given rule discount_pct=90%, When quoting, Then capped at 30% & max_discount_kzt."""
    eng = make_engine()
    eng.rules["BND-STARTER"].discount_pct = 90
    eng.rules["BND-STARTER"].max_discount_kzt = 20000
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    assert q.discount_kzt == 20000


def test_07_ec06_promo_code_not_stacked_when_forbidden():
    """EC-06 (v1.1 Gap #2): Given non-stackable bundle + promo code, Then bundle discount is 0."""
    eng = make_engine()
    q = eng.calculate_quote("BND-STARTER", starter_cart(), promo_code_applied=True)
    assert q.discount_kzt == 0
    assert q.final_total_kzt == q.subtotal_kzt
    assert any("does not stack" in w for w in q.warnings)


def test_08_ec06_promo_code_allowed_when_stackable():
    """EC-06: Given stackable bundle + promo code, Then bundle discount still applies."""
    eng = make_engine()
    cart = [CartItem("PHONE-16", 1), CartItem("CHRG-20W", 1)]
    q = eng.calculate_quote("BND-POWER", cart, promo_code_applied=True)
    assert q.discount_kzt > 0


def test_09_ec07_rejects_incomplete_bundle_and_invalid_qty():
    """EC-07: Given missing component or qty=0/99, When quoting, Then explicit 400 error."""
    eng = make_engine()
    with pytest.raises(BundleEngineError) as exc1:
        eng.calculate_quote("BND-STARTER", [CartItem("PHONE-16", 1)])
    assert exc1.value.code == "BUNDLE_INCOMPLETE"
    assert exc1.value.http_status == 400

    with pytest.raises(BundleEngineError) as exc2:
        eng.calculate_quote("BND-STARTER", [CartItem("PHONE-16", 0)])
    assert exc2.value.code == "INVALID_QTY"


# ---- FR-03: Atomic Stock Reservation & Concurrency ----

def test_10_fr03_atomic_reservation_holds_all_skus():
    """FR-03: Given valid quote, When reserving, Then stock is reserved across all SKUs atomically."""
    eng = make_engine(stock_phone=3, stock_case=1, stock_glass=2)
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    res, replayed = eng.reserve_bundle(q.quote_id, "user-1", "idem-key-0001")
    assert replayed is False
    assert res.status == "RESERVED"
    assert eng.catalog["PHONE-16"].available == 2
    assert eng.catalog["CASE-CLR"].available == 0
    assert eng.catalog["GLASS-3D"].available == 1


def test_11_ec05_race_condition_last_component_only_one_wins():
    """EC-05 / NFR-02: Given CASE-CLR stock=1 and 2 concurrent buyers, Then 1 succeeds & 0 oversell."""
    eng = make_engine(stock_phone=5, stock_case=1, stock_glass=5)
    q1 = eng.calculate_quote("BND-STARTER", starter_cart())
    q2 = eng.calculate_quote("BND-STARTER", starter_cart())

    def try_reserve(args):
        qid, uid, key = args
        try:
            res, _ = eng.reserve_bundle(qid, uid, key)
            return ("OK", res.reservation_id)
        except BundleEngineError as e:
            return ("ERR", e.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_reserve, [(q1.quote_id, "u1", "idem-race-1111"), (q2.quote_id, "u2", "idem-race-2222")]))

    statuses = sorted(r[0] for r in results)
    assert statuses == ["ERR", "OK"]
    assert eng.catalog["CASE-CLR"].available == 0
    # Verify rollback invariant: losing buyer did NOT reserve phone or glass
    assert eng.catalog["PHONE-16"].available == 4
    assert eng.catalog["GLASS-3D"].available == 4


def test_12_ec03_idempotent_reservation_no_double_hold():
    """EC-03: Given duplicate request with same idempotency_key, Then returns same reservation."""
    eng = make_engine(stock_phone=5, stock_case=2, stock_glass=5)
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    r1, replay1 = eng.reserve_bundle(q.quote_id, "u1", "idem-retry-9999")
    r2, replay2 = eng.reserve_bundle(q.quote_id, "u1", "idem-retry-9999")
    assert replay1 is False
    assert replay2 is True
    assert r1.reservation_id == r2.reservation_id
    assert eng.catalog["CASE-CLR"].available == 1


def test_13_ec04_expired_hold_auto_releases_stock():
    """EC-04 (v1.1 Gap #1): Given hold TTL elapsed (601s), When purging, Then stock returns."""
    now = [1000.0]
    eng = make_engine(clock=lambda: now[0], stock_case=1)
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    res, _ = eng.reserve_bundle(q.quote_id, "u1", "idem-ttl-1234")
    assert eng.catalog["CASE-CLR"].available == 0

    now[0] += 601.0
    released = eng.purge_expired()
    assert released == 1
    assert eng.reservations[res.reservation_id].status == "EXPIRED"
    assert eng.catalog["CASE-CLR"].available == 1


def test_14_ec08_manual_release_and_confirm_lifecycle():
    """EC-08: Given reserved hold, When released then stock restores; when confirmed stock deducts."""
    eng = make_engine(stock_phone=3, stock_case=2, stock_glass=3)
    q1 = eng.calculate_quote("BND-STARTER", starter_cart())
    r1, _ = eng.reserve_bundle(q1.quote_id, "u1", "idem-rel-1111")
    eng.release_reservation(r1.reservation_id, reason="buyer_changed_mind")
    assert eng.catalog["CASE-CLR"].available == 2

    q2 = eng.calculate_quote("BND-STARTER", starter_cart())
    r2, _ = eng.reserve_bundle(q2.quote_id, "u2", "idem-cnf-2222")
    eng.confirm_payment(r2.reservation_id)
    assert eng.catalog["CASE-CLR"].stock == 1
    assert eng.catalog["CASE-CLR"].reserved == 0


def test_15_ec10_quote_rejected_if_sku_deactivated_before_reserve():
    """EC-10: Given SKU deactivated after quote but before reserve, Then 409 SKU_REMOVED."""
    eng = make_engine()
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    eng.catalog["GLASS-3D"].active = False
    with pytest.raises(BundleEngineError) as exc:
        eng.reserve_bundle(q.quote_id, "u1", "idem-deact-1111")
    assert exc.value.code == "SKU_REMOVED"
    assert exc.value.http_status == 409


# ---- NFR: Performance, Security, Rate Limiting ----

def test_16_nfr01_pricing_latency_under_150ms_budget():
    """NFR-01: Given 50 sequential quote calls, Then p95 latency stays strictly < 150 ms."""
    eng = make_engine()
    latencies = [eng.calculate_quote("BND-STARTER", starter_cart()).latency_ms for _ in range(50)]
    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < 150.0


def test_17_nfr04_nfr05_audit_redacts_tokens_and_enforces_rate_limit():
    """NFR-04/NFR-05: Tokens never hit audit logs; >60 req/min returns 429."""
    now = [2000.0]
    eng = make_engine(clock=lambda: now[0])
    q = eng.calculate_quote("BND-STARTER", starter_cart())
    secret_token = "super-secret-merchant-token-xyz"
    eng.reserve_bundle(q.quote_id, "u-sec", "idem-sec-1111", auth_token=secret_token)
    assert all(secret_token not in str(entry) for entry in eng.audit_log)

    for _ in range(60):
        eng.check_rate_limit("u-rate", max_per_minute=60)
    with pytest.raises(BundleEngineError) as exc:
        eng.check_rate_limit("u-rate", max_per_minute=60)
    assert exc.value.http_status == 429


def test_18_ec09_nfr06_webhook_hmac_and_replay_protection():
    """EC-09 / NFR-06: Given valid HMAC inside 5-min window passes; tampered or stale fails."""
    now = [5000.0]
    eng = make_engine(clock=lambda: now[0])
    payload = '{"event":"order.paid","reservation_id":"rs_123"}'
    sig = eng.sign_webhook(payload, 5000)
    assert eng.verify_webhook(payload, 5000, sig) is True
    assert eng.verify_webhook(payload, 5000, "bad-sig") is False
    # Replay older than 300s must fail
    assert eng.verify_webhook(payload, 4600, eng.sign_webhook(payload, 4600)) is False
