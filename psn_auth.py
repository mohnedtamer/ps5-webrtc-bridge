#!/usr/bin/env python3
"""Helper script using chiaki-ng's OAuth settings to obtain PSN_OAUTH_TOKEN and PSN_ACCOUNT_ID.

For single-console local testing, paste the printed variables into .env.
For multi-console production setups, pass the redirect URL to POST /psn/link.
"""

import base64
import json
import secrets
import sys
from urllib.error import HTTPError, URLError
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
    except URLError as exc:
        raise RuntimeError(f"Network error: {exc.reason}") from exc
    except (TimeoutError, ValueError) as exc:
        raise RuntimeError(f"Invalid Sony OAuth response: {exc}") from exc


def encode_psn_account_id(raw_user_id) -> str:
    try:
        uid = int(str(raw_user_id).strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Invalid numeric user_id in Sony account info response.") from exc
    if uid < 0 or uid >= (1 << 64):
        raise RuntimeError("Sony user_id is out of 64-bit unsigned range.")
    return base64.b64encode(uid.to_bytes(8, "little")).decode("ascii")


def exchange_redirect_url(redirect_input: str) -> dict[str, str]:
    query = parse_qs(urlparse(redirect_input).query)
    code = (query.get("code") or [""])[0].strip()
    if not code:
        raise RuntimeError("'code' parameter not found in the pasted URL.")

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
    access_token = (token_data.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("access_token missing in Sony OAuth response.")

    info_req = Request(
        f"{TOKEN_URL}/{quote(access_token, safe='')}",
        method="GET",
        headers={"Authorization": auth_header},
    )
    account_info = _http_json(info_req)
    user_id = account_info.get("user_id")
    if user_id is None:
        raise RuntimeError("user_id missing in Sony account info response.")

    return {
        "access_token": access_token,
        "refresh_token": (token_data.get("refresh_token") or "").strip(),
        "psn_account_id": encode_psn_account_id(user_id),
    }


def main() -> int:
    print("\n1) Open this official Sony login URL in your browser:\n")
    print(build_authorize_url())
    print("\n2) After signing in, paste the full redirect URL from your browser address bar:")
    redirect_input = input("> ").strip()

    try:
        creds = exchange_redirect_url(redirect_input)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("\n# Add these lines to your .env file (local fallback mode):")
    print(f"PSN_OAUTH_TOKEN={creds['access_token']}")
    if creds["refresh_token"]:
        print(f"PSN_REFRESH_TOKEN={creds['refresh_token']}")
    print(f"PSN_ACCOUNT_ID={creds['psn_account_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
