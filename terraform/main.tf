# Long-lived infrastructure only. Services, routes and plugins belong to decK.
terraform {
  required_version = ">= 1.7"

  required_providers {
    konnect = {
      source  = "kong/konnect"
      version = "~> 3.0"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 3.0"
    }
  }

  # State is kept in Git, so nothing secret may be managed here. See README.
  backend "local" {
    path = "terraform.tfstate"
  }
}

provider "konnect" {
  personal_access_token = var.konnect_token
  server_url            = "https://us.api.konghq.com"
}

# Signs in with your Azure CLI session (az login)
provider "azuread" {
  tenant_id = var.tenant_id
}

# --- Konnect control planes, one per region ---

resource "konnect_gateway_control_plane" "region" {
  for_each = var.control_planes

  name = each.value.name

  lifecycle {
    prevent_destroy = true
  }
}

# --- Entra ID application for the API ---

resource "azuread_application" "kong_api" {
  display_name     = "kong-api"
  sign_in_audience = "AzureADMyOrg"
  identifier_uris  = ["api://${var.app_id}"]

  api {
    # v2 tokens carry the issuer that Kong checks
    requested_access_token_version = 2
  }

  lifecycle {
    prevent_destroy = true
    # Client secrets are created with the Azure CLI and must never reach the state
    ignore_changes = [password]
  }
}

resource "azuread_service_principal" "kong_api" {
  client_id = azuread_application.kong_api.client_id

  lifecycle {
    prevent_destroy = true
  }
}
