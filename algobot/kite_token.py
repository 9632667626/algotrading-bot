"""Where today's Kite access token comes from.

KITE_TOKEN_SOURCE=env (default, for your PC)
    KITE_ACCESS_TOKEN from .env, written by generate_kite_token.py.

KITE_TOKEN_SOURCE=ssm (AWS)
    The phone login flow: the bot sends you the Kite login link on Telegram, you log in,
    Kite redirects to the Lambda function (deploy/lambda_kite_login.py), which creates the
    access token and stores it encrypted in AWS SSM Parameter Store as
        {"access_token": "...", "created_at": "2026-12-21T08:31:02+05:30", "user_id": "AB1234"}
    The bot waits for a token created today and starts trading with it.

Kite flushes every access token at about 06:00 IST, so a token only counts as "today's"
if it was created after 06:00 IST today.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Callable

from .config import IST, Settings, now_ist

logger = logging.getLogger(__name__)

KITE_FLUSH_TIME = dt.time(6, 0)


def kite_login_url(api_key: str) -> str:
    return f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"


def token_is_from_today(created_at: str | None, now: dt.datetime | None = None) -> bool:
    if not created_at:
        return False
    try:
        created = dt.datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=IST)
    now = now or now_ist()
    flush = dt.datetime.combine(now.date(), KITE_FLUSH_TIME, tzinfo=IST)
    if now < flush:  # before 06:00 the token from yesterday (after yesterday's flush) is still valid
        flush -= dt.timedelta(days=1)
    return created >= flush


class TokenProvider:
    """Returns today's access token, or None if there isn't one yet."""

    def __init__(self, settings: Settings, ssm_client_factory: Callable | None = None):
        self.s = settings
        self._ssm_factory = ssm_client_factory
        self._ssm = None

    @property
    def source(self) -> str:
        return self.s.kite_token_source

    def _client(self):
        if self._ssm is None:
            if self._ssm_factory is not None:
                self._ssm = self._ssm_factory()
            else:
                import boto3  # only needed on AWS
                self._ssm = boto3.client("ssm", region_name=self.s.aws_region)
        return self._ssm

    def current(self) -> str | None:
        if self.source == "env":
            return self.s.kite_access_token
        try:
            resp = self._client().get_parameter(Name=self.s.kite_token_param, WithDecryption=True)
        except Exception as exc:
            if type(exc).__name__ == "ParameterNotFound" or "ParameterNotFound" in str(exc):
                return None
            raise
        try:
            data = json.loads(resp["Parameter"]["Value"])
        except (KeyError, ValueError):
            logger.warning("Token parameter %s is not in the expected format", self.s.kite_token_param)
            return None
        if not token_is_from_today(data.get("created_at")):
            return None
        return data.get("access_token") or None
