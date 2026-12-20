"""
generate_kite_token.py

One-shot script to:
1. Read KITE_API_KEY and KITE_API_SECRET from .env
2. Open the Kite login URL in the default browser
3. Start a temporary local HTTP server on port 8000 to capture the redirect
4. Extract request_token from the redirect URL automatically
5. Exchange request_token for KITE_ACCESS_TOKEN via kiteconnect
6. Save the access token to .env

Usage:
    python generate_kite_token.py

Requirements:
    pip install kiteconnect python-dotenv
"""

import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
from dotenv import load_dotenv

# Load .env from project root
ENV_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '.env'))
load_dotenv(ENV_PATH)

API_KEY = os.getenv('KITE_API_KEY')
API_SECRET = os.getenv('KITE_API_SECRET')

if not API_KEY or not API_SECRET:
    print("[ERROR] KITE_API_KEY and KITE_API_SECRET must be set in .env")
    sys.exit(1)

try:
    from kiteconnect import KiteConnect
except ImportError:
    print("[ERROR] kiteconnect not installed. Run: pip install kiteconnect")
    sys.exit(1)

# Storage for captured token
_captured = {}


class _CallbackHandler(BaseHTTPRequestHandler):
    """Handles the redirect callback from Kite after login."""

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if 'request_token' in params:
            _captured['request_token'] = params['request_token'][0]
            _captured['status'] = params.get('status', [''])[0]
            html = b"<html><body><h2>Login successful!</h2><p>You can close this tab and return to the terminal.</p></body></html>"
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(html)
        else:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"<html><body><h2>Missing request_token</h2></body></html>")

        # Signal server to stop
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, format, *args):
        # Suppress default access logs
        pass


def _start_server(port=8000):
    server = HTTPServer(('127.0.0.1', port), _CallbackHandler)
    server.serve_forever()
    return server


def save_token_to_env(token: str, env_path: str):
    """Write KITE_ACCESS_TOKEN into the .env file."""
    try:
        with open(env_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []

    key = 'KITE_ACCESS_TOKEN'
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + '='):
            lines[i] = f'{key}={token}\n'
            found = True
            break
    if not found:
        lines.append(f'{key}={token}\n')

    with open(env_path, 'w', encoding='utf-8') as f:
        f.writelines(lines)
    print(f"[OK] {key} saved to .env")


def main():
    kc = KiteConnect(api_key=API_KEY)
    login_url = kc.login_url()

    print("=" * 60)
    print("  Kite Access Token Generator")
    print("=" * 60)
    print(f"\n[1] Login URL:\n{login_url}\n")
    print("[2] Starting local server on http://127.0.0.1:8000 ...")
    print("[3] Opening browser automatically...\n")

    # Start server in background thread
    server_thread = threading.Thread(target=_start_server, args=(8000,), daemon=True)
    server_thread.start()

    # Open browser
    webbrowser.open(login_url)

    print("[4] Waiting for Kite login and redirect...")
    server_thread.join(timeout=120)  # Wait up to 2 minutes

    if 'request_token' not in _captured:
        print("[ERROR] Timed out waiting for request_token. Please try again.")
        sys.exit(1)

    request_token = _captured['request_token']
    print(f"[OK] request_token captured: {request_token[:8]}... (truncated for safety)")

    # Exchange for access token
    print("[5] Exchanging request_token for access_token...")
    try:
        data = kc.generate_session(request_token, api_secret=API_SECRET)
        access_token = data.get('access_token') or data.get('data', {}).get('access_token')
        if not access_token:
            print(f"[ERROR] No access_token in response: {data}")
            sys.exit(1)
    except Exception as e:
        print(f"[ERROR] Failed to generate session: {e}")
        sys.exit(1)

    print(f"[OK] access_token received: {access_token[:8]}... (truncated for safety)")

    # Save to .env
    save_token_to_env(access_token, ENV_PATH)

    print("\n" + "=" * 60)
    print("  Done! KITE_ACCESS_TOKEN has been saved to .env")
    print("  You can now place live orders.")
    print("=" * 60)


if __name__ == '__main__':
    main()

