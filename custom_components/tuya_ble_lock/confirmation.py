"""One outstanding request per authenticated connection and loaded manager."""

from secrets import token_urlsafe
from time import monotonic


class Confirmations:
    def __init__(self):
        self._pending = None

    def issue(self, user_id: str, target: str, action: str, revision: int,
              assignment_id: str | None = None) -> str:
        if type(revision) is not int:
            raise ValueError
        token = token_urlsafe(32)
        self._pending = (token, user_id, target, action, revision, assignment_id)
        self._deadline = monotonic() + 30
        return token

    def consume(self, token: str, user_id: str, target: str, action: str, revision: int,
                assignment_id: str | None = None) -> bool:
        pending, self._pending = self._pending, None
        return (type(revision) is int and pending == (token, user_id, target, action, revision, assignment_id)
                and monotonic() < self._deadline)
