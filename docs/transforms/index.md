# Transforms

Transforms are callables that manipulate the pyxsd object tree between
parsing and writing. The `pyxsd.transforms` framework includes `PrintData`
for XML output and `ToDict` for dictionary/JSON export. Scientific
application transforms live in `examples/legacy/` as reference
implementations.

For a callable that reads named bindings and runs only after a validation
gate, see {doc}`/pipelines`.

```{toctree}
:maxdepth: 1

using
writing
class
```
