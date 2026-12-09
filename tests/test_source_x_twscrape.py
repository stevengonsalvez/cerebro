import asyncio
import logging

import pytest

from cerebro.sources import x_twscrape

NoAccountError = pytest.importorskip("twscrape.accounts_pool").NoAccountError


MAX_CALLS = 50   # far above any bounded run; unbounded polling hits this and fails fast


class FakePool:
    def __init__(self, free_after_polls=None, locked=True):
        self.polls, self.free_after, self.locked = 0, free_after_polls, locked

    async def get_for_queue(self, queue):
        self.polls += 1
        assert self.polls <= MAX_CALLS, "unbounded polling"
        if self.free_after is not None and self.polls > self.free_after:
            return "acct"

    async def next_available_at(self, queue):
        return "12:00:00" if self.locked else None


@pytest.fixture
def naps(monkeypatch):
    seen = []

    async def fake_sleep(s):
        seen.append(s)
        assert len(seen) <= MAX_CALLS, "unbounded sleeping"

    monkeypatch.setattr(x_twscrape.asyncio, "sleep", fake_sleep)
    return seen


def test_brief_rate_limit_is_waited_out(naps):
    wait = x_twscrape._bounded_wait(FakePool(free_after_polls=3), 60)
    assert asyncio.run(wait("SearchTimeline")) == "acct"
    assert naps == [5, 5, 5]


def test_wait_is_bounded_and_warns_once(naps, caplog):
    wait = x_twscrape._bounded_wait(FakePool(), 12, step_s=5)   # locked for good
    with caplog.at_level(logging.WARNING, logger=x_twscrape.log.name):
        for _ in range(2):                  # two queries: the second skips with no further wait
            with pytest.raises(NoAccountError):
                asyncio.run(wait("SearchTimeline"))
    assert naps == [5, 5, 2]               # budget is not a multiple of the step: last nap is clipped
    assert len([r for r in caplog.records if "skipping" in r.message]) == 1


def test_unusable_account_skips_without_waiting(naps):
    wait = x_twscrape._bounded_wait(FakePool(locked=False), 60)   # no active account
    with pytest.raises(NoAccountError):
        asyncio.run(wait("SearchTimeline"))
    assert naps == []
