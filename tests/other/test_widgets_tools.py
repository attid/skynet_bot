"""Tests for other/widgets_tools.py — Bot API 10.4 widgets support."""

import os
import random
import zlib

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer

from other import widgets_tools
from other.widgets_tools import (
    WIDGET_HTML_MAX_BYTES,
    WIDGET_HTML_MAX_COMPRESSED_BYTES,
    WidgetHtmlError,
    available_widgets,
    has_widget,
    load_widget_html,
    send_widget,
    send_widget_file,
    validate_widget_html,
)
from tests.conftest import TEST_BOT_TOKEN

WIDGET_SLUG = "mtl_mountain"

SEND_WIDGET_RESPONSE = {
    "ok": True,
    "result": {
        "message_id": 42,
        "date": 1234567890,
        "chat": {"id": 12345, "type": "private"},
        "caption": "caption",
    },
}


@pytest.fixture(autouse=True)
def clear_widget_cache():
    """Widget HTML is cached per slug; tests patch the directory, so the cache must be dropped."""
    load_widget_html.cache_clear()
    yield
    load_widget_html.cache_clear()


def _widget_html_of_compressed_size(target: int) -> str:
    """Build a minimal html whose zlib-9 size is exactly ``target`` bytes."""
    for seed in range(100):
        rng = random.Random(seed)
        payload = "".join(rng.choice("0123456789abcdef") for _ in range(target * 2 + 64))
        low, high = 1, len(payload)
        while low < high:
            middle = (low + high) // 2
            if len(zlib.compress((f"<p>{payload[:middle]}").encode("utf-8"), 9)) >= target:
                high = middle
            else:
                low = middle + 1
        for size in (low, low - 1, low + 1):
            candidate = f"<p>{payload[:size]}"
            if len(zlib.compress(candidate.encode("utf-8"), 9)) == target:
                return candidate
    raise AssertionError(f"Cannot build widget HTML compressing to {target} bytes")


class TestValidateWidgetHtml:
    def test_accepts_project_widget(self):
        """The mountain widget fits both server limits."""
        html_code = load_widget_html(WIDGET_SLUG)

        validate_widget_html(html_code)

        assert len(html_code.encode("utf-8")) <= WIDGET_HTML_MAX_BYTES
        assert len(zlib.compress(html_code.encode("utf-8"), 9)) <= WIDGET_HTML_MAX_COMPRESSED_BYTES

    def test_rejects_empty(self):
        with pytest.raises(WidgetHtmlError):
            validate_widget_html("")

    def test_rejects_nul_character(self):
        with pytest.raises(WidgetHtmlError, match="NUL"):
            validate_widget_html("<p>a\x00b</p>")

    def test_rejects_too_many_bytes(self):
        with pytest.raises(WidgetHtmlError, match="the limit is 32768"):
            validate_widget_html("a" * (WIDGET_HTML_MAX_BYTES + 1))

    def test_rejects_oversized_compressed_html(self):
        """Raw size is fine, but random data barely compresses."""
        html_code = "<p>" + os.urandom(10_000).hex() + "</p>"

        assert len(html_code.encode("utf-8")) <= WIDGET_HTML_MAX_BYTES
        assert len(zlib.compress(html_code.encode("utf-8"), 9)) > WIDGET_HTML_MAX_COMPRESSED_BYTES

        with pytest.raises(WidgetHtmlError, match="Compressed widget HTML"):
            validate_widget_html(html_code)

    def test_raw_size_boundary(self):
        """Exactly 32768 bytes pass, one more byte does not."""
        prefix = "<p>"
        suffix = "</p>"
        html_code = prefix + "a" * (WIDGET_HTML_MAX_BYTES - len(prefix) - len(suffix)) + suffix

        assert len(html_code.encode("utf-8")) == WIDGET_HTML_MAX_BYTES
        validate_widget_html(html_code)

        with pytest.raises(WidgetHtmlError):
            validate_widget_html(html_code + "a")

    def test_compressed_size_boundary(self):
        """A html compressing to exactly 4096 bytes passes, one compressed byte more does not."""
        accepted = _widget_html_of_compressed_size(WIDGET_HTML_MAX_COMPRESSED_BYTES)
        validate_widget_html(accepted)

        rejected = _widget_html_of_compressed_size(WIDGET_HTML_MAX_COMPRESSED_BYTES + 1)
        with pytest.raises(WidgetHtmlError, match="Compressed widget HTML"):
            validate_widget_html(rejected)


