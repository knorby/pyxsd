"""Local MusicXML 4.0 schema fixture shared by core's offline benchmarks.

The three W3C Community Group XSDs come from the ``v4.0`` tag under the W3C
Community Final Specification Agreement. The fetcher verifies the pristine
files before replacing the two absolute imports with local paths.
"""

from hashlib import sha256
from pathlib import Path

UPSTREAM_URL = "https://raw.githubusercontent.com/w3c-cg/musicxml/v4.0/schema"
UPSTREAM_DIGESTS = {
    "musicxml.xsd": "bfe37ed25a9ec00e6f2591d53df260b84efe12aed209ba3ac0a76f9287665a99",
    "xml.xsd": "616a3077df5cfc954ac74a75abe9697b95eef7a85dbe09367d995a483e840eb5",
    "xlink.xsd": "6e601f8eeb41618b50e4c7f944dff754e57ea43b602755470dda24c9c2f6df92",
}
LOCAL_ENTRY_DIGEST = "a9973e5b953c00b6561e54d8f45f6cda7369c3b04f9eb67f39a0cd1d62fd2209"
CACHE = Path(__file__).resolve().parents[1] / "tests/conformance/.cache/musicxml/schema"
SETUP_HINT = "run python -m tests.conformance.fetch musicxml to fetch the W3C schemas"

# A synthetic document with no musical passages. Both imports participate
# in validation: the link requires xlink:href and credit-words admits xml:lang.
INSTANCE = b"""\
<score-partwise version="4.0" xmlns:xlink="http://www.w3.org/1999/xlink">
  <credit>
    <link xlink:href="#example"/>
    <credit-words xml:lang="en">Schema fixture</credit-words>
  </credit>
  <part-list><score-part id="P1"><part-name>Fixture</part-name></score-part></part-list>
  <part id="P1"><measure number="1"/></part>
</score-partwise>
"""


def local_entry(content: bytes) -> bytes:
    """Point the verified entry schema's two imports at their local files."""
    for name in (b"xml.xsd", b"xlink.xsd"):
        content = content.replace(
            b'"http://www.musicxml.org/xsd/' + name + b'"', b'"' + name + b'"'
        )
    return content


def is_ready(directory: Path) -> bool:
    """Return whether the complete localized closure passes its digest checks."""
    pins = {**UPSTREAM_DIGESTS, "musicxml.xsd": LOCAL_ENTRY_DIGEST}
    try:
        return all(
            sha256((directory / name).read_bytes()).hexdigest() == pin for name, pin in pins.items()
        )
    except FileNotFoundError:
        return False
