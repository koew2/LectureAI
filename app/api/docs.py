"""Administrator-only API documentation with local, versioned resources."""

from html import escape

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.api.deps import require_docs_admin

router = APIRouter(include_in_schema=False, dependencies=[Depends(require_docs_admin)])
DOCS_HEADERS = {"Cache-Control": "no-store"}
DOCS_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "base-uri 'none'; frame-src 'none'; frame-ancestors 'none'; form-action 'self'"
)
SCHEMA_PATH = "/openapi.json"
OAUTH_REDIRECT_PATH = "/docs/oauth2-redirect"
DOCS_ASSETS = "/assets/docs"
SWAGGER_ASSETS = f"{DOCS_ASSETS}/swagger-ui-5.36.0"
REDOC_ASSETS = f"{DOCS_ASSETS}/redoc-2.5.3"


def docs_page(
    root: str, title: str, content: str, *, head: str = "", allow_worker: bool = False
) -> HTMLResponse:
    headers = {
        **DOCS_HEADERS,
        "Content-Security-Policy": DOCS_CSP + ("; worker-src blob:" if allow_worker else ""),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  <link rel="icon" type="image/svg+xml" href="{root}/assets/lectureai.svg">
  {head}
</head>
<body>
  {content}
</body>
</html>""",
        headers=headers,
    )


@router.get("/docs", response_class=HTMLResponse)
async def swagger_ui(request: Request) -> HTMLResponse:
    root = escape(request.scope.get("root_path", "").rstrip("/"))
    return docs_page(
        root,
        f"{request.app.title} – Swagger UI",
        f"""
  <div id="swagger-ui" data-schema="{root}{SCHEMA_PATH}"
       data-oauth-redirect="{root}{OAUTH_REDIRECT_PATH}"></div>
  <script src="{root}{SWAGGER_ASSETS}/swagger-ui-bundle.js"
          integrity="sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
          defer></script>
  <script src="{root}{DOCS_ASSETS}/swagger-init.js" defer></script>
        """,
        head=f"""
  <link rel="stylesheet" href="{root}{SWAGGER_ASSETS}/swagger-ui.css"
        integrity="sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc">
        """,
    )


@router.get(SCHEMA_PATH)
async def openapi_schema(request: Request) -> JSONResponse:
    return JSONResponse(request.app.openapi(), headers=DOCS_HEADERS)


@router.get("/redoc", response_class=HTMLResponse)
async def redoc(request: Request) -> HTMLResponse:
    root = escape(request.scope.get("root_path", "").rstrip("/"))
    return docs_page(
        root,
        f"{request.app.title} – ReDoc",
        f"""
  <noscript>ReDoc requires JavaScript to display the documentation.</noscript>
  <redoc spec-url="{root}{SCHEMA_PATH}"></redoc>
  <script src="{root}{REDOC_ASSETS}/redoc.standalone.js"
          integrity="sha384-xiEssMQFSpSfLbzRZCGfxxIM5QDb2DTrU6vyoZdp2sV1L6pmOMy6MpTtUoLbpC96"
          defer></script>
        """,
        head="<style>body { margin: 0; }</style>",
        allow_worker=True,
    )


@router.get(OAUTH_REDIRECT_PATH, response_class=HTMLResponse)
async def swagger_oauth_redirect(request: Request) -> HTMLResponse:
    root = escape(request.scope.get("root_path", "").rstrip("/"))
    return docs_page(
        root,
        "Swagger UI OAuth redirect",
        f"""
  <script src="{root}{SWAGGER_ASSETS}/oauth2-redirect.js"
          integrity="sha384-XuY48ztmqRBrZqX+bDrPUqkTumNohu9Bl+yztOEp/hDTS5qXIApmbiD04MrTFpjk"
          defer></script>
        """,
    )
