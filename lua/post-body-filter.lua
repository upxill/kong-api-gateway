-- Add the response body (first 2,000 characters) to the log entry
local body = kong.response.get_raw_body()
if body and #body > 0 then
  kong.log.set_serialize_value("response.body", body:sub(1, 2000))
end
