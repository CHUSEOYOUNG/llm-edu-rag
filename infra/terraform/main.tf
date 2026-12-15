data "google_project" "current" {}

locals {
  # Cloud Run 기본 주소는 서비스 이름, 프로젝트 번호, 리전으로 정해진다.
  service_host = "${var.service_name}-${data.google_project.current.number}.${var.region}.run.app"
  image        = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.ghcr.repository_id}/${var.ghcr_image_path}@${var.image_digest}"
  services = toset([
    "artifactregistry.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
    "sts.googleapis.com",
  ])
}

resource "google_project_service" "enabled" {
  for_each           = local.services
  service            = each.value
  disable_on_destroy = false
}

# GHCR 이미지를 그대로 쓰되, Cloud Run은 같은 프로젝트의 Artifact Registry를 거쳐 받는다.
resource "google_artifact_registry_repository" "ghcr" {
  # checkov:skip=CKV_GCP_84: 공개 이미지의 읽기 전용 캐시라 고객 관리 키를 쓰지 않고 Google 관리 암호화를 쓴다.
  location      = var.region
  repository_id = "ghcr-remote"
  description   = "ghcr.io 원격 저장소 (읽기 전용 캐시)"
  format        = "DOCKER"
  mode          = "REMOTE_REPOSITORY"

  remote_repository_config {
    description = "GitHub Container Registry"
    docker_repository {
      custom_repository {
        uri = "https://ghcr.io"
      }
    }
  }

  depends_on = [google_project_service.enabled]
}
