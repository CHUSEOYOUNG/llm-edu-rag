# 실행용 서비스 계정. 프로젝트 수준 권한은 없고 데이터 버킷 읽기만 가진다.
resource "google_service_account" "runtime" {
  account_id   = "edu-rag-runtime"
  display_name = "llm-edu-rag Cloud Run 실행 계정"
}

resource "google_storage_bucket_iam_member" "runtime_reads_data" {
  bucket = google_storage_bucket.data.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# 외부 주소는 열려 있어도 IAM 인증을 통과한 호출만 컨테이너에 닿는다.
resource "google_cloud_run_v2_service" "search" {
  name                = var.service_name
  location            = var.region
  deletion_protection = true
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account                  = google_service_account.runtime.email
    timeout                          = "60s"
    max_instance_request_concurrency = 4

    scaling {
      min_instance_count = 0
      max_instance_count = var.max_instances
    }

    containers {
      image = local.image

      ports {
        container_port = 8765
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "4Gi"
        }
        cpu_idle = true
      }

      env {
        name  = "OLLAMA_ENABLED"
        value = "0"
      }
      env {
        name  = "EDU_RAG_ALLOWED_HOSTS"
        value = local.service_host
      }

      volume_mounts {
        name       = "data"
        mount_path = "/app/data"
      }
      volume_mounts {
        name       = "models"
        mount_path = "/home/app/.cache/huggingface"
      }

      # 모델을 읽는 데 시간이 걸려서 포트가 열릴 때까지 넉넉히 기다린다.
      startup_probe {
        initial_delay_seconds = 10
        period_seconds        = 10
        timeout_seconds       = 5
        failure_threshold     = 24
        tcp_socket {
          port = 8765
        }
      }
    }

    volumes {
      name = "data"
      gcs {
        bucket        = google_storage_bucket.data.name
        read_only     = true
        mount_options = ["only-dir=data"]
      }
    }
    volumes {
      name = "models"
      gcs {
        bucket        = google_storage_bucket.data.name
        read_only     = true
        mount_options = ["only-dir=huggingface"]
      }
    }
  }

  depends_on = [
    google_project_service.enabled,
    google_storage_bucket_iam_member.runtime_reads_data,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = toset(var.invoker_members)
  name     = google_cloud_run_v2_service.search.name
  location = google_cloud_run_v2_service.search.location
  role     = "roles/run.invoker"
  member   = each.value
}
