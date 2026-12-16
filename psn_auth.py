#!/usr/bin/env python3
"""Helper script using chiaki-ng's OAuth settings to obtain PSN_OAUTH_TOKEN and PSN_ACCOUNT_ID."""

import base64
import json
import secrets
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

CLIENT_ID = "ba495a24-818c-472b-b12d-ff231c1b5745"
CLIENT_SECRET = "mvaiZkRsAsI1IBkY"
REDIRECT_URI = "https://remoteplay.dl.playstation.net/remoteplay/redirect"
SCOPE = (
    "psn:clientapp "
    "referenceDataService:countryConfig.read "
    "pushNotification:webSocket.desktop.connect "
    "sessionManager:remotePlaySession.system.update"
)
AUTHORIZE_BASE_URL = (
    "https://auth.api.sonyentertainmentnetwork.com/2.0/oauth/authorize"
    f"?service_entity=urn:service-entity:psn"
    f"&response_type=code"
    f"&client_id={CLIENT_ID}"
    f"&redirect_uri={REDIRECT_URI}"
    f"&scope={quote(SCOPE)}"
    f"&request_locale=en_US"
    f"&ui=pr"
    f"&service_logo=ps"
    f"&layout_type=popup"
    f"&smcid=remoteplay"
    f"&prompt=always"
    f"&PlatformPrivacyWs1=minimal"
)
TOKEN_URL = "https://auth.api.sonyentertainmentnetwork.com/2.0/oauth/token"


def generate_psn_duid() -> str:
    return "0000000700410080" + secrets.token_hex(16)


def build_authorize_url() -> str:
    return f"{AUTHORIZE_BASE_URL}&duid={generate_psn_duid()}"


AUTHORIZE_URL = build_authorize_url()


def _basic_auth_header() -> str:
    raw = f"{CLIENT_ID}:{CLIENT_SECRET}".encode("ascii")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _http_json(req: Request) -> dict:
    try:
        with urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def main() -> int:
    print("\n1) Open this official Sony login URL in your browser:\n")
    print(build_authorize_url())
    print("\n2) After signing in, paste the full redirect URL from your browser address bar:")
    redirect_input = input("> ").strip()

    query = parse_qs(urlparse(redirect_input).query)
    code = (query.get("code") or [""])[0].strip()
    if not code:
        print("Error: 'code' parameter not found in the pasted URL.", file=sys.stderr)
        return 1

    auth_header = _basic_auth_header()
    form = urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "scope": SCOPE,
            "redirect_uri": REDIRECT_URI,
        }
    ).encode("ascii")

    token_req = Request(
        TOKEN_URL,
        data=form,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    token_data = _http_json(token_req)
    access_token = token_data.get("access_token", "").strip()
    if not access_token:
        print("Error: access_token missing in Sony OAuth response.", file=sys.stderr)
        return 1

    info_req = Request(
        f"{TOKEN_URL}/{quote(access_token)}",
        method="GET",
        headers={"Authorization": auth_header},
    )
    account_info = _http_json(info_req)
    user_id = account_info.get("user_id")
    if user_id is None:
        print("Error: user_id missing in Sony account info response.", file=sys.stderr)
        return 1

    psn_account_id = base64.b64encode(int(user_id).to_bytes(8, "little")).decode("ascii")

    print("\n# Add these lines to your .env file:")
    print(f"PSN_OAUTH_TOKEN={access_token}")
    if token_data.get("refresh_token"):
        print(f"PSN_REFRESH_TOKEN={token_data['refresh_token']}")
    print(f"PSN_ACCOUNT_ID={psn_account_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
