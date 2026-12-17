#!/usr/bin/env python3
"""Get a user token from the XSUAA instance (authorization code flow) for testing.

Use the values from the XSUAA service key (cf create-service-key / cf env):

    export XSUAA_URL=... XSUAA_CLIENT_ID=... XSUAA_CLIENT_SECRET=...
    python scripts/xsuaa_login.py            # local browser, callback on :8765
    python scripts/xsuaa_login.py --manual   # SAP Business Application Studio / remote shell

--manual prints the login URL. After logging in the browser is redirected to
http://localhost:8765/callback?code=... and shows an error page: copy the
complete address from the address bar and paste it here.

Prints the access token and checks the two claims that decide whether
principal propagation works: user_name (must equal the Datasphere user's
e-mail) and the SAML group 'sac'.
"""
import argparse
import base64
import json
import os
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

REDIRECT = "http://localhost:8765/callback"


def claims(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manual", action="store_true")
    args = ap.parse_args()
    try:
        url = os.environ["XSUAA_URL"].rstrip("/")
        cid, secret = os.environ["XSUAA_CLIENT_ID"], os.environ["XSUAA_CLIENT_SECRET"]
    except KeyError as e:
        sys.exit(f"Set {e.args[0]} (value from the XSUAA service key).")

    login = f"{url}/oauth/authorize?" + urllib.parse.urlencode(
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
    with urllib.request.urlopen(urllib.request.Request(f"{url}/oauth/token", data=data)) as r:
        token = json.loads(r.read())["access_token"]

    c = claims(token)
    groups = c.get("xs.system.attributes", {}).get("xs.saml.groups", [])
    print(f"user_name: {c.get('user_name')}  (must equal the e-mail in Datasphere)")
    print(f"SAML groups: {groups}  ({'OK' if 'sac' in groups else 'MISSING sac -> blog step 4'})")
    print("\nAccess token:\n" + token)


if __name__ == "__main__":
    main()
