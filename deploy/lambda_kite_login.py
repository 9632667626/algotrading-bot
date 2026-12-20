"""AWS Lambda: receives Kite's login redirect and stores today's access token.

Flow: you tap the login link the bot sends on Telegram -> log in on Kite (user ID, password,
TOTP) -> Kite redirects your browser to this function's URL with ?request_token=... ->
this function exchanges it for an access token and saves it, encrypted, in SSM Parameter Store.
The bot on EC2 picks it up within ~10 seconds.

Environment variables (set on the Lambda function):
    KITE_API_KEY        your Kite Connect API key (optional; otherwise read from KEY_PARAM)
    KEY_PARAM           SSM parameter holding the Kite API key           (default /algobot/kite_api_key)
    SECRET_PARAM        SSM SecureString holding the Kite API secret   (default /algobot/kite_api_secret)
    TOKEN_PARAM         SSM SecureString the token is written to       (default /algobot/kite_access_token)

No passwords or TOTP are stored anywhere; this only completes a login you did yourself.
Standard library + boto3 (included in the Lambda Python runtime) only.
"""

import datetime as dt
import hashlib
import html
import json
import os
import urllib.parse
import urllib.request

import boto3

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
KITE_SESSION_URL = "https://api.kite.trade/session/token"

_ssm = boto3.client("ssm")


def _page(status: int, title: str, body: str) -> dict:
    content = (
        "<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title></head>"
        "<body style='font-family:system-ui;padding:2rem;max-width:32rem;margin:auto'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p></body></html>"
    )
    return {"statusCode": status, "headers": {"Content-Type": "text/html; charset=utf-8"}, "body": content}


def _exchange(api_key: str, api_secret: str, request_token: str) -> dict:
    checksum = hashlib.sha256((api_key + request_token + api_secret).encode()).hexdigest()
    data = urllib.parse.urlencode(
        {"api_key": api_key, "request_token": request_token, "checksum": checksum}
    ).encode()
    req = urllib.request.Request(KITE_SESSION_URL, data=data, method="POST",
                                 headers={"X-Kite-Version": "3"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode())
    if payload.get("status") != "success":
        raise RuntimeError(payload.get("message") or "Kite rejected the login")
    return payload["data"]


def handler(event, context):
    params = event.get("queryStringParameters") or {}
    if params.get("status") not in (None, "success"):
        return _page(400, "Kite login not completed", f"Kite returned status '{params.get('status')}'. Try again.")
    request_token = params.get("request_token")
    if not request_token or not request_token.isalnum() or len(request_token) > 64:
        return _page(400, "Missing login details",
                     "Open the login link the bot sent you on Telegram and log in to Kite.")

    secret_param = os.environ.get("SECRET_PARAM", "/algobot/kite_api_secret")
    token_param = os.environ.get("TOKEN_PARAM", "/algobot/kite_access_token")
    try:
        api_key = os.environ.get("KITE_API_KEY") or _ssm.get_parameter(
            Name=os.environ.get("KEY_PARAM", "/algobot/kite_api_key"), WithDecryption=True)["Parameter"]["Value"]
        api_secret = _ssm.get_parameter(Name=secret_param, WithDecryption=True)["Parameter"]["Value"]
        session = _exchange(api_key, api_secret, request_token)
    except Exception as exc:  # never echo secrets; the message is from Kite or AWS
        print(f"login failed: {type(exc).__name__}: {exc}")
        return _page(502, "Login failed", "Kite did not accept the login. Tap the link in Telegram and try again.")

    value = json.dumps({
        "access_token": session["access_token"],
        "created_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "user_id": session.get("user_id"),
    })
    _ssm.put_parameter(Name=token_param, Value=value, Type="SecureString", Overwrite=True)
    print(f"token stored for user {session.get('user_id')}")
    return _page(200, "✅ Logged in", "The trading bot has today's Kite session and will start in a few seconds. "
                                      "You can close this page.")
