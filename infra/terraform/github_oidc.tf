# GitHub Actions가 서비스 계정 키 없이 짧게 쓰는 토큰으로 배포하도록 한다.
resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github-actions"
  display_name              = "GitHub Actions"

  depends_on = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC"

  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository"    = "assertion.repository"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.ref"           = "assertion.ref"
    "attribute.workflow_ref"  = "assertion.job_workflow_ref"
  }

  # 이 저장소(숫자 ID까지 일치)의 main 브랜치에서 실행된 워크플로 토큰만 받는다.
  # 신뢰 조건은 리뷰할 때 한눈에 보이도록 변수로 빼지 않고 그대로 적는다.
  attribute_condition = "assertion.sub == 'repo:CHUSEOYOUNG/llm-edu-rag:ref:refs/heads/main' && assertion.repository_id == '${var.github_repository_id}'"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

# 배포 계정. 이 서비스 하나의 개정판만 바꿀 수 있고 실행 계정으로만 배포할 수 있다.
resource "google_service_account" "deployer" {
  account_id   = "edu-rag-deployer"
  display_name = "llm-edu-rag GitHub Actions 배포 계정"
}

resource "google_service_account_iam_member" "github_impersonates_deployer" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository_id/${var.github_repository_id}"
}

resource "google_cloud_run_v2_service_iam_member" "deployer_updates_service" {
  name     = google_cloud_run_v2_service.search.name
  location = google_cloud_run_v2_service.search.location
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_service_account_iam_member" "deployer_uses_runtime" {
  service_account_id = google_service_account.runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer.email}"
}
