# CourseVault

A personal archive of my HCMUT Moodle courses ([lms.hcmut.edu.vn](https://lms.hcmut.edu.vn)), built entirely on
**AWS ECS Fargate**. It scans every course I'm enrolled in, downloads every file the lecturers upload, keeps
**every version** (including files that were later replaced or deleted), turns lecture videos into small previews,
makes PDFs searchable, **streams lecture videos with resume**, and emails me when something new appears.

Cloud Computing (CO3141) mini-project, HCMUT, semester 1 2026–2027. Seminar topic: AWS Fargate.

## Architecture

```
 EventBridge Scheduler (6 h) ─┐        ┌──────────── "Scan now" ───────────┐
                              ▼        ▼                                   │
 Secrets Manager ──► [crawler task]  one-off Fargate task, one user at a time │
 (each user's LMS key)   │  Moodle web-service API, diff with DynamoDB     │
                         ▼                                                 │
                 SQS download (+DLQ)                                       │
                         ▼                                                 │
        [downloader service] Fargate Spot, 0..5 on queue depth ──► S3 archive (versioned)
                         │                                  └────► DynamoDB (files, versions, scans)
                         ▼                                  └────► SNS email "new file in ..."
                 SQS process (+DLQ)                                        │
                         ▼                                                 │
        [media service] Fargate Spot, 0..2, 60 GiB disk: ffmpeg 480p preview + thumbnail, PDF text
                                                                           │
 users ─HTTPS─► CloudFront ──► ALB (CloudFront only) ─┬─► [web service] FastAPI: sign-up, login, LMS link ─┘
                                                      └─► /stream/* ► [stream service] 1..3 tasks: HLS + byte ranges from S3, watch progress
 all tasks ──► CloudWatch Logs (JSON) ──► dashboard, alarms (DLQ, token expired, 5xx), budget
```

| Component | Fargate feature it demonstrates | Code |
|---|---|---|
| Web app | Service behind ALB, health checks, rolling deploy + circuit breaker, target-tracking autoscaling | `src/coursevault/web/` |
| Crawler | Scheduled and on-demand `RunTask` (EventBridge Scheduler, `ecs:RunTask` from the web app) | `src/coursevault/crawler.py` |
| Downloader | Queue-driven service scaling 0→N, **Fargate Spot**, SIGTERM handling, task scale-in protection, visibility heartbeat | `src/coursevault/downloader.py`, `worker_loop.py` |
| Media processor | Heavy image (ffmpeg, poppler), **large ephemeral storage**, jobs longer than Lambda's 15 min; makes 480p MP4 + HLS segments | `src/coursevault/media.py` |
| Stream service | Second ALB-routed service (path `/stream/*`), long-lived connections, autoscaling on requests and CPU, longer deregistration delay for viewers | `src/coursevault/stream.py` |
| Accounts | Invite-only sign-up, scrypt passwords, signed session cookie shared by web and stream, per-user LMS key in Secrets Manager, per-user data namespace | `src/coursevault/accounts.py`, `web/auth.py` |
| All | Graviton (ARM64), per-task IAM roles, secrets injection, ECS Exec, Container Insights, HTTPS via CloudFront | `infra/terraform/` |

Idempotency: a file's identity is `course:module:path/name`; a version is `timemodified + sha256`. The version
row is written with a conditional put, so a duplicate SQS delivery never creates a second version, and identical
bytes re-uploaded by a lecturer are not stored twice. S3 bucket versioning keeps every replaced copy.

## Video streaming: why a Fargate service and not Lambda

A recorded lecture is hundreds of MB to several GB and is watched for an hour or more, with seeking.
The stream service serves HLS (6-second segments made by the media processor) and HTTP range requests
(206 Partial Content) straight from S3 in 256 KB chunks, so memory stays flat whatever the file size,
and it records the playback position for "continue watching".

| Option | Limit that matters for video |
|---|---|
| Lambda behind the ALB | Response capped at 1 MB |
| Lambda function URL, buffered | Response capped at 6 MB |
| Lambda response streaming | 200 MB per response, throttled to 2 MB/s after the first 6 MB, 15 min per invocation |
| **Fargate service (this repo)** | No response size or duration cap; scales on ALB requests per target and CPU |

The cheapest alternative is a short-lived S3 presigned URL straight to the browser (or CloudFront in front of S3).
The stream service is chosen because it keeps the bucket private behind one login, adds watch progress,
logs every view in one place, and is the comparison point for the seminar. It costs one small always-on task
(0.5 vCPU, 1 GB ARM), about $0.50/day in Sydney.

## Repository layout

| Path | What |
|---|---|
| `src/coursevault/` | Python package: `moodle.py` (API client), `diff.py`, `store.py` (DynamoDB), `crawler.py`, `downloader.py`, `media.py`, `stream.py`, `worker_loop.py`, `accounts.py`, `web/` |
| `tests/` | `pytest` with `moto` (no AWS needed), incl. full new / changed / removed / duplicate cycle |
| `docker/` | `Dockerfile.app` (web, crawler, downloader) and `Dockerfile.media` |
| `infra/terraform/` | Whole stack as code |
| `tools/get_token.py` | BK-LMS login helper: prints your key (`--print`) or stores it for a user (`--user`) |
| `tools/invite.py` | Creates sign-up invite codes |
| `tools/build-and-push.sh`, `tools/deploy.sh` | Build/push images from a Mac, roll out a tag |
| `.github/workflows/` | CI (tests, terraform validate) and Deploy (OIDC → ECR → ECS) |

## How to run it

### 0. What you need (once)
- macOS with **Docker Desktop**, **AWS CLI v2**, **Terraform ≥ 1.6**, **Python 3.12**
- AWS CLI signed in to the project: `aws login --region ap-southeast-2` (check: `aws sts get-caller-identity`)
- Your HCMUT account (to link your own archive)

```bash
git clone https://github.com/Hyriki/course-vault && cd course-vault
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
```

### 1. Run the tests (no AWS needed)
```bash
python -m pytest -q          # 16 tests; the media test also needs `brew install ffmpeg`
```

### 2. Deploy to AWS (first time, ~30 min)
```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars     # set admin_user (the username you will sign up with) and your email
terraform init
terraform apply -target=aws_ecr_repository.repo  # a) image repositories first
cd ../..
tools/build-and-push.sh                          # b) build ARM64 images on the Mac, push to ECR (tag = git commit)
cd infra/terraform
terraform apply -var image_tag=$(git rev-parse --short HEAD)   # c) everything else
cd ../..
```
Confirm the "AWS Notification - Subscription Confirmation" email.

### 3. Invite people (you included)
Nobody can sign up without an invite code. Make one per person (or one with several uses for your team):
```bash
python tools/invite.py --url $(terraform -chdir=infra/terraform output -raw web_url)            # 1 use
python tools/invite.py --uses 5 --note team --url $(terraform -chdir=infra/terraform output -raw web_url)
```
Send each person their sign-up link (`https://<id>.cloudfront.net/signup?invite=...`).

### 4. Use it (every user does this)
1. Open the sign-up link, choose a username and a **new** password (never the HCMUT password).
2. **Link your BK-LMS account** on the page that follows. The page explains it step by step: log in to
   lms.hcmut.edu.vn, open the browser console, click the link on the page, copy the `moodlemobile://token=...`
   address from the console error, paste it. CourseVault checks it with the LMS and stores it in Secrets Manager
   as `coursevault/users/<username>`. Alternatives: `python tools/get_token.py --print` prints the key to paste;
   the deployer can also run `python tools/get_token.py --user <username>` to store it directly.
3. Press **Scan now** (at most once per 10 minutes per user). The 6-hourly schedule scans every linked user.

Each user sees only their own courses, files, versions, videos and watch progress: DynamoDB keys are prefixed
`U#<username>#`, S3 objects live under `users/<username>/`, and the web and stream services check the logged-in
user on every request. **Unlink** on the LMS link page deletes the stored key.

Watch it work in the CloudWatch dashboard (`terraform output dashboard`): the download queue fills, downloader
tasks scale up, files appear.

Without the web app, scan one user from the terminal:
```bash
aws ecs run-task --cluster coursevault --launch-type FARGATE --task-definition coursevault-crawler \
  --overrides '{"containerOverrides":[{"name":"crawler","environment":[{"name":"SCAN_USER","value":"<username>"}]}]}' \
  --network-configuration "awsvpcConfiguration={subnets=[$(aws ec2 describe-subnets --filters Name=default-for-az,Values=true \
  --query 'Subnets[0].SubnetId' --output text)],securityGroups=[$(aws ec2 describe-security-groups --group-names coursevault-workers \
  --query 'SecurityGroups[0].GroupId' --output text)],assignPublicIp=ENABLED}"
```

### 5. Run pieces on your laptop against the deployed AWS resources (for development)
```bash
export AWS_REGION=ap-southeast-2 PYTHONPATH=src TABLE_NAME=coursevault
export ARCHIVE_BUCKET=$(terraform -chdir=infra/terraform output -raw archive_bucket)
export DOWNLOAD_QUEUE_URL=$(aws sqs get-queue-url --queue-name coursevault-download --query QueueUrl --output text)
export PROCESS_QUEUE_URL=$(aws sqs get-queue-url --queue-name coursevault-process --query QueueUrl --output text)
export COURSEVAULT_DEV=1 COOKIE_SECURE=0          # dev session secret, cookies over plain http

python tools/invite.py                           # then sign up at http://localhost:8080/signup
SCAN_USER=<username> python -m coursevault.crawler   # one scan for that user (key from Secrets Manager)
python -m coursevault.downloader                 # worker loop, Ctrl+C to stop
uvicorn coursevault.web.app:app --port 8080      # web app on http://localhost:8080
uvicorn coursevault.stream:app --port 8081       # stream service (in AWS the ALB serves both on one address)
```

### 6. Deploy changes
- Automatic: set repository variables `AWS_DEPLOY_ROLE_ARN` (= `terraform output deploy_role_arn`) and
  `DEPLOY_ENABLED=true`. Every push to `main` that passes CI is built and rolled out.
- Manual: `tools/build-and-push.sh && tools/deploy.sh $(git rev-parse --short HEAD)`.
- When you run `terraform apply` later, pass the deployed tag: `-var image_tag=<tag>`.

## Cost and clean-up

Rough, Sydney: ALB ≈ $0.60/day, CloudFront free tier (1 TB/month out), web task (0.25 vCPU ARM) ≈ $0.30/day, stream task (0.5 vCPU ARM) ≈ $0.50/day, crawler a few task-minutes per day,
downloader/media only while queues have work (Spot), S3/DynamoDB/SQS/SNS cents. **≈ $2–3/day while deployed.**
A $20/month budget alert is created.

- Pause: set `--desired-count 0` on the `web` and `stream` services (workers already idle at 0)
  and disable the schedule.
- Remove: empty the archive bucket (all versions), then `terraform destroy`.

## Responsible use

Each user archives only their own enrolled courses with their own LMS key; nobody sees anyone else's archive.
Scans run one user at a time at ≤ 2 API requests/second, every 6 hours, and "Scan now" is limited to once per
10 minutes per user. Sign-up is invite-only. The app is HTTPS-only through CloudFront; the ALB refuses anything
that does not come from CloudFront with the secret origin header. LMS keys live only in Secrets Manager (one secret
per user, deleted on unlink); passwords are scrypt-hashed. Course materials belong to the lecturers: don't share
files outside the course. Holding other students' LMS keys is a responsibility: invite only people you know,
and check the school's rules before opening it wider.
