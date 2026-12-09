"""Pointer validation shared by the public catalog error constructors."""

import pytest

from pyxsd.catalog import CatalogDefinitionError, CatalogIdentityError, CatalogLockError


@pytest.mark.parametrize("error", [CatalogIdentityError, CatalogDefinitionError, CatalogLockError])
def test_pointer_is_text_or_none(error):
    assert error("invalid").pointer is None
    assert error("invalid", pointer="/profile/id").pointer == "/profile/id"
    with pytest.raises(TypeError, match="pointer must be a string or None") as caught:
        error("invalid", pointer=1)
    assert type(caught.value) is TypeError