class TestWidgetCatalog:
    def test_project_widget_is_available(self):
        assert WIDGET_SLUG in available_widgets()
        assert has_widget(WIDGET_SLUG)

    def test_unknown_slug_is_not_available(self):
        assert not has_widget("nope_does_not_exist")

    def test_load_unknown_slug_raises_key_error(self):
        with pytest.raises(KeyError):
            load_widget_html("nope_does_not_exist")

    def test_slugs_have_no_path_parts(self):
        """Slugs come from file names, never from an update, so they cannot point outside the dir."""
        assert all("/" not in slug and "." not in slug for slug in available_widgets())

    def test_missing_directory_gives_empty_catalog(self, monkeypatch, tmp_path):
        monkeypatch.setattr(widgets_tools, "WIDGETS_DIR", tmp_path / "does_not_exist")

        assert available_widgets() == {}
        assert not has_widget(WIDGET_SLUG)

    def test_kebab_case_file_is_available(self, monkeypatch, tmp_path):
        """The deep link allows dashes, so kebab-case widget files must resolve too."""
        monkeypatch.setattr(widgets_tools, "WIDGETS_DIR", tmp_path)
        load_widget_html.cache_clear()
        (tmp_path / "kebab-case.html").write_text("<p>hi</p>", encoding="utf-8")

        assert has_widget("kebab-case")
        assert load_widget_html("kebab-case") == "<p>hi</p>"


@pytest.mark.asyncio
async def test_send_widget_file_payload(mock_telegram, router_bot):
    """The widget is sent as a static widget with no queries allowed."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)

    message = await send_widget_file(
        router_bot,
        12345,
        WIDGET_SLUG,
        caption="⛰ Monte Libero — тест виджета",
        height=440,
    )

    assert message.message_id == 42
    requests = [request for request in mock_telegram.get_requests() if request["method"] == "sendWidget"]
    assert len(requests) == 1

    data = requests[0]["data"]
    assert data["html"] == load_widget_html(WIDGET_SLUG)
    assert str(data["chat_id"]) == "12345"
    assert data["caption"] == "⛰ Monte Libero — тест виджета"
    assert str(data["height"]) == "440"
    assert "allow_queries" not in data
    assert "is_shared" not in data
    assert "public_data" not in data
    assert "chat_data" not in data
    assert "width" not in data


@pytest.mark.asyncio
async def test_send_widget_rejects_invalid_html_before_request(mock_telegram, router_bot):
    with pytest.raises(WidgetHtmlError):
        await send_widget(router_bot, 12345, "")

    assert not [request for request in mock_telegram.get_requests() if request["method"] == "sendWidget"]


@pytest.mark.asyncio
async def test_parse_mode_comes_from_bot_default(mock_telegram, telegram_server_config):
    """The production bot parses captions as HTML, so parse_mode must reach the request."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)
    session = AiohttpSession(api=TelegramAPIServer.from_base(telegram_server_config["url"]))
    bot = Bot(token=TEST_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"), session=session)

    try:
        await send_widget_file(bot, 12345, WIDGET_SLUG, caption="text")
    finally:
        await session.close()

    data = next(r for r in mock_telegram.get_requests() if r["method"] == "sendWidget")["data"]
    assert data["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_parse_mode_can_be_disabled(mock_telegram, telegram_server_config):
    """`parse_mode=None` must override the HTML default of the production bot."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)
    session = AiohttpSession(api=TelegramAPIServer.from_base(telegram_server_config["url"]))
    bot = Bot(token=TEST_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"), session=session)

    try:
        await send_widget_file(bot, 12345, WIDGET_SLUG, caption="a < b", parse_mode=None)
    finally:
        await session.close()

    data = next(r for r in mock_telegram.get_requests() if r["method"] == "sendWidget")["data"]
    assert "parse_mode" not in data


@pytest.mark.asyncio
async def test_unreadable_widget_file_raises_widget_error(monkeypatch, tmp_path):
    """A binary file named *.html must not blow up with UnicodeDecodeError."""
    monkeypatch.setattr(widgets_tools, "WIDGETS_DIR", tmp_path)
    load_widget_html.cache_clear()
    (tmp_path / "binary.html").write_bytes(b"\xff\xfe\x00\x01")

    with pytest.raises(WidgetHtmlError, match="Cannot read widget file"):
        load_widget_html("binary")
