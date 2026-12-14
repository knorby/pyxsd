"""Prepared Python conversion runners for the official catalog.

This package is intentionally import-free: importing it must not load a
renderer or any optional dependency. A runner module is executed explicitly
as ``python -m pyxsd_catalog.runners.<name>`` by a trusted adapter with a
prepared interpreter; at most one conversion runs per process.
"""
