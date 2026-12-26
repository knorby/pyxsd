# Type stubs for generated binding classes

Schema compilation creates classes at runtime. `Schema.stub()` describes
those classes for static type checkers or for inspection without instance XML.
Stubs describe declarations and construction APIs; some parsed complex-child
descriptors remain `None`. Retrieve those children with document queries.

## Generate and consume a stub

Using the `inventory.xsd` supplied in {doc}`quickstart`:

```sh
pyxsd --emit-stubs inventory.pyi -s inventory.xsd --namespaces strict
```

The Python equivalent is `schema.stub()`, returning text; save it with UTF-8
encoding. The full form contains imports of real pyxsd datatype classes,
generated class definitions with inheritance, and aliases for global elements.
It is a `.pyi` file, not an importable runtime module. Import its types only
under `TYPE_CHECKING` and cast the corresponding runtime object for your editor.
Inspect the emitted class names rather than guessing names for anonymous types.
The package's PEP 561 `py.typed` marker lets type checkers resolve datatype imports.

## Compact views and filtering

`schema.stub(compact=True)` returns a readable description, not Python source.
Catalog targets use `--emit-stubs --target REF`; their declarative record
binding and engine settings govern compilation, and nondefault `--mode`,
`--namespaces`, or `--xsd-version` overrides are usage errors.
It uses one line per class/member, folds facet-only simple types onto their
members, and includes an alias legend and root list. On the CLI, add
`--stubs-compact` to `--emit-stubs`.

For a large schema, select declarations through `pyxsd.introspection`:

```python
from pyxsd.introspection import describe_component, find_components, related_components

# schema is the compiled Schema from the quickstart.
matches = find_components(schema, text="inventory", kind="element", namespace="urn:inventory")
root = next(match for match in matches if match.global_declaration)
declaration = describe_component(schema, root.id)
dependencies = related_components(schema, declaration.id, direction="uses", depth=2)
print(schema.stub(compact=True, component_ids=(declaration.id,), depth=1))
```

`component_ids` selects declarations and excludes unrelated root aliases.
`depth=None` follows all dependencies; `0` includes only selected bindings;
an empty tuple selects nothing. Explicitly selected simple types remain
visible in compact mode. Namespace filters use expanded-name namespaces;
`namespace=""` selects unqualified declarations.

## Annotations and runtime limits

- Repeated elements use `list[T]`. Optional members, including choice branches
  or optional ancestor groups, add `| None`. An absent repeated member reads
  as `None`, because its list is created on first binding.
- Required attributes use `T`; other attributes use `T | None`.
- Members with a default or fixed value use `T | str | None` plus a comment.
  An absent declaration-local default element can read as a lexical `str`;
  an absent fixed element reads `None`. Attribute defaults/fixed values are
  applied as typed values by the binder.
- Required members can also read `None` in invalid documents. An annotation
  is not proof that a document passed validation.
- Repeated descriptor assignment appends one item, not a list, and does not
  update the serialized tree. See {doc}`data-model` for mutation behavior.
- Union members, recursion back edges, unresolved declarations, and names
  unsuitable for dot access use `Any`, comments, or both. Mixed/wildcard/open
  content is described in comments rather than fully typed.

`stub()` does not reject a schema whose report contains errors. Call
`schema.require_valid()` first when invalid schemas should stop generation.

Two renderer limits also affect static checking: non-literal overlay parameter
defaults are emitted as their repr and may not type-check; schema types named
`Any` or `SchemaBase` collide with generated imports. These limits do not change
runtime XML validation.

## Mixin methods and conditional view members

When `schema` was compiled with `extensions=...`, both `schema.stub()` and
`schema.stub(compact=True)` (and `pyxsd.stubs.emit_stub` /
`pyxsd.relaxng.stubs.emit_relaxng_stub`) include the winning direct mixin
methods on the generated class blocks:

- Ordinary undecorated public methods are typed too; a method does not need
  `@operation` to appear in a typing stub. Conversely, `@operation` publication
  does not override typing facts: an undecorated override stays typed as its
  own Python method and revokes operation publication in `describe()` and
  `methods_at`. `extension_policy` (such as `operations="off"`) controls external
  calls, not Python method types in stubs.
