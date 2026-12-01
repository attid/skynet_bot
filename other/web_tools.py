import aiohttp
import asyncio
import os
import time
from dataclasses import dataclass
from typing import Optional, Dict, Any, Union
from urllib.parse import parse_qs, urlsplit

from loguru import logger

from other.config_reader import config


# Датакласс для ответа
@dataclass
class WebResponse:
    status: int  # Статус код ответа
    data: Union[Dict[str, Any], str]  # Данные ответа (JSON или текст)
    headers: Optional[Dict[str, str]] = None  # Заголовки ответа
    elapsed_time: Optional[float] = None  # Время выполнения запроса (в секундах)


class HTTPSessionManager:
    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None
        self.session_start_time: float = 0.0
        self.max_session_duration = 3600  # 1 час в секундах
        self._lock = asyncio.Lock()  # Асинхронный lock для синхронизации

    async def get_session(self) -> aiohttp.ClientSession:
        async with self._lock:  # Блокируем доступ к сессии
            current_time = time.monotonic()
            if (
                self.session is None
                or self.session.closed
                or current_time - self.session_start_time > self.max_session_duration
            ):
                if self.session and not self.session.closed:
                    await self.session.close()
                self.session = aiohttp.ClientSession()
                self.session_start_time = current_time
                logger.info("Сессия создана или пересоздана.")
            return self.session

    async def close(self):
        async with self._lock:  # Блокируем доступ к сессии
            if self.session and not self.session.closed:
                await self.session.close()
                logger.info("Сессия закрыта.")

    async def get_web_request(
        self,
        method: str,
        url: str,
        json: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Union[Dict[str, Any], str]] = None,
        return_type: Optional[str] = None,
    ) -> WebResponse:
        """
        Выполняет HTTP-запрос с использованием текущей сессии.

        :param method: HTTP-метод (GET, POST, PUT и т.д.).
        :param url: URL для запроса.
        :param json: JSON-данные для отправки (для POST/PUT).
        :param headers: Заголовки запроса.
        :param data: Данные для отправки (для GET/POST).
        :param return_type: Ожидаемый тип ответа ('json' или None).
        :return: Экземпляр WebResponse.
        """
        session = await self.get_session()
        start_time = time.monotonic()

        try:
            async with session.request(method.upper(), url, json=json, headers=headers, data=data) as response:
                content_type = response.headers.get("Content-Type", "")
                elapsed_time = time.monotonic() - start_time

                # Определяем, как обрабатывать ответ
                if "application/json" in content_type or return_type == "json":
                    data = await response.json(content_type=None)
                else:
                    data = await response.text()

                return WebResponse(
                    status=response.status,
                    data=data,
                    headers=dict(response.headers),
                    elapsed_time=elapsed_time,
                )
        except aiohttp.ClientError as e:
            raise Exception(f"Ошибка при выполнении запроса: {e}")


async def get_debank_balance(
    account_id: str, chain: str = "bsc", session_manager: Optional[HTTPSessionManager] = None
) -> float:
    """
    Получает баланс аккаунта в USD через DeBank API.
    Использует HTTPSessionManager для управления сессией.

    :param account_id: ID аккаунта.
    :param chain: Идентификатор блокчейна (по умолчанию 'bsc').
    :param session_manager: Опциональный экземпляр HTTPSessionManager.
    :return: Баланс в USD.
    """
    # Создаём session_manager, если он не передан
    if session_manager is None:
        session_manager = http_session_manager

    url = f"https://pro-openapi.debank.com/v1/user/chain_balance?id={account_id}&chain_id={chain}"

    headers = {"accept": "application/json", "AccessKey": config.debank.get_secret_value()}

    try:
        response = await session_manager.get_web_request("GET", url, headers=headers, return_type="json")
        if response.status == 200:
            if isinstance(response.data, dict):
                return float(response.data.get("usd_value", 0.0))
            return 0.0
        else:
            raise Exception(f"Ошибка запроса: Статус {response.status}")
    except Exception as e:
        logger.error(f"Ошибка при получении баланса: {e}")
        raise


http_session_manager = HTTPSessionManager()


class EurmtlXdrError(Exception):
    """Raised when the eurmtl.me tool page does not return a transaction XDR."""


# Пример использования
async def main():
    session_manager = HTTPSessionManager()
    try:
        # GET-запрос
        response = await session_manager.get_web_request("GET", "https://example.com", return_type="json")
        print(f"GET Response: {response}")

        # POST-запрос
        post_data = {"key": "value"}
        response = await session_manager.get_web_request("POST", "https://example.com", json=post_data)
        print(f"POST Response: {response}")

    finally:
        await session_manager.close()


