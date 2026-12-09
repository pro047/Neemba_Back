from src.consumer.consumer import TranscriptConsumer
from src.separator.kss_separator import SentenceSeparator
from src.ws.websocket import WebSocketHub


async def build(hub: WebSocketHub, separator: SentenceSeparator, nats_config: dict[str, str]) -> None:
    consumer = TranscriptConsumer(
        nats_url=nats_config["nats_url"],
        nats_subject=nats_config["nats_subject"],
        stream_name=nats_config["nats_stream_name"],
        consumer_name=nats_config["nats_consumer_name"],
        separator=separator,
        # 1: worker_concurrency is also the fetch batch, and nats-py holds a
        # delivered message until the batch fills or the 5s timeout passes.
        # Translation is serial in the separator, so more workers add no speed.
        worker_concurrency=1,
    )

    await consumer.connect()
    try:
        await consumer.run()
    finally:
        await consumer.close()
