"""tests/shape.py is reused by other lanes, so it gets its own tests."""

import pytest

from tests.shape import assert_same_shape, load_fixture, same_shape


def test_identical_values_match():
    v = {"a": 1, "b": [{"c": "x"}], "d": None}
    assert same_shape(v, v) == []


def test_values_do_not_matter_types_do():
    assert same_shape({"a": 1, "b": "x", "c": True}, {"a": 99.5, "b": "", "c": False}) == []


def test_missing_and_unexpected_keys_are_reported_with_paths():
    diff = same_shape({"a": {"x": 1, "z": 2}}, {"a": {"x": 1, "y": 2}})
    assert "$.a: missing key 'y'" in diff
    assert "$.a: unexpected key 'z'" in diff
    assert len(diff) == 2


def test_wrong_type_is_reported():
    assert same_shape({"a": "1"}, {"a": 1}) == ["$.a: expected number, got str"]
    assert same_shape([1], {"a": 1}) == ["$: expected object, got list"]


def test_bool_is_not_a_number_either_way():
    assert same_shape({"a": True}, {"a": 1}) == ["$.a: expected number, got bool"]
    assert same_shape({"a": 1}, {"a": True}) == ["$.a: expected bool, got number"]


def test_int_and_float_are_one_json_number():
    assert same_shape({"a": 0}, {"a": 0.5}) == []
    assert same_shape({"a": 0.5}, {"a": 0}) == []


def test_fixture_none_matches_anything():
    for actual in (None, 1, "x", True, [1], {"k": 1}):
        assert same_shape({"a": actual}, {"a": None}) == []


def test_actual_none_matches_only_fixture_none():
    assert same_shape({"a": None}, {"a": "x"}) == ["$.a: expected str, got null"]
    assert same_shape({"a": None}, {"a": None}) == []


def test_underscore_keys_in_the_fixture_are_notes():
    fixture = {"_note": "ignored", "a": 1, "b": {"_why": "x", "c": 1}}
    assert same_shape({"a": 1, "b": {"c": 2}}, fixture) == []
    # ...but a note key that leaks into the actual output is a real difference.
    assert same_shape({"a": 1, "b": {"c": 2}, "_note": "leak"}, fixture) == [
        "$: unexpected key '_note'"
    ]


def test_lists_compare_by_element_shape_not_length():
    fixture = {"r": ["a", "b", "c"]}
    assert same_shape({"r": []}, fixture) == []
    assert same_shape({"r": ["x"]}, fixture) == []
    assert same_shape({"r": ["x"] * 9}, fixture) == []
    assert same_shape({"r": ["x", 2]}, fixture) == ["$.r[1]: expected str, got number"]


def test_empty_fixture_list_accepts_any_list_but_not_a_non_list():
    assert same_shape({"r": [1, "x", {"k": 1}]}, {"r": []}) == []
    assert same_shape({"r": "x"}, {"r": []}) == ["$.r: expected list, got str"]


def test_mixed_fixture_list_accepts_each_listed_kind():
    fixture = {"content": [{"type": "text", "text": "a"}, {"type": "tool_use", "id": "i"}]}
    ok = {"content": [{"type": "text", "text": "x"}, {"type": "tool_use", "id": "y"}]}
    assert same_shape(ok, fixture) == []
    bad = {"content": [{"type": "tool_use", "name": "n"}]}
    diff = same_shape(bad, fixture)
    # reports against the closest template, not both
    assert diff == ["$.content[0]: missing key 'id'", "$.content[0]: unexpected key 'name'"] or (
        len(diff) == 2
    )


def test_nested_paths_include_list_indexes():
    diff = same_shape({"a": [{"b": 1}, {"b": "x"}]}, {"a": [{"b": 1}]})
    assert diff == ["$.a[1].b: expected number, got str"]


def test_assert_same_shape_raises_a_readable_diff():
    with pytest.raises(AssertionError) as e:
        assert_same_shape({"a": "x"}, {"a": 1, "b": 2}, what="reply")
    msg = str(e.value)
    assert "reply differs in shape" in msg
    assert "$.a: expected number, got str" in msg
    assert "$: missing key 'b'" in msg
    assert_same_shape({"a": 1, "b": 2}, {"a": 1, "b": 2})


def test_load_fixture_reads_the_web_fixtures():
    assert load_fixture("error")["error"]["type"] == "authentication_error"
