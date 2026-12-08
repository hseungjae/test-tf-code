module "vpc" {
  source = "./vpc"
  prefix = var.prefix
  region = var.region
}

module "s3" {
  source = "./s3"
  prefix = var.prefix
}