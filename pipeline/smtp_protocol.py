"""Record size refusals at the native aiosmtpd protocol boundary.

The library enforces SIZE and streaming DATA limits before handle_DATA. Keep
that implementation and its SMTP replies unchanged. No message content is saved.
"""
import asyncio
import logging
import re

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP
from django.db import close_old_connections

from pipeline.rejections import SMTP_PREFIX, record_rejection

logger = logging.getLogger(__name__)


class IntakeSMTP(SMTP):
    _intake_stage = None
    _declared_size = None
    _refusal_logged = False

    async def smtp_MAIL(self, arg):
        # SIZE is optional. Do not retain the sender or full command.
        self._intake_stage = "MAIL"
        self._declared_size = None
        self._refusal_logged = False
        match = re.search(r"(?:^|\s)SIZE=([0-9]{1,18})(?:\s|$)", arg or "", re.I)
        if match:
            self._declared_size = int(match.group(1))
        try:
            return await super().smtp_MAIL(arg)
        finally:
            self._intake_stage = None

    async def smtp_DATA(self, arg):
        self._intake_stage = "DATA"
        self._refusal_logged = False
        try:
            return await super().smtp_DATA(arg)
        finally:
            self._intake_stage = None
            self._declared_size = None

    async def push(self, status):
        raw = status.decode("ascii", "replace") if isinstance(status, bytes) else status
        if (self._intake_stage and not self._refusal_logged
                and isinstance(raw, str) and raw.startswith("552 ")):
            self._refusal_logged = True
            try:
                # Only allowlisted sources may generate durable refusal rows.
                # A DB outage must never change the SMTP refusal into success.
                refusal, config = await self.event_handler.authorize(self.session)
                if not refusal:
                    stage, declared = self._intake_stage, self._declared_size
                    limit = min(config["max_bytes"], self.data_size_limit or config["max_bytes"])

                    def save():
                        close_old_connections()
                        try:
                            detail = f"SMTP 552 · {stage}: недопустимый размер сообщения; лимит {limit} байт."
                            if declared is not None:
                                detail += f" Заявлено отправителем SIZE={declared} байт."
                            record_rejection(SMTP_PREFIX, "SMTP: сообщение не принято", detail)
                        finally:
                            close_old_connections()

                    await asyncio.to_thread(save)
            except Exception:
                logger.warning("SMTP size refusal could not be recorded")
        return await super().push(status)


class IntakeController(Controller):
    def factory(self):
        return IntakeSMTP(self.handler, **self.SMTP_kwargs)
