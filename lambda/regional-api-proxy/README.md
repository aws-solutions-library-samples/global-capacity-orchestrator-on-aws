# Regional API Proxy

Proxies IAM-authenticated requests from each always-deployed regional API bridge to the regional internal [ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html) through a [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) function in the workload VPC.
The centralized aggregator always uses this path, and so do region-pinned calls by other principals of the account whose IAM policy allows `execute-api:Invoke` on the bridge; in AWS partitions other than `aws` this is the required supported workload ingress because [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) is omitted.

## Table of Contents

- [Trigger](#trigger)
- [How It Works](#how-it-works)
- [Backend Discovery and Verification](#backend-discovery-and-verification)
- [Environment Variables](#environment-variables)
- [Failure Behavior](#failure-behavior)
- [IAM Permissions](#iam-permissions)
- [Dependencies](#dependencies)

## Trigger

Regional [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html)'s buffered `/api/v1/{proxy+}` integration.
The bridge also exposes `/inference/{proxy+}` through the separate Node.js response-streaming proxy.
Every method requires [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) authorization ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html)).

## How It Works

1. Regional API Gateway validates the caller's IAM credentials.
2. The Lambda retrieves the HMAC signing key from [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html) through a bounded TTL/stale cache.
3. It resolves and verifies the current regional platform ALB.
4. It allowlists supported end-to-end request headers, then signs the version, timestamp, random nonce, method, exact path/query, and body digest.
5. It reads the public root bundle, sends/asserts
   `backend.<project>.gco.internal`, and forwards to the internal ALB over
   private-root HTTPS/443.
6. The ALB terminates the private-root client connection and re-encrypts the target hop to a TLS-only proxy sidecar on the selected Kubernetes pod.
   The sidecar hot-reloads its cert-manager-projected leaf and forwards only over pod loopback.
   ALB target TLS provides confidentiality but does not validate the workload leaf (issued by the cluster's internal CA); HMAC proves trusted-proxy key possession and request integrity on protected paths, while API Gateway IAM authenticates the original caller.
7. Backend middleware validates freshness, integrity, and process-local nonce replay before serving the request.
8. The Lambda returns the buffered upstream response to the caller.

Only safe read-only methods (`GET`, `HEAD`, and `OPTIONS`) use bounded exponential backoff for 429/502/503/504 responses or transport failures (a refused, reset or cut-short connection, or a timeout), and each retry is signed afresh because the backend refuses a reused nonce with 403.
Mutating methods are attempted once so the proxy cannot duplicate a successful write whose response was lost, with one narrow exception: the ALB's own `503 Service Temporarily Unavailable` page.
The load balancer serves that page when it has no target to hand the request to (no registered or healthy target, or the target optimizer refused it), a decision it makes before selecting a target, so the write provably never reached the backend and the proxy replays it within the same attempt budget and backoff.
The proxy recognizes the page by its exact body and requires any `Server` header to be `awselb/2.0`; a target's 503 (JSON, with the service's own `Server` header), an ALB 502/504 (both produced after a target was selected), and any transport failure are still never replayed, and a transport failure after such a replay is reported as the result rather than masked by the earlier 503.

## Backend Discovery and Verification

Production wiring omits `ALB_ENDPOINT`.
At request time the Lambda reads `/<project>/alb-hostname-<target-region>` from [SSM](https://docs.aws.amazon.com/systems-manager/latest/userguide/what-is-systems-manager.html) in `REGISTRY_REGION`, validates that the value is an ELB DNS name under the CDK-provided `AWS_URL_SUFFIX`, and verifies with Elastic Load Balancing APIs that it is:

- an internal application load balancer;
- owned by `AWS_ACCOUNT_ID` in `TARGET_REGION`;
- tagged for the exact `<project>-<region>` [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) cluster; and
- tagged with the exact `gco.aws/gateway: gco-system/gco-gateway` ownership marker.

Verified endpoints are cached for 60 seconds by default.
`REGIONAL_ENDPOINT_CACHE_TTL_SECONDS=0` disables the cache; accepted values are 0–300 seconds.
Resolution or ownership failures are never cached.

`ALB_ENDPOINT` is an optional compatibility override for isolated stack synthesis or controlled tests.
When supplied, the Lambda validates its ELB DNS shape but intentionally skips SSM lookup and ELB ownership/tag verification.
Production deployments should use the registry path.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `SECRET_ARN` | Yes | Secrets Manager ARN containing the backend HMAC signing key |
| `REGISTRY_REGION` | Registry mode | AWS Region containing the project ALB-hostname SSM registry |
| `TARGET_REGION` | Registry mode | Workload Region served by this regional API |
| `PROJECT_NAME` | Registry mode | Deployment prefix used in the SSM path, EKS cluster name, and ownership checks |
| `AWS_ACCOUNT_ID` | Registry mode | AWS account that must own the resolved ALB |
| `AWS_URL_SUFFIX` | Registry mode | CDK-provided DNS suffix for the active AWS partition; the ALB hostname must end in the exact regional ELB suffix |
| `ALB_ENDPOINT` | No | Literal ELB DNS override for compatibility/isolated use; bypasses registry ownership checks |
| `REGIONAL_ENDPOINT_CACHE_TTL_SECONDS` | No | Verified endpoint cache TTL, 0–300 seconds (default: 60; `0` disables caching) |
| `PROXY_MAX_RETRIES` | No | Maximum attempts per request (default: 3); read-only methods spend them on any retryable answer, mutating methods only on the ALB's own 503 page |
| `PROXY_RETRY_BACKOFF_BASE` | No | Base retry backoff in seconds (default: 0.3) |
| `PROXY_CONNECT_TIMEOUT_SECONDS` | No | Longest one resolved address may take to connect and finish the TLS handshake, in seconds (default: 5, bounds 0.5–28); each attempt also caps it at its remaining budget divided by the address count |
| `SECRET_CACHE_TTL_SECONDS` | No | Normal signing-key cache TTL in seconds (default: 300) |
| `SECRET_CACHE_MAX_STALE_SECONDS` | No | Maximum bounded stale-key age during refresh failures (default: 900) |
| `SECRET_CACHE_RETRY_SECONDS` | No | Minimum delay between failed secret-refresh attempts (default: 5) |
| `BACKEND_TLS_SERVER_NAME` | Yes | Stable private certificate identity sent through SNI and asserted during verification |
| `BACKEND_TLS_ROOT_CA_PARAMETER` | Yes | SSM parameter containing public CA roots only |
| `BACKEND_TLS_ROOT_CA_REGION` | Yes | Region containing the public trust parameter |
| `BACKEND_TLS_CA_CACHE_TTL_SECONDS` | No | Normal public-trust refresh interval |
| `BACKEND_TLS_CA_MAX_STALE_SECONDS` | No | Maximum bounded stale-trust interval |

“Registry mode” variables are required when `ALB_ENDPOINT` is absent, which is the normal application wiring.

## Failure Behavior

- Signing-key retrieval failure returns `503 Backend authentication is temporarily unavailable`.
- Registry lookup, malformed endpoint, ELB API, or ownership verification failure returns `502 Regional backend is temporarily unavailable`.
  The function's log names the reason: for an AWS SDK failure, the call and its error code (`DescribeLoadBalancers answered Throttling`) or the client error (`EndpointConnectionError: ...`). The inference streaming proxy logs the same for its regional lookup.
- Base64-encoded request bodies return `415`; the proxy does not reinterpret binary payloads.
- A request path with a `.` or `..` segment, literal or percent-encoded, returns `400`: the HTTP client would remove the segment and reach a different route than API Gateway authorized.
- Upstream status codes and bounded transport failures are returned by the shared forwarding utility: `503 Service unavailable` when the connection could not be opened or was dropped, `504 Gateway timeout` when the ALB did not answer in time.

## IAM Permissions

The regional proxy role needs:

- `secretsmanager:GetSecretValue` and `secretsmanager:DescribeSecret` on the signing secret;
- `ssm:GetParameter` on the exact `/<project>/alb-hostname-<region>` endpoint parameter and public backend-root trust parameter;
- `elasticloadbalancing:DescribeLoadBalancers` and `elasticloadbalancing:DescribeTags` for ownership verification (these Describe APIs do not support resource-level scoping); and
- Lambda [VPC](https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html) ENI permissions through `AWSLambdaVPCAccessExecutionRole` so it can reach the internal ALB.

## Dependencies

- `proxy_utils.py` — shared secret caching, request signing, header sanitization, URL construction, retry, and HTTPS forwarding utilities copied from `lambda/proxy-shared/`
- `backend_tls.py` — strict public-trust loading, TLS 1.3 only, SNI, and hostname verification copied from `lambda/tls-shared/`
- `openssl.cnf` — copied from `lambda/tls-shared/`; named by the function's `OPENSSL_CONF`, it makes the handshake offer the X25519MLKEM768 post-quantum key exchange group first ([Key Exchange](../tls-shared/README.md#key-exchange))
