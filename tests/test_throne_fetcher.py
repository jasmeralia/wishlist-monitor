"""Unit tests for Throne wishlist extraction strategies."""

import json
import logging
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from tenacity import RetryError

_IMPORT_TMP = tempfile.TemporaryDirectory()
os.environ["DEBUG_DIR"] = str(Path(_IMPORT_TMP.name) / "debug_dumps")
os.environ["LOG_TO_FILE"] = "false"

from core.models import Item
from fetchers import throne


def _next_data_html(payload: object) -> str:
    """Wrap a JSON payload in a minimal Next.js data script."""
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'


def _jsonld_html(payload: object) -> str:
    """Wrap a JSON payload in a minimal JSON-LD script."""
    return f'<script type="application/ld+json">{json.dumps(payload)}</script>'


def test_normalize_target_and_extract_slug() -> None:
    """Throne usernames normalize to URLs and URL identifiers reduce to slugs."""
    assert throne._normalize_target("creator") == "https://throne.com/creator"
    assert throne._normalize_target("https://throne.com/creator") == (
        "https://throne.com/creator"
    )
    assert throne._extract_slug(" creator/ ") == "creator"
    assert throne._extract_slug("https://www.throne.com/creator/item/123") == "creator"


def test_fetch_returns_response_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The low-level fetch helper validates status and returns response text."""
    response = mock.Mock(text="<html>ok</html>")
    get = mock.Mock(return_value=response)
    monkeypatch.setattr(throne.SESSION, "get", get)

    assert throne._fetch("https://throne.com/creator") == "<html>ok</html>"
    get.assert_called_once_with("https://throne.com/creator", timeout=30)
    response.raise_for_status.assert_called_once_with()


def _fallback_shell_html() -> str:
    """Reproduce the Next.js fallback shell Throne served in failed polls."""
    payload = {
        "props": {"pageProps": {}, "__N_SSG": True},
        "page": "/[slug]",
        "query": {},
        "buildId": "abc",
        "isFallback": True,
    }
    return (
        '<html><head><meta property="og:url" content="https://throne.com/undefined"/>'
        '<script type="application/ld+json">{"@type":"Organization","name":"Throne"}'
        "</script></head><body>"
        '<a href="/undefined">Wishlist $5</a>'
        f"{_next_data_html(payload)}</body></html>"
    )


def test_is_fallback_shell_detects_shell_only() -> None:
    """Only fallback shells are flagged, not populated or malformed pages."""
    assert throne._is_fallback_shell(_fallback_shell_html())
    # Without isFallback, both empty pageProps and the /undefined og:url are needed.
    og_undefined = '<meta property="og:url" content="https://throne.com/undefined"/>'
    empty_props = {"props": {"pageProps": {}}, "page": "/[slug]"}
    assert throne._is_fallback_shell(og_undefined + _next_data_html(empty_props))
    assert not throne._is_fallback_shell(_next_data_html(empty_props))
    assert not throne._is_fallback_shell(og_undefined)
    populated_with_undefined_og = og_undefined + _next_data_html(
        {
            "props": {"pageProps": {"items": [{"name": "A", "price": 1}]}},
            "page": "/[slug]",
            "isFallback": False,
        }
    )
    assert not throne._is_fallback_shell(populated_with_undefined_og)
    # An explicit isFallback:false wins over both weak signals.
    explicit_false = og_undefined + _next_data_html(
        {**empty_props, "isFallback": False}
    )
    assert not throne._is_fallback_shell(explicit_false)
    populated = _next_data_html(
        {
            "props": {"pageProps": {"items": [{"name": "A", "price": 1}]}},
            "page": "/[slug]",
            "isFallback": False,
        }
    )
    assert not throne._is_fallback_shell(populated)
    assert not throne._is_fallback_shell(
        _next_data_html({"items": [{"id": "one", "name": "One", "price": 10}]})
    )
    assert not throne._is_fallback_shell("<html></html>")
    assert not throne._is_fallback_shell('<script id="__NEXT_DATA__">{bad</script>')


def test_fetch_raises_on_fallback_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 200 response carrying a fallback shell is raised for retry."""
    response = mock.Mock(text=_fallback_shell_html())
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(return_value=response))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())

    with pytest.raises(RetryError) as excinfo:
        throne._fetch("https://throne.com/creator")

    last = excinfo.value.last_attempt.exception()
    assert isinstance(last, throne.ThroneFallbackShellError)
    assert last.body == response.text
    assert throne.SESSION.get.call_count == 5  # type: ignore[attr-defined]


