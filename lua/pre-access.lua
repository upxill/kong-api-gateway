local name = kong.request.get_header("X-Client-Name") or "unknown"
if #name > 50 or not name:match("^[%w_-]+$") then
  return kong.response.exit(400, {
    message = "X-Client-Name must be 1-50 letters, numbers, - or _"
  })
end
kong.service.request.set_header("X-Client-Name", name)
