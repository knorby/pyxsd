"""Tests for this family score workflow (MusicXML to WAV and SVG preview).

Offline tests build a minimal partwise schema in the test file, following
the ``GPX_SUBSET_SCHEMA`` precedent in ``tests/test_example_applications.py``.
The real-score tests skip until the pinned MusicXML 4.0 schema is fetched
into the verified catalog cache.
"""

from __future__ import annotations

import io
import runpy
import sys
import wave
import xml.etree.ElementTree as ET
from functools import cache
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from examples.musicxml import download_sources, note_stats, render_preview, synthesize
from examples.musicxml.common import schemas, sources
from examples.musicxml.common.schemas import compile_schema

from pyxsd import Schema
from pyxsd.binding import ParseModes
from pyxsd.catalog import (
    Catalog,
    CatalogSettings,
    ResolvedArchive,
    ResourceVerificationError,
)
from pyxsd.formats.mxl import (
    MXL_FORMAT,
    MXL_PACKAGE_MEDIA_TYPE,
    MxlImportAdapter,
)
from pyxsd.pipeline import AdapterContext, DocumentProvenance, Occurrence, SourceRef
from pyxsd.remote import HttpClientTransport
from pyxsd.xdm import as_xdm


def test_cli_defaults_use_the_musicxml_family_root():
    family_root = Path(synthesize.__file__).resolve().parent
    for module, output_name in (
        (synthesize, "chorale.wav"),
        (render_preview, "score-preview.svg"),
        (note_stats, "note-stats.xml"),
    ):
        assert family_root / "instance.xml" == module._DEFAULT_INPUT
        assert family_root / "out" / output_name == module._DEFAULT_OUTPUT
    assert (family_root / "instance.xml").is_file()


SCORE_SCHEMA = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="score-partwise">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="part-list" minOccurs="0">
          <xs:complexType>
            <xs:sequence>
              <xs:element name="score-part" maxOccurs="unbounded">
                <xs:complexType>
                  <xs:sequence>
                    <xs:element name="part-name" type="xs:string" minOccurs="0"/>
                  </xs:sequence>
                  <xs:attribute name="id" type="xs:string" use="required"/>
                </xs:complexType>
              </xs:element>
            </xs:sequence>
          </xs:complexType>
        </xs:element>
        <xs:element name="part" maxOccurs="unbounded">
          <xs:complexType>
            <xs:sequence>
              <xs:element name="measure" maxOccurs="unbounded">
                <xs:complexType>
                  <xs:choice minOccurs="0" maxOccurs="unbounded">
                    <xs:element name="attributes">
                      <xs:complexType>
                        <xs:sequence>
                          <xs:element name="divisions" type="xs:integer"/>
                          <xs:element name="time" minOccurs="0">
                            <xs:complexType>
                              <xs:sequence>
                                <xs:element name="beats" type="xs:integer"/>
                                <xs:element name="beat-type" type="xs:integer"/>
                              </xs:sequence>
                            </xs:complexType>
                          </xs:element>
                          <xs:element name="clef" minOccurs="0">
                            <xs:complexType>
                              <xs:sequence>
                                <xs:element name="sign" type="xs:string"/>
                                <xs:element name="line" type="xs:integer"/>
                              </xs:sequence>
                            </xs:complexType>
                          </xs:element>
                        </xs:sequence>
                      </xs:complexType>
                    </xs:element>
                    <xs:element name="note">
                      <xs:complexType>
                        <xs:sequence>
                          <xs:element name="chord" minOccurs="0"/>
                          <xs:choice>
                            <xs:element name="pitch">
                              <xs:complexType>
                                <xs:sequence>
                                  <xs:element name="step" type="xs:string"/>
                                  <xs:element name="alter" type="xs:decimal" minOccurs="0"/>
                                  <xs:element name="octave" type="xs:integer"/>
                                </xs:sequence>
                              </xs:complexType>
                            </xs:element>
                            <xs:element name="rest"/>
                          </xs:choice>
                          <xs:element name="duration" type="xs:integer"/>
                          <xs:element name="voice" type="xs:string" minOccurs="0"/>
                          <xs:element name="type" type="xs:string" minOccurs="0"/>
                          <xs:element name="tie" minOccurs="0" maxOccurs="2">
                            <xs:complexType>
                              <xs:attribute name="type" type="xs:string" use="required"/>
                            </xs:complexType>
                          </xs:element>
                        </xs:sequence>
                      </xs:complexType>
                    </xs:element>
                    <xs:element name="forward">
                      <xs:complexType>
                        <xs:sequence>
                          <xs:element name="duration" type="xs:integer"/>
                        </xs:sequence>
                      </xs:complexType>
                    </xs:element>
                    <xs:element name="backup">
                      <xs:complexType>
                        <xs:sequence>
                          <xs:element name="duration" type="xs:integer"/>
                        </xs:sequence>
                      </xs:complexType>
                    </xs:element>
                    <xs:element name="sound">
                      <xs:complexType>
                        <xs:attribute name="tempo" type="xs:decimal"/>
                      </xs:complexType>
                    </xs:element>
                  </xs:choice>
                  <xs:attribute name="number" type="xs:string"/>
                </xs:complexType>
              </xs:element>
            </xs:sequence>
            <xs:attribute name="id" type="xs:string"/>
          </xs:complexType>
        </xs:element>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""