def test_fetch_recovers_after_transient_fallback_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell followed by a real page succeeds on retry."""
    good = _next_data_html({"items": [{"id": "one", "name": "One", "price": 10}]})
    responses = [mock.Mock(text=_fallback_shell_html()), mock.Mock(text=good)]
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(side_effect=responses))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())

    assert throne._fetch("https://throne.com/creator") == good


def test_fetch_items_reports_persistent_fallback_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A persistent shell yields a dedicated reason and keeps the last body dump."""
    shell = _fallback_shell_html()
    response = mock.Mock(text=shell)
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(return_value=response))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())
    dump = tmp_path / "shell.html"
    write = mock.Mock(return_value=dump)
    monkeypatch.setattr(throne, "write_dump", write)
    jsonld = mock.Mock(return_value=None)
    grid = mock.Mock(return_value=None)
    monkeypatch.setattr(throne, "_extract_items_jsonld", jsonld)
    monkeypatch.setattr(throne, "_extract_items_grid", grid)

    result = throne.fetch_items("creator", "List")

    assert not result.complete
    assert result.failure_reason == "throne_fallback_shell"
    assert result.dump_paths == [dump]
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    write.assert_called_once_with("throne", "List", shell)
    jsonld.assert_not_called()
    grid.assert_not_called()


def test_fetch_items_keeps_http_error_reason_but_dumps_earlier_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Shells then an HTTP error report the HTTP error but keep the shell dump."""
    shell = _fallback_shell_html()
    responses: list[object] = [mock.Mock(text=shell)] * 4
    error_response = mock.Mock()
    error_response.raise_for_status.side_effect = throne.requests.HTTPError("503")
    responses.append(error_response)
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(side_effect=responses))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())
    dump = tmp_path / "shell.html"
    write = mock.Mock(return_value=dump)
    monkeypatch.setattr(throne, "write_dump", write)

    result = throne.fetch_items("creator", "List")

    assert not result.complete
    assert "fetch_failed_after_retries" in (result.failure_reason or "")
    assert result.dump_paths == [dump]
    write.assert_called_once_with("throne", "List", shell)


def test_fetch_items_unexpected_error_after_shell_dumps_and_clears_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A non-retryable error after a shell keeps the shell dump and clears state."""
    shell = _fallback_shell_html()
    responses: list[object] = [mock.Mock(text=shell), RuntimeError("boom")]
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(side_effect=responses))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())
    dump = tmp_path / "shell.html"
    write = mock.Mock(return_value=dump)
    monkeypatch.setattr(throne, "write_dump", write)

    result = throne.fetch_items("creator", "List")

    assert result.failure_reason == "unexpected_error: boom"
    assert result.dump_paths == [dump]
    write.assert_called_once_with("throne", "List", shell)
    assert not throne._LAST_SHELL_BODIES


def test_fetch_items_http_errors_without_shell_have_no_dump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plain HTTP failures after retries produce no dump."""
    error_response = mock.Mock()
    error_response.raise_for_status.side_effect = throne.requests.HTTPError("503")
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(return_value=error_response))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())
    write = mock.Mock()
    monkeypatch.setattr(throne, "write_dump", write)

    result = throne.fetch_items("creator", "List")

    assert result.dump_paths == []
    write.assert_not_called()


def test_fetch_items_retries_shell_then_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient shell is retried and the following real page is parsed."""
    good = _next_data_html({"items": [{"id": "one", "name": "One", "price": 10}]})
    responses = [mock.Mock(text=_fallback_shell_html()), mock.Mock(text=good)]
    monkeypatch.setattr(throne.SESSION, "get", mock.Mock(side_effect=responses))
    monkeypatch.setattr(throne._fetch.retry, "sleep", mock.Mock())
    monkeypatch.setattr(throne, "write_dump", mock.Mock(return_value=None))

    result = throne.fetch_items("creator", "List")

    assert result.complete
    assert [item.item_id for item in result.items] == ["one"]


def test_extractors_reject_fallback_shell() -> None:
    """No extraction strategy accepts the fallback shell."""
    shell = _fallback_shell_html()
    assert throne._extract_items_next_data(shell) is None
    assert throne._extract_items_jsonld(shell) is None
    assert throne._extract_items_grid(shell) is None


def test_next_data_returns_none_for_missing_invalid_or_empty_payload() -> None:
    """NEXT_DATA extraction rejects missing, malformed, and item-free payloads."""
    assert throne._extract_items_next_data("<html></html>") is None
    assert (
        throne._extract_items_next_data('<script id="__NEXT_DATA__">{bad</script>')
        is None
    )
    assert (
        throne._extract_items_next_data(_next_data_html({"props": {"values": [1, 2]}}))
        is None
    )


