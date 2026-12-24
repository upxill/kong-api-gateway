# Kong API Gateway: Konnect control plane, self-managed data planes

Reference implementation of a Kong Gateway 3.16 hybrid deployment. Konnect hosts the
control planes, one per region. Two self-managed data planes run on separate Minikube clusters
that stand in for the regions, behind an HAProxy load balancer. Microsoft Entra ID issues the
tokens. Kong validates them, maps each calling app to a consumer, and applies rules by tier.

Everything is declarative. decK applies the gateway configuration, GitHub Actions checks it and
deploys it one region at a time, and Terraform manages the control planes and the Entra ID app.

**Scope:** local proof of concept on macOS. It demonstrates behaviour, not production
availability: everything shares one laptop. See [Production target](#10-production-target).

**Contents:**
[1 Architecture](#1-architecture) ·
[2 Request lifecycle](#2-request-lifecycle) ·
[3 Repository](#3-repository) ·
[4 Build](#4-build-from-scratch) ·
[5 Delivery](#5-delivery) ·
[6 Plugins](#6-plugin-reference) ·
[7 Verification](#7-verification) ·
[8 Operations](#8-operations) ·
[9 Decisions and gaps](#9-design-decisions-and-known-gaps) ·
[10 Production](#10-production-target)

---

## 1. Architecture

![Kong API gateway: a client gets a token from Entra ID and calls HAProxy, which balances across the east and west Kong data planes. Both take configuration from Konnect and proxy to httpbin.](docs/architecture.svg)

| Component | Role | Production equivalent |
|---|---|---|
| Konnect | Configuration, telemetry, node inventory. Not in the request path. | Same |
| Kong data plane | TLS termination, authentication, policy, proxying, logging | Kong on AKS, one cluster per region |
| HAProxy | Health checks, round robin, failover | Azure Front Door |
| Entra ID | Token issuer (OAuth 2.0 client credentials) | Same |
| httpbin | Sample upstream | Your APIs |

Properties that matter to the design:

- **Data planes are stateless.** JWTs are validated locally against Entra's published
  signing keys, so there is no shared session and any node can serve any request.
- **The control plane is not a runtime dependency.** Running nodes keep serving from their
  cached configuration if Konnect is unreachable. New nodes start without a cache; see
  [Production target](#10-production-target).
- **Each region has its own control plane.** Both are built from one template, but a change
  reaches one region at a time, so a bad change can be caught before it reaches the other.

### Endpoints

| Address | Target | Notes |
|---|---|---|
| `https://localhost:9443` | Both regions, through HAProxy | Default. Self-signed certificate. |
| `http://localhost:9080` | Both regions, through HAProxy | Plain HTTP, loopback only |
| `http://localhost:9404` | HAProxy status page | Loopback only |
| `https://localhost:8443` | East only | Needs `kubectl port-forward` |
| `https://localhost:8444` | West only | Needs `kubectl port-forward` |

### Identifiers

| Item | Value |
|---|---|
| East control plane | `kong-dp-east`, ID `5f7647ba-7fe6-453f-98f1-93e1909dfd42` |
| West control plane | `kong-dp-west`, ID `764865d4-8493-4319-9870-ec6310045f42` |
| East endpoints | `fadbc7266a.us.cp.konghq.com:443`, `fadbc7266a.us.tp.konghq.com:443` |
| West endpoints | `e3f6bd646f.us.cp.konghq.com:443`, `e3f6bd646f.us.tp.konghq.com:443` |
| Kubernetes contexts | `kong-east`, `kong-west` |
| Namespace / Helm release | `kong` / `kong` |
| Entra tenant ID | `d2b71c13-af02-4110-8fba-7459cec3dd52` |
| Entra app (client) ID | `f23750c7-ecd1-4ab7-b9cd-18b340dd67eb` (`kong-api`) |
| Developer portal | `https://c60bd11b564a.us.kongportals.com` (`kong-practice`) |
| Calling apps | `kong-api` (gold), `reports-app` `6763401a-61a3-4ab9-8157-e03daa93a9a4` (silver) |

These are identifiers, not credentials. Treat the repository as private anyway.

---

## 2. Request lifecycle

Plugins run by priority, not by their order in the file.

| Step | Plugin | Phase | Behaviour | Rejects with |
|---|---|---|---|---|
| 1 | `pre-function` | access | Validates `X-Client-Name`; defaults it to `unknown` | `400` |
| 2 | `correlation-id` | access | Keeps the caller's `X-Correlation-ID` or generates a UUID | |
| 3 | `openid-connect` | access | Checks JWT signature, issuer, expiry and audience, then finds the consumer for the calling app | `401` bad token, `403` unknown app |
| 4 | `rate-limiting-advanced` | access | Counts the request against the consumer's tier | `429` |
| 5 | `request-transformer` | access | Removes `Authorization` | |
| 6 | `proxy-cache` | access | On `/cached` only: answers from memory if it has a fresh copy | |
| 7 | `post-function` | access | Captures the request body for the log | |
| | *upstream call* | | | |
| 8 | `correlation-id` | header_filter | Returns the ID to the caller | |
| 9 | `response-transformer` | header_filter | Adds `X-Tier` and `X-Processed-By` for the consumer's group | |
| 10 | `post-function` | body_filter | Captures the response body for the log | |
| 11 | `file-log` | log | Writes one JSON entry to stdout | |

Consequences:

- `pre-function` runs before authentication. Treat all its input as untrusted.
- A `400` from `pre-function` happens before a correlation ID is assigned.
- The `Authorization` header stops at the gateway. Upstreams do not receive it. They get the
  caller's identity in `X-Consumer-Username`, `X-Consumer-Custom-Id` and `X-Consumer-Id` instead.
- A valid token is not enough. An app that is not registered as a consumer is refused.
- HAProxy adds `X-Region` to every response, showing which data plane answered.

---

## 3. Repository

| Path | Purpose | Edit | Commit |
|---|---|---|---|
| `kong.template.yaml` | Services, routes, upstreams, consumers, groups and plugins, with `@lua/...` placeholders | Yes | Yes |
| `lua/pre-access.lua` | `pre-function`, access phase | Yes | Yes |
| `lua/post-access.lua` | `post-function`, access phase | Yes | Yes |
| `lua/post-body-filter.lua` | `post-function`, body_filter phase | Yes | Yes |
| `build.py` | Inlines the Lua and writes one decK file per region | Rarely | Yes |
| `kong.east.yaml` | **Generated.** East, control plane `kong-dp-east`. | No | Yes |
| `kong.west.yaml` | **Generated.** West, control plane `kong-dp-west`. | No | Yes |
| `values.yaml` | Helm values shared by both data planes, with the east endpoints | Yes | Yes |
| `values.west.yaml` | West endpoints, applied on top of `values.yaml` | Yes | Yes |
| `setup-west.sh` | First-time setup of the west control plane and its certificate | Rarely | Yes |
| `terraform/*.tf` | Control planes and the Entra ID application | Yes | Yes |
| `terraform/tf.sh` | Plan and apply, with safeguards for state in Git | Rarely | Yes |
| `terraform/find-ids.sh`, `ids.auto.tfvars` | Look up and record existing resource IDs | No | Yes |
| `terraform/check_state.py` | Looks for secrets in the state | Rarely | Yes |
| `terraform/terraform.tfstate`, `.terraform.lock.hcl` | State and provider versions, written by Terraform | **Never by hand** | Yes |
| `haproxy.cfg` | Load balancer configuration | Yes | Yes |
| `k8s/demo-backends.yaml` | Two practice backends, applied to both clusters | Yes | Yes |
| `portal/*-api.yaml` | OpenAPI descriptions, one for each published API | Yes | Yes |
| `portal/getting-access.md`, `home.md` | Other pages of the developer portal | Yes | Yes |
| `portal/setup-portal.py` | Creates or updates the portal in Konnect | Rarely | Yes |
| `tests/regression.py` | Finds every route in Kong and tests it | Rarely | Yes |
| `tests/api.hurl` | Hurl test: every endpoint and the status code it should return | Yes | Yes |
| `tests/report.csv` | **Generated.** Every endpoint and its status codes from the last full run | No | Yes |
| `tests/baseline.json` | **Generated.** The accepted setup, without secrets | No, use `--save` | Yes |
| `docs/architecture.svg` | Architecture diagram used in this document | Yes | Yes |
| `.github/workflows/checks.yml` | CI: validates every change, previews it on pull requests | Yes | Yes |
| `.github/workflows/deploy.yml` | CD: manual sync to Konnect from `main` | Yes | Yes |
| `.github/workflows/regression.yml` | Runs the regression tests on demand | Yes | Yes |
| `.github/workflows/hurl.yml` | Runs the Hurl tests through a temporary tunnel | Yes | Yes |
| `.github/scripts/check_deletes.py` | Stops a deployment that would delete entities | Rarely | Yes |
| `tls.crt`, `tls.key`, `tls-west.crt`, `tls-west.key` | Data plane client certificates for Konnect mTLS, one pair per region | No | **Never** |
| `lb.crt`, `lb.key`, `lb.pem` | Self-signed certificate for HAProxy | No | **Never** |
| `*.original.yaml` | **Obsolete** local snapshots. They target the old name `kong-dp` and no longer sync. Safe to delete. | No | No |

`.gitignore` excludes the certificates, keys, `*.original.yaml`, saved Terraform plans and the
`.terraform/` folder.

---

## 4. Build from scratch

Prerequisites: macOS, Homebrew, a Konnect account whose plan includes `openid-connect`,
permission to register apps in Entra ID, and Docker Desktop with at least 8 GB of memory.

Run everything from the project directory.

### 4.1 Tools

```bash
brew install azure-cli minikube kubernetes-cli helm
brew install --cask docker
brew tap kong/deck && brew install deck
brew install hashicorp/tap/terraform gh
helm repo add kong https://charts.konghq.com && helm repo update
```

### 4.2 Control planes and certificates

Create the control planes `kong-dp-east` and `kong-dp-west` in Konnect. In each one, create a
data plane node. Save the
generated pairs as `tls.crt` / `tls.key` for east and `tls-west.crt` / `tls-west.key` for west,
and put the west endpoints in `values.west.yaml`. For west, `bash setup-west.sh` does all of
this through the Konnect API, using `DECK_KONNECT_TOKEN`.

```bash
chmod 600 tls.key tls-west.key
openssl x509 -in tls.crt -noout -subject -dates
openssl x509 -in tls-west.crt -noout -subject -dates
```

### 4.3 East data plane

```bash
minikube start -p kong-east --driver=docker --cpus=2 --memory=3072
kubectl --context kong-east create namespace kong
kubectl --context kong-east create secret tls kong-cluster-cert -n kong \
  --cert=./tls.crt --key=./tls.key
helm upgrade --install kong kong/kong -n kong --kube-context kong-east -f values.yaml \
  --set replicaCount=1 --set proxy.type=NodePort --set proxy.tls.nodePort=30443
```

### 4.4 West data plane

```bash
minikube start -p kong-west --driver=docker --cpus=2 --memory=3072
kubectl --context kong-west create namespace kong
kubectl --context kong-west create secret tls kong-cluster-cert -n kong \
  --cert=./tls-west.crt --key=./tls-west.key
helm upgrade --install kong kong/kong -n kong --kube-context kong-west \
  -f values.yaml -f values.west.yaml \
  --set replicaCount=1 --set proxy.type=NodePort --set proxy.tls.nodePort=30443
kubectl config use-context kong-east
```

The `--set` flags override `values.yaml`, which defaults to two replicas. Pass them on every
upgrade of these clusters, or HAProxy loses its fixed port.

Changes to the values Konnect generates:

| Setting | Change | Reason |
|---|---|---|
| `cluster_control_plane` | Added `:443` | Makes the port explicit |
| `cluster_server_name` | Added | Makes the TLS server name explicit |
| `resources.requests` | 250m CPU, 512Mi (from 1 CPU, 2Gi) | Fits Minikube. Restore for production. |

### 4.5 Entra ID application

Needed once per tenant. Terraform adopts the app afterwards; see
[Infrastructure with Terraform](#infrastructure-with-terraform). For a new tenant, also update `issuer`, `client_id` and
`audience_required` in `kong.template.yaml`.

```bash
az login
TENANT_ID=$(az account show --query tenantId -o tsv)
APP_ID=$(az ad app create --display-name kong-api --sign-in-audience AzureADMyOrg --query appId -o tsv)
OBJ_ID=$(az ad app show --id $APP_ID --query id -o tsv)

az ad app update --id $APP_ID --identifier-uris "api://$APP_ID"
az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications/$OBJ_ID" \
  --headers "Content-Type=application/json" \
  --body '{"api":{"requestedAccessTokenVersion":2}}'
az ad sp create --id $APP_ID
```

`requestedAccessTokenVersion: 2` matters: v1 tokens carry a different issuer and would fail
validation against the v2.0 issuer configured in Kong.

### 4.6 Gateway configuration

Follow [Delivery](#5-delivery) to build and sync both regions' files. Do
this before starting HAProxy, whose health checks need the `/health` route.

### 4.7 Load balancer

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -keyout lb.key -out lb.crt -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
cat lb.crt lb.key > lb.pem
chmod 644 lb.pem haproxy.cfg

docker create --name kong-lb --network kong-east \
  -p 127.0.0.1:9443:8443 -p 127.0.0.1:9080:8080 -p 127.0.0.1:9404:8404 \
  -v "$PWD/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro" \
  -v "$PWD/lb.pem:/usr/local/etc/haproxy/lb.pem:ro" haproxy:lts
docker network connect kong-west kong-lb
docker start kong-lb
```

The container joins both Minikube Docker networks, so it reaches each cluster by container
name without port-forwarding.

---

## 5. Delivery

### Gateway configuration with decK

```
                                        +--> kong.east.yaml  --> kong-dp-east --> east
lua/*.lua + kong.template.yaml -- build.py
                                        +--> kong.west.yaml  --> kong-dp-west --> west
```

```bash
read -s "DECK_KONNECT_TOKEN?Konnect token: "; export DECK_KONNECT_TOKEN
export DECK_KONNECT_ADDR="https://us.api.konghq.com"

python3 build.py

# East first
deck gateway diff kong.east.yaml
deck gateway sync kong.east.yaml

# Test east, then west
deck gateway diff kong.west.yaml
deck gateway sync kong.west.yaml
```

Rules:

- **`sync` is authoritative.** It deletes any entity in the target control plane that is not in
  the file, including changes made in the Konnect UI. Review every diff.
- **Sync only the generated files.** Each names its own control plane. Do not set
  `DECK_KONNECT_CONTROL_PLANE_NAME`, because decK stops when the two disagree.
- **Keep the `/health` route.** Without it, HAProxy takes the region out of service.
- `build.py` checks that the Lua files exist and are not empty. It does not check Lua syntax.
- The `@lua/...` placeholder belongs to `build.py`. decK does not understand it.

To add a phase, create the file (for example `lua/post-log.lua`) and reference it under the
plugin's `config`:

```yaml
      log:
      - "@lua/post-log.lua"
```

### Onboarding a calling app

1. Register the app in Entra ID and note its ID:

   ```bash
   CALLER_ID=$(az ad app create --display-name my-app --sign-in-audience AzureADMyOrg --query appId -o tsv)
   az ad sp create --id $CALLER_ID --query displayName -o tsv
   echo "$CALLER_ID"
   ```

2. Add it under `consumers` in `kong.template.yaml`, in the right tier:

   ```yaml
   - username: my-app
     custom_id: <CALLER_ID>
     groups:
     - name: silver
   ```

3. Run `python3 build.py`, open a pull request, and deploy each region.
4. Create its secret with `az ad app credential reset --id <CALLER_ID>` and hand it over securely.

To change an app's tier, edit its group. To revoke it, remove the consumer: the app then gets
`403`, even with a token that is still valid. Removing one is a deletion, so the deployment needs
`allow_deletes`. Until both regions are deployed, the app still works in the other one.

### Developer portal

A private Konnect portal documents every route the gateway serves. Visitors must sign up, be
approved, and sign in.

| API | Routes | Token |
|---|---|---|
| Practice API | `/httpbin`, `/cached` | Required |
| Load Balancing Demo | `/demo` | None |
| Gateway Health | `/health` | None |

`/httpbin` passes on every httpbin path. The portal describes the useful ones, not all of them.

```bash
python3 portal/setup-portal.py     # uses DECK_KONNECT_TOKEN; run again after any edit
```

It is **documentation only**. The APIs are not linked to Kong services and have no auth strategy, so
the portal cannot change the gateway. Apps are still onboarded as described above.

Before turning on self-service registration, test it on a separate service. Konnect would then
apply its own authentication to the linked service, next to the `openid-connect` plugin and
consumers managed here, and decK may see those additions as entities to delete.

To add an API, write its OpenAPI file in `portal/` and list it in `setup-portal.py`. Update these
files in the same pull request as any route, limit or timeout change.

### CI/CD

GitHub Actions covers the gateway configuration in Konnect. It does not touch the data
planes: GitHub's runners cannot reach Minikube, so Helm and HAProxy changes stay manual.

| Workflow | Trigger | What it does |
|---|---|---|
| Checks | Pull request, push to `main` | Looks for committed keys; checks Lua syntax, that the generated files are up to date, and the decK, Helm and HAProxy files. Pull requests also show the Konnect diff for each region. |
| Deploy to Konnect | Manual, `main` only, one region per run | Diffs, stops on deletions, syncs, then confirms that no drift remains. Runs queue, so the regions never deploy together. |
| Regression tests | Manual | Pulls the routes from Kong, and compares them with the baseline and between regions |
| Hurl tests | Manual, with a tunnel address | Calls every endpoint in `tests/api.hurl` through a temporary tunnel and lists the status codes |

Setup: store a Konnect token as the repository secret `KONNECT_TOKEN`. Prefer a system
account token limited to `kong-dp-east` and `kong-dp-west` over a personal one.

Flow:

1. Branch, edit, run `python3 build.py`, open a pull request, review both diffs, merge.
2. Run **Actions > Deploy to Konnect** with region `east`.
3. Test east directly (see below). Stop here if anything looks wrong: west is untouched.
4. Run the workflow again with region `west`, and repeat the test.

Set `allow_deletes` only after reviewing the deletions. To test one region, bypass HAProxy:

```bash
kubectl --context kong-east port-forward -n kong svc/kong-kong-proxy 8443:443   # east
kubectl --context kong-west port-forward -n kong svc/kong-kong-proxy 8444:443  # west
```

Between steps 2 and 4 the regions run different configurations while HAProxy uses both. Keep
changes backward compatible, or drain a region first.

Deployment is manual because GitHub offers required reviewers on private repositories only
with its Enterprise plan. To roll back, revert the commit, merge, and deploy each region again.

### Infrastructure with Terraform

| Tool | Owns |
|---|---|
| Terraform | Konnect control planes, Entra ID application and service principal. Later AKS and Front Door. |
| decK | Services, routes, upstreams, consumers, groups, plugins and Lua |
| `portal/setup-portal.py` | Developer portal and its published APIs |
| Neither (manual) | Calling apps such as `reports-app`, client secrets, data plane certificates, Helm, HAProxy |

Never let both tools manage the same object.

**Adopting what exists.** The control planes and the app were created before Terraform.
`find-ids.sh` records their IDs in `ids.auto.tfvars`, and the `import` blocks in `imports.tf`
adopt them on the first apply. That plan should show 4 to import, 0 to add and 0 to destroy.
If it wants to add or destroy anything, do not apply it.

**Every change after that.** Edit the files, merge to `main`, then:

```bash
export DECK_KONNECT_TOKEN      # set as shown above
az login
cd terraform
bash tf.sh plan                # saves the plan and shows it
bash tf.sh apply               # shows it again, asks, then applies exactly that plan
git add terraform.tfstate && git commit -m "Update Terraform state" && git push
```

State is committed to Git, which brings two constraints:

- **No secrets in state.** State is plain text and Git history is permanent. Do not add resources
  that generate or hold a secret, such as `azuread_application_password` or `tls_private_key`.
- **No locking.** `tf.sh` runs only on an up-to-date `main`. Only one person may apply at a time,
  and must push the state straight away.

If the state check reports a secret, do not commit the state. Find the cause first.

Renaming a control plane keeps its ID and addresses, so data planes are unaffected. Change the
name in `ids.auto.tfvars`, `find-ids.sh`, `build.py`, `kong.template.yaml` and `setup-west.sh`,
whichever apply. decK finds control planes by name, so expect its checks to fail until Konnect
and the files agree.

Every resource has `prevent_destroy`, so Terraform refuses to delete it. Move the state to a
remote backend with locking before several people, or a pipeline, need to apply.

### Rollback

Git history is the source for rollbacks. The normal route is through the pipeline:

```bash
git switch main && git pull
git switch -c revert-change
git revert <COMMIT>            # for a merged pull request: git revert -m 1 <MERGE_COMMIT>
git push -u origin revert-change
gh pr create --fill
```

Merge it, then deploy each region again, starting with the one that is failing. In an emergency,
sync the reverted files from your machine with the decK commands above, then merge.

If only one region has the bad change, take it out of service first: scale its Kong deployment
to zero and HAProxy sends all traffic to the other.

---

## 6. Plugin reference

### openid-connect

| Setting | Value | Why |
|---|---|---|
| `issuer` | `https://login.microsoftonline.com/<TENANT_ID>/v2.0` | Discovery and issuer check |
| `auth_methods` | `bearer` | All nine methods were enabled at first, which made Kong redirect to a login page (`302`) |
| `audience_required` | App (client) ID | Rejects tenant tokens issued for other APIs |
| `audience` | unset | Only adds a request parameter. It does not validate tokens. |
| `consumer_claims` | `[[azp]]` | The token field holding the calling app's ID. Each entry is a path, hence the nesting. |
| `consumer_by` | `custom_id` | Matches that ID only, never a display name |
| `consumer_optional` | `false` | Refuses apps that have no consumer |

### Consumers and groups

A consumer is one calling application, not a person. A group is a tier that shares rules.

| Consumer | `custom_id` (Entra app ID) | Group |
|---|---|---|
| `kong-api` | `f23750c7-ecd1-4ab7-b9cd-18b340dd67eb` | `gold` |
| `reports-app` | `6763401a-61a3-4ab9-8157-e03daa93a9a4` | `silver` |

A plugin with `consumer_group: gold` runs only for consumers in that group. Each tier adds an
`X-Tier` response header and has its own rate limit.

### rate-limiting-advanced

| Tier | Limit for each app, in each region |
|---|---|
| `gold` | 20 requests per minute |
| `silver` | 5 requests per minute |

- **Counters are local to each node.** HAProxy alternates between two regions, so an app can make
  up to twice its limit in total. More Kong replicas raise that further. An exact global limit
  needs `strategy: redis` and a Redis that every node can reach.
- **The window is fixed.** Counters reset each minute. This is easy to test, but allows a burst
  across the boundary. Prefer `sliding` in production.
- **Refused requests still count**, unless `disable_penalty` is set.
- `namespace` is set explicitly, because otherwise it is regenerated on every decK update.
- These limits are low so they are easy to reach. Raise them for real use.

### request-transformer and response-transformer

Built-in replacements for custom Lua.

- `request-transformer` removes the `Authorization` header after the token has been checked. The
  OIDC plugin's `hide_credentials` is also on.
- `response-transformer` adds `X-Tier` and `X-Processed-By`. Both are listed in each tier.
  **Kong runs only one instance of a plugin per request**, and one on a consumer group wins over
  one on a service, so a separate service-level instance would never run for these callers.

### proxy-cache on `/cached`

`/cached` reaches the same backend as `/httpbin`, but Kong reuses answers for 30 seconds.
`X-Cache-Status` shows `Miss`, `Hit`, `Refresh` or `Bypass`.

- Only `GET` requests with a `200` JSON answer are stored.
- **Copies are separate for each consumer**, so one app never gets another's answer. A consumer is
  an app, though, not a person. Do not cache answers that differ between users of the same app.
- The token check and the rate limit run first, so cached answers need a valid token and count
  towards the limit.
- Each Kong node keeps its own copies in memory, and loses them when it restarts. Sharing them
  needs `proxy-cache-advanced` with Redis.
- With this setup, copies cannot be cleared by hand. Keep `cache_ttl` short enough to wait out.

### pre-function and post-function

Used only where no built-in plugin fits: checking `X-Client-Name`, and copying bodies to the log.

Lua only, running in Kong's sandbox. Call `kong.response.exit` only in the access phase.
Anyone who can edit these plugins can run code on the gateway, so restrict that permission.
Prefer a bundled plugin where one exists.

### correlation-id

`X-Correlation-ID`, UUID generator, echoed to the caller and logged as `correlation_id`.
Callers can supply any value, so it is for tracing only and is not guaranteed unique. Use
`X-Kong-Request-Id` when you need an identifier the caller cannot choose.

### file-log

One JSON entry per request on stdout, holding request, response, latencies, route and
service. `Authorization` and `Cookie` headers are removed. Bodies are truncated to 2,000
characters.

### Timeouts and retries

Set on the `httpbin` service. Each timeout applies to one attempt, not to the whole request.

| Setting | Value | Limits |
|---|---|---|
| `connect_timeout` | 2 seconds | Opening the connection |
| `write_timeout` | 3 seconds | Each pause while sending the request |
| `read_timeout` | 3 seconds | Each pause while waiting for the response |
| `retries` | 1 | Extra attempts after a failed connection or a timeout |

- **Timeouts and retries multiply.** A slow `GET` takes up to 3 seconds x 2 attempts = 6 seconds
  before the caller gets `504`. With 5 retries it would be 18.
- **`POST` and `PATCH` are not retried after the backend has received them**, because repeating
  one could create a second order or payment. They fail after 3 seconds.
- **Error responses such as `500` and `503` are not retried.** Only connection failures and
  timeouts are.
- Keep the total below HAProxy's 30-second `timeout server`, or HAProxy gives up first.
- For one slow route, use the `upstream-timeout` plugin on that route. It overrides these values.

### Upstream `demo-backends`

The `demo` service (`/demo`) points to an upstream, not to a host. The upstream has two targets,
`backend-a` and `backend-b`, and Kong shares requests between them.

| Setting | Value | Effect |
|---|---|---|
| `algorithm` | `round-robin` | Shares requests by weight |
| Target `weight` | 100 each | An even split. Use 90 and 10 for a canary release. |
| `healthchecks.active` | Every 5 seconds, 2 results to change state | Removes a failed target and brings it back by itself |
| `retries` on the service | 5 | A failed connection is retried on another target, which hides most failures from the caller |

- Kong looks up the targets inside each cluster, so each region uses its own backends.
- Every Kong node checks health separately. Nodes can briefly disagree.
- When every target is down, Kong returns `503`.
- `/health` does not cover this. HAProxy keeps sending traffic to a region whose backends are down.
- `/demo` has no token check and no rate limit. Do not put real data behind it.

Set it up in both clusters before syncing the configuration:

```bash
for c in kong-east kong-west; do kubectl --context $c apply -f k8s/demo-backends.yaml; done
```

### request-termination on `/health`

Returns `200` without contacting an upstream. It proves that the node is up and has loaded
its configuration. It says nothing about the health of the backend.

---

## 7. Verification

### Get a token

```bash
TENANT_ID=d2b71c13-af02-4110-8fba-7459cec3dd52
APP_ID=f23750c7-ecd1-4ab7-b9cd-18b340dd67eb
read -s "CLIENT_SECRET?Client secret: "

TOKEN=$(curl -s -X POST "https://login.microsoftonline.com/$TENANT_ID/oauth2/v2.0/token" \
  -d grant_type=client_credentials -d client_id=$APP_ID \
  --data-urlencode "client_secret=$CLIENT_SECRET" \
  --data-urlencode "scope=api://$APP_ID/.default" \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("access_token") or d)')
```

For `reports-app`, use its ID as `client_id` with its own secret. Keep the same `scope`, because
that names the API being called.

To issue a new secret (**this invalidates the current one**, including in Postman):

```bash
az ad app credential reset --id f23750c7-ecd1-4ab7-b9cd-18b340dd67eb --query password -o tsv | tr -d '\n' | pbcopy
```

### Regression tests

`tests/regression.py` has no list of routes. On each run it pulls routes, plugins, tiers and apps for
both regions from Konnect, works out what each route should do from its plugins, and checks it. A
new route is tested on the next run.

```bash
python3 tests/regression.py --list     # show what Kong has
python3 tests/regression.py --setup    # compare with the baseline, without calling the gateway
python3 tests/regression.py            # compare, then call every endpoint
python3 tests/regression.py --save     # accept the current setup as the baseline
```

It needs `DECK_KONNECT_TOKEN`, and `CLIENT_SECRET` for the calls with a token.

- **Why a baseline:** a route that is deleted from Kong would otherwise just not be tested. Losing a
  route, plugin or app fails. New ones and changed settings are only noted. After an intended
  change, run `--save` and commit the file.
- Run it after **both** regions are deployed. Until then they are meant to differ.
- Kong only knows the start of each address, such as `/httpbin`. The complete endpoints, such as
  `/httpbin/get`, come from the API descriptions in `portal/`. Add new ones there to have them tested.
- Each line shows the endpoint with the status code it returned without a token and with one. The same
  results are saved in `tests/report.csv`, which each full run replaces. Commit it, so GitHub can show it.
- Regex routes are skipped, because they need an example address.
- With a token it sends only `GET`, `HEAD` or `OPTIONS`, so it cannot change data.

**From GitHub:** Actions > Regression tests > Run workflow. It needs only the `KONNECT_TOKEN` secret.

- **Checked live:** lost routes, plugins and apps, and differences between the regions.
- **Shown from `tests/report.csv`:** every endpoint with its status codes, and when they were tested.
  GitHub cannot reach this gateway, so these come from the last full run on this Mac. A failure in that
  file fails the workflow, and an endpoint that is not in it is reported as skipped.

### Endpoint tests with Hurl

`tests/api.hurl` is a plain text list of endpoints and the status code each should return. Hurl gets
the token itself, then calls every endpoint through the load balancer.

```bash
brew install hurl
export HURL_SECRET_client_secret="$CLIENT_SECRET"
hurl --test --insecure --continue-on-error --variable base=https://localhost:9443 \
  --report-html tests/hurl-report tests/api.hurl
open tests/hurl-report/index.html
```

- **Adding an endpoint:** add its method, address and expected status code to the file.
- `--insecure` accepts the self-signed gateway certificate. The call to Entra ID turns that off, so its
  certificate is still checked.
- The secret and token are hidden in the report. Git ignores the report folder.
- The load balancer picks the region for each call. To test every endpoint in both regions, use
  `tests/regression.py`.

**From GitHub:** GitHub cannot reach this gateway directly, so open a temporary tunnel for the test. It
needs the `KONG_API_SECRET` secret, holding a client secret of `kong-api`.

```bash
brew install cloudflared
cloudflared tunnel --url http://localhost:9080      # prints an https://....trycloudflare.com address
```

In a second terminal, with that address:

```bash
gh workflow run hurl.yml -f address=https://some-words.trycloudflare.com
```

The log lists the status code, method, region and address of every call. Press Ctrl+C in the first
terminal afterwards. While the tunnel is open, anyone who has its address can reach the gateway:
`/health` and `/demo` answer without a login, and the other routes still need a token. The test
traffic, including the access token, passes through Cloudflare.

### Test matrix

| # | Request | Expected |
|---|---|---|
| 1 | `GET /health` | `200` |
| 2 | `GET /httpbin/get`, no token | `401` |
| 3 | `GET /httpbin/get`, `X-Client-Name: bad name!` | `400` |
| 4 | `GET /httpbin/get`, valid token | `200`, `X-Processed-By`, no `Authorization` in the echoed headers |
| 5 | `POST /httpbin/post`, valid token, JSON body | `200`, both bodies in the log |
| 6 | Any request with `X-Correlation-ID: test-123` | Same ID in the response and the log |
| 7 | `GET /httpbin/get`, `kong-api` token | `200`, `X-Tier: gold`, `X-Consumer-Username: kong-api` |
| 8 | `GET /httpbin/get`, `reports-app` token | `200`, `X-Tier: silver`, `X-Consumer-Username: reports-app` |
| 9 | More than 5 requests a minute to one region, `reports-app` token | `429` with `Retry-After` |
| 10 | `GET /httpbin/get`, token from an app that is not a consumer | `403` |

```bash
BASE=https://localhost:9443
code() { curl -sk -o /dev/null -w "%{http_code}\n" "$@"; }

code $BASE/health
code $BASE/httpbin/get
code $BASE/httpbin/get -H "X-Client-Name: bad name!"
code $BASE/httpbin/get -H "Authorization: Bearer $TOKEN"
code -X POST $BASE/httpbin/post -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -H "X-Correlation-ID: test-123" -d '{"order": 123}'
```

Expected output: `200`, `401`, `400`, `200`, `200`.

### Timeouts

```bash
slow() { curl -sk -o /dev/null -w "%{http_code} after %{time_total}s\n" "$@" -H "Authorization: Bearer $TOKEN"; }

slow https://localhost:9443/httpbin/delay/1             # 200 after about 1 second
slow https://localhost:9443/httpbin/delay/10            # 504 after about 6: tried twice
slow -X POST https://localhost:9443/httpbin/delay/10    # 504 after about 3: tried once
```

### Caching

```bash
cached() { curl -sk -o /dev/null -D - -w "%{time_total}s\n" https://localhost:9443/cached/delay/2 -H "Authorization: Bearer $TOKEN" | tr -d '\r' | grep -iE "^HTTP|x-region|x-cache-status|s$" | xargs; }

for i in {1..4}; do cached; done
```

The first call to each region is a `Miss` and takes about 2 seconds. The next ones are a `Hit` and
return almost at once. After 30 seconds, Kong fetches a new copy.

### Backend load balancing

```bash
demo() { for i in {1..20}; do curl -sk -w " %{http_code}\n" https://localhost:9443/demo | tr -d '\n'; echo; done | sort | uniq -c; }
scale_b() { for c in kong-east kong-west; do kubectl --context $c scale deployment/backend-b -n backends --replicas=$1; done; }

demo                         # A and B, about half each
scale_b 0; sleep 15; demo    # A only, all 200
scale_b 1; sleep 30; demo    # both again
```

### Region failover

```bash
regions() { for i in {1..6}; do curl -sk -o /dev/null -D - https://localhost:9443/httpbin/get | grep -i x-region; done; }

regions                                                                      # alternates
kubectl --context kong-west scale deployment/kong-kong -n kong --replicas=0
sleep 10; regions                                                            # east only
kubectl --context kong-west scale deployment/kong-kong -n kong --replicas=1
kubectl --context kong-west rollout status deployment/kong-kong -n kong
sleep 10; regions                                                            # alternates
```

HAProxy probes every 3 seconds and changes a node's state after two consecutive results.

### Verification status

| Behaviour | Status |
|---|---|
| Token enforcement: `401` without a token, `200` with one | Confirmed on the gateway |
| Traffic alternating between east and west | Confirmed on the gateway |
| `/health` live in both regions | Confirmed (HAProxy routes only to nodes that pass it) |
| HTTPS on HAProxy | Confirmed on the gateway |
| Failover and recovery | Confirmed with mock gateways only |
| Load balancing between `backend-a` and `backend-b` | Confirmed on the gateway |
| Removing and restoring a failed backend | Configured; results not recorded |
| Timeouts and retries: `GET` tried twice, `POST` once | Confirmed on the gateway |
| Caching, and token removal with built-in plugins | Configured; results not recorded |
| Developer portal created and API published | Confirmed in Konnect |
| Developer sign-up, approval and sign-in on the portal | Confirmed on the portal |
| Pull request validation (Lua, decK, Helm, HAProxy) | Confirmed: the job has passed on GitHub |
| Token removed before the upstream; `X-Client-Name` and correlation ID passed on | Confirmed on the gateway |
| `kong-api` matched to its consumer, identity headers sent upstream | Confirmed on the gateway |
| `X-Tier` headers, `reports-app` access, `403` for unknown apps, `429` over the limit | Configured; results not recorded |
| `400` for a bad client name, combined log entry | Lua logic tested outside Kong; end-to-end results not recorded |
| Each region updates separately, from its own control plane | Confirmed on the gateway |
| Deploy to Konnect workflow, one region at a time | Written and linted; no completed run recorded |
| Terraform import of existing resources | Written; not yet applied, so there is no state file |

Update this table as each item is confirmed.

### Postman

Turn off SSL certificate verification for local use, and keep `client_secret` in an
environment variable. Add this post-response script to the token request:

```javascript
pm.environment.set("access_token", pm.response.json().access_token);
```

Then call `https://localhost:9443/httpbin/post` with `Authorization: Bearer {{access_token}}`.

---

## 8. Operations

### Stop and start

```bash
docker stop kong-lb; minikube stop -p kong-west; minikube stop -p kong-east

# With Docker Desktop running:
minikube start -p kong-east; minikube start -p kong-west; docker start kong-lb
kubectl config use-context kong-east
```

### Logs

Entries are on whichever region served the request, so search both:

```bash
for c in kong-east kong-west; do
  echo "== $c"
  kubectl --context $c logs -n kong -l app.kubernetes.io/name=kong --tail=200 | grep '"test-123"'
done
```

### Certificate and secret expiry

| Item | Valid for | To renew |
|---|---|---|
| `tls.crt` (east) | 10 years | Register a new certificate in `kong-dp-east`, update the Kubernetes secret, restart Kong |
| `tls-west.crt` (west) | 3 years | Move the old pair away, run `setup-west.sh`, update the Kubernetes secret, restart Kong |
| `lb.crt` (HAProxy) | 1 year | Repeat section 4.7 |
| Entra client secrets | 1 year by default | `az ad app credential reset`, then update every caller |
| Konnect token in GitHub | Set when created | `gh secret set KONNECT_TOKEN` |

To see when each certificate expires:

```bash
for c in tls.crt tls-west.crt lb.crt; do echo "$c: $(openssl x509 -in $c -noout -enddate)"; done
```

Renew one region at a time so the other keeps serving.

### Active-passive

Append `backup` to the `server west` line in `haproxy.cfg`, then run `docker restart kong-lb`.

### Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `ECONNREFUSED` on 8443 | Port-forward stopped; it dies when its pod is replaced | Use 9443, or restart port-forward |
| `WRONG_VERSION_NUMBER` | HTTPS sent to 9080, which is HTTP | Use `https://localhost:9443` |
| `426 Upgrade Required` | HTTP sent to a route that is HTTPS only | Use HTTPS |
| `302` to Microsoft | `auth_methods` is not limited to `bearer` | Sync that region's generated file |
| `401` with a token | Token expired, or wrong audience | Request a new token |
| `403` with a valid token | The calling app has no consumer in that region | Check `azp` in the token against `custom_id`; deploy both regions |
| `X-Tier` or access differs between requests | Only one region has the latest configuration | Check `X-Region`, then deploy the other region |
| `429` | The app has reached its tier's limit | Wait for the seconds in `Retry-After`, or move the app to another tier |
| `504` from Kong | The backend was slower than `read_timeout` on every attempt | Fix the slow call first; raise the timeout only if it is meant to be slow |
| `405` HTML page | Response from httpbin: method and path do not match | GET `/get`, POST `/post` |
| `503` from Kong on `/demo` | Every target is unhealthy, or the backends are not installed in that region | `kubectl get pods -n backends` in both clusters |
| `503` from HAProxy | Neither region passes `/health` | Check 9404, the pods, and that `/health` is synced |
| `AADSTS7000215` | Wrong or replaced secret, or no Postman environment selected | Update the stored secret |
| `500` | Usually a Lua error | Check the pod logs in both regions |
| decK: `control plane not found` | The name in the file does not exist in Konnect, or the token cannot see it | Compare the names; check the token's access |
| decK: control plane name is different from the state file | `DECK_KONNECT_CONTROL_PLANE_NAME` is set | `unset DECK_KONNECT_CONTROL_PLANE_NAME` |
| CI: generated files do not match | A generated file was edited, or not rebuilt | `python3 build.py`, then commit |
| `tf.sh: command not found` | Run without `bash` | `bash tf.sh plan` from `terraform/` |
| `tf.sh` refuses to run | Not on `main`, not up to date, or uncommitted Terraform files | Follow the message it prints |
| Pod `Pending` | Not enough CPU or memory | `kubectl describe pod`, then raise Docker's limits |

### Remove everything

**These commands are destructive.**

```bash
docker rm -f kong-lb
minikube delete -p kong-west
minikube delete -p kong-east
az ad app delete --id f23750c7-ecd1-4ab7-b9cd-18b340dd67eb
az ad app delete --id 6763401a-61a3-4ab9-8157-e03daa93a9a4
az group delete --name rg-kong
```

Delete the `kong-practice` portal and its three APIs in Konnect. Then delete `kong-dp-east` and `kong-dp-west` in Konnect. Terraform's `prevent_destroy` does not
stop deletions made outside Terraform, so remove `terraform/terraform.tfstate` as well.

---

## 9. Design decisions and known gaps

### Decisions

| Decision | Rationale | Trade-off |
|---|---|---|
| Hybrid mode with Konnect | No control plane or database to operate; traffic stays on our nodes | Depends on Konnect for changes |
| Minikube instead of AKS, for now | The subscription had 0 vCPU quota for `Standard_D2s_v5` in `eastus2`, and no `D2s` size was available there | No real infrastructure isolation |
| JWT validation at the gateway | Stateless and fast; no call to Entra per request | A token stays valid until it expires |
| Consumer required for every caller | Known callers only; each can be tiered or revoked at the gateway | Each new app needs a configuration change and a deployment |
| Built-in plugins before custom Lua | Less code to test and maintain | Kong's precedence rules decide which instance runs |
| Lua files plus a build step | Reviewable code, kept apart from configuration | One extra step before each sync |
| Lua rather than Python plugins | Kong's documentation is inconsistent on Python plugin support with Konnect | Heavier logic needs a separate service |
| One combined log entry per request | No request/response joining; includes latencies | Written only when the request completes |
| One control plane per region | Changes roll out one region at a time | Two sets of Konnect settings; regions can drift |
| Manual deployment button | Approval gates on private repositories need GitHub Enterprise | Someone has to run it for each region |
| Terraform for infrastructure, decK for gateway config | Saved, reviewable plans for long-lived resources; the fast decK workflow is unchanged | Two tools, and a boundary to respect |
| Terraform state in Git | No extra service to run | No locking, and nothing secret can be managed |
| HAProxy as a stand-in for Front Door | Runs locally with the same health-check and failover model | It is itself a single point of failure |

### Known gaps

| Gap | Risk | Remediation |
|---|---|---|
| Bodies are logged | Personal data or credentials in logs | Remove capture from `post-access.lua` and the `body_filter` block, or mask fields |
| Tokens are also accepted in the query string and body (`bearer_token_param_type`) | Tokens in a URL can reach logs | Set it to `header` only |
| No role or scope check | A registered app can call every route and method | Define app roles, set `roles_required`, or restrict routes by group |
| `kong-api` is both the API and a caller | Its secret and access cannot be managed separately from the API | Give that caller its own app, then remove the `kong-api` consumer |
| `reports-app` is not in Terraform | It can drift or be lost | Add calling apps to `terraform/main.tf`, without their secrets |
| HAProxy does not forward the client address | Logs show the load balancer's IP | Add `option forwardfor`, then set `trusted_ips` and `real_ip_header` in Kong |
| Certificate verification is off between HAProxy and Kong | No protection against interception | Use trusted certificates |
| Terraform is not checked in CI | A broken file is found only when planning | Add `terraform fmt -check` and `terraform validate` to Checks |
| Terraform state in Git has no locking | Two applies could conflict | Move to Azure Storage or HCP Terraform before a second person applies |
| `/demo` is open to anyone who can reach the gateway | Fine for echo servers on one laptop, not for real services | Remove it, or add `openid-connect` to the `demo` service |
| A region with failed backends still receives traffic | Callers get `503` from that region | Give HAProxy or Front Door a deeper check, if the backends are not shared between regions |
| The regression workflow compares settings but sends no requests | A setting that looks right but does not work is missed on GitHub | Run the full test by hand; call the gateway from GitHub once it is reachable, such as on AKS |
| The portal's API description is maintained by hand | It can drift from the real routes | Review both in the same pull request |
| Rate limits are counted per node | The real limit grows with regions and replicas | Use `strategy: redis` with a shared Redis |
| Requests with a missing or bad token are not rate limited | Someone can still flood the gateway | Add a limit by IP address, or use the load balancer's or Front Door's |

---

## 10. Production target

```
Clients --> Azure Front Door (TLS, WAF, health probes)
                 |                          |
          Region A: AKS              Region B: AKS
          Kong, 3+ pods, 3 zones     Kong, 3+ pods, 3 zones
          Regional backends          Regional backends
```

| Area | Requirement |
|---|---|
| Compute | At least three nodes per region across availability zones. Size each region for the full load. |
| Kong | 3+ replicas, autoscaling, disruption budget, zone spreading, original CPU and memory requests |
| Edge | Front Door with equal priority and weight for active-active; origins accept traffic only from it |
| Secrets | Azure Key Vault for certificates and credentials; one data plane certificate per region |
| Config rollout | Extend the existing pipeline with an approval gate, and add a smoke test after each region |
| Infrastructure | Extend Terraform to AKS, networking and Front Door, with state in a remote backend that supports locking |
| Konnect outage | Configure Kong's fallback configuration storage (Azure Blob is supported) so new pods can start without the control plane |
| Observability | Ship logs from both regions to one platform, tagged with the region |
| Data | Backends and databases must also run in both regions, or gateway redundancy adds little |

Suggested order: one region across three zones, then a second region once the backends
support it.

Before creating AKS clusters, check quota **and** SKU availability. They are separate limits:

```bash
az vm list-usage -l <REGION> -o table
az vm list-skus -l <REGION> --size Standard_D2 --resource-type virtualMachines --query "[].name" -o tsv
```

References:
[Kong hybrid mode](https://developer.konghq.com/gateway/hybrid-mode/),
[Kong control plane outage management](https://developer.konghq.com/gateway/cp-outage/),
[AKS active-active](https://learn.microsoft.com/azure/aks/active-active-solution).
