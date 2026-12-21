"""Check the German Embassy in Belgrade's current visa pickup list once."""

import json
import os
import re
from base64 import b64decode
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values
from pypdf import PdfReader

from visa_pickup_monitor.domain import State

DEFAULT_PAGE_URL = "https://belgrad.diplo.de/rs-sr/service/2339474-2339474"
STATE_PATH = Path("data/state.json")

NUMBER_PATTERN = re.compile(r"[0-9]{6}")
ENTRY_PATTERN = re.compile(
    r"(?<!\w)([0-9]{6})\s+([0-9]{2}\.[0-9]{2}\.[0-9]{4})\s+"
    r"([0-9]{2}:[0-9]{2})\s*-\s*([0-9]{2}:[0-9]{2})(?![\w:])"
)

T = TypeVar("T")


class MonitorError(Exception):
    """A configuration, download, or pickup-list processing failure."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class TelegramConfig:
    token: str = field(repr=False)
    chat_id: str


def read_settings(env_path: str | Path = ".env") -> dict[str, str | None]:
    try:
        return {**dotenv_values(env_path), **os.environ}
    except (OSError, UnicodeError) as exc:
        raise MonitorError("Could not read the .env file.") from exc


def load_telegram(settings: dict[str, str | None]) -> TelegramConfig | None:
    token = (settings.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (settings.get("TELEGRAM_CHAT_ID") or "").strip()
    broadcast_id = (settings.get("TELEGRAM_BROADCAST_CHAT_ID") or "").strip()
    if not token and not chat_id and not broadcast_id:
        return None
    if not token or (not chat_id and not broadcast_id):
        raise MonitorError(
            "Set TELEGRAM_BOT_TOKEN and at least one Telegram destination, or leave all empty."
        )
    if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) is None:
        raise MonitorError("TELEGRAM_BOT_TOKEN has an invalid format.")
    return TelegramConfig(token, chat_id) if chat_id else None


def load_broadcast(settings: dict[str, str | None]) -> TelegramConfig | None:
    chat_id = (settings.get("TELEGRAM_BROADCAST_CHAT_ID") or "").strip()
    if not chat_id:
        return None
    load_telegram(settings)
    return TelegramConfig((settings.get("TELEGRAM_BOT_TOKEN") or "").strip(), chat_id)


def load_config(settings: dict[str, str | None]) -> tuple[str, tuple[str, ...]]:
    page_url = (settings.get("PAGE_URL") or DEFAULT_PAGE_URL).strip()
    try:
        parsed_url = urlsplit(page_url)
    except ValueError as exc:
        raise MonitorError("PAGE_URL must be an absolute HTTP or HTTPS URL.") from exc
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise MonitorError("PAGE_URL must be an absolute HTTP or HTTPS URL.")

    if (
        not (settings.get("NUMBERS") or "").strip()
        and (settings.get("TELEGRAM_BROADCAST_CHAT_ID") or "").strip()
    ):
        return page_url, ()
    numbers = tuple(
        number.strip() for number in (settings.get("NUMBERS") or "").split(",")
    )
    if any(NUMBER_PATTERN.fullmatch(number) is None for number in numbers):
        raise MonitorError(
            "Set NUMBERS to comma-separated six-digit application numbers."
        )
    return page_url, tuple(dict.fromkeys(numbers))


def load_state(path: Path) -> State:  # noqa: C901
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return State()
    except (OSError, UnicodeError, ValueError) as exc:
        raise MonitorError(
            "Could not read state; restore data/state.json before retrying."
        ) from exc

    try:
        if not isinstance(data, dict):
            raise ValueError
        version = data.pop("version", None)
        if type(version) is not int or version != 4:
            raise ValueError
        if set(data) != set(asdict(State())):
            raise ValueError
        state = State(**data)
        if type(state.broadcast_baseline) is not bool:
            raise ValueError
        if not isinstance(state.broadcast_seen, list) or any(
            not isinstance(pair, str)
            or re.fullmatch(r"[0-9]{6} [0-9]{2}\.[0-9]{2}\.[0-9]{4}", pair) is None
            for pair in state.broadcast_seen
        ):
            raise ValueError
        for pair in state.broadcast_seen:
            datetime.strptime(pair[7:], "%d.%m.%Y")
        if not isinstance(state.broadcast_pending, list) or any(
            not isinstance(message, str) or not message or len(message) > 4096
            for message in state.broadcast_pending
        ):
            raise ValueError
        for values in (state.last_targets, state.notified_numbers):
            if not isinstance(values, list) or any(
                not isinstance(number, str) or NUMBER_PATTERN.fullmatch(number) is None
                for number in values
            ):
                raise ValueError
        if not isinstance(state.found_numbers, dict) or any(
            not isinstance(number, str)
            or NUMBER_PATTERN.fullmatch(number) is None
            or not isinstance(url, str)
            or not url.startswith(("https://", "http://"))
            for number, url in state.found_numbers.items()
        ):
            raise ValueError
        if not set(state.notified_numbers) <= state.found_numbers.keys():
            raise ValueError
        if not isinstance(state.error_notifications, list) or any(
            not isinstance(message, str) for message in state.error_notifications
        ):
            raise ValueError
        if (state.last_pdf_url is None) != (state.last_processed_date is None):
            raise ValueError
        if state.last_pdf_url is not None:
            if not isinstance(
                state.last_pdf_url, str
            ) or not state.last_pdf_url.startswith(("https://", "http://")):
                raise ValueError
        if state.last_processed_date is not None:
            date.fromisoformat(state.last_processed_date)
        return state
    except (ValueError, TypeError) as exc:
        raise MonitorError(
            "Invalid state; restore data/state.json before retrying."
        ) from exc


def save_state(state: State, path: Path) -> None:
    data = {"version": 4, **asdict(state)}
    for name in ("last_targets", "notified_numbers", "error_notifications"):
        data[name] = sorted(data[name])
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    temporary = None
    try:
        if path.exists() and path.read_text(encoding="utf-8") == payload:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".state-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except (OSError, UnicodeError) as exc:
        raise MonitorError("Could not save data/state.json.") from exc
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def belgrade_date(now: datetime | None = None) -> str:
    try:
        return (
            (now or datetime.now(timezone.utc))
            .astimezone(ZoneInfo("Europe/Belgrade"))
            .date()
            .isoformat()
        )
    except ZoneInfoNotFoundError as exc:
        raise MonitorError(
            "Europe/Belgrade time zone data is missing; install tzdata."
        ) from exc


class _PickupLinkParser(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__()
        self.page_url = page_url
        self.links: set[str] = set()
        self.href: str | None = None
        self.label: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.label = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self.href is None:
            return
        label = " ".join(" ".join(self.label).casefold().split())
        url = urldefrag(urljoin(self.page_url, self.href))[0]
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"}
            and parts.path.lower().endswith(".pdf")
            and ("abholliste" in label or "lista za preuzimanje viza" in label)
        ):
            self.links.add(url)
        self.href = None


def resolve_pdf_url(html: str, page_url: str) -> str:
    parser = _PickupLinkParser(page_url)
    try:
        parser.feed(html)
        parser.close()
    except ValueError as exc:
        raise MonitorError(
            "Could not parse the source page's pickup-list links."
        ) from exc
    if len(parser.links) != 1:
        raise MonitorError(
            f"Expected one pickup-list PDF link; found {len(parser.links)}. "
            "Check the source page."
        )
    return next(iter(parser.links))


def retry(operation: Callable[[], T]) -> T:
    for attempt in range(2):
        try:
            return operation()
        except MonitorError as exc:
            if exc.retry_after is None or exc.retry_after > 30:
                raise
            sleep(max(2**attempt, exc.retry_after))
    return operation()


def retry_delay(code: int, body: bytes = b"") -> float | None:
    if code == 429:
        try:
            value = json.loads(body)["parameters"]["retry_after"]
            if type(value) is int and value >= 0:
                return value
        except (ValueError, KeyError, TypeError):
            pass
        return 1
    return 1 if code == 408 or code >= 500 else None


def request_once(request: Request, action: str) -> tuple[bytes, str]:
    try:
        with urlopen(request, timeout=30) as response:
            return response.read(), response.geturl()
    except HTTPError as exc:
        body = b""
        with exc:
            with suppress(OSError, HTTPException):
                body = exc.read()
        message = f"Could not {action} (HTTP {exc.code})."
        if exc.code == 400 and urlsplit(exc.geturl()).path == "/.enodia/challenge":
            message += " The site requires Enodia browser verification."
        raise MonitorError(message, retry_delay(exc.code, body)) from exc
    except (URLError, OSError, HTTPException, ValueError) as exc:
        raise MonitorError(
            f"Could not {action}; check the connection and URL.", 1
        ) from exc


def fetch(url: str, label: str) -> tuple[bytes, str]:
    request = Request(url, headers={"User-Agent": "visa-pickup-monitor/0.1"})
    return retry(lambda: request_once(request, f"download {label}"))


def _resolve_source_response(body: bytes, page_url: str) -> str:
    try:
        html = body.decode("utf-8")
    except UnicodeError as exc:
        raise MonitorError("The source page is not valid UTF-8 text.") from exc
    return resolve_pdf_url(html, page_url)


@contextmanager
def open_pickup_source(
    page_url: str,
) -> Iterator[tuple[str, Callable[[], tuple[bytes, str]]]]:
    if urlsplit(page_url).hostname != urlsplit(DEFAULT_PAGE_URL).hostname:
        body, effective_url = fetch(page_url, "the source page")
        pdf_url = _resolve_source_response(body, effective_url)
        yield pdf_url, lambda: fetch(pdf_url, "the pickup-list PDF")
        return

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise MonitorError(
            "The embassy source requires Playwright. Install requirements.txt."
        ) from exc

    try:
        with (
            sync_playwright() as playwright,
            playwright.chromium.launch(
                channel="chrome", chromium_sandbox=True
            ) as browser,
        ):
            page = browser.new_page()
            page.set_default_timeout(30_000)
            with page.expect_response(
                lambda response: response.ok
                and response.request.is_navigation_request()
                and response.frame == page.main_frame
            ) as document:
                page.goto(page_url, wait_until="commit")
            response = document.value
            pdf_url = _resolve_source_response(response.body(), response.url)

            def download_pdf() -> tuple[bytes, str]:
                page.wait_for_url(
                    lambda url: url == response.url, wait_until="domcontentloaded"
                )
                result = page.evaluate(
                    """async url => {
                        const response = await fetch(url, {
                            signal: AbortSignal.timeout(30000),
                        });
                        return {
                            status: response.status,
                            url: response.url,
                            body: response.ok ? (await response.bytes()).toBase64() : null,
                        };
                    }""",
                    pdf_url,
                )
                if result["body"] is None:
                    status = int(result["status"])
                    raise MonitorError(
                        f"Could not download the pickup-list PDF (HTTP {status}).",
                        retry_delay(status),
                    )
                return b64decode(result["body"]), str(result["url"])

            yield pdf_url, lambda: retry(download_pdf)
    except PlaywrightTimeoutError as exc:
        raise MonitorError("Timed out loading the pickup list in Chrome.") from exc
    except PlaywrightError as exc:
        raise MonitorError(
            "Could not load the pickup list in Chrome. "
            "Check that Google Chrome is installed and the source page opens."
        ) from exc


def send_telegram(config: TelegramConfig, text: str) -> None:
    request = Request(
        f"https://api.telegram.org/bot{config.token}/sendMessage",
        data=json.dumps({"chat_id": config.chat_id, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )

    def send() -> None:
        body, _ = request_once(request, "send Telegram notification")
        try:
            response = json.loads(body)
            if not isinstance(response, dict):
                raise ValueError
        except (ValueError, UnicodeError) as exc:
            raise MonitorError("Telegram returned an invalid response.", 1) from exc
        if response.get("ok") is not True:
            code = response.get("error_code", 0)
            delay = retry_delay(code, body) if type(code) is int else None
            raise MonitorError(
                "Telegram rejected the notification; check the bot and chat.", delay
            )

    retry(send)


def parse_entries(text: str) -> dict[str, list[str]]:
    entries: dict[str, list[str]] = {}
    for number, pickup_date, start, end in ENTRY_PATTERN.findall(text):
        try:
            datetime.strptime(pickup_date, "%d.%m.%Y")
            datetime.strptime(start, "%H:%M")
            datetime.strptime(end, "%H:%M")
        except ValueError:
            continue
        intervals = entries.setdefault(f"{number} {pickup_date}", [])
        interval = f"{start}-{end}"
        if interval not in intervals:
            intervals.append(interval)
    return entries


def parse_numbers(text: str) -> set[str]:
    return {pair[:6] for pair in parse_entries(text)}


def extract_entries(pdf: bytes) -> dict[str, list[str]]:
    try:
        texts = [page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages]
    except Exception as exc:
        raise MonitorError("Could not read the PDF or extract its text.") from exc
    entries: dict[str, list[str]] = {}
    for text in texts:
        for pair, intervals in parse_entries(text).items():
            existing = entries.setdefault(pair, [])
            existing.extend(
                interval for interval in intervals if interval not in existing
            )
    if not entries:
        raise MonitorError(
            "The PDF contains no valid pickup entries; check its format."
        )
    return entries


def extract_numbers(pdf: bytes) -> set[str]:
    return {pair[:6] for pair in extract_entries(pdf)}
