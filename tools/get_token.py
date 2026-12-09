"""Helper: log in to BK-LMS through HCMUT CAS and get your mobile-app web-service key.

    pip install playwright boto3 && playwright install chromium
    python tools/get_token.py --print            # prints the key: paste it on CourseVault's "LMS link" page
    python tools/get_token.py --user alice       # (deployer) stores it straight in Secrets Manager
                                                 #   as coursevault/users/alice
    python tools/get_token.py --check            # only checks that it works

A Chromium window opens. Log in with your HCMUT account as usual. Moodle then redirects to
moodlemobile://token=<base64>; this script catches that redirect, decodes the key and checks it with
core_webservice_get_site_info. Your password only ever goes to the HCMUT login page.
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
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--print", action="store_true", help="print the key so you can paste it in the web app")
    mode.add_argument("--user", help="CourseVault username: store the key in Secrets Manager for that account")
    mode.add_argument("--check", action="store_true", help="check only, print and store nothing")
    ap.add_argument("--secret-prefix", default="coursevault/users/")
    ap.add_argument("--table", default="coursevault")
    ap.add_argument("--region", default="ap-southeast-2")
    args = ap.parse_args()

    token = capture_token(args.moodle)
    info = check(args.moodle, token)
    print(f"Key works for {info.get('fullname')} (user id {info.get('userid')}) on {info.get('sitename')}.")
    if args.check:
        return
    if args.print:
        print("\nYour BK-LMS key (treat it like a password; paste it on CourseVault's LMS link page):\n")
        print(token)
        return
    import boto3
    secret_id = args.secret_prefix + args.user
    sm = boto3.client("secretsmanager", region_name=args.region)
    value = json.dumps({"token": token, "userid": info.get("userid")})
    try:
        sm.put_secret_value(SecretId=secret_id, SecretString=value)
    except sm.exceptions.ResourceNotFoundException:
        sm.create_secret(Name=secret_id, SecretString=value)
    import time
    boto3.resource("dynamodb", region_name=args.region).Table(args.table).update_item(
        Key={"pk": f"ACCOUNT#{args.user}", "sk": "PROFILE"},
        UpdateExpression="SET moodle_userid=:u, moodle_name=:n, linked_at=:t REMOVE token_invalid",
        ConditionExpression="attribute_exists(pk)",
        ExpressionAttributeValues={":u": int(info["userid"]), ":n": info.get("fullname", ""),
                                   ":t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    print(f"Stored in Secrets Manager as {secret_id} and linked to CourseVault user {args.user}. Press Scan now.")


if __name__ == "__main__":
    main()
