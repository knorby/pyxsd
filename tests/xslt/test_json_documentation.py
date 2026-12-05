"""Execute the JSON workflow printed in the XSLT guide."""

from pathlib import Path


def test_xslt_json_guide_example(tmp_path, monkeypatch) -> None:
    guide = Path(__file__).resolve().parents[2] / "docs" / "xslt.md"
    source = guide.read_text(encoding="utf-8")
    marker = "[example: xslt-json]: #\n```python\n"
    assert marker in source
    example = source.split(marker, 1)[1].split("\n```", 1)[0]
    monkeypatch.chdir(tmp_path)
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    assert namespace["data"] == {
        "inline": {"values": [1, True, None]},
        "file": {"values": [1, True, None]},
        "roundtrip": {"values": [1, True, None]},
    }
