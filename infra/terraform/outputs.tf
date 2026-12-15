output "service_url" {
  description = "Cloud Run 서비스 주소 (IAM 인증 필요)"
  value       = google_cloud_run_v2_service.search.uri
}

output "data_bucket" {
  description = "인덱스, 원문 PDF, 모델을 올릴 버킷"
  value       = google_storage_bucket.data.name
}

output "workload_identity_provider" {
  description = "GitHub Actions의 google-github-actions/auth에 넣을 provider 이름"
  value       = google_iam_workload_identity_pool_provider.github.name
}

output "deployer_service_account" {
  description = "GitHub Actions가 빌려 쓰는 배포 계정"
  value       = google_service_account.deployer.email
}
