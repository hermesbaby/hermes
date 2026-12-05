import tempfile

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse


class UploadLimitMiddleware:
    def __init__(self, app, limit, temp_directory=None):
        self.app = app
        self.limit = limit
        self.temp_directory = temp_directory

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "PUT":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = 0
        if length > self.limit:
            await JSONResponse({"detail": "Upload exceeds configured limit"}, status_code=413)(scope, receive, send)
            return

        try:
            body = tempfile.TemporaryFile(dir=self.temp_directory)
        except OSError:
            await JSONResponse({"detail": "Unable to buffer upload"}, status_code=507)(scope, receive, send)
            return
        with body:
            try:
                total = 0
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    total += len(chunk)
                    if total > self.limit:
                        await JSONResponse({"detail": "Upload exceeds configured limit"}, status_code=413)(scope, receive, send)
                        return
                    await run_in_threadpool(body.write, chunk)
                    if not message.get("more_body", False):
                        break
                await run_in_threadpool(body.seek, 0)
            except OSError:
                await JSONResponse({"detail": "Unable to buffer upload"}, status_code=507)(scope, receive, send)
                return

            async def replay():
                chunk = await run_in_threadpool(body.read, 65536)
                return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

            await self.app(scope, replay, send)
