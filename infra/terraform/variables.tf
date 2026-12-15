variable "project_id" {
  description = "배포할 GCP 프로젝트 ID"
  type        = string
}

variable "region" {
  description = "Cloud Run과 Artifact Registry 리전"
  type        = string
  default     = "asia-northeast3"
}

variable "service_name" {
  description = "Cloud Run 서비스 이름"
  type        = string
  default     = "llm-edu-rag-search"
}

variable "image_digest" {
  description = "배포할 이미지 digest (sha256:...). 태그 대신 서명된 digest로만 배포한다."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "image_digest는 sha256:로 시작하는 64자리 digest여야 합니다."
  }
}

variable "ghcr_image_path" {
  description = "GHCR 안의 이미지 경로 (소유자/이름, 소문자)"
  type        = string
  default     = "chuseoyoung/llm-edu-rag"
}

variable "github_repository_id" {
  description = "GitHub 저장소 숫자 ID. 같은 이름으로 다시 만든 저장소가 권한을 이어받지 못하게 이름과 함께 확인한다."
  type        = string
}

variable "invoker_members" {
  description = "서비스를 호출할 수 있는 주체 (예: user:me@example.com). 비워 두면 아무도 호출할 수 없다."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for member in var.invoker_members : !contains(["allUsers", "allAuthenticatedUsers"], member)])
    error_message = "allUsers, allAuthenticatedUsers에는 호출 권한을 줄 수 없습니다."
  }
}

variable "max_instances" {
  description = "동시에 뜰 수 있는 최대 인스턴스 수. 비용과 자원 고갈 공격의 상한이 된다."
  type        = number
  default     = 1
}
