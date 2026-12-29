"""One retry clock per source. Waiting jobs hold no download tickets."""
import asyncio
import logging
from time import monotonic, time

STEPS = (60, 120, 300, 600, 1800, 3600)
logger = logging.getLogger(__name__)


def next_delay(current):
    return next((value for value in STEPS if value > current), STEPS[-1])


async def interruptible(event, delay, sleep=asyncio.sleep):
    timer = asyncio.create_task(sleep(delay))
    wake = asyncio.create_task(event.wait())
    try:
        await asyncio.wait((timer, wake), return_when=asyncio.FIRST_COMPLETED)
        if timer.done():
            timer.result()
        return not event.is_set()
    finally:
        timer.cancel()
        wake.cancel()
        await asyncio.gather(timer, wake, return_exceptions=True)


class RetryRounds:
    def __init__(self, site):
        self.site = site
        self.store = None
        self.pending = set()
        self.failed = set()
        self.changed = asyncio.Event()
        self._clear()

    def _clear(self):
        self.number = 1
        self.checked = 0
        self.delay = 0
        self.deadline = 0
        self.after_hour = self.reported = False

    def restore(self, store):
        self.store = store
        state = store.load_round(self.site)
        if not state:
            return
        self.failed = set(state['failed']).intersection(store.entries)
        if not self.failed and not set(state.get('pending', ())).intersection(store.entries):
            store.save_round(self.site, None)
            return
        self.number = state['number']
        self.checked = state['checked']
        self.delay = state['delay']
        self.after_hour = state['after_hour']
        self.reported = state['reported']
        if state['expiry']:
            self.deadline = monotonic() + max(0, min(self.delay, state['expiry'] - time()))

    def _signal(self, *, wake=True):
        if wake:
            self.changed.set()
            self.changed = asyncio.Event()
        if self.store:
            try:
                self.store.save_round(self.site, dict(
                    failed=list(self.failed), pending=list(self.pending), number=self.number, checked=self.checked,
                    delay=self.delay, after_hour=self.after_hour, reported=self.reported,
                    expiry=time() + self.remaining if self.deadline else 0,
                ) if self.failed or self.number > 1 else None)
            except Exception as exc:
                logger.warning('round_save_failed site=%s type=%s', self.site, type(exc).__name__)

    @property
    def remaining(self):
        return max(0, self.deadline - monotonic())

    def register(self, key):
        if key not in self.failed:
            self.pending.add(key)

    def complete(self, key, *, retry=False):
        if key in self.pending:
            self.checked += 1
        self.pending.discard(key)
        if retry:
            self.failed.add(key)
        else:
            self.failed.discard(key)
        if not self.failed:
            self.deadline = 0
            if not self.pending:
                self._clear()
        self._signal(wake=not self.pending)

    def _advance(self):
        self.after_hour = self.delay == STEPS[-1]
        self.pending.update(self.failed)
        self.failed.clear()
        self.deadline = self.checked = 0
        self.number += 1
        self._signal()

    def reset(self):
        self.delay = 0
        self.after_hour = self.reported = False
        if self.deadline or (self.failed and not self.pending):
            self._advance()
        else:
            self._signal()

    async def wait(self, key, notify):
        # Let the next restored admin retry register before closing the pass.
        await asyncio.sleep(0)
        while key in self.failed:
            if not self.pending and not self.deadline:
                self.delay = next_delay(self.delay)
                self.deadline = monotonic() + self.delay
                self._signal()
            if self.deadline and self.after_hour and not self.reported and notify and notify[1]:
                self.reported = True
                self._signal()
                try:
                    await notify[0].send_message(notify[1],
                        f'{self.site} · после часового ожидания и повторной проверки '
                        f'осталось работ в очереди: {len(self.failed)}. /queue · /resetwait')
                except Exception as exc:
                    logger.warning('round_notice_failed type=%s', type(exc).__name__)
                    self.reported = False
                else:
                    continue
            if key not in self.failed:
                break
            if self.deadline and not self.remaining:
                self._advance()
                break
            try:
                await asyncio.wait_for(self.changed.wait(), self.remaining if self.deadline else None)
            except TimeoutError:
                pass
