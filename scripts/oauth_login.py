#!/usr/bin/env python3
"""Get a user token via OAuth authorization code flow, for testing the MCP server.

Datasphere ("Interactive Usage" client; values from System > Administration > App Integration):

    export OAUTH_CLIENT_ID=... OAUTH_CLIENT_SECRET=...
    export OAUTH_AUTHORIZE_URL=<Authorization URL> OAUTH_TOKEN_URL=<Token URL>

XSUAA (principal propagation variant; values from the service key):

    export XSUAA_URL=... XSUAA_CLIENT_ID=... XSUAA_CLIENT_SECRET=...

Then:

    python scripts/oauth_login.py            # local browser, callback on :8765
    python scripts/oauth_login.py --manual   # SAP Business Application Studio / remote shell

The redirect URI (default http://localhost:8765/callback, override with REDIRECT_URI)
must be registered at the OAuth client. With --manual the login URL is printed; after
logging in the browser is redirected to the callback and shows an error page: copy
the complete address from the address bar and paste it here.

Prints the access token and the claims that matter (user, scope, SAML groups).
"""
import argparse
import base64
import json
import os
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

REDIRECT = os.getenv("REDIRECT_URI", "http://localhost:8765/callback")


def claims(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manual", action="store_true")
    args = ap.parse_args()
    cid = os.getenv("OAUTH_CLIENT_ID") or os.getenv("XSUAA_CLIENT_ID")
    secret = os.getenv("OAUTH_CLIENT_SECRET") or os.getenv("XSUAA_CLIENT_SECRET")
    xsuaa = (os.getenv("XSUAA_URL") or "").rstrip("/")
    authorize = os.getenv("OAUTH_AUTHORIZE_URL") or (xsuaa and xsuaa + "/oauth/authorize")
    token_url = os.getenv("OAUTH_TOKEN_URL") or (xsuaa and xsuaa + "/oauth/token")
    if not (cid and secret and authorize and token_url):
        sys.exit("Set OAUTH_CLIENT_ID/_SECRET/_AUTHORIZE_URL/_TOKEN_URL (Datasphere) "
                 "or XSUAA_URL/_CLIENT_ID/_CLIENT_SECRET (XSUAA); see the docstring.")

    login = authorize + ("&" if "?" in authorize else "?") + urllib.parse.urlencode(
        {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT})
    print("Open this URL and log in:\n\n" + login + "\n")

    if args.manual:
        pasted = input("Paste the full redirected address: ").strip()
        code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)["code"][0]
    else:
        box = {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                box["code"] = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query).get("code", [None])[0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Login complete. You can close this tab.")

            def log_message(self, *a):
                pass

        HTTPServer(("127.0.0.1", 8765), H).handle_request()
        code = box.get("code")
        if not code:
            sys.exit("No authorization code received.")

    # client_secret_post: client ids contain '!' and '|', which break in HTTP Basic.
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": cid, "client_secret": secret}).encode()
    with urllib.request.urlopen(urllib.request.Request(token_url, data=data)) as r:
        token = json.loads(r.read())["access_token"]

    c = claims(token)
    print(f"user: {c.get('user_name') or c.get('email') or c.get('sub')}")
    print(f"scope: {c.get('scope')}  (Datasphere: more than openid/uaa.user means permissions were granted)")
    groups = c.get("xs.system.attributes", {}).get("xs.saml.groups")
    if groups is not None:
        print(f"SAML groups: {groups}  ({'OK' if 'sac' in groups else 'MISSING sac'})")
    print("\nAccess token:\n" + token)


if __name__ == "__main__":
    main()
