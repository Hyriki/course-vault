"""One-time helper: log in to Moodle through HCMUT CAS and store the mobile-app web-service token.

    pip install playwright boto3 && playwright install chromium
    python tools/get_token.py                    # saves to Secrets Manager "coursevault/moodle"
    python tools/get_token.py --print-check      # only checks the token, stores nothing

A Chromium window opens. Log in with your HCMUT account as usual. Moodle then redirects to
moodlemobile://token=<base64>; this script catches that redirect, decodes the token, checks it with
core_webservice_get_site_info and writes it straight to Secrets Manager. The token is never printed.
"""
import argparse
import base64
import json
import secrets
import sys
import urllib.parse
import urllib.request

MOODLE = "https://lms.hcmut.edu.vn"


def capture_token(moodle: str) -> str:
    from playwright.sync_api import sync_playwright

    passport = secrets.token_hex(8)
    launch = (f"{moodle}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
              f"&passport={passport}&urlscheme=moodlemobile")
    found = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page()

        def on_response(resp):
            loc = resp.headers.get("location", "")
            if loc.startswith("moodlemobile://token="):
                found["raw"] = loc.split("token=", 1)[1]

        def on_request(req):
            if req.url.startswith("moodlemobile://token="):
                found["raw"] = req.url.split("token=", 1)[1]

        page.on("response", on_response)
        page.on("request", on_request)
        page.on("framenavigated", lambda f: on_request(type("R", (), {"url": f.url})()))
        page.goto(f"{moodle}/login/index.php?authCAS=CAS")
        print("Log in in the browser window. Waiting for the dashboard...")
        page.wait_for_url(lambda u: u.startswith(moodle) and "/login/" not in u, timeout=300_000)
        try:
            page.goto(launch)
        except Exception:
            pass  # navigating to moodlemobile:// fails in the browser; the response handler already has it
        page.wait_for_timeout(1500)
        browser.close()
    if "raw" not in found:
        sys.exit("Did not see the token redirect. Is the Moodle mobile service enabled for your account?")
    decoded = base64.b64decode(urllib.parse.unquote(found["raw"])).decode()
    parts = decoded.split(":::")
    return parts[1]


def check(moodle: str, token: str) -> dict:
    data = urllib.parse.urlencode({"wstoken": token, "wsfunction": "core_webservice_get_site_info",
                                   "moodlewsrestformat": "json"}).encode()
    with urllib.request.urlopen(f"{moodle}/webservice/rest/server.php", data=data, timeout=30) as r:
        info = json.load(r)
    if "exception" in info:
        sys.exit(f"Token check failed: {info.get('errorcode')}")
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--moodle", default=MOODLE)
    ap.add_argument("--secret-id", default="coursevault/moodle")
    ap.add_argument("--region", default="ap-southeast-2")
    ap.add_argument("--print-check", action="store_true", help="check only, do not store")
    args = ap.parse_args()

    token = capture_token(args.moodle)
    info = check(args.moodle, token)
    print(f"Token works for {info.get('fullname')} (user id {info.get('userid')}) on {info.get('sitename')}.")
    if args.print_check:
        return
    import boto3
    sm = boto3.client("secretsmanager", region_name=args.region)
    value = json.dumps({"token": token, "userid": info.get("userid")})
    try:
        sm.put_secret_value(SecretId=args.secret_id, SecretString=value)
    except sm.exceptions.ResourceNotFoundException:
        sm.create_secret(Name=args.secret_id, SecretString=value)
    print(f"Stored in Secrets Manager as {args.secret_id}.")


if __name__ == "__main__":
    main()
