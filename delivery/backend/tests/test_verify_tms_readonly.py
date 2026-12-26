from scripts.verify_tms_readonly import _shape


def test_response_shape_contains_types_but_no_values():
    result = _shape({"name": "private", "items": [{"phone": "9999999999"}], "ok": True})
    assert result == {
        "name": "<str>",
        "items": {"type": "list", "length": 1, "item_shape": {"phone": "<str>"}},
        "ok": "<bool>",
    }
    assert "private" not in repr(result)
    assert "9999999999" not in repr(result)

