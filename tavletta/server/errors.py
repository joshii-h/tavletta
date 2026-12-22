"""The errors of the API: an HTTP status, a stable code and a message.

The message is translated when the error is made, in the language of the
request (i18n.language() is active while a request is handled); the code
stays the same in every language, for programs. It is without the marks that
keep names intact in a right-to-left text on the screen (i18n.plain()):
clients log and compare it.
"""

from __future__ import annotations

from tavletta.i18n import _, plain


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.message = plain(message)
        super().__init__(self.message)
        self.status = status
        self.code = code

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def bad_request(message: str, code: str = "bad_request") -> ApiError:
    return ApiError(400, code, message)


def invalid_field(name: str) -> ApiError:
    return ApiError(400, "invalid_field", _("Invalid value for %s") % name)


def not_found(code: str, message: str) -> ApiError:
    return ApiError(404, code, message)