def _measure(attributes: str, body: str, number: str = "1") -> str:
    return f'<measure number="{number}">{attributes}{body}</measure>'


_DIVISIONS_TWO = (
    "<attributes><divisions>2</divisions><clef><sign>G</sign><line>2</line></clef></attributes>"
)


def _score(*parts: str) -> str:
    return f"<score-partwise>{''.join(parts)}</score-partwise>"


def _part(body: str, part_id: str = "P1") -> str:
    return f'<part id="{part_id}">{body}</part>'


TIED_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<sound tempo='96'/>"
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration>"
            "<voice>1</voice><type>quarter</type><tie type='start'/></note>"
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration>"
            "<voice>1</voice><type>quarter</type><tie type='stop'/></note>"
            "<forward><duration>4</duration></forward>",
        )
    )
)

TWO_NOTE_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>A</step><octave>4</octave></pitch><duration>2</duration>"
            "<voice>1</voice></note>"
            "<note><pitch><step>B</step><octave>4</octave></pitch><duration>2</duration>"
            "<voice>1</voice></note>",
        )
    )
)

FORWARD_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration></note>"
            "<forward><duration>4</duration></forward>"
            "<note><pitch><step>D</step><octave>4</octave></pitch><duration>2</duration></note>",
        )
    )
)

REST_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration></note>"
            "<note><rest/><duration>2</duration></note>"
            "<note><pitch><step>D</step><octave>4</octave></pitch><duration>2</duration></note>",
        )
    )
)

BACKUP_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration></note>"
            "<backup><duration>2</duration></backup>"
            "<note><pitch><step>D</step><octave>4</octave></pitch><duration>2</duration></note>",
        )
    )
)

CHORD_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration></note>"
            "<note><chord/><pitch><step>E</step><octave>4</octave></pitch>"
            "<duration>2</duration></note>"
            "<note><pitch><step>D</step><octave>4</octave></pitch><duration>2</duration></note>",
        )
    )
)

DIVISIONS_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>2</duration></note>",
        )
        + _measure(
            "<attributes><divisions>4</divisions></attributes>",
            "<note><pitch><step>C</step><octave>4</octave></pitch><duration>8</duration></note>",
            number="2",
        )
    )
)

PITCH_SCORE = _score(
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>A</step><octave>4</octave></pitch><duration>2</duration></note>"
            "<note><pitch><step>C</step><alter>1</alter><octave>4</octave></pitch>"
            "<duration>2</duration></note>"
            "<note><pitch><step>B</step><alter>-1</alter><octave>3</octave></pitch>"
            "<duration>2</duration></note>",
        )
    )
)

