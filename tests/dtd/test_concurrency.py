from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier

import pytest

from pyxsd.dtd.schema import DTDSchema


def test_concurrent_parses_require_separate_schemas():
    ready = Barrier(2, timeout=5)
    released = Barrier(2, timeout=5)
    first = DTDSchema.compile(StringIO("<!ELEMENT r EMPTY>"))
    separate = DTDSchema.compile(StringIO("<!ELEMENT r EMPTY>"))

    class WaitingSource(StringIO):
        def read(self, size=-1):
            if self.tell() == 0:
                ready.wait()
                released.wait()
            return super().read(size)

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(first.parse, WaitingSource("<r/>"), root="r")
        try:
            ready.wait()
            with pytest.raises(RuntimeError, match="already"):
                first.parse(StringIO("<r/>"), root="r")
            assert separate.parse(StringIO("<r/>"), root="r").is_valid
            released.wait()
            assert result.result(timeout=5).is_valid
        except BaseException:
            ready.abort()
            released.abort()
            raise
