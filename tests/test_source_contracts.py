import pytest

from core.schemas.worker import bind_citations, bind_material_tools, request, reservation


@pytest.mark.parametrize("purpose", ["source_prepare", "general", "reply_edit"])
def test_structured_citation_choices_are_bound_to_read_evidence(purpose):
    value = request([{"role": "user", "content": "synthetic"}], purpose=purpose)
    labels = ["S1v2:head::L1-4"]
    bind_citations(value, labels)
    schema = value["text"]["format"]["schema"]
    target = schema["$defs"]["SourcePoint"] if purpose == "source_prepare" else schema
    assert target["properties"]["citations"]["items"]["enum"] == labels
    assert target["properties"]["citations"]["minItems"] == 1
    fresh = request([{"role": "user", "content": "another case"}], purpose=purpose)
    assert "S1v2:head::L1-4" not in str(fresh)


def test_visual_source_reservation_uses_full_context_and_long_band_upper_bound():
    value = request([{"role": "user", "content": "synthetic"}], purpose="source_prepare")
    upper, amount = reservation(value)
    assert upper == 1_050_000 and amount == 265_572_000


def test_unread_sources_cannot_produce_structured_facts_or_concerns():
    value = request([{"role": "user", "content": "synthetic"}], purpose="source_prepare")
    bind_citations(value, [])
    properties = value["text"]["format"]["schema"]["properties"]
    assert properties["facts"]["maxItems"] == 0 and properties["concerns"]["maxItems"] == 0
    assert "answer" not in properties["action"]["enum"]


def test_attachment_display_name_cannot_be_emitted_as_a_read_path():
    value = request([], purpose="source_prepare")
    bind_material_tools(
        value,
        [{"number": 2, "version": 3, "kind": "markdown", "name": "design-1.md", "path": ""}],
    )
    read = next(t for t in value["tools"] if t["name"] == "read_material")
    properties = read["parameters"]["properties"]
    assert properties["path"]["enum"] == [""]
    assert properties["number"]["enum"] == [2]
    assert properties["version"]["enum"] == [3]
    # A subsequent Git case must retain its separately authorized repository paths.
    other = request([], purpose="source_prepare")
    bind_material_tools(other, [{"number": 1, "version": 1, "kind": "git"}])
    read = next(t for t in other["tools"] if t["name"] == "read_material")
    assert "enum" not in read["parameters"]["properties"]["path"]