FOUR_PART_SCORE = _score(
    "<part-list>"
    '<score-part id="P1"><part-name>Soprano</part-name></score-part>'
    '<score-part id="P2"><part-name>Alto</part-name></score-part>'
    '<score-part id="P3"><part-name>Tenor</part-name></score-part>'
    '<score-part id="P4"><part-name>Bass</part-name></score-part>'
    "</part-list>",
    _part(
        _measure(
            _DIVISIONS_TWO,
            "<note><pitch><step>C</step><octave>5</octave></pitch><duration>2</duration></note>",
        ),
        "P1",
    ),
    _part(
        _measure(
            "<attributes><divisions>2</divisions>"
            "<clef><sign>G</sign><line>2</line></clef></attributes>",
            "<note><pitch><step>A</step><octave>4</octave></pitch><duration>2</duration></note>",
        ),
        "P2",
    ),
    _part(
        _measure(
            "<attributes><divisions>2</divisions>"
            "<clef><sign>F</sign><line>4</line></clef></attributes>",
            "<note><pitch><step>E</step><octave>3</octave></pitch><duration>2</duration></note>",
        ),
        "P3",
    ),
    _part(
        _measure(
            "<attributes><divisions>2</divisions>"
            "<clef><sign>F</sign><line>4</line></clef></attributes>",
            "<note><pitch><step>F</step><octave>2</octave></pitch><duration>2</duration></note>",
        ),
        "P4",
    ),
)

EMPTY_SCORE = _score(_part("<measure/>"))


@cache
def _schema() -> Schema:
    return Schema.compile(
        io.StringIO(SCORE_SCHEMA),
        mode=ParseModes.LAX.replace(namespaces="strict"),
    )


def _parse(xml: str):
    document = _schema().parse(io.StringIO(xml))
    assert not document.report.has_errors, [issue.message for issue in document.report.issues]
    return document


class TestNotes:
    def test_tie_pair_merges_into_one_span(self):
        found = synthesize.notes(_parse(TIED_SCORE))
        assert found == [{"part": "P1", "midi": 60, "start_q": 0.0, "dur_q": 2.0}]

    def test_forward_advances_time_without_a_note(self):
        found = synthesize.notes(_parse(FORWARD_SCORE))
        assert len(found) == 2
        assert [note["start_q"] for note in found] == [0.0, 3.0]

    def test_rest_advances_time_without_a_note(self):
        found = synthesize.notes(_parse(REST_SCORE))
        assert len(found) == 2
        assert [note["start_q"] for note in found] == [0.0, 2.0]

    def test_backup_rewinds_the_cursor(self):
        found = synthesize.notes(_parse(BACKUP_SCORE))
        assert [note["start_q"] for note in found] == [0.0, 0.0]

    def test_chord_shares_the_previous_onset(self):
        found = synthesize.notes(_parse(CHORD_SCORE))
        assert [note["start_q"] for note in found] == [0.0, 0.0, 1.0]
        assert [note["midi"] for note in found] == [60, 64, 62]

    def test_divisions_are_reread_from_later_attributes(self):
        found = synthesize.notes(_parse(DIVISIONS_SCORE))
        assert [(note["start_q"], note["dur_q"]) for note in found] == [
            (0.0, 1.0),
            (1.0, 2.0),
        ]

    def test_a4_is_midi_69_and_alter_applies(self):
        found = synthesize.notes(_parse(PITCH_SCORE))
        # A4 = 69; C♯4 = 61; B♭3 = 58.
        assert [note["midi"] for note in found] == [69, 61, 58]

    def test_empty_measure_has_no_notes(self):
        assert synthesize.notes(_parse(EMPTY_SCORE)) == []


class TestSchedule:
    def test_quarter_is_625_ms_at_96_qpm(self):
        spans = synthesize.schedule([{"part": "P1", "midi": 69, "start_q": 0.0, "dur_q": 1.0}])
        assert spans == [(0.0, 0.625, 440.0)]

    def test_tempo_scales_duration_and_start(self):
        spans = synthesize.schedule(
            [{"part": "P1", "midi": 69, "start_q": 2.0, "dur_q": 1.0}],
            tempo_qpm=120.0,
        )
        assert spans == [(1.0, 0.5, 440.0)]


