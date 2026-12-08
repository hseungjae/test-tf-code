module "vpc" {
  source = "./vpc"
  prefix = var.prefix
  region = var.region
}

module "s3" {
  source = "./s3"
  prefix = var.prefix
}

module "sg" {
  source = "./sg"
  prefix = var.prefix
  vpc_id = module.vpc.vpc_id
}
