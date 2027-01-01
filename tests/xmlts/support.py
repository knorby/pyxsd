"""Fetch the pinned XMLTS release explicitly; ordinary test runs are offline."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import stat
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree as ET

from pyxsd.dtd.api import validate
from pyxsd.dtd.errors import DTDInputError, DTDSyntaxError
from pyxsd.resource_policy import ResourceData

URL = "https://www.w3.org/XML/Test/xmlts20130923.zip"
DIGEST = "f9510b3532926e1b4c2e54855b021e4b8a66ec98a5337dcf4ff07e8a41968deb"
CONFORMANCE = Path(__file__).resolve().parents[1] / "conformance"
ROOT = CONFORMANCE / ".cache/xmlts20130923/xmlconf"
EXCLUSIONS = json.loads((CONFORMANCE / "dtd_xmlts_baseline.json").read_bytes())["exclusions"]


def extract(data: bytes, directory: Path, digest: str) -> None:
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("XMLTS SHA-256 mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        seen = set()
        for item in archive.infolist():
            name = item.filename
            target = (directory / name).resolve()
            if (
                PureWindowsPath(name).anchor
                or "\\" in name
                or ".." in Path(name).parts
                or not target.is_relative_to(directory.resolve())
                or target in seen
                or stat.S_ISLNK(item.external_attr >> 16)
            ):
                raise ValueError(f"unsafe XMLTS archive member: {name}")
            seen.add(target)
        archive.extractall(directory)


@dataclass(frozen=True)
class Case:
    id: str
    path: Path
    expected: str


def selected(attrs: dict[str, str]) -> bool:
    return (
        attrs["TYPE"] in ("valid", "invalid", "not-wf")
        and attrs.get("RECOMMENDATION", "XML1.0").startswith("XML1.0")
        and attrs.get("VERSION") != "1.1"
        and "5" in attrs.get("EDITION", "5").split()
        and attrs["ID"] not in EXCLUSIONS
    )


def cases(root: Path = ROOT) -> list[Case]:
    if not (root / "xmlconf.xml").is_file():
        return []
    index = (root / "xmlconf.xml").read_bytes()
    result = []
    # The index declares each group as a separate parsed external entity.
    # Some of these contain sibling TEST elements without a wrapper.
    for group in re.findall(rb'<!ENTITY\s+\S+\s+SYSTEM\s+"([^"]+)"', index):
        path = root / group.decode()
        content = re.sub(rb"^<\?xml [^?]+\?>", b"", path.read_bytes())
        tree = ET.fromstring(b"<group>" + content + b"</group>")
        for test in tree.iter("TEST"):
            attrs = test.attrib
            if selected(attrs):
                result.append(Case(attrs["ID"], path.parent / attrs["URI"], attrs["TYPE"]))
    if not result:
        raise ValueError("Empty XMLTS manifest")
    return result


class CorpusPolicy:
    def read(self, source, *, base, purpose):
        path = ((Path(base).parent if base else ROOT) / source).resolve()
        if not path.is_relative_to(ROOT.resolve()):
            raise ValueError(f"Outside XMLTS: {path}")
        return ResourceData(str(path), path.read_bytes())


def assess(case: Case) -> tuple[str, str]:
    try:
        result = validate(case.path, resource_policy=CorpusPolicy())
    except DTDSyntaxError as exc:
        return "not-wf", str(exc)
    except DTDInputError as exc:
        # XML 1.0 §2.8: a well-formed document without a DOCTYPE cannot be valid.
        if exc.code == "dtd-doctype-required":
            return "invalid", str(exc)
        raise
    return ("valid" if result.is_valid else "invalid"), ", ".join(i.code for i in result.report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["fetch"])
    parser.parse_args()
    with urllib.request.urlopen(URL, timeout=60) as response:
        extract(response.read(), ROOT.parent, DIGEST)
    print(f"Verified {len(cases())} selected XMLTS cases")
