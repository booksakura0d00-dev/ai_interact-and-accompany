class AppError(Exception):
    """只携带可公开的错误信息，不能把上游异常正文传进来。"""

    def __init__(self, code: str, message: str, status_code: int = 503, retryable: bool = False):
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        super().__init__(message)
