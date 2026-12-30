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

## What stays public

Some paths answer without credentials in every authentication mode:

- `/healthz` and `/readyz` sit at the root of the application, outside the
  context path, so an orchestrator can probe the service.
- The OpenAPI document under the context path stays readable, because a client
  needs it to learn how to call the API and how to authenticate.

Everything else under the context path needs the API key or a valid bearer
token when an authentication mode is on.
