"""Shopping agent: structured-data parsing, compliance guards, alert logic, deal digest."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
from sqlalchemy import select

from agentplat.db.models import Execution, PricePoint, Product, utcnow
from agentplat.tools.shopping import parse_inr, parse_product_html
from tests.conftest import FakeSlack, rss


def jsonld(
    price: float | str, avail: str = "https://schema.org/InStock", name: str = "Sony FE 85mm F1.8"
) -> str:
    data = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "BreadcrumbList"},
            {
                "@type": ["Product"],
                "name": name,
                "brand": {"@type": "Brand", "name": "Sony"},
                "sku": "SEL85F18",
                "offers": [
                    {"@type": "Offer", "price": str(price), "priceCurrency": "INR", "availability": avail}
                ],
            },
        ],
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(data)}</script></head></html>'


def test_parse_jsonld_product() -> None:
    r = parse_product_html(jsonld("44,990.00"))
    assert r["price"] == 44990.0 and r["currency"] == "INR" and r["availability"] == "in_stock"
    assert r["title"] == "Sony FE 85mm F1.8" and r["brand"] == "Sony" and r["source"] == "jsonld"


def test_parse_aggregate_offer_and_opengraph_fallback() -> None:
    agg = (
        '<script type="application/ld+json">{"@type":"Product","name":"X","offers":'
        '{"@type":"AggregateOffer","lowPrice":"999","priceCurrency":"INR"}}</script>'
    )
    assert parse_product_html(agg)["price"] == 999
    og = (
        '<meta property="og:title" content="Tripod"><meta property="product:price:amount" content="2499">'
        '<meta property="product:price:currency" content="INR">'
    )
    r = parse_product_html(og)
    assert r["price"] == 2499 and r["source"] == "opengraph" and r["title"] == "Tripod"
    assert parse_product_html("<title>Nothing here</title>")["price"] is None


def test_parse_inr() -> None:
    assert parse_inr("Sony lens drops to ₹44,990 today") == 44990
    assert parse_inr("Now Rs. 1,299 only") == 1299
    assert parse_inr("no price") is None


def page_handler(state: dict):  # type: ignore[no-untyped-def]
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /checkout\nDisallow: /blocked/\n")
        if "captcha" in r.url.path:
            return httpx.Response(200, text="<html>Enter the characters you see below (captcha)</html>")
        return httpx.Response(
            200, text=jsonld(state["price"], state.get("avail", "https://schema.org/InStock"))
        )

    return handler


def add_product(p, url: str, target: float | None = None) -> int:  # type: ignore[no-untyped-def]
    from agentplat.core.text import url_hash

    with p.db.session() as s:
        prod = Product(url=url, url_hash=url_hash(url), target_price=target)
        s.add(prod)
        s.flush()
        return prod.id


def run(p, mode: str):  # type: ignore[no-untyped-def]
    exec_id = p.runtime.run_sync("shopping", "test", {"mode": mode})
    with p.db.session() as s:
        return s.get(Execution, exec_id)


def test_watch_target_price_alert_and_dedupe(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack, state = FakeSlack(), {"price": 41000}
    p = make_platform(http=page_handler(state), slack=slack)
    pid = add_product(p, "https://www.croma.com/sony-85mm/p/1", target=42000)
    ex = run(p, "watch")
    assert ex.status == "success" and ex.output["alerts"] == 1
    assert "target" in json.dumps(slack.messages[0]["blocks"]) and slack.messages[0]["channel"] == "C_DEALS"
    run(p, "watch")  # same price again: no duplicate alert
    assert len(slack.messages) == 1
    with p.db.session() as s:
        assert len(list(s.scalars(select(PricePoint).where(PricePoint.product_id == pid)))) == 2


def test_genuine_drop_measured_against_own_history(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack, state = FakeSlack(), {"price": 40000}
    p = make_platform(http=page_handler(state), slack=slack)
    pid = add_product(p, "https://www.croma.com/lens/p/2")
    with p.db.session() as s:
        for i, price in enumerate([50000, 50500, 49500]):
            s.add(
                PricePoint(product_id=pid, ts=utcnow() - timedelta(days=5 - i), price=price, source="jsonld")
            )
    run(p, "watch")
    text = json.dumps(slack.messages[0]["blocks"])
    assert "below its 30-day median" in text and "lowest" in text


def test_back_in_stock_alert(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack, state = FakeSlack(), {"price": 9999, "avail": "https://schema.org/OutOfStock"}
    p = make_platform(http=page_handler(state), slack=slack)
    add_product(p, "https://www.lego.com/en-in/product/x-1")
    run(p, "watch")
    assert slack.messages == []
    state["avail"] = "https://schema.org/InStock"
    run(p, "watch")
    assert "back in stock" in json.dumps(slack.messages[0]["blocks"])


def test_compliance_guards(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=page_handler({"price": 1}), slack=slack)
    robots = add_product(p, "https://www.croma.com/blocked/item")
    captcha = add_product(p, "https://www.flipkart.com/captcha/item")
    amazon = add_product(p, "https://www.amazon.in/dp/B0ABC")
    ex = run(p, "watch")
    assert ex.status == "success" and ex.output["blocked"] == 3 and slack.messages == []
    with p.db.session() as s:
        assert s.get(Product, robots).last_status == "robots"
        assert s.get(Product, captcha).last_status == "captcha"
        assert s.get(Product, amazon).last_status == "domain_not_allowed"


DEALS = [
    {"title": "Sony FE 85mm F1.8 lens price drop to ₹39,990 — 20% off", "link": "https://d.example/1"},
    {"title": "LEGO Technic set officially announced", "link": "https://d.example/2"},
    {"title": "Sigma 24-70 deal at ₹2,10,000", "link": "https://d.example/3"},  # over budget (150k)
    {"title": "Best kitchen mixers sale", "link": "https://d.example/4"},  # no category
    {"title": "Garmin Edge 840 cycling computer sale ₹34,000", "link": "https://d.example/5"},
]


def test_digest_categorises_filters_and_matches_watches(make_platform) -> None:  # type: ignore[no-untyped-def]
    slack = FakeSlack()
    p = make_platform(http=lambda r: httpx.Response(200, text=rss(DEALS)), slack=slack)
    with p.db.session() as s:
        s.add(Product(query="Garmin Edge", target_price=35000))
    ex = run(p, "digest")
    assert ex.status == "success", ex.error
    alerts = [m for m in slack.messages if "Watch match" in m["text"]]
    digest = next(m for m in slack.messages if m["text"].startswith("Deals digest"))
    assert len(alerts) == 1
    blob = json.dumps(digest["blocks"])
    assert "Sony FE 85mm" in blob and "claims 20% off (unverified)" in blob
    assert "Sigma 24-70" not in blob and "kitchen" not in blob
    assert "New & notable" in blob and "LEGO Technic" in blob  # announcement, not presented as a deal
    # Same feed again: nothing new
    n = len(slack.messages)
    run(p, "digest")
    assert len(slack.messages) == n
