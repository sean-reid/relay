output "state_bucket" {
  description = "Name of the state bucket, passed to tofu init in infra/platform."
  value       = aws_s3_bucket.state.id
}

output "region" {
  description = "Region the state bucket lives in."
  value       = var.region
}
