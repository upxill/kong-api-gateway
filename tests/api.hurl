# Calls every endpoint and checks its HTTP status code.
# To add one: write the method and address, then "HTTP" and the status code you expect.

# ---------- Get a token from Entra ID ----------
# Sent as plain text, not as a [Form]: Hurl would encode a form, and then not hide the secret.

POST https://login.microsoftonline.com/d2b71c13-af02-4110-8fba-7459cec3dd52/oauth2/v2.0/token
Content-Type: application/x-www-form-urlencoded
[Options]
insecure: false
`grant_type=client_credentials&client_id=f23750c7-ecd1-4ab7-b9cd-18b340dd67eb&scope=api://f23750c7-ecd1-4ab7-b9cd-18b340dd67eb/.default&client_secret={{client_secret}}`
HTTP 200
[Captures]
token: jsonpath "$.access_token" redact

# ---------- Open endpoints ----------

GET {{base}}/health
HTTP 200

GET {{base}}/demo
HTTP 200

# ---------- Without a token: refused ----------

GET {{base}}/httpbin
HTTP 401

GET {{base}}/httpbin/get
HTTP 401

GET {{base}}/httpbin/headers
HTTP 401

GET {{base}}/httpbin/anything
HTTP 401

GET {{base}}/httpbin/uuid
HTTP 401

GET {{base}}/httpbin/status/200
HTTP 401

GET {{base}}/httpbin/delay/1
HTTP 401

GET {{base}}/cached
HTTP 401

GET {{base}}/cached/delay/2
HTTP 401

POST {{base}}/httpbin/post
HTTP 401

PUT {{base}}/httpbin/put
HTTP 401

PATCH {{base}}/httpbin/patch
HTTP 401

DELETE {{base}}/httpbin/delete
HTTP 401

# ---------- With a token: accepted ----------

GET {{base}}/httpbin
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/get
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/headers
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/anything
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/uuid
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/status/200
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/httpbin/delay/1
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/cached
Authorization: Bearer {{token}}
HTTP 200

GET {{base}}/cached/delay/2
Authorization: Bearer {{token}}
HTTP 200
