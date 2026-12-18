"""Throne wishlist fetcher with three extraction strategies: NEXT_DATA, JSON-LD, grid."""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup, Tag
from tenacity import (
    RetryError,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from core.dumps import write_dump
from core.logger import get_logger
from core.models import FetchResult, Item

logger = get_logger(__name__)


USER_AGENT = os.getenv(
    "THRONE_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
)
PROXY_URL = os.getenv("THRONE_PROXY_URL", "").strip()
DEBUG_LOG_SAMPLES = os.getenv("THRONE_DEBUG_LOG_SAMPLES", "true").lower() == "true"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})
if PROXY_URL:
    SESSION.proxies.update({"http": PROXY_URL, "https": PROXY_URL})


def _normalize_target(target: str) -> str:
    if target.startswith(("http://", "https://")):
        return target
    return f"https://throne.com/{target}"


def _extract_slug(identifier: str) -> str:
    """Extract the Throne username slug from an identifier (username or URL)."""
    s = identifier.strip()
    s = re.sub(r"^https?://(?:www\.)?throne\.com/", "", s)
    s = s.strip("/")
    return s.split("/", 1)[0]


class ThroneFallbackShellError(Exception):
    """Throne returned a Next.js fallback shell instead of the wishlist page.

    The shell is served with HTTP 200 and carries no wishlist data. The cause on
    Throne's side is not established; it is treated as transient and retried.
    """

    def __init__(self, url: str, body: str) -> None:
        super().__init__(f"Throne returned a fallback shell for {url}")
        self.url = url
        self.body = body


def _is_fallback_shell(html: str) -> bool:
    """Return True when the page is a Next.js fallback shell with no wishlist data.

    An explicit boolean ``isFallback`` is conclusive. Without it, an empty ``pageProps`` on
    ``/[slug]`` and an ``og:url`` ending in ``/undefined`` must both be present, so
    a single weak signal cannot discard an otherwise parseable wishlist page.
    """
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return False
    try:
        data = json.loads(script.string)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    fallback_flag = data.get("isFallback")
    if isinstance(fallback_flag, bool):
        return fallback_flag
    props = data.get("props")
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    if data.get("page") != "/[slug]" or page_props != {}:
        return False
    og_url = soup.find("meta", attrs={"property": "og:url"})
    content = og_url.get("content") if isinstance(og_url, Tag) else None
    return isinstance(content, str) and content.rstrip("/").endswith("/undefined")


# Last fallback-shell body seen per URL, so it can still be dumped when a later
# retry attempt ends in a different failure.
_LAST_SHELL_BODIES: dict[str, str] = {}


@retry(
    wait=wait_exponential_jitter(initial=1, max=30),
    stop=stop_after_attempt(5),
    retry=retry_if_exception_type(
        (requests.RequestException, ThroneFallbackShellError)
    ),
)
def _fetch(url: str) -> str:
    """Fetch a Throne page, retrying HTTP errors and fallback-shell responses."""
    r = SESSION.get(url, timeout=30)
    r.raise_for_status()
    if _is_fallback_shell(r.text):
        logger.warning("Throne returned a fallback shell for %s", url)
        _LAST_SHELL_BODIES[url] = r.text
        raise ThroneFallbackShellError(url, r.text)
    return r.text


