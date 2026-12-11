"""在退出或请求取消时等待已经启动的持久化工作结束。"""

import asyncio

from anyio import CancelScope


async def finish_started[T](work: asyncio.Future[T]) -> T:
    cancelled = False
    with CancelScope(shield=True):
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
    if cancelled and not work.cancelled():
        work.exception()
        raise asyncio.CancelledError
    return work.result()
