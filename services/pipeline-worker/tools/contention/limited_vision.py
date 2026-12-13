"""실제 연동 확인용 Gemini 요청을 전송 전에 누적 기록한다."""

import fcntl
import os
from pathlib import Path

import httpx

from .replay import ART, checked

GEMINI_LIMIT = 50
LEDGER = ART / "gemini-attempts.log"


class GeminiBudgetExceeded(RuntimeError):
    retryable = False
    code = "GEMINI_BUDGET_EXCEEDED"


def reserve_attempt(path: Path) -> int:
    # 프로세스가 전송 직후 종료돼도 같은 번호를 다시 쓸 수 없게 한다.
    with path.open("a+b") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        ledger.seek(0)
        lines = ledger.readlines()
        for number, line in enumerate(lines, 1):
            if line != f"{number}\n".encode():
                raise GeminiBudgetExceeded("호출 기록이 손상되어 추가 전송을 차단했습니다.")
        if len(lines) >= GEMINI_LIMIT:
            raise GeminiBudgetExceeded("Gemini 누적 50회에 도달했습니다.")
        number = len(lines) + 1
        ledger.write(f"{number}\n".encode())
        ledger.flush()
        os.fsync(ledger.fileno())
        return number


class LimitedGeminiTransport(httpx.AsyncHTTPTransport):
    def __init__(self, endpoint: str, record) -> None:
        super().__init__(retries=0, trust_env=False)
        self._endpoint = httpx.URL(endpoint)
        self._record = record

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url != self._endpoint:
            raise ValueError("허용하지 않은 Gemini 요청입니다.")
        number = reserve_attempt(checked(LEDGER))
        self._record("gemini_send", number)
        response = await super().handle_async_request(request)
        self._record("gemini_http", number, status=response.status_code)
        return response