class TestSynthesize:
    def test_writes_exact_wav_length_and_is_deterministic(self, tmp_path):
        document = _parse(TWO_NOTE_SCORE)
        first = synthesize.synthesize(document, tmp_path / "first.wav", sample_rate=8000)
        second = synthesize.synthesize(document, tmp_path / "second.wav", sample_rate=8000)

        # Two quarter notes at 96 qpm are 1.25 s at 8000 Hz.
        frames = round(2 * (60 / 96) * 8000)
        assert frames == 10_000
        assert len(first.read_bytes()) == 44 + frames * 2
        assert first.read_bytes() == second.read_bytes()

        with wave.open(str(first), "rb") as handle:
            assert handle.getnchannels() == 1
            assert handle.getsampwidth() == 2
            assert handle.getframerate() == 8000
            assert handle.getnframes() == frames

    def test_empty_score_writes_a_header_only_wav(self, tmp_path):
        dest = synthesize.synthesize(_parse(EMPTY_SCORE), tmp_path / "empty.wav", sample_rate=8000)
        assert len(dest.read_bytes()) == 44
        with wave.open(str(dest), "rb") as handle:
            assert handle.getnframes() == 0

    def test_rejects_non_positive_parameters(self, tmp_path):
        document = _parse(TWO_NOTE_SCORE)
        with pytest.raises(ValueError, match="tempo_qpm"):
            synthesize.synthesize(document, tmp_path / "x.wav", tempo_qpm=0)
        with pytest.raises(ValueError, match="sample_rate"):
            synthesize.synthesize(document, tmp_path / "x.wav", sample_rate=0)


class TestPreview:
    def test_draws_one_staff_per_part_and_one_notehead_per_note(self):
        svg = render_preview.render_preview(_parse(FOUR_PART_SCORE))
        assert svg.startswith("<svg")
        assert svg.count('class="staff"') == 4
        assert svg.count('class="staff-line"') == 20
        assert svg.count("<ellipse") == 4
        assert "Soprano" in svg
        assert "Bass" in svg

    def test_marks_accidentals(self):
        svg = render_preview.render_preview(_parse(PITCH_SCORE))
        assert svg.count("<ellipse") == 3
        assert "♯" in svg
        assert "♭" in svg

    def test_draws_ties_as_arcs(self):
        svg = render_preview.render_preview(_parse(TIED_SCORE))
        assert svg.count("<ellipse") == 2
        assert svg.count('class="tie"') == 1
        assert "<path" in svg

    def test_is_deterministic_and_honours_width(self):
        document = _parse(FOUR_PART_SCORE)
        first = render_preview.render_preview(document, width=640)
        assert first == render_preview.render_preview(document, width=640)
        assert 'width="640"' in first
        assert render_preview.render_preview(document) != first

    def test_rejects_non_positive_width(self):
        with pytest.raises(ValueError, match="width"):
            render_preview.render_preview(_parse(TWO_NOTE_SCORE), width=0)


INSTANCE = Path(__file__).resolve().parents[1] / "examples" / "musicxml" / "instance.xml"


XSD_ID = "catalog:pyxsd-catalog/resource/musicxml-4.0-xsd@4.0"
ARCHIVE_SHA = "4c815790c6cdcceef6b5c6a3c17b7229f52c2754eb31b61a63d30f60ef41acbc"
MUSICXML_SHA = "bfe37ed25a9ec00e6f2591d53df260b84efe12aed209ba3ac0a76f9287665a99"
LOCALIZED_MUSICXML_SHA = "27d038551bdffe4ec96a144e86d5bf3bb03537583f0734163cfa6af30f448d78"
LOCALIZED_OPUS_SHA = "40b90240778ca4e3d0f2c273da803078951716ea6866f2b69c07293893df5aa5"


def _musicxml_schema_ready() -> bool:
    try:
        sources.resource("musicxml-schema")
    except FileNotFoundError:
        return False
    return True


requires_musicxml_schema = pytest.mark.skipif(
    not _musicxml_schema_ready(),
    reason=sources.SETUP_HINT,
)


@pytest.fixture(scope="module")
def chorale():
    schema = compile_schema()
    return schema.parse(INSTANCE)


@requires_musicxml_schema
def test_real_score_validates_with_no_errors(chorale):
    assert chorale.report.error_count == 0
    assert INSTANCE.is_file()


