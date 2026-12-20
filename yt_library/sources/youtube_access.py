"""Shared signals for rejected YouTube observations and verification challenges."""

from typing import Literal


class YouTubeAuthenticationError(RuntimeError):
    def __init__(
        self, message: str, diagnostics: str = "", *, status: Literal["expired", "rejected"] = "rejected",
    ) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics
        self.status = status


class YouTubeBotChallenge(YouTubeAuthenticationError):
    """An explicit anti-bot response, independent of cookie validity."""

    def __init__(self) -> None:
        super().__init__("YouTube requested verification that the viewer is not a bot.")


def youtube_bot_challenge_message(message: str) -> bool:
    text = message.casefold().replace("’", "'")
    return "confirm you're not a bot" in text or "our systems have detected unusual traffic" in text
