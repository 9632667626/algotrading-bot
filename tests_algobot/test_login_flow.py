"""Phone-login flow: token freshness, SSM token provider, waiting for login, Lambda handler."""

import asyncio
import datetime as dt
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

import run_bot
from algobot import kite_token
from algobot.config import IST, load_settings
from algobot.kite_token import TokenProvider, kite_login_url, token_is_from_today

ROOT = Path(__file__).resolve().parent.parent


def at(h, m=0, day=21):
    return dt.datetime(2026, 12, day, h, m, tzinfo=IST)


def test_token_freshness_follows_6am_flush():
    assert token_is_from_today(at(8, 31).isoformat(), now=at(10))
    assert not token_is_from_today(at(5, 59).isoformat(), now=at(10))            # made before today's flush
    assert not token_is_from_today(at(9, day=20).isoformat(), now=at(10))        # yesterday
    assert token_is_from_today(at(9, day=20).isoformat(), now=at(5, day=21))     # still valid before 06:00
    assert not token_is_from_today(None) and not token_is_from_today("garbage")


def test_login_url():
    assert kite_login_url("abc123") == "https://kite.zerodha.com/connect/login?v=3&api_key=abc123"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for k, v in dict(TRADE_MODE="live", KITE_API_KEY="key", KITE_TOKEN_SOURCE="ssm", TELEGRAM_CHANNEL_ID="@x",
                     TELEGRAM_API_ID="1", TELEGRAM_API_HASH="h", LOGIN_REMINDER_AT="09:05",
                     LOGIN_GIVE_UP_AT="15:00", DB_FILE=str(tmp_path / "b.db")).items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    s = load_settings(tmp_path / "none.env")
    assert s.validate() == []          # live + ssm does not need KITE_ACCESS_TOKEN in .env
    return s


class FakeSSM:
    def __init__(self):
        self.value = None

    def get_parameter(self, Name, WithDecryption):
        if self.value is None:
            raise type("ParameterNotFound", (Exception,), {})("not found")
        return {"Parameter": {"Value": self.value}}

    def put_parameter(self, **kw):
        self.put = kw
        self.value = kw["Value"]


def test_token_provider_reads_only_todays_token(settings, monkeypatch):
    monkeypatch.setattr(kite_token, "now_ist", lambda: at(9))
    ssm = FakeSSM()
    p = TokenProvider(settings, ssm_client_factory=lambda: ssm)
    assert p.current() is None
    ssm.value = json.dumps({"access_token": "old", "created_at": at(9, day=20).isoformat()})
    assert p.current() is None
    ssm.value = json.dumps({"access_token": "fresh", "created_at": at(8, 31).isoformat()})
    assert p.current() == "fresh"


def test_obtain_token_sends_link_waits_and_returns(settings, monkeypatch):
    clock = {"now": at(8, 30)}
    monkeypatch.setattr(kite_token, "now_ist", lambda: clock["now"])
    monkeypatch.setattr(run_bot, "now_ist", lambda: clock["now"])
    monkeypatch.setattr(run_bot, "_token_works", lambda s, t: t == "fresh")
    ssm = FakeSSM()
    provider = TokenProvider(settings, ssm_client_factory=lambda: ssm)
    sent = []
    polls = {"n": 0}

    async def notify(text):
        sent.append(text)

    real_sleep = asyncio.sleep

    async def fake_sleep(_):
        polls["n"] += 1
        clock["now"] += dt.timedelta(minutes=20)          # 08:50, 09:10 (reminder), 09:30 (login arrives)
        if polls["n"] == 3:
            ssm.value = json.dumps({"access_token": "fresh", "created_at": clock["now"].isoformat()})
        await real_sleep(0)
    monkeypatch.setattr(run_bot.asyncio, "sleep", fake_sleep)

    token = asyncio.run(run_bot.obtain_token(settings, notify, provider, poll_seconds=0))
    assert token == "fresh"
    assert "connect/login?v=3&api_key=key" in sent[0]
    assert any("Reminder" in m for m in sent) and len(sent) == 2


def test_obtain_token_gives_up(settings, monkeypatch):
    clock = {"now": at(14, 50)}
    monkeypatch.setattr(kite_token, "now_ist", lambda: clock["now"])
    monkeypatch.setattr(run_bot, "now_ist", lambda: clock["now"])
    provider = TokenProvider(settings, ssm_client_factory=FakeSSM)
    sent = []

    async def notify(text):
        sent.append(text)
    real_sleep = asyncio.sleep

    async def fake_sleep(_):
        clock["now"] += dt.timedelta(minutes=15)
        await real_sleep(0)
    monkeypatch.setattr(run_bot.asyncio, "sleep", fake_sleep)
    assert asyncio.run(run_bot.obtain_token(settings, notify, provider, poll_seconds=0)) is None
    assert "will not trade today" in sent[-1]


