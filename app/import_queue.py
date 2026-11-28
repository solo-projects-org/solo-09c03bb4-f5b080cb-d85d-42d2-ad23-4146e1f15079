"""导入调度闸门：同一 UTC 日串行逐份处理，跨日最多两个日期并行。

规则
----
* 每个 UTC 日一把独立的 ``threading.Lock``：同日文件按服务收齐的先后
  排队，前一份没有入库结果（成功或失败）之前，下一份不会开始 CSV 校验。
* 全局条件变量维护“处理中的日期集合”，容量为 :data:`MAX_PARALLEL_DAYS`。
  同日排队的文件阻塞在日期锁上，并不占用并行名额；只有真正开始处理的
  日期才占用一个名额，因此另一个日期的文件可以在某日大表仍在校验时
  入库。
* 全部状态都在单进程内存中，配合单进程 uvicorn 工作进程使用。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

#: 最多同时处理导入的 UTC 日数量（同日排队文件不占名额）
MAX_PARALLEL_DAYS = 2


class ImportGate:
    """导入并发闸门（进程内单例即可，线程安全）。"""

    def __init__(self, max_parallel_days: int = MAX_PARALLEL_DAYS) -> None:
        self._cond = threading.Condition()
        self._day_locks: dict[str, threading.Lock] = {}
        self._active_days: set[str] = set()
        self._waiting: dict[str, int] = {}
        self._max_parallel_days = max_parallel_days

    def _day_lock(self, day: str) -> threading.Lock:
        with self._cond:
            lock = self._day_locks.get(day)
            if lock is None:
                lock = threading.Lock()
                self._day_locks[day] = lock
            return lock

    @contextmanager
    def slot(self, day: str) -> Iterator[None]:
        """取得某日的处理槽位。

        先在日期锁上排队（同日 FIFO、串行），拿到日期锁后再等待全局
        并行名额；退出时释放名额并通知所有等候者。导入在工作线程中
        运行且不支持中途取消，等候计数在正常流程内成对维护。
        """
        with self._cond:
            self._waiting[day] = self._waiting.get(day, 0) + 1

        day_lock = self._day_lock(day)
        day_lock.acquire()  # 同日文件在此串行，前一份完成前下一份不会继续
        try:
            with self._cond:
                # 该日已在处理集合中时（理论上不会，日期锁已独占）直接复用
                while (
                    day not in self._active_days
                    and len(self._active_days) >= self._max_parallel_days
                ):
                    self._cond.wait()
                self._active_days.add(day)
                self._waiting[day] -= 1
                if self._waiting[day] <= 0:
                    del self._waiting[day]

            # 扩展点：已占名额、尚未开始 CSV 校验。默认空操作，测试用于同步。
            self.on_slot_acquired(day)
            try:
                yield
            finally:
                with self._cond:
                    self._active_days.discard(day)
                    # 唤醒等待名额的其他日期，以及刚释放日期锁后的同日下一份
                    self._cond.notify_all()
        finally:
            day_lock.release()

    def on_slot_acquired(self, day: str) -> None:
        """槽位获取后的回调，默认空操作；测试可覆写以制造确定性的并发交错。"""

    def status(self) -> dict:
        """供网页/排障查看的调度快照（不泄露文件内容）。"""
        with self._cond:
            return {
                "max_parallel_days": self._max_parallel_days,
                "active_days": sorted(self._active_days),
                "waiting_days": sorted(self._waiting),
                "waiting_counts": dict(sorted(self._waiting.items())),
            }
