# Getting access

You need two things to call this API: an app that we have registered, and an access token.

## 1. Ask for access

Send the API team:

- the name of your app, and who owns it
- what you will use the API for
- roughly how many requests you will make each minute

We register your app and send you these values privately:

| Value | What it is |
|---|---|
| Tenant ID | Our Microsoft Entra ID directory |
| Client ID | Your app |
| Client secret | Your app's password. Never put it in code, a browser or a chat. |
| API ID | The API you are calling |

## 2. Get a token

```bash
curl -s -X POST "https://login.microsoftonline.com/<TENANT_ID>/oauth2/v2.0/token" \
  -d grant_type=client_credentials \
  -d client_id=<CLIENT_ID> \
  --data-urlencode "client_secret=<CLIENT_SECRET>" \
  --data-urlencode "scope=api://<API_ID>/.default"
```

Copy `access_token` from the answer. It lasts about an hour. Reuse it until it is close to expiring
instead of asking for a new one on every call.

## 3. Call the API

```bash
curl https://localhost:9443/httpbin/get \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "X-Client-Name: my-app"
```

## Limits

| Tier | Requests per minute, for each app in each region |
|---|---|
| Gold | 20 |
| Silver | 5 |

New apps start in silver.

## If something goes wrong

| Status | Meaning | What to do |
|---|---|---|
| `400` | `X-Client-Name` is not valid | Use 1 to 50 letters, numbers, `-` or `_` |
| `401` | Token missing or expired | Get a new token |
| `403` | Your app is not registered | Ask us for access |
| `429` | You reached your limit | Wait for the seconds in `Retry-After` |
| `504` | The backend was too slow | A `GET` is safe to repeat. Check before repeating a `POST`. |

When you report a problem, include the `X-Correlation-ID` from the response. Do not send your token.
