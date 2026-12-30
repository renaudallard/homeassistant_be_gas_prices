# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""How an address, an error or a supplier's text is quoted in a message.

A message reaches ``last_error``, the Repairs cards, the diagnostics and the
log, and what it quotes is the server's to choose.
"""

from __future__ import annotations

from urllib.parse import quote

import aiohttp

# How much of an address, or of an error, a message shows. A link read off a
# page can be as long as the page, and aiohttp's error for a malformed answer
# quotes the whole chunk the server sent; a message reaches last_error, the
# Repairs cards, the diagnostics and the log. The longest real address,
# Elegant's archive, was 358 characters on 6 November 2026.
_SHOWN = 500


def shown_text(text: str) -> str:
    """``text`` cut to :data:`_SHOWN` characters, for a message.

    Half a surrogate pair, which pypdf reads off a font map naming one and a
    JSON listing can hold, shows as "?": Home Assistant cannot send a state
    holding one, so the sensor quoting it went missing from the frontend.
    """
    cut = text if len(text) <= _SHOWN else f"{text[:_SHOWN]}..."
    return cut.encode("utf-8", "replace").decode("utf-8")


def shown_url(url: str) -> str:
    """``url`` as a message quotes it, cut like any other text (:func:`shown_text`).

    Percent-encoded wherever a URL may not hold the character as it is, so
    markup that a page put in a link reaches a Repairs card as escapes
    rather than as a link or an image there.
    """
    return shown_text(quote(url, safe=":/?#@!$&'()*+,;=%~", errors="replace"))


def error_text(err: BaseException) -> str:
    """The exception's message, or its class name when it carries none.

    aiohttp raises its timeouts argless, and ``str()`` of an argless
    exception is ``""``. Interpolated into a message that ends in ``": "``
    that produced a user-facing sentence trailing off after the colon, on
    all three surfaces that show ``last_error``: the ``snapshot_stale``
    Repairs card, the ``current_price`` sensor attribute, and diagnostics.
    Naming the class is the smallest thing that stays informative: the
    caller's own prefix already says what was being attempted.

    A ClientResponseError, TooManyRedirects among them, gives its class and
    status alone: on an answer it could not parse, aiohttp quotes the
    offending status line, header or chunk, which is the server's to choose.
    A status of 0 is aiohttp's default, TooManyRedirects', and is left out.
    A ServerDisconnectedError quotes a head cut short, reason phrase and
    headers, and a ClientPayloadError the chunk of a body it could not
    parse, so each is named alone. Anything else is cut like an address
    (:func:`shown_text`).
    """
    if isinstance(err, aiohttp.ClientResponseError) and err.status:
        return f"{type(err).__name__} {err.status}"
    if isinstance(
        err,
        aiohttp.ClientResponseError | aiohttp.ServerDisconnectedError | aiohttp.ClientPayloadError,
    ):
        return type(err).__name__
    return shown_text(str(err) or type(err).__name__)
