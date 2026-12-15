# 검색 인덱스, 원문 PDF, 임베딩 모델 가중치. 컨테이너에는 읽기 전용으로 붙인다.
resource "google_storage_bucket" "data" {
  name                        = "${var.project_id}-edu-rag-data"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  logging {
    log_bucket = google_storage_bucket.access_logs.name
  }

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket" "access_logs" {
  # checkov:skip=CKV_GCP_62: 접근 로그를 받는 버킷 자신의 접근 로그는 남기지 않는다.
  name                        = "${var.project_id}-edu-rag-access-logs"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled]
}
