"""BCC collector: acknowledge DATA only after durable PostgreSQL acceptance."""

import asyncio
import ipaddress
import logging
from uuid import uuid4

from django.conf import settings
from django.db import close_old_connections

from pipeline.ingestion import accept
from pipeline.smtp_config import configuration, parse_networks

logger = logging.getLogger(__name__)


class Collector:
    def __init__(self, networks=None):
        # Explicit networks are retained for isolated callers/tests; the daemon
        # uses the persisted policy, read afresh at RCPT and DATA.
        self.networks = parse_networks(networks) if networks is not None else None

    def allowed(self, session, networks=None):
        try:
            address = ipaddress.ip_address(session.peer[0])
            return any(address in network for network in (self.networks if networks is None else networks))
        except (ValueError, TypeError, IndexError):
            return False

    def policy(self):
        if self.networks is not None:
            return {"enabled": True, "starttls": False,
                    "max_bytes": settings.MICE_MAX_MESSAGE_BYTES}, self.networks
        close_old_connections()
        try:
            config = configuration()
            return config, parse_networks(config["networks"])
        finally:
            close_old_connections()

    async def authorize(self, session):
        try:
            config, networks = await asyncio.to_thread(self.policy)
        except Exception:
            logger.warning("SMTP configuration unavailable; refusing mail")
            return "451 Configuration unavailable", None
        if not config["enabled"]:
            return "451 SMTP intake paused", None
        if not self.allowed(session, networks):
            return "550 Source not allowed", None
        if config["starttls"] and not getattr(session, "ssl", None):
            return "530 STARTTLS required", None
        return None, config

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        refusal, _ = await self.authorize(session)
        if refusal:
            return refusal
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        refusal, config = await self.authorize(session)
        if refusal:
            return refusal
        data = envelope.original_content
        if not data or len(data) > config["max_bytes"]:
            return "552 Invalid message size"

        def save():
            close_old_connections()
            try:
                # Independent receipts remain events; identical bytes are deduped
                # by the existing ingestion implementation.
                accept(
                    data, "smtp", "smtp:" + uuid4().hex, "BCC",
                    {"peer": session.peer[0], "mail_from": envelope.mail_from,
                     "rcpt_tos": list(envelope.rcpt_tos)},
                )
            finally:
                close_old_connections()

        try:
            await asyncio.to_thread(save)
        except Exception:
            logger.warning("SMTP storage unavailable; sender must retry")
            return "451 Storage unavailable"
        return "250 Stored"