def test_next_data_parses_supported_item_shapes() -> None:
    """NEXT_DATA extraction normalizes identifiers, prices, images, URLs, and availability."""
    payload = {
        "props": {
            "nested": {
                "items": [
                    {
                        "id": "cents",
                        "name": "Cent Item",
                        "price_cents": "1234",
                        "currencyCode": "EUR",
                        "imgLink": "https://img/cents",
                    },
                    {
                        "uuid": "bad-cents",
                        "title": "Bad Cents",
                        "priceCents": "oops",
                        "image": "https://img/bad",
                    },
                    {
                        "itemId": "large-int",
                        "name": "Large Integer",
                        "price": 1501,
                        "extraImgLinks": ["https://img/extra"],
                    },
                    {
                        "id": "small-int",
                        "name": "Small Integer",
                        "price": 980,
                        "available": False,
                    },
                    {
                        "id": "small-int-string",
                        "name": "Small Integer String",
                        "price": "980",
                    },
                    {
                        "id": "float",
                        "name": "Float Price",
                        "price": 12.5,
                        "productUrl": "https://shop/float",
                        "imageUrl": "https://img/float",
                    },
                    {
                        "id": "large-float",
                        "name": "Large Float",
                        "price": 1500.5,
                    },
                    {
                        "id": "string",
                        "name": "String Price",
                        "price": "$12.34",
                        "url_path": "https://shop/string",
                    },
                    {"name": "Missing Price", "price": None},
                    {"name": "Bad Price", "price": "not-money"},
                ]
            }
        }
    }

    items = throne._extract_items_next_data(_next_data_html(payload), "creator")

    assert items is not None
    by_name = {item.name: item for item in items}
    assert by_name["Cent Item"].price_cents == 1234
    assert by_name["Cent Item"].currency == "EUR"
    assert by_name["Cent Item"].product_url == "https://throne.com/creator/item/cents"
    assert by_name["Bad Cents"].price_cents == -1
    assert by_name["Large Integer"].price_cents == 1501
    assert by_name["Large Integer"].item_id == "large-int"
    assert by_name["Large Integer"].image_url == "https://img/extra"
    assert by_name["Small Integer"].price_cents == 980
    assert not by_name["Small Integer"].available
    assert by_name["Small Integer String"].price_cents == 980
    assert by_name["Float Price"].price_cents == 1250
    assert by_name["Large Float"].price_cents == 1500
    assert by_name["String Price"].price_cents == 1234
    assert by_name["Missing Price"].price_cents == -1
    assert by_name["Bad Price"].price_cents == -1
    assert by_name["Bad Price"].item_id


def test_next_data_prefers_stable_item_id_over_changing_id() -> None:
    """A rotating source id must not turn the same Throne item into a new row."""
    snapshots = [
        {
            "id": "transient-1",
            "itemId": "stable-item",
            "name": "Same Item",
            "price": 500,
        },
        {
            "id": "transient-2",
            "itemId": "stable-item",
            "name": "Same Item",
            "price": 500,
        },
    ]

    parsed = [
        throne._extract_items_next_data(
            _next_data_html({"props": {"items": [snapshot]}}), "creator"
        )
        for snapshot in snapshots
    ]

    assert parsed[0] is not None and parsed[1] is not None
    assert parsed[0][0].item_id == parsed[1][0].item_id == "stable-item"
    assert parsed[0][0].product_url == parsed[1][0].product_url


@pytest.mark.parametrize(
    ("offers", "expected"),
    (
        (None, (-1, "USD")),
        ([], (-1, "USD")),
        ({"price": "12.34", "priceCurrency": "GBP"}, (1234, "GBP")),
        ([{"price": 5}], (500, "USD")),
        ({"price": "bad"}, (-1, "USD")),
    ),
)
def test_parse_jsonld_offer_handles_shapes(
    offers: object, expected: tuple[int, str]
) -> None:
    """JSON-LD offer parsing handles dictionaries, lists, absence, and bad prices."""
    assert throne._parse_jsonld_offer(offers) == expected


def test_parse_jsonld_item_entry_handles_wrapped_and_invalid_entries() -> None:
    """JSON-LD item entries support wrappers and reject non-object values."""
    assert throne._parse_jsonld_item_entry("bad") is None
    item = throne._parse_jsonld_item_entry(
        {
            "item": {
                "@id": "item-id",
                "name": " Wrapped ",
                "url": "https://shop/item",
                "image": "https://img/item",
                "offers": {"price": 8, "priceCurrency": "EUR"},
            }
        }
    )

    assert item is not None
    assert item.item_id == "item-id"
    assert item.name == "Wrapped"
    assert item.price_cents == 800
    assert item.currency == "EUR"


