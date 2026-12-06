import json
from pathlib import Path
import pytest

CASES = json.loads((Path(__file__).parent / "fixtures" / "scenarios.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_handover_scenario(client, case):
    response = client.post("/api/v1/chat", json={"text": case["text"]})
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == case["status"]
    assert result["intent"]["category"] == case["category"]
