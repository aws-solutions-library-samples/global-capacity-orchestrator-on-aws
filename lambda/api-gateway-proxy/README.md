# API Gateway Proxy

Proxies IAM-authenticated requests from the global [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html) through Global
Accelerator to regional ALBs. Each exact backend request carries a short-lived
HMAC envelope; the reusable [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html) signing key is never transmitted.

## Table of Contents

- [Trigger](#trigger)
- [How It Works](#how-it-works)
- [Input](#input)
- [Output](#output)
- [Environment Variables](#environment-variables)
- [IAM Permissions](#iam-permissions)
- [Dependencies](#dependencies)

## Trigger

API Gateway (proxy integration) — all routes are forwarded through this Lambda.

## How It Works

1. API Gateway validates the caller's [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) credentials ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html))
2. This [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) retrieves the HMAC signing key from Secrets Manager through a
   bounded TTL/stale cache
3. It allowlists supported end-to-end request headers, then signs the version,
   timestamp, random nonce, method, exact path/query, and body digest
4. It obtains a strict private-root connection pool, presenting and verifying
   `backend.<project>.gco.internal` through explicit SNI/hostname assertion
5. It forwards the signed request over HTTPS/443 through [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html);
   the accelerator is Layer 4 and does not terminate TLS
6. The regional [ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html) terminates the private-root client connection and re-encrypts the target hop to a TLS-only proxy sidecar on the selected Kubernetes pod.
   The sidecar hot-reloads its cert-manager-projected leaf and forwards only over pod loopback.
   ALB target TLS provides confidentiality but does not validate the workload leaf (issued by the cluster's internal CA); HMAC proves trusted-proxy key possession and request integrity on protected paths, while API Gateway IAM authenticates the original caller.
7. Backend middleware validates freshness, integrity, and process-local nonce
   replay before serving the request
8. The Lambda returns the buffered upstream response to the caller

Only safe read-only methods (`GET`, `HEAD`, `OPTIONS`) use bounded exponential
backoff for 429/502/503/504 or transport failures (a refused, reset or
cut-short connection, or a timeout), and each retry is signed afresh because
the backend refuses a reused nonce with 403. Mutating methods are attempted
once so the proxy cannot duplicate a successful write whose response was lost,
with one narrow exception: the ALB's own `503 Service Temporarily Unavailable`
page, which the load balancer serves before selecting a target when it has
none to hand the request to. That write provably never reached the backend, so
the proxy replays it within the same attempt budget. The page is recognized by
its exact body, and any `Server` header must be `awselb/2.0`; a target's 503,
an ALB 502/504 (produced after a target was selected), and transport failures
are still never replayed. A transport failure that ends the request is a
`503 Service unavailable` when the connection could not be opened or was
dropped and a `504 Gateway timeout` when the backend did not answer in time.

A request path with a `.` or `..` segment, literal or percent-encoded, is
refused with `400` before anything is forwarded (`has_dot_segment` in
`proxy_utils.py`).

## Input

API Gateway proxy event (httpMethod, path, queryStringParameters, headers, body).

## Output

API Gateway proxy response (statusCode, headers, body).

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `GLOBAL_ACCELERATOR_ENDPOINT` | Yes | DNS name of the Global Accelerator |
| `SECRET_ARN` | Yes | ARN of the Secrets Manager secret containing the backend HMAC signing key |
| `PROXY_MAX_RETRIES` | No | Max attempts per request (default: 3); read-only methods spend them on any retryable answer, mutating methods only on the ALB's own 503 page |
| `PROXY_RETRY_BACKOFF_BASE` | No | Base backoff in seconds (default: 0.3) |
| `PROXY_CONNECT_TIMEOUT_SECONDS` | No | Longest one resolved address may take to connect and finish the TLS handshake, in seconds (default: 5, bounds 0.5–28); each attempt also caps it at its remaining budget divided by the address count |
| `SECRET_CACHE_TTL_SECONDS` | No | Normal signing-key cache TTL in seconds (default: 300) |
| `SECRET_CACHE_MAX_STALE_SECONDS` | No | Maximum bounded stale-key age during refresh failures (default: 900) |
| `SECRET_CACHE_RETRY_SECONDS` | No | Minimum delay between failed refresh attempts (default: 5) |
| `BACKEND_TLS_SERVER_NAME` | Yes | Stable private certificate identity sent through SNI and asserted during verification |
| `BACKEND_TLS_ROOT_CA_PARAMETER` | Yes | [SSM](https://docs.aws.amazon.com/systems-manager/latest/userguide/what-is-systems-manager.html) parameter containing public CA roots only |
| `BACKEND_TLS_ROOT_CA_REGION` | Yes | Region containing the public trust parameter |
| `BACKEND_TLS_CA_CACHE_TTL_SECONDS` | No | Normal public-trust refresh interval |
| `BACKEND_TLS_CA_MAX_STALE_SECONDS` | No | Maximum bounded stale-trust interval |

## IAM Permissions

- `secretsmanager:GetSecretValue` on the HMAC secret ARN
- `ssm:GetParameter` on the exact public root trust parameter

The role cannot read the root private-key secret or use its [KMS](https://docs.aws.amazon.com/kms/latest/developerguide/overview.html) key.

## Dependencies

- `urllib3`, `boto3` (see `requirements.txt`)
- `proxy_utils.py` — shared secret caching, HMAC signing, and HTTPS forwarding utilities
- `backend_tls.py` — synchronized from `lambda/tls-shared/`; strict public-trust loading, TLS 1.3 only, SNI, and hostname verification
- `openssl.cnf` — synchronized from `lambda/tls-shared/`; named by the function's `OPENSSL_CONF`, it makes the handshake offer the X25519MLKEM768 post-quantum key exchange group first ([Key Exchange](../tls-shared/README.md#key-exchange))
