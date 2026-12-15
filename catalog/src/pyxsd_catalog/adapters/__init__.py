"""Provider adapters for the official pyxsd catalog.

This package is intentionally import-free: importing it must not load an
adapter, a renderer, or any optional dependency. Adapters are loaded only
through ``pyxsd.providers`` entry-point discovery.
"""
