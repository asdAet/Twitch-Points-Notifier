"""Domain-level application error with an HTTP status and user-safe message."""


class Problem(Exception):
    def __init__(self, status, msg):
        self.status = status
        self.msg = msg
        super().__init__(msg)
