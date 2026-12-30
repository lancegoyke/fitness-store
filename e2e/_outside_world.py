"""Keeps the browser suite off the network, web fonts aside.

Pages link to third parties: Google Fonts, analytics, video embeds. A page's
`load` event waits for a stylesheet, so one slow answer from Google Fonts used
to hang `page.goto()` until it timed out, and fail whichever test was running.

Every request that isn't for the live server is answered here instead. The
fonts are downloaded once per run and replayed from memory, because the layout
tests measure real text widths; if the download fails, pages fall back to
system fonts for the whole run. Anything else is refused at once.
"""

import re
import warnings

import requests

NOT_THE_LIVE_SERVER = re.compile(r"^https?://(?!(localhost|127\.0\.0\.1)[:/])")
FONT_HOSTS = re.compile(r"^https://fonts\.(googleapis|gstatic)\.com/")
FONT_TIMEOUT_SECONDS = 5


class OutsideWorld:
    """Answers the browser's third-party requests for one test run."""

    def __init__(self, user_agent):
        # Google Fonts picks the font format by user agent.
        self._user_agent = user_agent
        self._fonts = {}

    def install(self, context):
        context.route(NOT_THE_LIVE_SERVER, self._answer)

    def _answer(self, route):
        url = route.request.url
        font = self._font(url) if FONT_HOSTS.match(url) else None
        if font is None:
            route.abort()
            return
        content_type, body = font
        route.fulfill(
            content_type=content_type,
            body=body,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    def _font(self, url):
        """The file's (content type, body), or None. Each URL is tried once."""
        if url not in self._fonts:
            self._fonts[url] = self._download(url)
        return self._fonts[url]

    def _download(self, url):
        try:
            response = requests.get(
                url,
                headers={"User-Agent": self._user_agent},
                timeout=FONT_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
        except requests.RequestException as error:
            warnings.warn(f"No web font, using system fonts: {error}", stacklevel=2)
            return None
        content_type = response.headers.get("Content-Type")
        if not content_type:
            # The browser ignores a stylesheet that doesn't say it is one.
            warnings.warn(f"No web font, {url} has no content type", stacklevel=2)
            return None
        return content_type, response.content
