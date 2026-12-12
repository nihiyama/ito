import pytest

from core.schemas.materials import material_request
from core.schemas.worker import ModelFailure


def test_explicit_source_operation_parsing():
    change = material_request("@ito S2を main に更新して", [])
    assert change["number"] == 2 and change["ref"] == "main"
    parsed = material_request("@ito https://git.example/repo.git の feature/x、src/ を確認して", [])
    assert parsed["ref"] == "feature/x" and parsed["path"] == "src/"
    parsed = material_request("@ito https://git.example/S3.git ref S1 path docs/S2 を確認して", [])
    assert parsed["number"] is None and parsed["ref"] == "S1" and parsed["path"] == "docs/S2"
    assert material_request("@ito S1とS2を確認して", [])["operation"] == "inspect"
    change = material_request("@ito S1を S3 に更新して", [])
    assert change["number"] == 1 and change["ref"] == "S3"
    assert not material_request("@ito READMEの差分を説明して。採用判断は不要です。", [])[
        "review_required"
    ]
    assert not material_request("@ito 資料の値を教えて。レビューは必要ありません。", [])[
        "review_required"
    ]
    assert not material_request("@ito 自動承認と事前承認の説明を教えて。採用判断は不要です。", [])[
        "review_required"
    ]
    assert material_request("@ito この案を承認してください。", [])["review_required"]
    assert material_request("@ito 採用判断は不要ですが、品質レビューをお願いします。", [])[
        "review_required"
    ]
    for invalid in ["@ito 差し替えて", "@ito S1 S2を除外して", "@ito S1を更新して除外して"]:
        with pytest.raises(ModelFailure):
            material_request(invalid, [])
