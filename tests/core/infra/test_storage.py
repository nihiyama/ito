from uuid import uuid4

import pytest

from core.infra.storage import SourceStore
from core.schemas.worker import ModelFailure


def test_store_versions_are_read_only_and_case_purge_does_not_follow_links(tmp_path):
    store = SourceStore(tmp_path / "store")
    a, b = uuid4(), uuid4()
    stage = store.stage(a)
    (stage / "original").write_text("synthetic")
    key = store.commit(a, stage, uuid4())
    assert store.path(key).joinpath("original").stat().st_mode & 0o222 == 0
    other = store.stage(b)
    (other / "keep").write_text("other case")
    store.case(a).joinpath("outside").symlink_to(other, target_is_directory=True)
    store.purge(a)
    assert (other / "keep").read_text() == "other case"
    assert not store.case(a).exists()
    with pytest.raises(ModelFailure):
        store.path("../escape")
    with pytest.raises(ModelFailure):
        store.path("/absolute")
    store.purge(a)
