# console-to-code chg-20261208-034424-f6c49e: 콘솔에서 만든 리소스 (2026-12-08T03:44:24Z)

resource "aws_security_group" "clickops_test" {
  name        = "${var.prefix}-test"
  description = "${var.prefix}-test"
  vpc_id      = var.vpc_id
}