def _extract_items_next_data(html: str, slug: str = "") -> list[Item] | None:
    """Extract items from the __NEXT_DATA__ JSON script tag."""
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return None
    try:
        data = json.loads(script.string)
    except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001
        return None

    found: list[Any] = []

    def is_item_list(lst: Any) -> bool:
        if not isinstance(lst, list):
            return False
        count = 0
        for x in lst:
            if isinstance(x, dict) and (
                ("name" in x or "title" in x)
                and any(k in x for k in ("price", "price_cents", "priceCents"))
            ):
                count += 1
        return count >= 1

    def deep_iter(node: Any) -> None:
        nonlocal found
        if isinstance(node, dict):
            for v in node.values():
                deep_iter(v)
        elif isinstance(node, list):
            if is_item_list(node):
                found = node
                return
            for v in node:
                deep_iter(v)

    deep_iter(data)
    if not found:
        return None

    items: list[Item] = []
    for it in found:
        name = it.get("name") or it.get("title") or ""
        price = None
        price_field = None
        for k in ("price", "price_cents", "priceCents", "priceCents"):
            if k in it:
                price = it.get(k)
                price_field = k
                break
        currency = it.get("currency") or it.get("currencyCode") or "USD"
        url = it.get("url") or it.get("productUrl") or it.get("url_path") or ""
        # Throne's itemId identifies the wishlist item across payload variants;
        # `id` can change while the same item remains on the wishlist.
        uuid_id = it.get("itemId") or it.get("id") or it.get("uuid")
        if not url and slug and uuid_id:
            url = f"https://throne.com/{slug}/item/{uuid_id}"

        # Prefer explicit image fields from Throne JSON; fall back to extras.
        image_val = it.get("imgLink") or it.get("image") or it.get("imageUrl")

        if not image_val:
            extra_imgs = it.get("extraImgLinks")
            if isinstance(extra_imgs, list) and extra_imgs:
                image_val = extra_imgs[0]

        image = str(image_val) if image_val is not None else ""
        item_id = (
            it.get("itemId")
            or it.get("id")
            or it.get("uuid")
            or (url and hashlib.sha1(url.encode()).hexdigest())
        )
        avail = it.get("available")
        if avail is None:
            avail = 1

        price_cents = None
        if price is None:
            price_cents = -1
        else:
            if price_field and "cent" in price_field.lower():
                try:
                    price_cents = int(price)
                except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001
                    price_cents = -1
            elif isinstance(price, int):
                # Throne's raw `price` field is also expressed in cents. Do not
                # infer units from magnitude: inexpensive items can be < $10.
                price_cents = price
            elif isinstance(price, float):
                price_cents = round(price * 100) if price < 1000 else int(price)
            else:
                s = (
                    str(price)
                    .strip()
                    .replace("$", "")
                    .replace("£", "")
                    .replace("€", "")
                    .replace(",", "")
                )
                try:
                    if re.fullmatch(r"\d+", s):
                        price_cents = int(s)
                    else:
                        price_cents = round(float(s) * 100)
                except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001
                    price_cents = -1

        items.append(
            Item(
                item_id=str(item_id)
                if item_id
                else hashlib.sha1((name + url).encode()).hexdigest(),
                name=str(name).strip(),
                price_cents=price_cents if price_cents is not None else -1,
                currency=currency,
                product_url=url,
                image_url=image or "",
                available=bool(avail),
            )
        )

    return items


def _parse_jsonld_offer(offers: Any, default_currency: str = "USD") -> tuple[int, str]:
    """Extract (price_cents, currency) from a JSON-LD offers object or list."""
    price_cents = -1
    currency = default_currency
    offer = (
        offers
        if isinstance(offers, dict)
        else (offers[0] if isinstance(offers, list) and offers else None)
    )
    if offer is None:
        return price_cents, currency
    price = offer.get("price")
    currency = offer.get("priceCurrency") or currency
    try:
        if price is not None:
            price_cents = round(float(str(price)) * 100)
    except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001, S110
        pass
    return price_cents, currency


def _parse_jsonld_item_entry(el: Any) -> Item | None:
    """Parse a single JSON-LD itemListElement entry into an Item, or return None."""
    item = el.get("item") if isinstance(el, dict) else el
    if not isinstance(item, dict):
        return None
    name = item.get("name") or ""
    url = item.get("url") or ""
    offers = item.get("offers")
    price_cents, currency = _parse_jsonld_offer(offers) if offers else (-1, "USD")
    item_id = item.get("@id") or (url and hashlib.sha1(url.encode()).hexdigest())
    return Item(
        item_id=str(item_id)
        if item_id
        else hashlib.sha1((name + url).encode()).hexdigest(),
        name=name.strip(),
        price_cents=price_cents,
        currency=currency,
        product_url=url or "",
        image_url=item.get("image") or "",
        available=True,
    )


