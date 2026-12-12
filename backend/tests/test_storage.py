"""Storage insert and query."""

from __future__ import annotations

import time

import pytest

from fancontrol.storage import Storage


@pytest.mark.asyncio
async def test_insert_and_history(temp_db: str):
    st = Storage(temp_db)
    await st.start()
    ts = time.time()
    await st.enqueue_samples([(ts, "cpu0_temp", 55.0), (ts + 1, "cpu0_temp", 56.0)])
    await st.flush()
    series = await st.query_history(["cpu0_temp"], ts - 1, ts + 2, res="raw")
    assert len(series) == 1
    assert len(series[0].points) == 2
    await st.stop()