def test_extract_items_jsonld_parses_lists_deduplicates_and_skips_bad_scripts() -> None:
    """JSON-LD extraction collects ItemLists while ignoring malformed and invalid entries."""
    item_list = {
        "@type": "ItemList",
        "itemListElement": [
            {"item": {"@id": "one", "name": "One", "url": "https://shop/one"}},
            {"item": {"@id": "one", "name": "One New", "url": "https://shop/one"}},
            "invalid",
        ],
    }
    html = '<script type="application/ld+json">{bad</script>' + _jsonld_html(
        [{"@type": "Thing"}, item_list]
    )

    items = throne._extract_items_jsonld(html)

    assert items is not None
    assert len(items) == 1
    assert items[0].name == "One New"
    assert throne._extract_items_jsonld(_jsonld_html({"@type": "Thing"})) is None


def test_extract_items_grid_parses_currencies_filters_and_deduplicates() -> None:
    """Grid extraction finds nearby prices, filters navigation, and deduplicates links."""
    html = """
    <nav><a href="/login">Login now $1.00</a></nav>
    <div><a href="/short">Hi</a><span>$2.00</span></div>
    <div><a href="/one">First Gift</a><span>€12,34</span></div>
    <div><a href="/one">First Gift Updated</a><span>€12,34</span></div>
    <section><div><a href="https://shop/two">Second Gift</a></div><span>£5.00</span></section>
    """

    items = throne._extract_items_grid(html)

    assert items is not None
    assert len(items) == 2
    by_currency = {item.currency: item for item in items}
    assert by_currency["EUR"].price_cents == 1234
    assert by_currency["EUR"].product_url == "https://throne.com/one"
    assert by_currency["GBP"].price_cents == 500
    assert by_currency["GBP"].product_url == "https://shop/two"
    assert throne._extract_items_grid('<a href="/none">No Price Gift</a>') is None


def test_fetch_items_prefers_next_data_and_records_dump(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fetch orchestration uses NEXT_DATA first and returns its diagnostic dump."""
    html = _next_data_html({"items": [{"id": "one", "name": "One", "price": 10}]})
    dump = tmp_path / "dump.html"
    monkeypatch.setattr(throne, "_fetch", mock.Mock(return_value=html))
    monkeypatch.setattr(throne, "write_dump", mock.Mock(return_value=dump))

    result = throne.fetch_items("creator", "List")

    assert result.complete
    assert [item.item_id for item in result.items] == ["one"]
    assert result.dump_paths == [dump]


def test_fetch_items_falls_back_to_jsonld_then_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fetch orchestration tries JSON-LD and grid when earlier strategies are empty."""
    parsed = [Item("grid", "Grid Item")]
    monkeypatch.setattr(throne, "_fetch", mock.Mock(return_value="<html></html>"))
    monkeypatch.setattr(throne, "write_dump", mock.Mock(return_value=None))
    monkeypatch.setattr(
        throne, "_extract_items_next_data", mock.Mock(return_value=None)
    )
    monkeypatch.setattr(throne, "_extract_items_jsonld", mock.Mock(return_value=None))
    grid = mock.Mock(return_value=parsed)
    monkeypatch.setattr(throne, "_extract_items_grid", grid)

    result = throne.fetch_items("https://throne.com/creator")

    assert result.complete
    assert result.items == parsed
    grid.assert_called_once()


def test_fetch_items_returns_incomplete_when_no_strategy_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful page fetch with no parsed items is marked incomplete."""
    monkeypatch.setattr(throne, "_fetch", mock.Mock(return_value="<html></html>"))
    monkeypatch.setattr(throne, "write_dump", mock.Mock(return_value="dump.html"))

    result = throne.fetch_items("creator", "List")

    assert not result.complete
    assert result.failure_reason == "no_items_parsed"
    assert result.dump_paths == ["dump.html"]


def test_fetch_items_handles_retry_and_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fetch failures are normalized to incomplete results with useful reasons."""
    monkeypatch.setattr(
        throne, "_fetch", mock.Mock(side_effect=RetryError(mock.Mock()))
    )
    retry_result = throne.fetch_items("creator")
    monkeypatch.setattr(throne, "_fetch", mock.Mock(side_effect=RuntimeError("boom")))
    unexpected_result = throne.fetch_items("creator")

    assert not retry_result.complete
    assert "fetch_failed_after_retries" in (retry_result.failure_reason or "")
    assert not unexpected_result.complete
    assert unexpected_result.failure_reason == "unexpected_error: boom"