@requires_musicxml_schema
def test_real_score_has_pinned_merged_note_count(chorale):
    found = synthesize.notes(chorale)
    # 165 notated notes in the chorale; the P1 and P3 tie pairs each merge
    # two notated notes into one sounding span (165 - 2 = 163).
    assert len(found) == 163
    assert {note["part"] for note in found} == {"P1", "P2", "P3", "P4"}


@requires_musicxml_schema
def test_real_score_synthesizes_22_5_seconds(chorale, tmp_path):
    dest = synthesize.synthesize(chorale, tmp_path / "chorale.wav")
    with wave.open(str(dest), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
    # 36 sounding quarters at 96 qpm: 22.5 s exactly at the default rate.
    assert frames == 496_125
    assert abs(frames / rate - 22.5) <= 0.1


@requires_musicxml_schema
def test_real_score_preview_draws_four_staves(chorale):
    svg = render_preview.render_preview(chorale)
    assert svg.startswith("<svg")
    assert svg.count('class="staff"') == 4
    assert svg.count('class="staff-line"') == 20
    assert svg.count("<ellipse") == 165
    assert svg.count('class="tie"') == 2


@requires_musicxml_schema
def test_note_stats_cli_writes_the_summary(tmp_path):
    output = tmp_path / "note-stats.xml"
    assert note_stats.main(["--output", str(output)]) == 0
    root = ET.parse(output).getroot()
    assert root.tag == "noteStats"
    assert root.attrib == {
        "totalNotes": "165",
        "totalDuration": "288",
        "rests": "0",
        "parts": "4",
        "measures": "40",
        "lowestPitch": "42",
        "highestPitch": "76",
    }


def test_single_schema_family_rejects_variants():
    from examples.musicxml.common import schemas

    assert not hasattr(schemas, "ENTRIES")
    with pytest.raises(KeyError, match="single schema entry"):
        compile_schema("1.7")


@requires_musicxml_schema
def test_musicxml_schema_closure_is_verified_localized_and_scoped():
    selected = sources.resource("musicxml-schema")
    assert str(selected.record_id) == XSD_ID
    assert selected.archive_entry == "schema/musicxml.xsd"
    assert selected.digest == MUSICXML_SHA
    assert selected.source_digest == ARCHIVE_SHA
    assert sha256(selected.read_bytes()).hexdigest() == MUSICXML_SHA

    with sources.materialize("musicxml-schema") as path:
        assert path.name == "musicxml.xsd"
        assert sha256(path.read_bytes()).hexdigest() == LOCALIZED_MUSICXML_SHA
        opus = path.parent / "opus.xsd"
        assert sha256(opus.read_bytes()).hexdigest() == LOCALIZED_OPUS_SHA
        schema_text = path.read_text(encoding="utf-8")
        assert 'schemaLocation="../schema/xml.xsd"' in schema_text
        assert 'schemaLocation="../schema/xlink.xsd"' in schema_text
        assert (
            sha256((path.parent / "xml.xsd").read_bytes()).hexdigest()
            == "616a3077df5cfc954ac74a75abe9697b95eef7a85dbe09367d995a483e840eb5"
        )
        assert (
            sha256((path.parent / "xlink.xsd").read_bytes()).hexdigest()
            == "6e601f8eeb41618b50e4c7f944dff754e57ea43b602755470dda24c9c2f6df92"
        )
        compiled = compile_schema(fresh=True)
        assert compiled.report.error_count == 0
        assert not compiled.report.issues
        document = compiled.parse(INSTANCE)
        assert document.report.error_count == 0
        assert not document.report.issues
    assert not path.exists()
    assert schemas.MODE == ParseModes.LAX_NAMESPACED


def test_musicxml_selection_and_catalog_errors_name_verified_setup(monkeypatch, tmp_path):
    with pytest.raises(KeyError):
        sources.resource("missing")
    with pytest.raises(KeyError), sources.materialize("missing"):
        pass
    with pytest.raises(KeyError):
        sources.fetch_sources(only=["missing"])
    with pytest.raises(KeyError):
        sources.samples("missing")

    empty = Catalog.discover(installed=False)
    monkeypatch.setattr(Catalog, "discover", lambda: empty)
    with pytest.raises(FileNotFoundError) as missing_catalog:
        sources.resource("musicxml-schema")
    assert XSD_ID in str(missing_catalog.value)
    assert "download_sources.py" in str(missing_catalog.value)
    assert "pyxsd catalog fetch" in str(missing_catalog.value)

    monkeypatch.undo()
    monkeypatch.setattr(sources, "CACHE_ROOT", tmp_path)
    with pytest.raises(FileNotFoundError) as missing_cache:
        sources.resource("musicxml-schema")
    assert XSD_ID in str(missing_cache.value)
    assert "--only musicxml-schema" in str(missing_cache.value)
    with pytest.raises(FileNotFoundError):
        compile_schema(fresh=True)
    assert sources.samples("musicxml-schema") == ()


def test_musicxml_cache_verification_failures_name_force_and_selection(monkeypatch):
    class CorruptStore:
        def cached(self, record, *, provenance, authorize):
            raise ResourceVerificationError("digest mismatch")

    monkeypatch.setattr(sources, "_store", lambda: CorruptStore())
    with pytest.raises(ResourceVerificationError) as corrupt:
        sources.resource("musicxml-schema")
    assert "digest mismatch" in str(corrupt.value)
    assert "download_sources.py --force --only musicxml-schema" in str(corrupt.value)
    assert XSD_ID in str(corrupt.value)

    class MissingStore:
        def cached(self, record, *, provenance, authorize):
            return None

    monkeypatch.setattr(sources, "_store", lambda: MissingStore())
    with pytest.raises(FileNotFoundError) as missing:
        sources.resource("musicxml-schema")
    assert "Missing verified resource" in str(missing.value)
    assert XSD_ID in str(missing.value)


def test_musicxml_cache_root_follows_settings_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "SETTINGS", CatalogSettings(cache_root=str(tmp_path)))
    monkeypatch.setattr(sources, "CACHE_ROOT", None)
    assert sources.cache_root() == tmp_path
    override = tmp_path / "override"
    monkeypatch.setattr(sources, "CACHE_ROOT", override)
    assert sources.cache_root() == override.absolute()


