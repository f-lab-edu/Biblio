from unittest.mock import Mock

import pytest

from src import bootstrap
from src.config.settings import Settings
from src.schemas.messages import MessageType


@pytest.mark.parametrize("queues", [
    [MessageType.TRANSCRIBE_PART],
    [MessageType.ENRICH_CHUNK],
    [MessageType.TRANSCRIBE_PART, MessageType.ENRICH_CHUNK],
])
def test_only_selected_adapters_are_initialized_with_their_own_locations(monkeypatch, queues):
    stt = Mock()
    vision = Mock()
    embedding = Mock()
    monkeypatch.setattr(bootstrap, "build_stt_callable", stt)
    monkeypatch.setattr(bootstrap, "GoogleSTTAdapter", Mock())
    monkeypatch.setattr(bootstrap, "GeminiVisionAdapter", vision)
    monkeypatch.setattr(bootstrap, "EmbeddingClient", embedding)
    settings = Settings.model_construct(
        gcp_project_id="offline", stt_location="us", vision_location="global", worker_queues=queues,
    )
    context = bootstrap.ProductionContext(engine=Mock())
    handlers = bootstrap.WorkerHandlers(settings, Mock(), Mock(), context)
    handlers.storage = Mock()

    handlers.build(bootstrap.consumer_loop_specs(settings))

    assert stt.call_count == int(MessageType.TRANSCRIBE_PART in queues)
    assert vision.call_count == int(MessageType.ENRICH_CHUNK in queues)
    if stt.called:
        assert stt.call_args.kwargs["location"] == "us"
    if vision.called:
        assert vision.call_args.kwargs["location"] == "global"
    embedding.assert_not_called()
