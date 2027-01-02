---
icon: material/shield-lock-outline
---

# :material-shield-lock-outline: Security choices an operator should know

fastgeoapi makes a few security decisions for you, and some of them limit
what a client can do. This page lists them, with the clients they affect and,
where one exists, the way to change them.

## Browser clients on another origin

Every origin may call the API. A response to a cross-origin request carries
`Access-Control-Allow-Origin: *` and never `Access-Control-Allow-Credentials`.
When a script asks the browser to add its own credentials (cookies, the Basic
login it manages itself, TLS client certificates), the browser keeps the
response from the script. A request that needs a preflight is not sent at all.
A simple request, such as a GET, still leaves with whatever cookies the
SameSite rules allow. CORS decides who may read an answer, and it cannot stop
a request from reaching the server.

The credentials fastgeoapi checks travel in headers that the client sets: the
`X-API-KEY` header or an `Authorization: Bearer` token. For the browser these
are ordinary headers, and the preflight answer allows them. A web client on
any origin reaches a protected API by sending its key or token.

| Client                                                                                                             | Works                           |
| ------------------------------------------------------------------------------------------------------------------ | ------------------------------- |
| A web map on another domain (MapStore, OpenLayers, Leaflet) that sends `X-API-KEY` or a bearer token from its code | yes                             |
| fastgeoapi's HTML pages, Swagger UI and the OAuth consent pages of the MCP server, all on the same origin          | yes                             |
| QGIS, QField, curl, scripts and MCP clients that run outside a browser, where CORS does not apply                  | yes                             |
| A web app on another domain that relies on cookies of the fastgeoapi domain, or on the browser's Basic login       | no                              |
| A client library set to `withCredentials: true` or `credentials: "include"`                                        | no, until the option is removed |

Accepting every origin and allowing credentials at the same time would let any
site read answers sent with a visitor's cookies, so fastgeoapi never combines
the two. If a web app on another domain really needs cookies, the safe shape is
a list of named origins with credentials allowed for those origins only.
There is no setting for it: the list goes in `create_app`.

## Errors on the server

An unhandled error answers `500 Internal Server Error` with no body detail. The
traceback goes to the log, where an operator can read it. A traceback in the
response would show anyone who can trigger an error the SQL the provider ran,
the paths of the bucket and parts of the configuration.