def test_musicxml_localize_uses_oasis_mapping_and_leaves_unknown_urls(monkeypatch, tmp_path):
    schema_dir = tmp_path / "schema"
    schema_dir.mkdir()
    schema = schema_dir / "musicxml.xsd"
    schema.write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:import namespace="urn:xml" '
        'schemaLocation="http://www.musicxml.org/xsd/xml.xsd"/>'
        '<xs:import namespace="urn:other" '
        'schemaLocation="http://example.invalid/other.xsd"/>'
        "</xs:schema>",
        encoding="utf-8",
    )
    (schema_dir / "xml.xsd").write_text("<xs:schema/>", encoding="utf-8")
    untouched = schema_dir / "untouched.xsd"
    untouched.write_text(
        '<xs:schema schemaLocation="http://example.invalid/other.xsd"/>',
        encoding="utf-8",
    )
    archive = SimpleNamespace(entries={"schema/xml.xsd": object()})
    sources._localize(cast(ResolvedArchive, archive), tmp_path)
    rewritten = schema.read_text(encoding="utf-8")
    assert 'schemaLocation="../schema/xml.xsd"' in rewritten
    assert 'schemaLocation="http://example.invalid/other.xsd"' in rewritten
    assert untouched.read_text(encoding="utf-8") == (
        '<xs:schema schemaLocation="http://example.invalid/other.xsd"/>'
    )


