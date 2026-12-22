# Everything here already exists. These blocks adopt it instead of creating it again.
# After the first apply they do nothing, and can be removed.

import {
  for_each = var.control_planes
  to       = konnect_gateway_control_plane.region[each.key]
  id       = each.value.id
}

import {
  to = azuread_application.kong_api
  id = "/applications/${var.app_object_id}"
}

import {
  to = azuread_service_principal.kong_api
  id = "/servicePrincipals/${var.service_principal_object_id}"
}
