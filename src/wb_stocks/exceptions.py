class WBStocksError(Exception):
    pass


class ConfigurationError(WBStocksError):
    pass


class CatalogError(WBStocksError):
    pass


class RunAlreadyRunning(WBStocksError):
    pass


class WBRequestError(WBStocksError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