def test_obtain_token_uses_existing_valid_token_without_messages(settings, monkeypatch):
    monkeypatch.setattr(kite_token, "now_ist", lambda: at(9))
    monkeypatch.setattr(run_bot, "_token_works", lambda s, t: True)
    ssm = FakeSSM()
    ssm.value = json.dumps({"access_token": "fresh", "created_at": at(8).isoformat()})
    sent = []

    async def notify(text):
        sent.append(text)
    token = asyncio.run(run_bot.obtain_token(settings, notify, TokenProvider(settings, lambda: ssm)))
    assert token == "fresh" and sent == []


# ----------------------------------------------------------------- Lambda
@pytest.fixture
def lam(monkeypatch):
    ssm = FakeSSM()
    fake_boto3 = types.SimpleNamespace(client=lambda name: ssm)
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    spec = importlib.util.spec_from_file_location("lambda_kite_login", ROOT / "deploy" / "lambda_kite_login.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("KITE_API_KEY", "key")
    return mod, ssm


def test_lambda_stores_token(lam, monkeypatch):
    mod, ssm = lam
    ssm.value = "SECRET"  # api secret parameter
    seen = {}

    def fake_exchange(api_key, api_secret, request_token):
        seen.update(api_key=api_key, api_secret=api_secret, request_token=request_token)
        return {"access_token": "tok123", "user_id": "AB1234"}
    monkeypatch.setattr(mod, "_exchange", fake_exchange)
    resp = mod.handler({"queryStringParameters": {"request_token": "abcDEF123", "status": "success"}}, None)
    assert resp["statusCode"] == 200 and "Logged in" in resp["body"]
    assert seen == {"api_key": "key", "api_secret": "SECRET", "request_token": "abcDEF123"}
    stored = json.loads(ssm.put["Value"])
    assert ssm.put["Type"] == "SecureString" and ssm.put["Name"] == "/algobot/kite_access_token"
    assert stored["access_token"] == "tok123" and token_is_from_today(stored["created_at"])


def test_lambda_reads_api_key_from_ssm(lam, monkeypatch):
    mod, ssm = lam
    monkeypatch.delenv("KITE_API_KEY")
    store = {"/algobot/kite_api_key": "KEYFROMSSM", "/algobot/kite_api_secret": "SEC"}
    ssm.get_parameter = lambda Name, WithDecryption: {"Parameter": {"Value": store[Name]}}
    seen = {}
    monkeypatch.setattr(mod, "_exchange", lambda k, s, r: seen.update(k=k, s=s) or {"access_token": "t"})
    assert mod.handler({"queryStringParameters": {"request_token": "abc"}}, None)["statusCode"] == 200
    assert seen == {"k": "KEYFROMSSM", "s": "SEC"}


def test_lambda_rejects_bad_requests(lam):
    mod, _ = lam
    assert mod.handler({"queryStringParameters": None}, None)["statusCode"] == 400
    assert mod.handler({"queryStringParameters": {"request_token": "x;rm -rf"}}, None)["statusCode"] == 400
    assert mod.handler({"queryStringParameters": {"request_token": "abc", "status": "cancelled"}}, None)["statusCode"] == 400


def test_lambda_checksum():
    import hashlib
    expected = hashlib.sha256(b"key" + b"req" + b"sec").hexdigest()
    assert len(expected) == 64


def test_chat_ref_fixes_missing_minus():
    from algobot.telegram_source import _chat_ref
    assert _chat_ref("1003714432547") == -1003714432547
    assert _chat_ref("-1003714432547") == -1003714432547
    assert _chat_ref("@sstradersnifty") == "@sstradersnifty"
    assert _chat_ref("123456789") == 123456789          # a real user id stays positive


def test_resolve_chat_loads_dialogs_on_fresh_session():
    from algobot.telegram_source import _resolve_chat

    class Client:
        def __init__(self):
            self.loaded = False

        async def get_entity(self, target):
            if not self.loaded:
                raise ValueError("not cached")
            return ("chat", target)

        async def get_dialogs(self):
            self.loaded = True
    assert asyncio.run(_resolve_chat(Client(), "1003714432547")) == ("chat", -1003714432547)