async def get_eurmtl_xdr(url: str) -> str:
    """Fetch the transaction XDR behind an eurmtl.me sign_tools link.

    Supports both layouts:
      * ``https://eurmtl.me/sign_tools/<tool_id>`` — XDR is fetched from
        ``https://eurmtl.me/remote/get_xdr/<tool_id>``;
      * ``https://eurmtl.me/sign_tools?xdr=...`` — the XDR is already in the link.

    Raises:
        EurmtlXdrError: when the link has no tool id, the request failed or
            the tool did not return an XDR. Callers can show this reason to
            the user instead of a generic "cannot parse" message.
    """
    parsed = urlsplit(url or "")
    query = parse_qs(parsed.query)
    inline_xdr = (query.get("xdr") or [None])[0] or (parse_qs(parsed.fragment).get("xdr") or [None])[0]
    if inline_xdr:
        logger.debug("get_eurmtl_xdr: xdr taken from the link itself, len={}", len(inline_xdr))
        return inline_xdr

    segments = [segment for segment in parsed.path.split("/") if segment]
    tool_id = segments[-1] if len(segments) > 1 else ""
    logger.debug("get_eurmtl_xdr: input url={!r} path={!r} tool_id={!r}", url, parsed.path, tool_id)
    if not tool_id:
        raise EurmtlXdrError(f"в ссылке нет идентификатора тулзы: {url!r}")

    request_url = "https://eurmtl.me/remote/get_xdr/" + tool_id
    logger.info("get_eurmtl_xdr: GET {}", request_url)
    try:
        response = await http_session_manager.get_web_request("GET", url=request_url)
    except Exception as e:
        logger.exception("get_eurmtl_xdr: request failed url={}", request_url)
        raise EurmtlXdrError(f"запрос к eurmtl.me упал: {type(e).__name__}: {e}") from e

    data = getattr(response, "data", None)
    logger.debug(
        "get_eurmtl_xdr: url={} status={} payload_type={} payload_keys={}",
        request_url,
        getattr(response, "status", None),
        type(data).__name__,
        list(data)[:10] if isinstance(data, dict) else None,
    )
    if isinstance(data, dict) and data.get("xdr"):
        xdr = str(data["xdr"])
        logger.debug("get_eurmtl_xdr: got xdr len={} for {}", len(xdr), request_url)
        return xdr

    logger.warning("get_eurmtl_xdr: no xdr in payload of {}", request_url)
    raise EurmtlXdrError(f"тулза не вернула xdr ({request_url}), проверь что ссылка живая")


EURMTL_CHANNEL_POST_URL = "https://eurmtl.me/remote/d2_channel_post"
CHANNEL_POST_TIMEOUT_S = 10
CHANNEL_POST_RETRY_DELAYS = (2.0, 10.0)
_sleep = asyncio.sleep


class EurmtlChannelPostError(Exception):
    """Raised when a channel post was not delivered to eurmtl.me after all retries."""


def _channel_post_url() -> str:
    return os.getenv("EURMTL_CHANNEL_POST_URL", EURMTL_CHANNEL_POST_URL)


async def post_eurmtl_channel_post(payload: dict[str, Any]) -> None:
    """Deliver a channel post dump (``message.model_dump(mode="json")``) to eurmtl.me.

    The site owns all import logic; the bot is only the transport. Network errors,
    timeouts and 5xx responses are retried (``1 + len(CHANNEL_POST_RETRY_DELAYS)``
    attempts). Any 4xx response (bad key, unknown route, malformed payload) is final
    and is not retried. Every failure raises so ``sentry_error_handler`` reports the
    lost post; a 2xx response is the only silent outcome (the site answers 200 with
    ``{"status": "imported" | "ignored", ...}``). Each call uses its own
    ``aiohttp.ClientSession`` with a total timeout: the shared ``http_session_manager``
    has no per-request timeout and hides the error type.

    Args:
        payload: Channel post as returned by aiogram
            ``deserialize_telegram_object_to_python(Message)``: only the fields
            Telegram sent (a full ``model_dump`` cannot serialize aiogram ``Default`` placeholders).

    Raises:
        EurmtlChannelPostError: when the site rejected the post or every attempt failed.
    """
    url = _channel_post_url()
    headers = {
        "Authorization": f"Bearer {config.eurmtl_key}",
        "Content-Type": "application/json",
    }
    chat = payload.get("chat")
    message_id = payload.get("message_id")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    attempts = len(CHANNEL_POST_RETRY_DELAYS) + 1
    last_error = "no attempt made"
    attempt = 0

    timeout = aiohttp.ClientTimeout(total=CHANNEL_POST_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for attempt in range(1, attempts + 1):
            try:
                async with session.post(url, json=payload, headers=headers) as response:
                    status = response.status
                    body = (await response.text(errors="replace"))[:300]
            except (aiohttp.ClientError, TimeoutError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if 200 <= status < 300:
                    logger.info(
                        "post_eurmtl_channel_post: delivered message_id={} chat_id={} status={} answer={}",
                        message_id,
                        chat_id,
                        status,
                        body,
                    )
                    return
                last_error = f"status {status}: {body}"
                if 400 <= status < 500:
                    break

            if attempt < attempts:
                delay = CHANNEL_POST_RETRY_DELAYS[attempt - 1]
                logger.warning(
                    "post_eurmtl_channel_post: attempt {}/{} failed message_id={} chat_id={} error={} retry in {}s",
                    attempt,
                    attempts,
                    message_id,
                    chat_id,
                    last_error,
                    delay,
                )
                await _sleep(delay)

    logger.error(
        "post_eurmtl_channel_post: giving up message_id={} chat_id={} attempt={} error={}",
        message_id,
        chat_id,
        attempt,
        last_error,
    )
    raise EurmtlChannelPostError(
        f"channel post message_id={message_id} chat_id={chat_id} not delivered (attempt {attempt}): {last_error}"
    )
