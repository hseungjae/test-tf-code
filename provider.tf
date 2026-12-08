terraform {
  backend "s3" {
    bucket       = "clickops-s3-backend"
    key          = "test-tf-code/terraform.tfstate"
    region       = "ap-northeast-2"
    use_lockfile = true
  }
}

provider "aws" {
  region  = var.region
  profile = var.awscli_profile
}
