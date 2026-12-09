"""Regression (2026-12-05): consumer batch size = worker_concurrency.

nats-py 2.11.0 `_fetch_n` holds an already-delivered message until the batch
fills or the fetch timeout (5s) passes. With sentence-level messages (~1 per
6s) batch=5 added a median 2.89s NATS wait (dev replay, observation-2026-12-05).
"""
import asyncio
from unittest import mock

from src import compose


def test_build_uses_single_worker_so_fetch_returns_per_message():
    consumer = mock.MagicMock()
    consumer.connect = mock.AsyncMock()
    consumer.run = mock.AsyncMock()
    consumer.close = mock.AsyncMock()
    with mock.patch.object(compose, 'TranscriptConsumer', return_value=consumer) as ctor:
        asyncio.run(compose.build(
            hub=mock.MagicMock(),
            separator=mock.MagicMock(),
            nats_config={
                'nats_url': 'nats://x:4222',
                'nats_subject': 's.*',
                'nats_stream_name': 'S',
                'nats_consumer_name': 'c',
            },
        ))
    assert ctor.call_args.kwargs['worker_concurrency'] == 1
