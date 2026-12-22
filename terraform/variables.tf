variable "konnect_token" {
  description = "Konnect access token. tf.sh passes it from DECK_KONNECT_TOKEN."
  type        = string
  sensitive   = true
}

# The rest are identifiers, not secrets. find-ids.sh writes them to ids.auto.tfvars.

variable "control_planes" {
  description = "Konnect control plane name and ID for each region"
  type        = map(object({ name = string, id = string }))
}

variable "tenant_id" {
  type = string
}

variable "app_id" {
  description = "Entra application (client) ID"
  type        = string
}

variable "app_object_id" {
  type = string
}

variable "service_principal_object_id" {
  type = string
}