- Generated descriptors (XSD elements and attributes, RELAX NG route fields)
  and overlay members win over a same-named mixin method on that class block,
  matching `doc.methods_at(...)`. Inheritance follows the stub class bases: only
  identically inherited members (the same winning function, property or plain
  attribute value object) already declared on an emitted base block are not
  duplicated on the derived block. A subclass mixin override has a different
  winning value identity — or changes between method and property — so its own
  signature/kind is emitted on the derived block and replaces the base
  declaration; plain attribute overrides likewise keep the derived attribute's
  type. In full `.pyi` mode an incompatible override carries the specific
  `# type: ignore[override]` or `# type: ignore[assignment]` code mypy uses for
  that conflict (compatible signatures, default-value-only changes, widening a
  parameter by adding a default and covariant union-return narrowing emit no
  ignore, so `warn_unused_ignores` stays clean; dropping a default so an optional
  parameter becomes required, or making a positional parameter keyword-only
  with `*`, does carry `override`, while removing `*` or changing `/`
  positional-only markers stays ignore-free). Compact mode omits ignore
  comments. If `component_ids`/`depth` excludes that base block, inherited mixin
  methods are still emitted on the derived block so filtering never drops an
  available method.
- Properties render `@property` + `def` in full mode and a `name: Type` value
  line in compact mode; getters are never called. Plain non-callable mixin
  attributes render as field annotations (`int`, `bool`, `float`, `str` where
  exact, otherwise `Any` with a comment).
- **Safe structural signatures only.** Parameter and return annotations accept
  builtins, rendered stub classes, XSD builtin classes, `Any`, simple typing
  generics (normalized to `list`/`dict`/`X | None` unions) and `datetime.`/
  `decimal.` qualifiers. Annotation text is never evaluated (`eval` is never
  called); an unknown type or non-type expression annotates `Any` with a comment
  naming the identifier. Literal defaults render as literals; non-literal
  defaults render as `...` so arbitrary repr strings never enter the stub.
  Unannotated returns become `Any` with a comment. `methods_at` and `describe()`
  apply stricter `@operation` wire contracts separately from typing.
- **Conditional view members are separate.** `for_occurrence` view mixins — and
  for RELAX NG `for_element(name, fallback="view")` on generic
  `RelaxNGElement` occurrences — never claim methods on universal class types.
  They appear in a trailing `# Conditional view members ...` comment section
  with their selector and signatures. A `fallback="view"` mixin whose selector
  directly matched a stable RELAX NG route *does* appear on that route's class
  (direct receiver), matching `methods_at` on that occurrence.

`doc.methods_at(address)` is the runtime cross-check: its direct `members`
(`selector.receiver == "direct"`) match the mixin members on the corresponding
generated class, while view `members` (`selector.receiver == "view"`) belong on
`doc.view_at(address)`. Schemaless XML and native JSON/TOML/YAML documents do not
have `.pyi` class stubs; inspect their per-occurrence members with `methods_at`.

```python
def _extension_stub_example():
    from io import StringIO
    from pyxsd import Extensions, Schema, operation

    class RectOps:
        __slots__ = ()

        @operation
        def area(self, scale: float = 1.0) -> float:
            return scale * scale

        def ordinary_label(self) -> str:
            return "rect"

    ext = Extensions()
    ext.for_type("Shape", mixin=RectOps)
    compiled = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
      <xs:complexType name="Shape"><xs:attribute name="w" type="xs:int"/></xs:complexType>
      <xs:element name="shape" type="Shape"/>
    </xs:schema>"""),
        extensions=ext,
    )
    full = compiled.stub()
    compact = compiled.stub(compact=True)
    assert "def area(self, scale: float = 1.0) -> float" in full
    assert "def area(self, scale: float = 1.0) -> float" in compact
    assert "def ordinary_label(" in full and "def ordinary_label(" in compact


_extension_stub_example()
```

## Regenerate after overlays

Stub rendering reads the live class table at call time. After loading an
overlay, regenerate the stub to include that class's members. With the CLI:

```sh
pyxsd --emit-stubs inventory.pyi -s inventory.xsd -c overlay.py
```

This command assumes you supplied `overlay.py`; see {doc}`architecture` for
the experimental overlay API and {doc}`extensions` for mixin registration.
Use {doc}`api` for introspection signatures and {doc}`cli` for flag behavior.
