terraform {
  required_version = ">= 1.6"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 5.80" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
  # Local state by default. For a team, move it to S3:
  # backend "s3" { bucket = "<state-bucket>" key = "coursevault.tfstate" region = "ap-southeast-2" }
}

provider "aws" {
  region = var.region
  default_tags { tags = { Project = "coursevault" } }
}

data "aws_caller_identity" "me" {}
