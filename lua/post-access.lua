-- The token is already verified, so do not pass it to the backend
kong.service.request.clear_header("Authorization")

-- Add the request body (first 2,000 characters) to the log entry
local body = kong.request.get_raw_body()
if body and #body > 0 then
  kong.log.set_serialize_value("request.body", body:sub(1, 2000))
end
