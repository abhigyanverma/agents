"""Product page reading via published structured data (schema.org JSON-LD / OpenGraph).

This reads only what a retailer publishes for search engines on a page you
chose to watch. It honours robots.txt, a per-domain allowlist you control,
and stops on any bot challenge. It never logs in, never adds to cart, never
buys.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from agentplat.core.errors import FetchBlocked
from agentplat.core.tools import tool

if TYPE_CHECKING:
    from agentplat.core.agent import AgentContext

_JSONLD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
_META = re.compile(r'<meta[^>]+(?:property|name)=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']', re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_PRICE = re.compile(r"(?:₹|rs\.?|inr)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", re.I)


def _walk(node: Any) -> Any:
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _types(node: dict[str, Any]) -> set[str]:
    t = node.get("@type")
    return {str(x).lower() for x in (t if isinstance(t, list) else [t]) if x}


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _availability(v: Any) -> str | None:
    if not v:
        return None
    s = str(v).rsplit("/", 1)[-1].lower()
    if "instock" in s or "limitedavailability" in s:
        return "in_stock"
    if "outofstock" in s or "soldout" in s or "discontinued" in s:
        return "out_of_stock"
    if "preorder" in s or "backorder" in s:
        return "preorder"
    return s[:40]


def parse_product_html(html: str) -> dict[str, Any]:
    """Extract name/price/currency/availability. Returns {} fields as None when absent."""
    result: dict[str, Any] = {
        "title": None,
        "price": None,
        "currency": None,
        "availability": None,
        "brand": None,
        "sku": None,
        "source": None,
    }
    for block in _JSONLD.findall(html):
        try:
            data = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        for node in _walk(data):
            if "product" not in _types(node):
                continue
            result["title"] = result["title"] or node.get("name")
            brand = node.get("brand")
            result["brand"] = result["brand"] or (brand.get("name") if isinstance(brand, dict) else brand)
            result["sku"] = result["sku"] or node.get("sku") or node.get("mpn")
            offers = node.get("offers")
            for offer in _walk(offers) if offers else []:
                otypes = _types(offer)
                if not ({"offer", "aggregateoffer"} & otypes):
                    continue
                price = _num(offer.get("price")) or _num(offer.get("lowPrice"))
                if price is None:
                    spec = offer.get("priceSpecification")
                    if isinstance(spec, dict):
                        price = _num(spec.get("price"))
                if price is not None:
                    result["price"] = price
                    result["currency"] = offer.get("priceCurrency") or result["currency"]
                    result["availability"] = _availability(offer.get("availability"))
                    result["source"] = "jsonld"
                    return result
    metas = {k.lower(): v for k, v in _META.findall(html)}
    price = _num(metas.get("product:price:amount") or metas.get("og:price:amount"))
    if price is not None:
        result.update(
            price=price,
            currency=metas.get("product:price:currency") or metas.get("og:price:currency"),
            availability=_availability(metas.get("product:availability") or metas.get("og:availability")),
            title=result["title"] or metas.get("og:title"),
            source="opengraph",
        )
        return result
    if not result["title"]:
        m = _TITLE.search(html)
        result["title"] = m.group(1).strip()[:300] if m else None
    return result


def parse_inr(text: str) -> float | None:
    m = _PRICE.search(text)
    return _num(m.group(1)) if m else None


def domain_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


@tool("product_page", "Read price/availability from a watched product page's structured data")
def product_page(ctx: AgentContext, url: str, allowed_domains: list[str]) -> dict[str, Any]:
    dom = domain_of(url)
    if not any(dom == d or dom.endswith("." + d) for d in allowed_domains):
        raise FetchBlocked(f"{dom} is not in shopping.allowed_domains", "domain_not_allowed")
    res = ctx.platform.http.get(
        url, ctx=ctx, tool="product_page", respect_robots=True, detect_captcha=True, attempts=2
    )
    parsed = parse_product_html(res.text)
    parsed["final_url"] = res.url
    parsed["retailer"] = dom
    return parsed
