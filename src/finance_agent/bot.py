"""Telegram bot entry point: handles updates, records transactions, answers questions.

Run with: python -m finance_agent.bot
The authenticated Telegram user_id is the only identity used for data access.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from .agent import FinanceAgent
from .config import Config, load_config
from .currency import SUPPORTED_CURRENCIES, format_amount, get_currency, normalize_currency
from .db import Database
from .i18n import category_label, normalize_language, t
from .parser import detected_currency_mismatch
from .service import FinanceService
from .telegram_client import TelegramClient

logger = logging.getLogger("finance_agent.bot")

# Common question prefixes identify read-only Q&A before incidental edit vocabulary.
# Destructive requests retain their separate conservative interception.
_QUESTION_PREFIXES = (
    "berapa", "apa", "kenapa", "bagaimana", "how", "what", "why", "when", "which",
)


def _parse_int(text: str) -> Optional[int]:
    """Parse a positive integer id; return None if invalid."""
    text = text.strip()
    if not text.isascii() or not text.isdigit() or len(text) > 19:
        return None
    value = int(text)
    return value if 0 < value <= 9_223_372_036_854_775_807 else None


class FinanceBot:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._db = Database(config.db_path)
        self._service = FinanceService(self._db)
        self._tg = TelegramClient(config.telegram_bot_token)
        # The agent is created lazily on first need, so the bot can run the fast
        # (local parser) path even if the model backend is temporarily unavailable.
        self._agent: Optional[FinanceAgent] = None

    def _get_agent(self) -> Optional[FinanceAgent]:
        if self._agent is None:
            try:
                self._agent = FinanceAgent(self._config.openminion_config)
            except Exception as exc:  # noqa: BLE001
                logger.warning("agent unavailable: %s", type(exc).__name__)
                return None
        return self._agent

    # ----- update handling -------------------------------------------------

    def handle_update(self, update: dict) -> None:
        if "message" in update:
            message = update["message"]
            if message.get("chat", {}).get("type") == "private":
                self._handle_message(message)
        elif "callback_query" in update:
            callback = update["callback_query"]
            if callback.get("message", {}).get("chat", {}).get("type") == "private":
                self._handle_callback(callback)

    def _lang(self, user_id: int) -> str:
        return self._db.get_language(user_id) or "id"

    def _handle_message(self, message: dict) -> None:
        chat_id = message.get("chat", {}).get("id")
        user = message.get("from", {})
        user_id = user.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or user_id is None or not text:
            return

        if text.startswith("/"):
            self._handle_command(chat_id, user_id, text)
            return

        # First contact: prompt language, then currency.
        if self._db.get_language(user_id) is None:
            self._db.ensure_user(user_id)
            self._prompt_language(chat_id)
            return
        if self._db.get_currency(user_id) is None:
            self._prompt_currency(chat_id, self._lang(user_id))
            return

        lang = self._lang(user_id)
        if self._db.get_timezone(user_id) is None:
            from .timezones import prompt
            prompt(self, chat_id, lang)
            return
        currency = self._service.user_currency(user_id)

        from .delete_processing import is_delete, prepare as prepare_delete
        if is_delete(text):
            prepare_delete(self, chat_id, user_id, lang, text)
            return

        # Explicit interrogatives remain read-only even when mentioning amount/category.
        # Destructive language above retains its conservative confirmation guard.
        if text.lower().startswith(_QUESTION_PREFIXES):
            self._answer_question(chat_id, user_id, lang, text)
            return

        from .edit_processing import is_edit, prepare
        if is_edit(text):
            prepare(self, chat_id, user_id, lang, text)
            return

        # Questions must never reach the transaction-writing fast path.
        if self._looks_like_question(text):
            self._answer_question(chat_id, user_id, lang, text)
            return

        # A mismatched currency marker (e.g. "$5" for an IDR user) is ambiguous, so ask
        # the user to restate it instead of storing a wrong value.
        if detected_currency_mismatch(text, currency) is not None:
            self._tg.send_message(
                chat_id,
                t(lang, "wrong_currency", currency=get_currency(currency).code),
            )
            return

        from .processing import DeferredRecord
        raise DeferredRecord((chat_id, user_id, lang, text, currency), {})

    def _handle_command(self, chat_id: int, user_id: int, text: str) -> None:
        cmd = text.split()[0].lstrip("/").lower()
        lang = self._lang(user_id)
        if cmd == "start":
            self._db.ensure_user(user_id)
            self._prompt_language(chat_id)
        elif cmd in {"bahasa", "language", "lang"}:
            self._prompt_language(chat_id)
        elif cmd in {"matauang", "currency", "mata_uang"}:
            self._prompt_currency(chat_id, lang)
        elif cmd == "help":
            self._tg.send_message(chat_id, t(lang, "help"))
        elif cmd in {'timezone', 'zonawaktu'}:
            from .timezones import command
            command(self, chat_id, user_id, lang, text)
        elif cmd in {'ringkasan', 'summary', 'terakhir', 'recent'} and self._db.get_timezone(user_id) is None:
            from .timezones import prompt
            prompt(self, chat_id, lang)
        elif cmd in {"ringkasan", "summary"}:
            from .summary_processing import prepare
            prepare(chat_id, user_id, lang)
        elif cmd in {"terakhir", "recent"}:
            from .recent_processing import prepare
            prepare(chat_id, user_id, lang)
        elif cmd in {"edit", "ubah"}:
            self._handle_edit(chat_id, user_id, lang, text)
        elif cmd in {"hapus", "delete", "del"}:
            self._handle_delete(chat_id, user_id, lang, text)
        else:
            self._tg.send_message(chat_id, t(lang, "help"))

    def _handle_callback(self, callback: dict) -> None:
        data = callback.get("data") or ""
        user = callback.get("from", {})
        user_id = user.get("id")
        message = callback.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        cb_id = callback.get("id")
        if cb_id:
            # Answering is best-effort: a 400 here (already answered / stale id) must not
            # abort the rest of the flow (e.g. sending the currency prompt).
            try:
                self._tg.answer_callback_query(cb_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("answer_callback_query failed: %s", type(exc).__name__)
        if chat_id is None or user_id is None:
            return
        if data.startswith("lang:"):
            lang = normalize_language(data.split(":", 1)[1])
            self._db.set_language(user_id, lang)
            self._tg.send_message(chat_id, t(lang, "language_set"))
            # Continue onboarding with currency if not set yet.
            if self._db.get_currency(user_id) is None:
                self._prompt_currency(chat_id, lang)
            elif self._db.get_timezone(user_id) is None:
                from .timezones import prompt
                prompt(self, chat_id, lang)
            else:
                self._tg.send_message(chat_id, t(lang, "welcome"))
        elif data.startswith("cur:"):
            lang = self._lang(user_id)
            currency = normalize_currency(data.split(":", 1)[1])
            self._db.set_currency(user_id, currency)
            self._tg.send_message(
                chat_id,
                t(lang, "currency_set", currency=get_currency(currency).code),
            )
            if self._db.get_timezone(user_id) is None:
                from .timezones import prompt
                prompt(self, chat_id, lang)
            else:
                self._tg.send_message(chat_id, t(lang, "welcome"))
        elif data.startswith('tz:'):
            from .timezones import callback as timezone_callback
            timezone_callback(self, chat_id, user_id, self._lang(user_id), data[3:])
        elif data.startswith(("dyes:", "dno:")):
            lang = self._lang(user_id)
            confirm = data.startswith("dyes:")
            success = self._db.resolve_delete_confirmation(
                data.split(":", 1)[1], user_id, chat_id,
                message.get("message_id"), confirm=confirm,
            )
            key = "delete_done" if success and confirm else "delete_cancelled" if success else "delete_expired"
            self._tg.send_message(chat_id, t(lang, key))
        elif data.startswith(("del:", "delcancel:")):
            self._tg.send_message(chat_id, t(self._lang(user_id), "delete_expired"))

    # ----- responses -------------------------------------------------------

    def _prompt_language(self, chat_id: int) -> None:
        keyboard = {
            "inline_keyboard": [[
                {"text": "Bahasa Indonesia", "callback_data": "lang:id"},
                {"text": "English", "callback_data": "lang:en"},
            ]]
        }
        self._tg.send_message(
            chat_id, t("id", "choose_language"), reply_markup=keyboard
        )

    def _prompt_currency(self, chat_id: int, lang: str) -> None:
        keyboard = {
            "inline_keyboard": [[
                {"text": get_currency(code).label, "callback_data": f"cur:{code}"}
                for code in SUPPORTED_CURRENCIES
            ]]
        }
        self._tg.send_message(
            chat_id, t(lang, "choose_currency"), reply_markup=keyboard
        )

    def _send_record_confirmation(self, chat_id: int, lang: str, result) -> None:
        tx = result.transaction
        key = "recorded_income" if tx.kind == "income" else "recorded_expense"
        label = category_label(tx.category, lang)
        msg = t(
            lang, key, amount=format_amount(tx.amount, tx.currency), category=label
        )
        if result.budget_warning:
            msg = f"{msg}\n{result.budget_warning}"
        self._tg.send_message(chat_id, msg)

    def _send_summary(self, chat_id: int, user_id: int, lang: str, *, snapshot=None) -> None:
        s = snapshot if snapshot is not None else self._service.month_summary(user_id)
        currency = s["currency"]
        if s["expense"] == 0 and s["income"] == 0:
            self._tg.send_message(chat_id, t(lang, "summary_empty"))
            return
        lines = [
            t(lang, "summary_title"),
            t(lang, "summary_line_income", amount=format_amount(s["income"], currency)),
            t(lang, "summary_line_expense", amount=format_amount(s["expense"], currency)),
        ]
        if s["by_category"]:
            lines.append("")
            lines.append(t(lang, "summary_by_category"))
            for category, total in s["by_category"]:
                label = category_label(category, lang)
                lines.append(f"- {label}: {format_amount(total, currency)}")
        self._tg.send_message(chat_id, "\n".join(lines))

    def _send_recent(self, chat_id: int, user_id: int, lang: str, *, rows=None) -> None:
        if rows is None:
            rows = self._service.recent(user_id, 10)
        if not rows:
            self._tg.send_message(chat_id, t(lang, "recent_empty"))
            return
        lines = [t(lang, "recent_title")]
        for tx in rows:
            sign = "+" if tx.kind == "income" else "-"
            from .timezones import local_date
            date = local_date(self._db, user_id, tx.occurred_at)
            amount = format_amount(tx.amount, tx.currency)
            label = category_label(tx.category, lang)
            lines.append(f"#{tx.seq} {date} {sign}{amount} {label} ({tx.note})")
        self._tg.send_message(chat_id, "\n".join(lines))

    def _handle_edit(self, chat_id: int, user_id: int, lang: str, text: str) -> None:
        parts = text.split()
        if len(parts) < 3:
            self._tg.send_message(chat_id, t(lang, "edit_usage"))
            return
        tx_id = _parse_int(parts[1])
        amount_text = " ".join(parts[2:])
        if tx_id is None:
            self._tg.send_message(chat_id, t(lang, "edit_usage"))
            return
        updated = self._service.edit_amount(user_id, tx_id, amount_text)
        if updated is None:
            # Distinguish "amount unreadable" from "id not found" by re-checking id.
            if self._service.get_transaction(user_id, tx_id) is None:
                self._tg.send_message(chat_id, t(lang, "not_found", id=tx_id))
            else:
                self._tg.send_message(chat_id, t(lang, "invalid_amount"))
            return
        label = category_label(updated.category, lang)
        self._tg.send_message(
            chat_id,
            t(
                lang,
                "edited",
                id=updated.seq,
                amount=format_amount(updated.amount, updated.currency),
                category=label,
            ),
        )

    def _handle_delete(self, chat_id: int, user_id: int, lang: str, text: str) -> None:
        parts = text.split()
        if len(parts) != 2:
            self._tg.send_message(chat_id, t(lang, "delete_usage"))
            return
        tx_id = _parse_int(parts[1])
        if tx_id is None:
            self._tg.send_message(chat_id, t(lang, "delete_usage"))
            return
        tx = self._service.get_transaction(user_id, tx_id)
        if tx is None:
            self._tg.send_message(chat_id, t(lang, "not_found", id=tx_id))
            return
        token = self._db.create_delete_confirmation(user_id, chat_id, tx_id)
        if token is None:
            self._tg.send_message(chat_id, t(lang, "not_found", id=tx_id))
            return
        label = category_label(tx.category, lang)
        keyboard = {
            "inline_keyboard": [[
                {"text": t(lang, "confirm_yes"), "callback_data": f"dyes:{token}"},
                {"text": t(lang, "confirm_cancel"), "callback_data": f"dno:{token}"},
            ]]
        }
        self._tg.send_message(
            chat_id,
            t(
                lang,
                "delete_confirm",
                note=tx.note,
                id=tx.seq,
                amount=format_amount(tx.amount, tx.currency),
                category=label,
            ),
            reply_markup=keyboard,
        )

    def _answer_question(self, chat_id: int, user_id: int, lang: str, text: str) -> None:
        agent = self._get_agent()
        if agent is None:
            # Model unavailable: fall back to a plain numeric summary.
            self._send_summary(chat_id, user_id, lang)
            return
        self._tg.send_message(chat_id, t(lang, "processing"))
        try:
            context = self._service.summary_context(user_id)
            answer = agent.answer(
                text, context=context, session_id=f"user-{user_id}"
            )
            from .reply_text import plain_answer
            self._tg.send_message(chat_id, plain_answer(answer) if answer else t(lang, "error_generic"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("answer failed: %s", type(exc).__name__)
            self._send_summary(chat_id, user_id, lang)

    @staticmethod
    def _looks_like_question(text: str) -> bool:
        lowered = text.lower().strip()
        return lowered.endswith("?") or lowered.startswith(_QUESTION_PREFIXES)

    # ----- main loop -------------------------------------------------------

    def run(self, *, stop_event=None) -> None:
        import queue
        import sqlite3
        import threading
        from .polling import PollingWorker
        stop_event = stop_event if stop_event is not None else threading.Event()
        # Refuse a same-object restart until its prior blocked network call exits.
        previous = getattr(self, '_poller', None)
        if previous is not None and previous.thread.is_alive():
            raise RuntimeError('previous Telegram poll is still stopping')
        outbound = getattr(self, '_outbound', None)
        if outbound is not None and any(thread.is_alive() for thread in outbound.threads):
            raise RuntimeError('previous Telegram outbound worker is still stopping')
        try:
            me = self._tg.get_me()
            username = me.get("result", {}).get("username", "?")
            logger.info("bot online as @%s", username)
            from .processing import UpdateProcessor
            processor = UpdateProcessor(self, async_questions=True, async_delivery=True)
            poller = None
            try:
                self._outbound = processor.outbound
                from .queue_ops import QueueOperations
                maintenance = QueueOperations(self._db)
                next_cleanup = 0.0
                transport = self._tg
                poller = self._poller = PollingWorker(transport)
                poller.start(transport, processor.store.offset())
                receipt_batch = None
                receipt_retry_at = 0.0
                while not stop_event.is_set():
                    try:
                        if time.monotonic() >= next_cleanup:
                            maintenance.cleanup()
                            next_cleanup = time.monotonic() + 60
                        if receipt_batch is None:
                            try:
                                receipt_batch = self._poller.results.get_nowait()
                            except queue.Empty:
                                pass
                        if receipt_batch is not None and time.monotonic() >= receipt_retry_at:
                            try:
                                processor.receive(receipt_batch)
                                offset = processor.store.offset()
                            except Exception as exc:
                                # Keep exactly this batch; no acknowledgement until both
                                # durable receipt and reading its committed offset succeed.
                                logger.warning('receipt failed: %s', type(exc).__name__)
                                receipt_retry_at = time.monotonic() + 2
                            else:
                                receipt_batch = None
                                if not stop_event.is_set():
                                    self._poller.requests.put_nowait(offset)
                        if not self._poller.thread.is_alive():
                            raise RuntimeError('Telegram polling worker stopped unexpectedly')
                        # Resume durable work even during a poll or retry backoff.
                        started = time.monotonic()
                        processor.process_pending()
                        logger.debug('event=bot.processing.completed elapsed_ms=%d',
                                     round((time.monotonic() - started) * 1000))
                        started = time.monotonic()
                        processor.deliver_pending(stop_event=stop_event)
                        logger.debug('event=bot.delivery.completed elapsed_ms=%d',
                                     round((time.monotonic() - started) * 1000))
                    except sqlite3.OperationalError as exc:
                        # Only genuine SQLITE_BUSY (including extended codes) is transient.
                        if getattr(exc, 'sqlite_errorcode', -1) & 0xff != sqlite3.SQLITE_BUSY:
                            raise
                        logger.warning('event=bot.sqlite_busy retry_ms=250')
                        stop_event.wait(0.25)
                        continue
                    stop_event.wait(0.05)
            finally:
                try:
                    if poller is not None:
                        poller.close()
                finally:
                    processor.close()
        finally:
            self._db.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()
    if not config.telegram_bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (see .env.example)")
    import signal
    import threading
    stopping = threading.Event()
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    def request_stop(signum, frame):
        stopping.set()
    try:
        for sig in previous:
            signal.signal(sig, request_stop)
        bot = FinanceBot(config)
        bot.run(stop_event=stopping)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
