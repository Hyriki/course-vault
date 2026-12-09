"""Create an invite code for CourseVault sign-up (run by whoever deployed it).

    python tools/invite.py                 # one-use code
    python tools/invite.py --uses 5 --note "team"
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import boto3  # noqa: E402

from coursevault.accounts import Accounts  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uses", type=int, default=1)
    ap.add_argument("--note", default="")
    ap.add_argument("--table", default="coursevault")
    ap.add_argument("--region", default="ap-southeast-2")
    ap.add_argument("--url", default=os.environ.get("COURSEVAULT_URL", ""), help="app URL, to print a sign-up link")
    args = ap.parse_args()
    code = Accounts(args.table, boto3.resource("dynamodb", region_name=args.region)).create_invite(args.uses, args.note)
    print(f"Invite code: {code}  ({args.uses} use{'s' if args.uses != 1 else ''})")
    if args.url:
        print(f"Sign-up link: {args.url.rstrip('/')}/signup?invite={code}")


if __name__ == "__main__":
    main()
