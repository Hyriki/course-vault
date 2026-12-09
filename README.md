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
 Secrets Manager ──► [crawler task]  one-off Fargate task                  │
 (Moodle token)          │  Moodle web-service API, diff with DynamoDB     │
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
 you ──► ALB (your IPs only) ─┬─► [web service] FastAPI, 1..2 tasks ──────┘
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
| All | Graviton (ARM64), per-task IAM roles, secrets injection, ECS Exec, Container Insights | `infra/terraform/` |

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
| `src/coursevault/` | Python package: `moodle.py` (API client), `diff.py`, `store.py` (DynamoDB), `crawler.py`, `downloader.py`, `media.py`, `stream.py`, `worker_loop.py`, `web/` |
| `tests/` | `pytest` with `moto` (no AWS needed), incl. full new / changed / removed / duplicate cycle |
| `docker/` | `Dockerfile.app` (web, crawler, downloader) and `Dockerfile.media` |
| `infra/terraform/` | Whole stack as code |
| `tools/get_token.py` | One-time Moodle login helper, stores the token in Secrets Manager |
| `tools/build-and-push.sh`, `tools/deploy.sh` | Build/push images from a Mac, roll out a tag |
| `.github/workflows/` | CI (tests, terraform validate) and Deploy (OIDC → ECR → ECS) |

## Run the tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
```

## Deploy (first time, ~30 min)

Everything goes to the AWS project's Region, **ap-southeast-2 (Sydney)**. Needs AWS CLI signed in, Docker Desktop, Terraform ≥ 1.6.

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars        # put your IP and email in it
terraform init
terraform apply -target=aws_ecr_repository.repo      # 1. image repositories first
cd ../.. && tools/build-and-push.sh                  # 2. build ARM64 images on the Mac and push
cd infra/terraform && terraform apply -var image_tag=$(git rev-parse --short HEAD)   # 3. everything else
cd ../.. && pip install playwright boto3 && playwright install chromium
python tools/get_token.py                            # 4. log in once; token goes to Secrets Manager
aws ecs run-task ...  # or open the web app and press "Scan now"
```

- Web app: `terraform output web_url`, user `me`, password:
  `aws secretsmanager get-secret-value --secret-id coursevault/app-password --query SecretString --output text`
- Confirm the SNS subscription email AWS sends you.
- CI/CD: set repository variables `AWS_DEPLOY_ROLE_ARN` (= `terraform output deploy_role_arn`) and
  `DEPLOY_ENABLED=true`. After that every push to `main` that passes CI is built and rolled out.
  When you run `terraform apply` later, pass the deployed tag: `-var image_tag=<tag>`.

## Cost and clean-up

Rough, Sydney: ALB ≈ $0.60/day, web task (0.25 vCPU ARM) ≈ $0.30/day, stream task (0.5 vCPU ARM) ≈ $0.50/day, crawler a few task-minutes per day,
downloader/media only while queues have work (Spot), S3/DynamoDB/SQS/SNS cents. **≈ $2–3/day while deployed.**
A $20/month budget alert is created.

- Pause: set `--desired-count 0` on the `web` and `stream` services (workers already idle at 0)
  and disable the schedule.
- Remove: empty the archive bucket (all versions), then `terraform destroy`.

## Responsible use

Archives only the courses of the account that logs in, at ≤ 2 API requests/second, every 6 hours. The archive is
private (bucket blocks public access, web app limited to your IPs). Course materials belong to the lecturers:
don't share the archive. The Moodle token and app password live only in Secrets Manager.
