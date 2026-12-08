module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.9"

  name = "${var.prefix}-vpc"
  cidr = "10.0.0.0/16"

  azs            = ["${var.region}a", "${var.region}b", "${var.region}c"]
  public_subnets = ["10.0.101.0/24", "10.0.102.0/24", "10.0.103.0/24"]

  public_subnet_names = ["${var.prefix}-subnet-pub-a", "${var.prefix}-subnet-pub-b", "${var.prefix}-subnet-pub-c"]

  tags = {
    Terraform = "true"
  }
  public_route_table_tags = {
    Name = "${var.prefix}-pub-rt"
  }
  igw_tags = {
    Name = "${var.prefix}-igw"
  }
}