def _extract_items_jsonld(html: str) -> list[Item] | None:
    """Extract items from JSON-LD ItemList script tags."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[Item] = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001, S112
            continue
        data_list = data if isinstance(data, list) else [data]
        for d in data_list:
            if d.get("@type") == "ItemList" and isinstance(
                d.get("itemListElement"), list
            ):
                for el in d["itemListElement"]:
                    item = _parse_jsonld_item_entry(el)
                    if item is not None:
                        out.append(item)
    if not out:
        return None
    uniq: dict[str, Item] = {}
    for it in out:
        uniq[it.item_id] = it
    return list(uniq.values())


def _extract_items_grid(html: str) -> list[Item] | None:
    """Extract items by scanning anchor tags with adjacent price text."""
    soup = BeautifulSoup(html, "html.parser")
    items: list[Item] = []
    price_re = re.compile(r"(?<!\w)([$€£])\s?([0-9]+(?:[.,][0-9]{2})?)")

    for a in soup.find_all("a", href=True):
        txt = a.get_text(" ", strip=True)
        if not txt or len(txt) < 3:
            continue
        lower = txt.lower()
        if any(
            k in lower
            for k in (
                "login",
                "sign up",
                "about",
                "contact",
                "faq",
                "feature requests",
                "how it works",
                "follow",
                "wishlist",
                "gifters",
            )
        ):
            continue

        price_cents = -1
        currency = "USD"
        container = a
        found_price = False
        for _ in range(4):
            if container is None:
                break
            text_block = container.get_text(" ", strip=True)
            m = price_re.search(text_block or "")
            if m:
                symbol, num = m.groups()
                if symbol == "€":
                    currency = "EUR"
                elif symbol == "£":
                    currency = "GBP"
                try:
                    price_cents = round(float(num.replace(",", ".")) * 100)
                except Exception:  # pylint: disable=broad-exception-caught  # noqa: BLE001
                    price_cents = -1
                found_price = True
                break
            parent = container.parent
            if isinstance(parent, Tag):
                container = parent
            else:
                break
        if not found_price:
            continue

        href_raw = a.get("href")
        if not isinstance(href_raw, str):
            continue

        href = href_raw
        if href.startswith("/"):
            href = "https://throne.com" + href
        key = href or txt
        item_id = hashlib.sha1(key.encode()).hexdigest()

        items.append(
            Item(
                item_id=item_id,
                name=txt,
                price_cents=price_cents,
                currency=currency,
                product_url=href,
                image_url="",
                available=True,
            )
        )

    if not items:
        return None

    uniq: dict[str, Item] = {}
    for it in items:
        uniq[it.item_id] = it
    return list(uniq.values())


def _shell_dump_paths(wishlist_name: str | None, body: str | None) -> list[Path | str]:
    """Dump a fallback-shell body for diagnostics, if one was seen."""
    if body is None:
        return []
    path = write_dump("throne", wishlist_name, body)
    return [path] if path else []


def fetch_items(
    identifier: str,
    wishlist_name: str | None = None,
    options: dict[str, Any] | None = None,  # pylint: disable=unused-argument
) -> FetchResult:
    """Fetch items from a Throne wishlist (by username or URL).

    `options` is accepted for interface compatibility with fetchers that use
    source-specific config (e.g. Honey Birdette) and is ignored here.
    """
    url = _normalize_target(identifier)
    logger.info("Checking Throne wishlist '%s' at %s", wishlist_name or identifier, url)

    _LAST_SHELL_BODIES.pop(url, None)
    try:
        html = _fetch(url)
        _LAST_SHELL_BODIES.pop(url, None)
        dump_path = write_dump("throne", wishlist_name, html)
    except RetryError as e:
        shell_body = _LAST_SHELL_BODIES.pop(url, None)
        last = e.last_attempt.exception() if e.last_attempt else None
        if isinstance(last, ThroneFallbackShellError):
            logger.error(
                "Throne kept returning a fallback shell for %s after retries", url
            )
            return FetchResult(
                items=[],
                dump_paths=_shell_dump_paths(wishlist_name, last.body),
                complete=False,
                failure_reason="throne_fallback_shell",
            )
        logger.error("Throne fetch failed for %s after retries: %s", url, e)
        # Keep the final error as the reason, but retain any earlier shell body.
        return FetchResult(
            items=[],
            dump_paths=_shell_dump_paths(wishlist_name, shell_body),
            complete=False,
            failure_reason=f"fetch_failed_after_retries: {e}",
        )
    except Exception as e:  # pylint: disable=broad-exception-caught  # noqa: BLE001
        logger.error("Throne fetch threw unexpected exception for %s: %s", url, e)
        shell_body = _LAST_SHELL_BODIES.pop(url, None)
        return FetchResult(
            items=[],
            dump_paths=_shell_dump_paths(wishlist_name, shell_body),
            complete=False,
            failure_reason=f"unexpected_error: {e}",
        )

    dump_paths: list[Path | str] = [dump_path] if dump_path else []

    slug = _extract_slug(identifier)
    items = _extract_items_next_data(html, slug)
    if not items:
        logger.debug("Throne NEXT_DATA extraction failed or empty; trying JSON-LD")
        items = _extract_items_jsonld(html)
    if not items:
        logger.debug("Throne JSON-LD extraction failed or empty; trying grid")
        items = _extract_items_grid(html)

    if not items:
        logger.warning("Throne parsed 0 items for %s.", url)
        return FetchResult(
            items=[],
            dump_paths=dump_paths,
            complete=False,
            failure_reason="no_items_parsed",
        )

    if DEBUG_LOG_SAMPLES:
        logger.debug("Throne sample items for %s: %s", url, items[:3])

    logger.info("Throne: found %d items for %s", len(items), url)
    return FetchResult(items=items, dump_paths=dump_paths, complete=True)
