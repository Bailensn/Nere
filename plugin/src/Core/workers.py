"""耗时操作的并发执行：最多 WORKERS 个任务同时运行，结果按输入顺序返回。"""

import asyncio

WORKERS = 5  # 同时进行的耗时操作上限


async def run_bounded(items, func, workers: int = WORKERS):
    jobs = list(items)
    if not jobs:
        return []
    results = [None] * len(jobs)
    cursor = 0

    async def worker():
        nonlocal cursor
        while cursor < len(jobs):
            index = cursor
            cursor += 1
            results[index] = await func(jobs[index])

    outcomes = await asyncio.gather(
        *(worker() for _ in range(min(max(1, workers), len(jobs)))),
        return_exceptions=True,
    )
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return results
