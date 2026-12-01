import io
import json
import os
from unittest.mock import patch

from bot import ai_summary


with patch.dict(os.environ, {"CRM_AI_ENABLED": "false"}, clear=True):
    assert not ai_summary.ai_enabled()
    try:
        ai_summary.summarize("test")
    except ValueError:
        pass
    else:
        raise AssertionError("Disabled integration accepted input")

env = {"CRM_AI_ENABLED": "true", "OPENAI_API_KEY": "fake-key", "OPENAI_MODEL": "test-model"}
response = {"status": "completed", "output": [{"type": "message", "content": [
    {"type": "output_text", "text": "Summary of synthetic text"}
]}]}
with patch.dict(os.environ, env, clear=True), patch.object(
    ai_summary, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())
) as send:
    assert ai_summary.summarize("synthetic") == "Summary of synthetic text"
    request = send.call_args.args[0]
    assert request.full_url == "https://api.openai.com/v1/responses"
    payload = json.loads(request.data)
    assert payload["store"] is False and payload["input"] == "synthetic"
    assert "tools" not in payload

print("PASS: opt-in, request, and response parsing without network access")