`FASTGEOAPI_DEBUG=true`, with the `DEV_` or `PROD_` prefix of your
`ENV_STATE`, puts the traceback in the responses of the API under the context
path and of the probes. `/admin` and `/mcp` keep it in the log either way. It
is off by default in both environments, and fastgeoapi starts with any value.
Turn it on only where nobody else can reach the server. The
[how-to guide](../how-to/index.md#see-the-traceback-of-a-server-error) shows
the settings for a local run.

A request that fails validation answers `422 Unprocessable Content` with the
location of each error and the reason. The value that was sent is left out, so
a secret put in the wrong parameter does not come back in the response.

## API key

With `API_KEY_ENABLED`, a request passes when its `X-API-KEY` header holds the
value of `PYGEOAPI_KEY_GLOBAL`, set with the prefix of your `ENV_STATE`. The
comparison runs in constant time, so timing the answers can reveal at most the
length of the key, never its content. Other `PYGEOAPI_KEY_*`
variables are not keys: fastgeoapi names them in a warning at startup and
ignores them.

A request without the header gets a 401 with `{"detail": "Not authenticated"}`,
one with a wrong key `{"detail": "Invalid credentials"}`. Both carry
`WWW-Authenticate: ApiKey realm="<base URL>"`. `OPTIONS` requests pass without
the key, as they do in the bearer token mode.

## Bearer tokens

With `JWKS_ENABLED`, a bearer token is accepted when the identity provider's
keys sign it and its `exp` lies in the future. A token without `exp` is
refused, because it would never expire. fastgeoapi downloads the keys from
`OAUTH2_JWKS_ENDPOINT` and does not start if you leave it out.

Set `OAUTH2_EXPECTED_AUDIENCE`, `OAUTH2_EXPECTED_ISSUER` or both, with the
prefix of your `ENV_STATE`. Without them fastgeoapi checks only the signature
and the expiry, so a token the same identity provider issued for another
application opens this API too. The server still starts that way, with a
warning in the log.

Without a token you get a 401 with `{"detail": "Not authenticated"}` and
`WWW-Authenticate: Bearer realm="<audience>"`. The realm is the base URL when
no audience is set. `Authorization: Basic ...` counts as no token, and so does
a token sent without `Bearer` in front of it.

With a token fastgeoapi refuses, the body is
`{"detail": "Invalid credentials"}` and the header adds
`error="invalid_token"`. To find out which check failed, read the log.

fastgeoapi caches the identity provider's keys for an hour, plus one more at
most if it can't download them again. After that valid tokens get the 401 too,
so if all your clients are refused at once, see if the server can reach
`OAUTH2_JWKS_ENDPOINT`. A server with no keys yet, for example after a
restart, tries the download again at most every five seconds and refuses all
tokens until it works.

## What is public

This depends on the mode. Replace `/geoapi` with your `FASTGEOAPI_CONTEXT`.

| Path                            | No authentication | API key | Bearer tokens | OPA    |
| ------------------------------- | ----------------- | ------- | ------------- | ------ |
| `/healthz`, `/readyz`           | public            | public  | public        | public |
| `/geoapi/openapi`               | public            | public  | public        | public |
| Everything else under `/geoapi` | public            | 401     | 401           | login  |
| `/admin/config/reload`          | public            | 401     | 401           | login  |

You need `/healthz` and `/readyz` open for the orchestrator's probes. A client
reads `/geoapi/openapi` to find out how to authenticate, so it's public in
every mode. It names your collections but holds none of their data. If even
the names are confidential, block it in the proxy.

FastAPI's own `/docs`, `/redoc` and `/openapi.json` are off, because they say
nothing about the OGC API. If you add routes to the application and want them
listed there, set `FASTGEOAPI_ROOT_DOCS=true`. The pages are then public in
every mode.

Look at the last row if your API is open to everyone. Anyone who reaches the
server can also `POST` to `/admin/config/reload` and make it load the
configuration again, so block `/admin` in the proxy.

With MCP on, `/mcp` has its own login, while the server card and the OAuth
metadata under `/.well-known/` are public. Be careful with
`FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED=true`: the MCP tools then read the API
for anyone, even if you turned the API key on.

## Request size

A request body over 10 MiB gets a 413, with or without credentials. Set
`FASTGEOAPI_MAX_BODY_SIZE`, in bytes, if you need more, for example to send a
process large geometries. `0` removes the limit, and then you should set one
in the proxy.

`/mcp/token` has to read the form before it knows who is calling, so its limit
is lower: 64 KiB, in `FASTGEOAPI_MCP_TOKEN_MAX_BODY_SIZE`. With `0` the general
limit applies to it too.

## The Server header

`fastgeoapi run` and the Docker image don't send `Server: uvicorn`. Set
`UVICORN_SERVER_HEADER=true`, without the `DEV_` or `PROD_` prefix, to get it
back. If you start uvicorn yourself, pass it `--no-server-header`.

## What the CI checks

Every push and pull request runs two OWASP checks.

The first is a ZAP scan of the API itself, with the API key on. ZAP reads the
OpenAPI document to find the operations, then tries its passive and active
rules on each, the alpha ones too. A warning fails the job unless
`.zap/rules.tsv` lists its rule.

The second lints the generated document against Stoplight's OWASP API
Security Top 10 2023 ruleset, version 2.0.1. Much of what it reports comes
from the OGC schemas the document links to, and those findings never fail
the job. An error in our own documents does, unless
`.github/scripts/owasp_gate.py` accepts it.

ZAP also looks at response headers. fastgeoapi sends
`X-Content-Type-Options: nosniff`, so a browser won't treat a JSON answer as
HTML, and removes the `X-Powered-By: pygeoapi <version>` header that would
point an attacker at the flaws of one release.

Rate limiting is not done here. Configure it in the reverse proxy or the
platform.

Rules the checks don't enforce are in the table. A test fails if a check
relaxes a rule without a row for it.

| Rule                                        | Check              | Reason                                                                                                                                                        |
| ------------------------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `90004`, site isolation against Spectre     | ZAP, ignored       | Every origin may read the API, so a `Cross-Origin-Resource-Policy` header could only say `cross-origin`.                                                      |
| `100001`, unexpected content type           | ZAP, ignored       | OGC API resources have an HTML representation, and the document declares `text/html`.                                                                         |
| `owasp:api4:2023-string-limit`              | OpenLint, warning  | The findings sit in the OGC schemas the document references, which predate the rule.                                                                          |
| `owasp:api4:2023-string-restricted`         | OpenLint, warning  | As above.                                                                                                                                                     |
| `owasp:api4:2023-array-limit`               | OpenLint, warning  | As above.                                                                                                                                                     |
| `owasp:api4:2023-integer-limit-legacy`      | OpenLint, warning  | As above.                                                                                                                                                     |
| `owasp:api4:2023-integer-format`            | OpenLint, warning  | As above.                                                                                                                                                     |
| `owasp:api4:2023-rate-limit`                | OpenLint, warning  | Rate limiting belongs to the proxy in front of fastgeoapi, and the warning keeps the gap visible.                                                             |
| `owasp:api8:2023-define-cors-origin`        | OpenLint, warning  | CORS is set in the application, and the document cannot declare it.                                                                                           |
| `owasp:api1:2023-no-numeric-ids`            | OpenLint, accepted | The flagged `id` and `stn_id` are queryables of the sample datasets, whose keys happen to be integers.                                                        |
| `owasp:api8:2023-no-server-http`            | OpenLint, accepted | CI builds the document against `http://localhost`. The server URL comes from `PYGEOAPI_BASEURL`, and the deployed service uses https.                         |
| `owasp:api2:2023-short-lived-access-tokens` | OpenLint, accepted | The rule asks for a `refreshUrl`. The oauth2 scheme has only the client credentials flow, where the server issues no refresh token (RFC 6749, section 4.4.3). |
