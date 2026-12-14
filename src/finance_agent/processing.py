"""Apply durable Telegram updates and send replies after committing money writes."""
from __future__ import annotations

import logging
from typing import Any

from .delivery import DeliveryStore

logger = logging.getLogger(__name__)


class DeferredQuestion(Exception):
    def __init__(self, args: tuple, kwargs: dict):
        self.args_to_call = args
        self.kwargs_to_call = kwargs


class DeferredRecord(DeferredQuestion):
    """Interpret outside the financial transaction, then commit atomically."""


class ReplyCollector:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict:
        from .reply_text import split_text
        parts = split_text(text)
        for index, part in enumerate(parts):
            options = dict(kwargs)
            if index < len(parts) - 1:
                options.pop('reply_markup', None)
            self.calls.append(('sendMessage', {'chat_id': chat_id, 'text': part, **options}))
        return {'ok': True, 'result': {}}

    def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict:
        self.calls.append(('answerCallbackQuery', {'callback_query_id': callback_query_id, 'text': text}))
        return {'ok': True}


class UpdateProcessor:
    def __init__(self, bot: Any, async_questions: bool = False, *, async_delivery: bool = False) -> None:
        self.bot = bot
        self.store = DeliveryStore(bot._db)
        from .question_worker import QuestionWorker
        self.questions = None
        self.outbound = None
        self.transport = bot._tg
        import threading
        self.stopping = threading.Event()
        try:
            self.questions = QuestionWorker() if async_questions else None
            if async_delivery:
                from .outbound import OutboundWorker
                self.outbound = OutboundWorker(self.transport)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.stopping.set()
        if self.outbound is not None:
            self.outbound.close()
        agent = getattr(self.bot, '_agent', None)
        try:
            if agent is not None:
                agent.cancel_active()
        finally:
            try:
                if self.questions is not None:
                    self.questions.close()
            finally:
                agent = getattr(self.bot, '_agent', None)
                if agent is not None:
                    agent.close()

    def _collect_answers(self) -> None:
        if self.questions is None:
            self._collect_summary_results()
            return
        from .i18n import t
        if not hasattr(self, '_summary_results'):
            self._summary_results = {}
        for update_id, future in self.questions.completed():
            if not future.cancelled() and future.exception() is None:
                result = future.result()
                if isinstance(result, tuple) and len(result) == 4 and isinstance(result[3], dict) and result[3].get('_summary'):
                    self._summary_results[update_id] = result
                    continue
            try:
                chat_id, user_id, lang, answer = future.result()
                collector = ReplyCollector()
                if isinstance(answer, dict) and answer.get('_summary'):
                    from .summary_processing import complete as complete_summary
                    complete_summary(self, update_id, chat_id, user_id, lang, answer)
                    continue
                if isinstance(answer, dict) and answer.get('_delete'):
                    from .delete_processing import complete as complete_delete
                    complete_delete(self, update_id, chat_id, user_id, lang, answer)
                    continue
                if isinstance(answer, dict) and answer.get('_edit'):
                    from .edit_processing import complete
                    complete(self, update_id, chat_id, user_id, lang, answer)
                    continue
                if isinstance(answer, dict) and answer.get('_record'):
                    self._complete_record(update_id, chat_id, user_id, lang, answer.get('proposal'))
                    continue
                if answer is None:
                    transport = self.bot._tg
                    self.bot._tg = collector
                    try:
                        self.bot._send_summary(chat_id, user_id, lang)
                    finally:
                        self.bot._tg = transport
                else:
                    from .reply_text import plain_answer
                    collector.send_message(chat_id, plain_answer(str(answer)))
                with self.bot._db.atomic():
                    for ordinal, (method, payload) in enumerate(collector.calls, start=1):
                        self.store.enqueue(update_id, ordinal, method, payload, user_id)
                    self.store.complete(update_id)
            except Exception as exc:
                self.store.fail_update(update_id, exc)
        self._collect_summary_results()

    def _collect_summary_results(self):
        for update_id, result in list(getattr(self, '_summary_results', {}).items()):
            try:
                from .summary_processing import complete as complete_summary
                complete_summary(self, update_id, *result)
            except Exception as exc:
                logger.warning('event=commentary.collect_failed error_class=%s', type(exc).__name__)
                continue
            del self._summary_results[update_id]

    def _complete_record(self, update_id, chat_id, user_id, lang, proposal):
        from .i18n import t
        collector = ReplyCollector()
        transport = self.bot._tg
        self.bot._tg = collector
        try:
            with self.bot._db.atomic():
                row = self.bot._db._conn.execute('SELECT status FROM inbox_updates WHERE update_id=?', (update_id,)).fetchone()
                if row is None or row[0] != 'pending':
                    return
                if proposal is None:
                    collector.send_message(chat_id, t(lang, 'not_understood'))
                else:
                    result = self.bot._service.record(user_id, **proposal)
                    self.bot._send_record_confirmation(chat_id, lang, result)
                for ordinal, (method, payload) in enumerate(collector.calls, start=1):
                    self.store.enqueue(update_id, ordinal, method, payload, user_id)
                self.store.complete(update_id)
        finally:
            self.bot._tg = transport

    def _submit_record(self, update, record):
        from .interpretation import interpret
        chat_id, user_id, lang, text, currency = record.args_to_call
        def compute():
            proposal = None
            try:
                if self.stopping.is_set():
                    raise RuntimeError('Processor stopping')
                agent = self.bot._get_agent()
                if self.stopping.is_set():
                    raise RuntimeError('Processor stopping')
                if agent is None:
                    raise RuntimeError('Model unavailable')
                proposal = interpret(agent, text, currency, f'update-{update["update_id"]}')
            except ValueError:
                logger.warning('transaction interpretation invalid; clarification required')
            return chat_id, user_id, lang, {'_record': True, 'proposal': proposal}
        if self.questions is None:
            _, _, _, answer = compute()
            self._complete_record(update['update_id'], chat_id, user_id, lang, answer['proposal'])
        else:
            self._queue_processing(update['update_id'], chat_id, user_id, lang)
            self.questions.submit(update['update_id'], compute)

    def _queue_processing(self, update_id, chat_id, user_id, lang):
        from .i18n import t
        # Ordinal zero is a durable once-per-update notice, including after send.
        with self.bot._db.atomic():
            self.store.enqueue(update_id, 0, 'sendMessage',
                               {'chat_id': chat_id, 'text': t(lang, 'processing')}, user_id)

    def _submit_question(self, update: dict, question: DeferredQuestion) -> None:
        chat_id, user_id, lang, text = question.args_to_call
        self._queue_processing(update['update_id'], chat_id, user_id, lang)
        assert self.questions is not None
        # Admission is main-thread-only; keep DB snapshot work off full queues.
        if len(self.questions.jobs) >= self.questions.capacity:
            return
        context = self.bot._service.summary_context(user_id)
        def compute():
            try:
                if self.stopping.is_set():
                    return chat_id, user_id, lang, None
                agent = self.bot._get_agent()
                if self.stopping.is_set():
                    return chat_id, user_id, lang, None
                answer = agent.answer(text, context=context, session_id=f'user-{user_id}') if agent is not None else None
            except Exception:
                answer = None
            return chat_id, user_id, lang, answer or None
        self.questions.submit(update['update_id'], compute)

    def receive(self, updates: list[dict]) -> None:
        self.store.receive(updates)

    def _save_replies(self, update: dict, collector: ReplyCollector) -> None:
        subject = update.get('message') or update.get('callback_query') or {}
        user_id = subject.get('from', {}).get('id') or 0
        for ordinal, (method, payload) in enumerate(collector.calls):
            self.store.enqueue(update['update_id'], ordinal, method, payload, user_id)
        self.store.complete(update['update_id'])

    def process_pending(self) -> None:
        self._collect_deliveries()
        self._collect_answers()
        for update in self.store.pending_updates():
            if self.questions is not None and update['update_id'] in self.questions.jobs:
                continue
            real_transport = self.bot._tg
            answer_question = self.bot._answer_question
            collector = ReplyCollector()
            def defer(*args: Any, **kwargs: Any) -> None:
                raise DeferredQuestion(args, kwargs)
            self.bot._tg = collector
            self.bot._answer_question = defer
            try:
                try:
                    with self.bot._db.atomic():
                        # Recheck inside the write transaction, including other workers.
                        row = self.bot._db._conn.execute('SELECT status FROM inbox_updates WHERE update_id=?', (update['update_id'],)).fetchone()
                        if row is None or row[0] != 'pending':
                            continue
                        self.bot.handle_update(update)
                        self._save_replies(update, collector)
                except DeferredQuestion as question:
                    # No network/model I/O inside the financial transaction.
                    collector.calls.clear()
                    from .delete_processing import DeferredDelete, submit as submit_delete
                    from .edit_processing import DeferredEdit, submit
                    from .summary_processing import DeferredSummary, submit as submit_summary
                    if isinstance(question, DeferredSummary):
                        submit_summary(self, update, question)
                    elif isinstance(question, DeferredDelete):
                        submit_delete(self, update, question)
                    elif isinstance(question, DeferredEdit):
                        submit(self, update, question)
                    elif isinstance(question, DeferredRecord):
                        self._submit_record(update, question)
                    elif self.questions is not None:
                        self._submit_question(update, question)
                    else:
                        answer_question(*question.args_to_call, **question.kwargs_to_call)
                        with self.bot._db.atomic():
                            self._save_replies(update, collector)
            except Exception as exc:
                self.store.fail_update(update['update_id'], exc)
                logger.warning('update processing failed: %s', type(exc).__name__)
            finally:
                self.bot._tg = real_transport
                self.bot._answer_question = answer_question
        from .summary_processing import schedule
        schedule(self)

    def _prepare_delivery(self, reply):
        from .i18n import t
        import json
        payload = reply['payload']
        tokens = self._preview_tokens(payload)
        if any(not self.bot._db.delete_preview_valid(token, reply['user_id'], payload['chat_id']) for token in tokens):
            payload = {key: value for key, value in payload.items() if key in ('chat_id', 'reply_parameters')}
            payload['text'] = t(self.bot._db.get_language(reply['user_id']) or 'id', 'delete_clarify')
            with self.bot._db.atomic():
                self.bot._db._conn.execute('UPDATE reply_outbox SET payload=? WHERE id=?', (json.dumps(payload), reply['id']))
            reply = dict(reply, payload=payload)
        return reply

    @staticmethod
    def _preview_tokens(payload):
        return [button['callback_data'][5:] for row in payload.get('reply_markup', {}).get('inline_keyboard', [])
                for button in row if button.get('callback_data', '').startswith('dyes:')]

    def _finish_delivery(self, reply, result, error):
        from .i18n import t
        with self.bot._db.atomic():
            row = self.bot._db._conn.execute('SELECT status FROM reply_outbox WHERE id=?', (reply['id'],)).fetchone()
            if row is None or row[0] != 'pending':
                return
            if reply['method'] == 'sendMessage' and error:
                self.store.fail_reply(reply['id'], error)
                return
            payload = reply['payload']
            invalid = False
            for token in self._preview_tokens(payload):
                message = result.get('result') if isinstance(result, dict) else None
                message_id = message.get('message_id') if isinstance(message, dict) else None
                if not self.bot._db.bind_delete_confirmation(token, reply['user_id'], payload['chat_id'], message_id):
                    invalid = True
                    self.bot._db._conn.execute("UPDATE deletion_confirmations SET state='invalid' WHERE token=? AND state='pending'", (token,))
            if invalid:
                ordinal = self.bot._db._conn.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM reply_outbox WHERE update_id=?', (reply['update_id'],)).fetchone()[0]
                self.store.enqueue(reply['update_id'], ordinal, 'sendMessage',
                                   {**{key: value for key, value in payload.items() if key in ('chat_id', 'reply_parameters')},
                                    'text': t(self.bot._db.get_language(reply['user_id']) or 'id', 'delete_clarify')}, reply['user_id'])
            self.store.sent(reply['id'])

    def _collect_deliveries(self):
        if self.outbound is None or self.stopping.is_set():
            return
        # Retain completed results and reservations if the local commit fails.
        if not hasattr(self, '_delivery_results'):
            self._delivery_results = {}
        for reply, result, error_class in self.outbound.completed():
            self._delivery_results[reply['id']] = (reply, result, error_class)
        for row_id, (reply, result, error_class) in list(self._delivery_results.items()):
            error = type(error_class, (Exception,), {})() if error_class else None
            try:
                self._finish_delivery(reply, result, error)
            except Exception as exc:
                logger.warning('event=telegram.outbound.collect_failed error_class=%s', type(exc).__name__)
                continue
            self.outbound.acknowledge(row_id)
            del self._delivery_results[row_id]

    def deliver_pending(self, *, stop_event=None) -> None:
        if self.stopping.is_set() or (stop_event is not None and stop_event.is_set()):
            return
        if self.outbound is not None:
            self._collect_deliveries()
            for reply in self.store.pending_replies(limit=None):
                if self.outbound.available(reply):
                    self.outbound.submit(self._prepare_delivery(reply))
            return
        # Refresh eligibility after each pass so successor ordinals do not wait
        # for another network poll. Bound both passes and wall-clock scheduling.
        import time
        deadline = time.monotonic() + 0.05
        for _ in range(8):
            if stop_event is not None and stop_event.is_set():
                break
            replies = self.store.pending_replies()
            if not replies:
                break
            self._deliver_replies(replies, stop_event=stop_event, deadline=deadline)
            if time.monotonic() >= deadline:
                break

    def _deliver_replies(self, replies, *, stop_event, deadline) -> None:
        import time
        for reply in replies:
            if (stop_event is not None and stop_event.is_set()) or time.monotonic() >= deadline:
                break
            try:
                reply = self._prepare_delivery(reply)
                if reply['method'] == 'sendMessage':
                    result = self.transport.send_message(**reply['payload'])
                    if not result.get('ok'):
                        raise RuntimeError('Telegram rejected response')
                else:
                    try:
                        result = self.transport.answer_callback_query(**reply['payload'])
                    except Exception:
                        result = None
                self._finish_delivery(reply, result, None)
            except Exception as exc:
                self.store.fail_reply(reply['id'], exc)
                logger.warning('reply delivery failed: %s', type(exc).__name__)
