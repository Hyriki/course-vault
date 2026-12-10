variable "region" {
  type    = string
  default = "ap-southeast-2" # the AWS project's selected Region (Sydney)
}

variable "name" {
  type    = string
  default = "coursevault"
}

variable "image_tag" {
  description = "Image tag in ECR to deploy (git short sha). Set by CI or tools/build-and-push.sh."
  type        = string
  default     = "latest"
}

variable "cpu_architecture" {
  description = "ARM64 (Graviton, ~20% cheaper) or X86_64. Must match how the images were built."
  type        = string
  default     = "ARM64"
}

variable "moodle_url" {
  type    = string
  default = "https://lms.hcmut.edu.vn"
}

variable "course_filter" {
  description = "Regex on course full name; empty archives every enrolled course."
  type        = string
  default     = ""
}

variable "max_file_bytes" {
  type    = number
  default = 5368709120 # 5 GiB
}

variable "scan_schedule" {
  type    = string
  default = "rate(6 hours)"
}

variable "max_users" {
  description = "Cost guard for open sign-up: no new accounts after this many (existing users can still sign in). 0 = no limit."
  type        = number
  default     = 50
}

variable "domain" {
  description = "Optional own domain for the app, e.g. vault.example.net. Empty = only the *.cloudfront.net address."
  type        = string
  default     = ""
}

variable "admin_user" {
  description = "CourseVault username (m<your LMS user id>, shown on the home page) that gets the per-file emails and LMS-key alerts."
  type        = string
  default     = ""
}

variable "notify_email" {
  description = "Email for new-file and alarm notifications (confirm the subscription email from AWS)."
  type        = string
  default     = ""
}

variable "downloader_max_tasks" {
  type    = number
  default = 5
}

variable "media_max_tasks" {
  type    = number
  default = 2
}

variable "media_ephemeral_gib" {
  description = "Task disk for the media processor (21-200 GiB). Lecture videos need room for source + output."
  type        = number
  default     = 60
}

variable "github_repo" {
  description = "owner/repo allowed to deploy through GitHub Actions OIDC. Empty disables the CI role."
  type        = string
  default     = "Hyriki/course-vault"
}

variable "create_github_oidc_provider" {
  description = "Set false if the account already has the token.actions.githubusercontent.com provider."
  type        = bool
  default     = true
}

variable "monthly_budget_usd" {
  type    = number
  default = 20
}

variable "stream_max_tasks" {
  type    = number
  default = 3
}

variable "delete_archive_on_destroy" {
  description = "Let terraform destroy delete the archive bucket with every file version. Set only by ./coursevault down."
  type        = bool
  default     = false
}

variable "download_concurrency" {
  description = "Files each downloader task fetches at the same time (I/O-bound, so more than 1 helps)."
  type        = number
  default     = 4
}
