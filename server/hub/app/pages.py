"""Small HTML pages shown in the browser during sign-in. They never redirect to LCA."""

from __future__ import annotations

from html import escape

from fastapi.responses import HTMLResponse

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title} - LCA Hub</title>
<style>
body {{ font-family: system-ui, sans-serif; background: #111; color: #eee;
       display: grid; place-items: center; min-height: 100vh; margin: 0; }}
main {{ max-width: 32rem; padding: 2rem; }}
h1 {{ font-size: 1.4rem; }}
</style>
</head>
<body><main><h1>{title}</h1><p>{message}</p></main></body>
</html>
"""


def page(status: int, title: str, message: str) -> HTMLResponse:
    html = _PAGE.format(title=escape(title), message=escape(message))
    return HTMLResponse(html, status_code=status, headers={"Cache-Control": "no-store"})


def refused(reason_text: str) -> HTMLResponse:
    return page(
        403,
        "Sign-in refused",
        f"You cannot sign in to LCA: {reason_text}. Ask an admin if this is wrong.",
    )


def discord_error() -> HTMLResponse:
    return page(
        502,
        "Discord sign-in failed",
        "Discord did not complete the sign-in. Close this tab and try again from LCA.",
    )


def expired() -> HTMLResponse:
    return page(
        400,
        "Sign-in expired",
        "This sign-in link is no longer valid. Close this tab and start again from LCA.",
    )


def not_configured() -> HTMLResponse:
    return page(503, "Sign-in unavailable", "Sign-in is not set up on this hub yet.")