def test_musicxml_member_resolution_rejects_missing_or_non_archive_entries():
    class Resolver:
        def __init__(self, target):
            self.target = target

        def resolve_uri(self, url):
            return self.target

    class FakeCatalog:
        def __init__(self, record):
            self.record = record

        def get(self, target):
            return self.record

    archive = SimpleNamespace(entries={"schema/xml.xsd": object()})
    target = "catalog:pyxsd-catalog/resource/musicxml-4.0-xml-xsd@4.0"
    assert sources._member_for(Resolver(None), FakeCatalog(None), archive, "u") is None
    assert (
        sources._member_for(Resolver("https://example.invalid/u"), FakeCatalog(None), archive, "u")
        is None
    )
    assert (
        sources._member_for(
            Resolver(target), FakeCatalog(SimpleNamespace(archive_entry=None)), archive, "u"
        )
        is None
    )
    assert (
        sources._member_for(
            Resolver(target),
            FakeCatalog(SimpleNamespace(archive_entry="schema/missing.xsd")),
            archive,
            "u",
        )
        is None
    )


@pytest.mark.parametrize(
    "relative",
    [
        "/score.musicxml",
        "C:/score.musicxml",
        "C:score.musicxml",
        "../score.musicxml",
        "x/../../score.musicxml",
        "x/../score.musicxml",
        r"x\score",
        r"\\server\share\score.musicxml",
    ],
)
def test_musicxml_resolve_sample_rejects_unsafe_paths(relative):
    with pytest.raises(ValueError, match="sample"):
        sources.resolve_sample("musicxml-schema", relative)


@requires_musicxml_schema
def test_musicxml_resolve_sample_reads_verified_archive_member():
    member = sources.resolve_sample("musicxml-schema", "schema/xlink.xsd")
    assert member.digest == "6e601f8eeb41618b50e4c7f944dff754e57ea43b602755470dda24c9c2f6df92"
    assert (
        member.read_bytes()
        == sources.resource("musicxml-schema").archive.read_member("schema/xlink.xsd").read_bytes()
    )
    with pytest.raises(FileNotFoundError, match="Missing musicxml-schema sample"):
        sources.resolve_sample("musicxml-schema", "schema/missing.xsd")


@requires_musicxml_schema
def test_musicxml_fetch_sources_reuses_cache_without_network(monkeypatch, capsys):
    def no_network(*args, **kwargs):
        pytest.fail("verified cache reuse must not access the network")

    monkeypatch.setattr(HttpClientTransport, "fetch", no_network)
    selected, oasis = sources.fetch_sources()
    assert str(selected.record_id) == XSD_ID
    assert str(oasis.record_id) == sources.OASIS_CATALOG_ID
    assert download_sources.main(["--only", "musicxml-schema"]) == 0
    assert capsys.readouterr().out == (
        f"verified: {XSD_ID}\nverified: {sources.OASIS_CATALOG_ID}\n"
    )

    script = str(Path(download_sources.__file__))
    monkeypatch.setattr(sys, "argv", [script, "--only", "musicxml-schema"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(script, run_name="__main__")
    assert raised.value.code == 0
    assert capsys.readouterr().out == (
        f"verified: {XSD_ID}\nverified: {sources.OASIS_CATALOG_ID}\n"
    )


def test_musicxml_mxl_fixture_imports_with_shared_format():
    instance = INSTANCE.read_bytes()
    start = instance.index(b"<!DOCTYPE")
    end = instance.index(b">", start)
    score = instance[:start] + instance[end + 1 :]
    stream = io.BytesIO()
    container = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<container><rootfiles>"
        b'<rootfile full-path="chorale.musicxml" '
        b'media-type="application/vnd.recordare.musicxml+xml"/>'
        b"</rootfiles></container>"
    )
    with ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", MXL_PACKAGE_MEDIA_TYPE, compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", container, compress_type=ZIP_DEFLATED)
        archive.writestr("chorale.musicxml", score, compress_type=ZIP_DEFLATED)
    data = stream.getvalue()
    occurrence = Occurrence(
        as_xdm(data)[0],
        "select",
        DocumentProvenance(SourceRef("chorale.mxl")),
        0,
        None,
        None,
    )
    outcome = MxlImportAdapter().import_occurrence(occurrence, AdapterContext("import"))
    assert outcome.document.format == MXL_FORMAT
    assert outcome.document.tree.root_element.local_name == "score-partwise"
    assert outcome.native.rootfile == "chorale.musicxml"
    assert outcome.document.provenance.details == {
        "archive_sha256": sha256(data).hexdigest(),
        "rootfile": "chorale.musicxml",
    }
