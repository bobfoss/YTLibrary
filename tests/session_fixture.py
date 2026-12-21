"""Offline Netscape exports and instrumented response streams for host session tests."""

from email.message import Message
from io import BytesIO


def netscape_cookie(domain: str, expires: int = 4102444800) -> bytes:
    return (
        "# Netscape HTTP Cookie File\n"
        f".{domain}\tTRUE\t/\tTRUE\t{expires}\tSID\tsecret-value\n"
    ).encode("utf-8")


class Response(BytesIO):
    status = 200

    def __init__(self, body: str | bytes, url: str = "https://www.youtube.com") -> None:
        super().__init__(body.encode() if isinstance(body, str) else body)
        self.headers = Message()
        self.headers["Content-Type"] = "text/html; charset=utf-8"
        self.url = url
        self.read_sizes = []

    def geturl(self) -> str:
        return self.url

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)
