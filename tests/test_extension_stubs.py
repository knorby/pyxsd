"""Extension mixins reach typing stubs and inspection with exact receiver truth."""

from __future__ import annotations

import ast
import datetime
import decimal
import io
import typing
from decimal import Decimal
from pathlib import Path

import pytest

from pyxsd import ExtensionPolicy, Extensions, Schema, operation
from pyxsd.binding import ParseModes
from pyxsd.introspection import describe_component
from pyxsd.relaxng import compile as rng_compile

XSD_NS = "http://www.w3.org/2001/XMLSchema"
RNG_NS = "http://relaxng.org/ns/structure/1.0"
XSD_DT = "http://www.w3.org/2001/XMLSchema-datatypes"

SHAPE_XSD = f"""<xs:schema xmlns:xs="{XSD_NS}" xmlns:s="urn:shapes"
    targetNamespace="urn:shapes" elementFormDefault="qualified">
  <xs:complexType name="Rect">
    <xs:sequence><xs:element name="code" type="xs:string"/></xs:sequence>
    <xs:attribute name="label" type="xs:string"/>
  </xs:complexType>
  <xs:element name="rect" type="s:Rect"/>
</xs:schema>"""

SHAPE_RNG = f"""<element xmlns="{RNG_NS}" name="doc">
  <element name="rect">
    <attribute name="code"><text/></attribute>
    <element name="width"><data type="double" datatypeLibrary="{XSD_DT}"/></element>
  </element>
  <element name="other"><text/></element>
</element>"""


class TouchBomb:
    def __get__(self, instance, owner=None):
        raise AssertionError("descriptor was evaluated")

    def __set__(self, instance, value):
        raise AssertionError("descriptor was assigned")


class LowMixin:
    __slots__ = ()

    def hidden(self, a: int, b: int) -> int:
        return a + b


class ShapeMixin:
    __slots__ = ()

    bomb = TouchBomb()

    @operation
    def area(self, scale: float = 1.0) -> float:
        """Area of the shape.

        :example: area(scale=2.0)
        """
        return 4.0 * scale

    def ordinary(self, tag: str = "shape") -> str:
        return tag

    def hidden(self) -> str:
        return "winner"

    def unknown(self, item: MissingType = None) -> MissingOther:  # noqa: F821
        return item

    def never_eval(self, value: 1 / 0) -> None:
        return None

    @property
    def perimeter(self) -> float:
        raise AssertionError("property getter was called")


class DescriptorShadowMixin:
    __slots__ = ()

    def code(self) -> str:
        raise AssertionError("shadowed by generated descriptor")


class ViewMixin:
    __slots__ = ()

    view_flag = True

    def conditional_only(self, detail: str = "") -> str:
        return f"view:{detail}"

    @property
    def view_label(self) -> str:
        raise AssertionError("view property getter called")


class EmptyViewMixin:
    __slots__ = ()

    def _only_private(self) -> str:
        return "private"


def _xsd_fixture(*, policy: ExtensionPolicy | str | None = None):
    ext = Extensions(collection="urn:methods", revision="1")
    ext.for_type("Rect", mixin=LowMixin)
    ext.for_type("Rect", mixin=ShapeMixin)
    ext.for_type("Rect", mixin=DescriptorShadowMixin)
    ext.for_occurrence("/{urn:shapes}rect[1]", mixin=ViewMixin)
    ext.for_occurrence("/{urn:shapes}rect[2]", mixin=EmptyViewMixin)
    schema = Schema.compile(
        io.StringIO(SHAPE_XSD),
        extensions=ext,
        extension_policy=policy,
    )
    doc = schema.parse(
        io.StringIO('<s:rect xmlns:s="urn:shapes" label="L"><code>c</code></s:rect>')
    )
    return ext, schema, doc, "/{urn:shapes}rect[1]"


def _rng_fixture(*, policy: ExtensionPolicy | str | None = None):
    ext = Extensions(collection="urn:rng-methods", revision="2")
    ext.for_element("rect", mixin=LowMixin)
    ext.for_element("rect", mixin=ShapeMixin)
    ext.for_occurrence("/doc/rect", mixin=ViewMixin)
    ext.for_occurrence("/doc/missing", mixin=EmptyViewMixin)
    schema = rng_compile(io.StringIO(SHAPE_RNG), extensions=ext, extension_policy=policy)
    assert not schema.report.has_errors, schema.report
    doc = schema.parse(
        io.StringIO("<doc><rect code='c'><width>3</width></rect><other>x</other></doc>")
    )
    return ext, schema, doc, "/doc/rect"


def _full_classes(text: str) -> dict[str, ast.ClassDef]:
    tree = ast.parse(text)
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def _class_function(cls: ast.ClassDef, name: str) -> ast.FunctionDef:
    matches = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(matches) == 1, (name, matches)
    return matches[0]


def _compact_class_block(text: str, class_name: str) -> list[str]:
    lines = text.splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if line.startswith(f"class {class_name}") or line.startswith(f"class {class_name}(")
    )
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("  ") or not line:
            if not line and body:
                break
            body.append(line)
        else:
            break
    return body


def _stub_class_with(stub_text: str, method_name: str, *, compact: bool) -> str:
    if not compact:
        for name, cls in _full_classes(stub_text).items():
            if any(
                isinstance(node, ast.FunctionDef) and node.name == method_name for node in cls.body
            ):
                return name
        raise AssertionError(f"no full class block defines {method_name}")
    for block in stub_text.split("\n\n"):
        lines = block.splitlines()
        if (
            lines
            and lines[0].startswith("class ")
            and any(line.strip().startswith(f"def {method_name}(") for line in lines[1:])
        ):
            header = lines[0]
            return header.split("(", 1)[0].removeprefix("class ").rstrip(":")
    raise AssertionError(f"no compact class block defines {method_name}")


@pytest.mark.parametrize("binding", ["xsd", "rng"])
def test_stub_matches_receiver(binding: str):
    _ext, schema, doc, address = _xsd_fixture() if binding == "xsd" else _rng_fixture()
    full = schema.stub()
    compact = schema.stub(compact=True)

    for direct_stub in (full, compact):
        assert "def area(" in direct_stub

    full_class_name = _stub_class_with(full, "area", compact=False)
    compact_class_name = _stub_class_with(compact, "area", compact=True)
    assert full_class_name == compact_class_name
    rect_cls = _full_classes(full)[full_class_name]
    compact_lines = _compact_class_block(compact, compact_class_name)

    # Ordinary public methods are typed even without @operation.
    ordinary = _class_function(rect_cls, "ordinary")
    assert len(ordinary.args.args) == 2
    assert "def ordinary(" in "\n".join(compact_lines)

    # Higher-precedence override wins and losing signatures never reappear.
    hidden = _class_function(rect_cls, "hidden")
    assert [arg.arg for arg in hidden.args.args] == ["self"]
    assert "def hidden(self)" in "\n".join(compact_lines)

    # Properties are static: decorated def in full mode, value line in compact.
    perimeter = _class_function(rect_cls, "perimeter")
    assert [ast.unparse(d) for d in perimeter.decorator_list] == ["property"]
    assert ast.unparse(perimeter.returns) == ("float" if binding == "xsd" else "_builtins.float")
    assert any(line.strip() == "perimeter: float" for line in compact_lines)
    assert "def perimeter(" not in "\n".join(compact_lines)

    # Unknown annotations and non-type expressions degrade to Any, never evaluate.
    any_token = "Any" if binding == "xsd" else "_any"
    unknown = _class_function(rect_cls, "unknown")
    assert ast.unparse(unknown.args.args[1].annotation) == any_token
    assert ast.unparse(unknown.returns) == any_token
    never_eval = _class_function(rect_cls, "never_eval")
    assert ast.unparse(never_eval.args.args[1].annotation) == any_token

    # Raising descriptor is never touched and never rendered as a method call.
    assert not any(
        isinstance(node, ast.FunctionDef) and node.name == "bomb" for node in rect_cls.body
    )
    assert not any(line.strip().startswith("def bomb(") for line in compact_lines)

    # XSD element/attribute descriptors win over same-named mixin methods.
    if binding == "xsd":
        assert "label" not in {n.name for n in rect_cls.body if isinstance(n, ast.FunctionDef)}
        assert not any(line.strip().startswith("def label(") for line in compact_lines)

    # Conditional-only view methods are absent from every universal class type,
    # in both modes, but described in separate conditional-view guidance.
    for cls in _full_classes(full).values():
        assert all(getattr(node, "name", None) != "conditional_only" for node in cls.body)
    assert "def conditional_only(" not in full
    assert "def conditional_only(" not in compact
    for line in compact_lines:
        assert not line.strip().startswith("conditional_only")
    assert "conditional_only" in full and "for_occurrence" in full
    assert "conditional_only" in compact and "for_occurrence" in compact

    # Document occurrence inspection agrees on the direct receiver's mixin set
    # and keeps view members on the view receiver.
    inventory = doc.methods_at(address)
    direct_names = {
        member.name for member in inventory.members if member.selector.receiver == "direct"
    }
    view_names = {member.name for member in inventory.members if member.selector.receiver == "view"}
    class_names = {node.name for node in rect_cls.body if isinstance(node, ast.FunctionDef)} | {
        node.target.id
        for node in rect_cls.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    mixin_class_names = {name for name in class_names if name not in ("code", "label", "width")}
    if binding == "xsd":
        assert "code" not in direct_names  # shadowed by generated descriptor
        assert "code" in class_names  # descriptor AnnAssign carries the name
    assert direct_names == mixin_class_names
    assert "conditional_only" in view_names
    assert "conditional_only" not in direct_names
    assert [op.name for op in inventory.operations].count("area") == 1


def test_policy_off_keeps_python_typing_separate_from_publication():
    _ext, schema, doc, address = _xsd_fixture(policy=ExtensionPolicy(operations="off"))
    assert doc.methods_at(address).operations == ()
    full = schema.stub()
    compact = schema.stub(compact=True)
    assert "def area(" in full
    assert "def area(" in compact
    assert "def area(" in ext_member_def(full)

    # operation='off' string preset behaves the same for typing.
    _, off_schema, off_doc, off_addr = _xsd_fixture(policy="off")
    assert off_doc.methods_at(off_addr).operations == ()
    assert "def area(" in off_schema.stub()


def ext_member_def(text: str) -> str:
    cls = _full_classes(text)[_stub_class_with(text, "area", compact=False)]
    return ast.unparse(_class_function(cls, "area"))


def test_unsupported_wire_operation_still_types_as_python_method():
    class VariadicMixin:
        plain_attr = 5

        @operation
        def summarize(self, *values: object) -> int:
            return len(values)

        @property
        def summary_prop(self) -> int:
            return 1

    ext = Extensions()
    ext.for_type("Rect", mixin=VariadicMixin)
    with pytest.raises(TypeError, match="named arguments"):
        ext.describe()
    schema = Schema.compile(io.StringIO(SHAPE_XSD), extensions=ext)
    full = schema.stub()
    compact = schema.stub(compact=True)
    assert "def summarize(" in full
    assert "def summarize(" in compact


def test_child_mixin_overrides_replace_inherited_stub_signatures(tmp_path: Path):
    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}">
      <xs:complexType name="Base">
        <xs:sequence><xs:element name="x" type="xs:int" minOccurs="0"/></xs:sequence>
      </xs:complexType>
      <xs:complexType name="Child">
        <xs:complexContent><xs:extension base="Base"/></xs:complexContent>
      </xs:complexType>
      <xs:element name="child" type="Child"/>
    </xs:schema>"""

    class BaseOps:
        __slots__ = ()
        limit = 3

        def foo(self) -> int:
            return 1

        def to_prop(self) -> str:
            return "base-method"

        @property
        def to_method(self) -> int:
            raise AssertionError("base getter not called")

        def cov(self) -> int | None:
            return 1

        def with_default(self, scale: int = 1) -> int:
            return scale

        def messy(self, p: str) -> int:
            return len(p)

        def to_attr(self) -> int:
            return 3

        from_attr = 1

        @property
        def prop_to_attr(self) -> int:
            raise AssertionError("getter not called")

        @property
        def prop_cov_attr(self) -> int | None:
            raise AssertionError("getter not called")

        @property
        def prop_narrow(self) -> int | None:
            return 1

        @property
        def prop_change(self) -> int:
            return 1

        def area(self, scale: float = 1.0) -> float:
            return scale

        def req_opt(self, x: int) -> int:
            return x

        def type_only(self, x: int) -> int:
            return x

        def add_kw_only_star(self, x: int, y: int) -> int:
            return x + y

        def remove_kw_only_star(self, x: int, *, y: int) -> int:
            return x + y

        def add_kw_def_star(self, x: int, y: int = 1) -> int:
            return x + y

        def add_pos_only(self, x: int) -> int:
            return x

    class ChildOps:
        __slots__ = ()
        limit = "wide"

        def foo(self, a: str, b: str) -> str:
            return a + b

        @property
        def to_prop(self) -> int:
            raise AssertionError("child getter not called")

        def to_method(self, suffix: str) -> str:
            return suffix

    class ExtraChildOps:
        __slots__ = ()

        def cov(self) -> int:
            return 2

        def with_default(self, scale: int = 2) -> int:
            return scale * 2

        def messy(self, p: MissingMessyAnn, extra: int) -> int:  # noqa: F821
            return extra

        to_attr = 5

        def from_attr(self) -> str:
            return "s"

        prop_to_attr = "s"
        prop_cov_attr = 1

        @property
        def prop_narrow(self) -> int:
            return 2

        @property
        def prop_change(self) -> str:
            return "s"

        def area(self, scale: float) -> float:
            return scale * 2

        def req_opt(self, x: int = 3) -> int:
            return x * 2

        def type_only(self, x: str) -> int:
            return len(x)

        def add_kw_only_star(self, x: int, *, y: int) -> int:
            return x - y

        def remove_kw_only_star(self, x: int, y: int) -> int:
            return x * 10 + y

        def add_kw_def_star(self, x: int, *, y: int = 1) -> int:
            return x - y

        def add_pos_only(self, x: int, /) -> int:
            return x + 100

    ext = Extensions()
    ext.for_type("Base", mixin=BaseOps)
    ext.for_type("Child", mixin=ChildOps)
    ext.for_type("Child", mixin=ExtraChildOps)
    schema = Schema.compile(io.StringIO(xsd), extensions=ext)
    doc = schema.parse(io.StringIO("<child/>"))

    # Runtime receiver behavior matches ChildOps winners, not BaseOps.
    assert type(doc.root).__mro__[1:3] == (ExtraChildOps, ChildOps)
    assert doc.root.foo("a", "b") == "ab"
    assert doc.root.limit == "wide"
    assert doc.root.to_method("!") == "!"
    assert doc.root.area(2.0) == 4.0
    assert doc.root.req_opt() == 6
    assert doc.root.type_only("ab") == 2
    assert doc.root.add_kw_only_star(7, y=2) == 5
    assert doc.root.remove_kw_only_star(2, 3) == 23
    assert doc.methods_at("/child").operations == ()
    child_members = {m.name: m.declaration for m in doc.methods_at("/child").members}
    assert child_members["foo"].endswith("ChildOps.foo")

    full = schema.stub()
    compact = schema.stub(compact=True)
    classes = _full_classes(full)
    base_cls, child_cls = classes["Base"], classes["Child"]

    # Base keeps its own signatures; Child emits its overrides rather than
    # silently inheriting Base's incompatible stubs.
    assert [a.arg for a in _class_function(base_cls, "foo").args.args] == ["self"]
    foo = _class_function(child_cls, "foo")
    assert [a.arg for a in foo.args.args] == ["self", "a", "b"]
    assert ast.unparse(foo.returns) == "str"
    assert "limit: str" in "\n".join(
        ast.unparse(node) for node in child_cls.body if isinstance(node, ast.AnnAssign)
    )

    # Method -> property and property -> method overrides both retype on Child.
    to_prop = _class_function(child_cls, "to_prop")
    assert [ast.unparse(d) for d in to_prop.decorator_list] == ["property"]
    assert ast.unparse(to_prop.returns) == "int"
    to_method = _class_function(child_cls, "to_method")
    assert [a.arg for a in to_method.args.args] == ["self", "suffix"]

    # Compatible union-return narrowing and default-only changes emit without
    # a type: ignore (no unused-ignore under --warn-unused-ignores).
    lines_by_def = {node.name: node for node in child_cls.body if isinstance(node, ast.FunctionDef)}
    cov_node = lines_by_def["cov"]
    assert cov_node is not None  # emitted, not deduped away
    full_lines = full.splitlines()
    cov_line = next(
        line for line in full_lines if "def cov(self)" in line and "int | None" not in line
    )
    assert "type: ignore" not in cov_line
    default_line = next(
        line for line in full_lines if "def with_default(" in line and "= 2" in line
    )
    assert "type: ignore" not in default_line
    messy_line = next(line for line in full_lines if "def messy(" in line and "extra" in line)
    assert "# type: ignore[override]  # " in messy_line  # ignore code + comment coexist
    attr_assign_line = next(line for line in full_lines if line.strip().startswith("to_attr:"))
    assert "# type: ignore[assignment]" in attr_assign_line
    from_attr_line = next(line for line in full_lines if "def from_attr(" in line)
    assert "# type: ignore[override]" in from_attr_line
    prop_attr_line = next(line for line in full_lines if line.strip().startswith("prop_to_attr:"))
    assert "# type: ignore[assignment]" in prop_attr_line
    prop_cov_line = next(line for line in full_lines if line.strip().startswith("prop_cov_attr:"))
    assert "type: ignore" not in prop_cov_line
    prop_narrow_line = next(
        line for line in full_lines if "def prop_narrow(" in line and "-> int:" in line
    )
    assert "type: ignore" not in prop_narrow_line
    prop_change_line = next(
        line for line in full_lines if "def prop_change(" in line and "-> str:" in line
    )
    assert "# type: ignore[override]" in prop_change_line
    area_line = next(
        line
        for line in full_lines
        if "def area(self, scale: float)" in line and "=" not in line.split(")")[0]
    )
    assert "# type: ignore[override]" in area_line
    req_opt_line = next(line for line in full_lines if "def req_opt(" in line and "= 3" in line)
    assert "type: ignore" not in req_opt_line
    type_only_line = next(
        line for line in full_lines if "def type_only(" in line and "x: str" in line
    )
    assert "# type: ignore[override]" in type_only_line
    add_kw_line = next(
        line for line in full_lines if "def add_kw_only_star(" in line and "*, y" in line
    )
    assert "# type: ignore[override]" in add_kw_line
    rm_kw_line = next(
        line for line in full_lines if "def remove_kw_only_star(" in line and "*, y" not in line
    )
    assert "type: ignore" not in rm_kw_line
    add_kw_def_line = next(
        line for line in full_lines if "def add_kw_def_star(" in line and "*, y" in line
    )
    assert "# type: ignore[override]" in add_kw_def_line
    pos_only_line = next(
        line for line in full_lines if "def add_pos_only(" in line and ", /)" in line
    )
    assert "type: ignore" not in pos_only_line

    assert "def foo(self, a: str, b: str) -> str" in compact
    child_compact = "\n".join(_compact_class_block(compact, "Child"))
    assert "def foo(self, a: str, b: str) -> str" in child_compact
    assert "def to_prop(" not in child_compact and "to_prop: int" in child_compact
    assert "def to_method(self, suffix: str) -> str" in child_compact

    # Genuinely inherited members (same function identity, not overridden) are
    # still omitted from Child and inherited from Base.
    base_cls_members = {n.name for n in base_cls.body if isinstance(n, ast.FunctionDef)}
    assert "foo" in base_cls_members

    # mypy accepts calls matching the runtime Child receiver against the stub
    # and rejects a call that only matches the shadowed Base signature.
    mypy_api = pytest.importorskip("mypy.api")
    stub_path = tmp_path / "child_stubs.pyi"
    stub_path.write_text(full, encoding="utf-8")
    good = tmp_path / "good_client.py"
    good.write_text(
        "from child_stubs import Child\n"
        "def use(c: Child) -> str:\n"
        "    s: str = c.foo('a', 'b')\n"
        "    i: int = c.to_prop\n"
        "    m: str = c.to_method('!')\n"
        "    lim: str = c.limit\n"
        "    cv: int = c.cov()\n"
        "    wd: int = c.with_default()\n"
        "    mm: int = c.messy('x', 1)\n"
        "    ta: int = c.to_attr\n"
        "    fa: str = c.from_attr()\n"
        "    pa: str = c.prop_to_attr\n"
        "    pc: int = c.prop_cov_attr\n"
        "    pn: int = c.prop_narrow\n"
        "    pch: str = c.prop_change\n"
        "    ar: float = c.area(2.0)\n"
        "    ro1: int = c.req_opt()\n"
        "    ro2: int = c.req_opt(5)\n"
        "    to: int = c.type_only('s')\n"
        "    akw: int = c.add_kw_only_star(7, y=2)\n"
        "    rkw: int = c.remove_kw_only_star(2, y=3)\n"
        "    rkw2: int = c.remove_kw_only_star(2, 3)\n"
        "    akd: int = c.add_kw_def_star(1)\n"
        "    apo: int = c.add_pos_only(4)\n"
        "    return s\n",
        encoding="utf-8",
    )
    out, err, rc = mypy_api.run(
        [
            str(stub_path),
            str(good),
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
            "--warn-unused-ignores",
        ]
    )
    assert rc == 0, (out, err)

    bad = tmp_path / "bad_client.py"
    bad.write_text(
        "from child_stubs import Child\n"
        "def use(c: Child) -> int:\n"
        "    a: int = c.foo()\n"
        "    b: float = c.area()\n"
        "    return a + int(b)\n",
        encoding="utf-8",
    )
    out_bad, _, rc_bad = mypy_api.run(
        [
            str(stub_path),
            str(bad),
            "--no-incremental",
            "--ignore-missing-imports",
            "--follow-imports=silent",
        ]
    )
    assert rc_bad != 0 and "foo" in out_bad and "area" in out_bad


def test_lexical_attribute_covers_xsd_schema_base_in_process():
    from pyxsd import PyXSDError, lexical_attribute
    from pyxsd.schemaless import parse_xml

    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}">
      <xs:complexType name="R"><xs:attribute name="code" type="xs:string"/></xs:complexType>
      <xs:element name="r" type="R"/>
    </xs:schema>"""
    schema = Schema.compile(io.StringIO(xsd))
    doc = schema.parse(io.StringIO('<r code="007"/>'))
    assert type(doc.root).__name__ == "R"
    # XSD SchemaBase branch reads the lexical attribute store verbatim.
    assert lexical_attribute(doc.root, "code") == "007"
    assert lexical_attribute(doc.root, "{http://www.w3.org/2001/XMLSchema-instance}nil") is None
    assert lexical_attribute(doc.view_at("/r"), "code") == "007"

    # In-process LexicalElement branch and non-mapping/non-string failure arms.
    lex_doc = parse_xml(io.StringIO('<r a="1"/>'))
    assert lexical_attribute(lex_doc.root, "a") == "1"
    original_store = lex_doc.root._attribs_
    try:
        lex_doc.root._attribs_ = {"a": 5}
        with pytest.raises(PyXSDError, match="evidence is unavailable"):
            lexical_attribute(lex_doc.root, "a")
        lex_doc.root._attribs_ = None
        with pytest.raises(PyXSDError, match="evidence is unavailable"):
            lexical_attribute(lex_doc.root, "a")
    finally:
        lex_doc.root._attribs_ = original_store


def test_validation_doc_policy_block_has_no_stray_fence():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "docs" / "validation.md").read_text("utf-8")
    assert text.count("\n_policy_gate_example()\n") == 1
    # Fenced python blocks balance cleanly before Strict mode.
    before_strict = text.split("## Strict mode", 1)[0]
    fence_count = sum(1 for line in before_strict.splitlines() if line.startswith("```"))
    assert fence_count % 2 == 0


def test_inherited_mixins_and_component_selection(tmp_path: Path):
    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}">
      <xs:complexType name="Base">
        <xs:sequence><xs:element name="x" type="xs:int"/></xs:sequence>
      </xs:complexType>
      <xs:complexType name="Child">
        <xs:complexContent><xs:extension base="Base"/></xs:complexContent>
      </xs:complexType>
      <xs:element name="child" type="Child"/>
    </xs:schema>"""

    class BaseMethods:
        def base_method(self, n: int = 1) -> int:
            return n

    class ExtraMethods:
        def extra_method(self) -> str:
            return "e"

    ext = Extensions()
    ext.for_type("Base", mixin=BaseMethods)
    ext.for_type("Child", mixin=ExtraMethods)
    schema = Schema.compile(io.StringIO(xsd), extensions=ext)

    full = schema.stub()
    child_cls = _full_classes(full)["Child"]
    # Inherited from emitted Base block: not duplicated on Child.
    assert "base_method" not in {
        node.name for node in child_cls.body if isinstance(node, ast.FunctionDef)
    }
    assert "base_method" in full
    assert "extra_method" in {
        node.name for node in child_cls.body if isinstance(node, ast.FunctionDef)
    }

    from pyxsd.introspection import find_components

    child_type = find_components(schema, kind="type", text="Child")[0]
    filtered = schema.stub(component_ids=(child_type.id,), depth=0)
    filtered_cls = _full_classes(filtered)["Child"]
    assert "base_method" in {
        node.name for node in filtered_cls.body if isinstance(node, ast.FunctionDef)
    }

    filtered_compact = schema.stub(compact=True, component_ids=(child_type.id,), depth=0)
    assert "def base_method(" in filtered_compact


def test_descriptor_and_overlay_precedence_preserved(tmp_path: Path):
    class OverlayMethodMixin:
        def shared_name(self, wrong_param: int) -> str:
            raise AssertionError("mixin method loses to overlay")

    ext = Extensions()
    ext.for_type("Item", mixin=OverlayMethodMixin)
    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}">
      <xs:complexType name="Item"><xs:attribute name="size" type="xs:int"/></xs:complexType>
      <xs:element name="item" type="Item"/>
    </xs:schema>"""
    overlay = tmp_path / "overlay.py"
    overlay.write_text(
        "from pyxsd.schema_base import SchemaBase\n"
        "class Item(SchemaBase):\n"
        "    name = 'Item'\n"
        "    def shared_name(self, overlay_param: str = 'ok') -> str:\n"
        "        return overlay_param\n"
    )
    schema = Schema.compile(io.StringIO(xsd), overlay=overlay, extensions=ext)
    full = schema.stub()
    item_cls = _full_classes(full)["Item"]
    shared = _class_function(item_cls, "shared_name")
    assert [arg.arg for arg in shared.args.args] == ["self", "overlay_param"]


def test_namespace_collisions_and_stub_type_annotations(tmp_path: Path):
    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}"
      xmlns:a="urn:a" xmlns:b="urn:b" targetNamespace="urn:a"
      elementFormDefault="qualified">
      <xs:import namespace="urn:b" schemaLocation="b.xsd"/>
      <xs:complexType name="thing"><xs:sequence><xs:element name="x" type="xs:string"/></xs:sequence></xs:complexType>
      <xs:element name="root" type="a:thing"/>
    </xs:schema>"""
    other = f"""<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:b" elementFormDefault="qualified">
      <xs:complexType name="thing"><xs:sequence><xs:element name="y" type="xs:int"/></xs:sequence></xs:complexType>
    </xs:schema>"""
    (tmp_path / "a.xsd").write_text(xsd, encoding="utf-8")
    (tmp_path / "b.xsd").write_text(other, encoding="utf-8")

    class AMixin:
        def peer(self) -> object:
            return None

        def area(self) -> float:
            return 1.0

    class BMixin:
        def b_only(self) -> str:
            return "b"

    ext = Extensions()
    ext.for_type("{urn:a}thing", mixin=AMixin)
    ext.for_type("{urn:b}thing", mixin=BMixin)
    schema = Schema.compile(tmp_path / "a.xsd", mode=ParseModes.NAMESPACED, extensions=ext)

    # Bind return annotations to concrete generated classes after compile.
    cls_a = schema.classes["{urn:a}thing"]
    cls_b = schema.classes["{urn:b}thing"]
    AMixin.peer.__annotations__["return"] = cls_a

    from pyxsd.stubs import _inventory

    entries = _inventory(schema)
    a_cls_name = next(e.name for e in entries if e.cls is cls_a)
    b_cls_name = next(e.name for e in entries if e.cls is cls_b)
    assert a_cls_name != b_cls_name

    full = schema.stub()
    classes = _full_classes(full)
    peer = _class_function(classes[a_cls_name], "peer")
    assert ast.unparse(peer.returns) == a_cls_name
    assert _class_function(classes[b_cls_name], "b_only") is not None

    # Quoted forward-reference strings are never evaluated: degrade to Any with note.
    AMixin.peer.__annotations__["return"] = f'"{a_cls_name}"'
    full_quoted = schema.stub()
    peer_q = _class_function(_full_classes(full_quoted)[a_cls_name], "peer")
    assert ast.unparse(peer_q.returns) == "Any"

    # Plain string forward name for a rendered class resolves without eval.
    AMixin.peer.__annotations__["return"] = a_cls_name
    full_str = schema.stub()
    peer_s = _class_function(_full_classes(full_str)[a_cls_name], "peer")
    assert ast.unparse(peer_s.returns) == a_cls_name


def test_introspection_base_types_exclude_mixins():
    class Plain:
        pass

    ext = Extensions()
    ext.for_type("Rect", mixin=Plain)
    schema = Schema.compile(io.StringIO(SHAPE_XSD), extensions=ext)
    component = describe_component(schema, "type:{urn:shapes}Rect")
    assert component.base_types == ()

    plain_schema = Schema.compile(io.StringIO(SHAPE_XSD))
    plain_component = describe_component(plain_schema, "type:{urn:shapes}Rect")
    assert plain_component.base_types == ()


def test_complex_annotations_defaults_and_parameters_both_modes():
    class ParamMixin:
        __slots__ = ()

        def rich(
            self,
            a: int,
            /,
            b: str = "hi",
            *rest: float,
            c: list[int] | None = None,
            d=None,
            e="u",
            f=(),
            g: datetime.date = datetime.date(2024, 1, 1),
            h: decimal.Decimal = Decimal("1.25"),
            z: complex = 1j,
            **extra: object,
        ) -> dict[str, list[int]]:
            return {}

        def last_pos(self, a: int, /) -> int:
            return a

        def keyword_only(self, *, flag: bool = True) -> bool:
            return flag

        def nonliteral_default(self, obj: object = object()) -> object:
            return obj

        def nonascii_default(self, s: str = "caf\u00e9") -> str:
            return s

    ParamMixin.rich.__annotations__.update(
        {
            "d": typing.Optional[int],  # noqa: UP045
            "e": typing.Union[str, int],  # noqa: UP007
            "f": typing.List[str],  # noqa: UP006
        }
    )
    xsd = f"""<xs:schema xmlns:xs="{XSD_NS}">
      <xs:complexType name="T"><xs:attribute name="x" type="xs:string"/></xs:complexType>
      <xs:element name="t" type="T"/>
    </xs:schema>"""
    ext = Extensions()
    ext.for_type("T", mixin=ParamMixin)
    schema = Schema.compile(io.StringIO(xsd), extensions=ext)
    full = schema.stub()
    compact = schema.stub(compact=True)
    ast.parse(full)
    assert "def rich(" in compact
    t_cls = _full_classes(full)["T"]
    rich = _class_function(t_cls, "rich")
    assert rich.args.posonlyargs[1].arg == "a"
    assert rich.args.vararg is not None and rich.args.vararg.arg == "rest"
    assert rich.args.kwarg is not None and rich.args.kwarg.arg == "extra"
    assert ast.unparse(rich.returns) == "dict[str, list[int]]"
    kw = _class_function(t_cls, "keyword_only")
    assert kw.args.kwonlyargs[0].arg == "flag"
    nonlit = _class_function(t_cls, "nonliteral_default")
    assert ast.unparse(nonlit.args.defaults[0]) == "..."
    nonascii = _class_function(t_cls, "nonascii_default")
    assert ast.literal_eval(ast.unparse(nonascii.args.defaults[0])) == "caf\u00e9"
    assert "import datetime" in full.splitlines()
    assert "import decimal" in full.splitlines()

    # Same mixin shape is safe on RELAX NG full and compact stubs too.
    rng_schema = rng_compile(io.StringIO(SHAPE_RNG), extensions=_rng_param_ext(ParamMixin))
    rfull = rng_schema.stub()
    rcompact = rng_schema.stub(compact=True)
    tree = ast.parse(rfull)
    assert any(
        isinstance(n, ast.ClassDef) and "rich" in {getattr(m, "name", None) for m in n.body}
        for n in tree.body
    )
    assert "def rich(" in rfull and "def rich(" in rcompact
    assert "import datetime" in rfull.splitlines()
    assert "import decimal" in rfull.splitlines()


def _rng_param_ext(mixin: type) -> Extensions:
    ext = Extensions()
    ext.for_element("rect", mixin=mixin)
    return ext


def test_rng_mixin_edges_and_conditional_fallback():
    class OnlyMethods:
        __slots__ = ()

        def area(self) -> int:
            return 9

    class FallbackExtra:
        __slots__ = ()

        def fallback_method(self, scale: int = 2) -> int:
            return scale

    class GenericViewOnly:
        __slots__ = ()

        def generic_view_only(self) -> str:
            return "gv"

    class SchemaViewOnly:
        def schema_view_method(self) -> str:
            return "sv"

    class AttributesMixin:
        __slots__ = ()
        answer = 42
        label_text = "fixed"
        ratio = 1.5
        enabled = True
        other = object()

    BadNameMixin = type("BadNameMixin", (), {"__slots__": (), "bad-name": 1})

    xsd_dt = XSD_DT
    body = (
        '<element name="left"><element name="item"><text/></element></element>'
        '<element name="right"><element name="item"><choice>'
        f'<data type="integer" datatypeLibrary="{xsd_dt}"/>'
        '<element name="nested"><empty/></element>'
        "</choice></element></element>"
        '<element name="plain"><empty/></element>'
        '<element name="gen"><choice>'
        f'<data type="integer" datatypeLibrary="{xsd_dt}"/>'
        '<element name="nested2"><empty/></element>'
        "</choice></element>"
    )
    grammar = f'<element xmlns="{RNG_NS}" name="doc">{body}</element>'
    ext = Extensions()
    ext.for_element("plain", mixin=OnlyMethods)
    ext.for_element("plain", mixin=AttributesMixin)
    ext.for_element("plain", mixin=BadNameMixin)
    ext.for_element("item", fallback="view", mixin=FallbackExtra)
    ext.for_element("gen", fallback="view", mixin=GenericViewOnly)
    ext.for_occurrence("/doc/right/item", mixin=SchemaViewOnly)
    schema = rng_compile(io.StringIO(grammar), extensions=ext)
    assert not schema.report.has_errors, schema.report

    full = schema.stub()
    compact = schema.stub(compact=True)
    ast.parse(full)
    classes = _full_classes(full)

    plain_cls = classes["Plain"]
    assert _class_function(plain_cls, "area") is not None
    # No bare ellipsis body statement when methods exist on a fieldless route.
    assert "    ..." not in full.split("class Plain(", 1)[1].split("\n\n", 1)[0]
    assert "def area(" in compact

    # Plain mixin attributes become annotated fields, never defs or crashes.
    assert any(
        isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "answer"
        for n in plain_cls.body
    )

    # Stable item route carries fallback mixin directly; no other class does.
    item_cls = classes["Item"]
    assert "fallback_method" in {n.name for n in item_cls.body if isinstance(n, ast.FunctionDef)}
    for name, cls in classes.items():
        names = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)} | {
            n.target.id
            for n in cls.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        }
        if name == "Item":
            assert "fallback_method" in names
        else:
            assert "fallback_method" not in names
        # Purely view-bound methods are never on universal class types.
        assert "generic_view_only" not in names
        assert "schema_view_method" not in names

    for text in (full, compact):
        assert "def generic_view_only(" not in text
        assert "def schema_view_method(" not in text
        assert "generic_view_only" in text
        assert "schema_view_method" in text
        assert "fallback_method" in text
        assert "generic" in text or "Generic" in text

    # Generic occurrence fallback is on the view receiver, matching guidance.
    doc = schema.parse(
        io.StringIO(
            "<doc><left><item>a</item></left><right><item>1</item></right><plain/><gen>2</gen></doc>"
        )
    )
    stable_inv = doc.methods_at("/doc/left/item")
    generic_inv = doc.methods_at("/doc/right/item")
    assert "fallback_method" in {
        m.name for m in stable_inv.members if m.selector.receiver == "direct"
    }
    assert "fallback_method" in {
        m.name for m in generic_inv.members if m.selector.receiver == "view"
    }
    gen_inv = doc.methods_at("/doc/gen")
    assert {m.name for m in gen_inv.members} >= {"generic_view_only"}


def test_rng_xsd_type_and_class_annotations_compact_aliases():
    from pyxsd import xsd_data_types

    class TypedMixin:
        __slots__ = ()

        def convert(self, n: xsd_data_types.Int) -> xsd_data_types.Decimal:
            return xsd_data_types.Decimal("1")

        def maybe(self, flag: typing.Any) -> typing.Any:
            return flag

    ext = Extensions()
    ext.for_element("rect", mixin=TypedMixin)
    schema = rng_compile(io.StringIO(SHAPE_RNG), extensions=ext)
    full = schema.stub()
    compact = schema.stub(compact=True)
    assert "def convert(" in full and "def convert(" in compact
    assert "_xsd.Int" not in full  # rewritten to private xsd alias
    ast.parse(full)
    # Compact legend carries aliases used by method signatures (including _Any).
    legend_line = next(line for line in compact.splitlines() if line.startswith("# aliases:"))
    assert "=" in legend_line
    # Also renders cleanly when 'Any' itself is a class/field alias name.
    grammar = f"""<element xmlns="{RNG_NS}" name="Any">
      <element name="rect"><empty/></element>
    </element>"""
    ext2 = Extensions()
    ext2.for_element("rect", mixin=TypedMixin)
    schema2 = rng_compile(io.StringIO(grammar), extensions=ext2)
    full2 = schema2.stub()
    compact2 = schema2.stub(compact=True)
    assert "def convert(" in full2 and "def convert(" in compact2


def test_unannotated_and_zero_arg_and_non_identifier_members():
    class BareMixin:
        __slots__ = ()

        def unannotated(self, x):
            return x

    class PropSubclass(property):
        @property
        def fget(self):
            raise AssertionError("fget descriptor touched")

    BareMixin.custom_prop = PropSubclass()
    weird = type("WeirdMixin", (), {"bad-name": lambda self: 1})
    zero_mixin = type("ZeroMixin", (), {"__slots__": (), "zero": lambda: 1})
    ext = Extensions()
    ext.for_type("Rect", mixin=BareMixin)
    ext.for_type("Rect", mixin=weird)
    ext.for_type("Rect", mixin=zero_mixin)
    # An empty registry also leaves the schema's stubs unchanged in shape.
    Schema.compile(io.StringIO(SHAPE_XSD), extensions=Extensions()).stub()
    schema = Schema.compile(io.StringIO(SHAPE_XSD), extensions=ext)
    full = schema.stub()
    compact = schema.stub(compact=True)
    ast.parse(full)
    assert "def zero(self)" in full and "def zero(self)" in compact
    cls = _full_classes(full)[_stub_class_with(full, "unannotated", compact=False)]
    bare = _class_function(cls, "unannotated")
    assert ast.unparse(bare.returns) == "Any"
    assert "custom_prop" in compact
    assert "bad-name" in full  # comment-only note, not invalid def syntax


def test_invalid_rng_schema_stub_with_extensions_untouched():
    ext = Extensions()
    ext.for_element("rect", mixin=ShapeMixin)
    bad = rng_compile(
        io.StringIO(f'<element xmlns="{RNG_NS}" name="doc"><ref name="missing-define"/></element>'),
        extensions=ext,
    )
    assert bad.report.has_errors
    assert "area" not in bad.stub()
    assert "area" not in bad.stub(compact=True)


def test_mypy_accepts_extended_xsd_and_rng_stubs(tmp_path: Path):
    mypy_api = pytest.importorskip("mypy.api")

    class RichMixin:
        __slots__ = ()

        def rich(
            self,
            a: int,
            /,
            *rest: float,
            b: list[int] | None = None,
            c: dict[str, list[int]] = {"k": [1]},  # noqa: B006
            **kw: object,
        ) -> tuple[int, ...]:
            return (a, *rest)

    ext_rich = Extensions()
    ext_rich.for_type("Rect", mixin=RichMixin)
    xsd_rich = Schema.compile(io.StringIO(SHAPE_XSD), extensions=ext_rich)
    ext_rng_rich = _rng_param_ext(RichMixin)
    rng_rich = rng_compile(io.StringIO(SHAPE_RNG), extensions=ext_rng_rich)

    _, xsd_schema, _, _ = _xsd_fixture()
    _, rng_schema, _, _ = _rng_fixture()

    for label, text in (
        ("xsd_stubs", xsd_schema.stub()),
        ("rng_stubs", rng_schema.stub()),
        ("xsd_rich", xsd_rich.stub()),
        ("rng_rich", rng_rich.stub()),
    ):
        assert "def " in text
        path = tmp_path / f"{label}.pyi"
        path.write_text(text, encoding="utf-8")
        stdout, stderr, status = mypy_api.run(
            [str(path), "--no-incremental", "--ignore-missing-imports", "--follow-imports=silent"]
        )
        assert status == 0, f"{label} failed mypy: {stdout}\n{stderr}\n{text}"


def test_public_stub_modules_and_exports_registered():
    from pyxsd import stubs
    from pyxsd.relaxng import stubs as rng_stubs

    assert stubs.__all__ == ["emit_stub"]
    assert rng_stubs.__all__ == ["emit_relaxng_stub"]
    for name in stubs.__all__:
        assert callable(getattr(stubs, name))
    for name in rng_stubs.__all__:
        assert callable(getattr(rng_stubs, name))

    tree = ast.parse(
        Path(__file__).resolve().parents[1].joinpath("docs/conf.py").read_text("utf-8")
    )
    public_modules = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in node.targets
        ):
            public_modules = ast.literal_eval(node.value.args[0])
    assert public_modules is not None
    for module in (
        "pyxsd.stubs",
        "pyxsd.relaxng.stubs",
        "pyxsd.introspection",
        "pyxsd.relaxng.introspection",
        "pyxsd.extension_views",
        "pyxsd.operations",
    ):
        assert module in public_modules

    from pyxsd import introspection as core_introspection

    assert "describe_schema" in core_introspection.__all__
    assert "ComponentDescription" in core_introspection.__all__


@pytest.mark.parametrize(
    "annotation",
    [
        "Any",
        "typing.Any",
        "List",
        "List[int]",
        "datetime.NoSuchAttribute",
        "decimal.NoSuchDecimal",
        "MissingLeft | int",
        "int | MissingRight",
        "foo.bar.Baz[int]",
        "Optional[int, str]",
        "Optional[MissingInner]",
        "Union[int]",
        "Union[int,]",
        "Union[int, MissingMember]",
        "tuple[int, MissingItem]",
        "tuple[()]",
        "list[MissingSlice]",
        "123",
        "not valid [",
        "   ",
    ],
)
def test_safe_annotation_text_variants(annotation: str):
    from pyxsd.introspection import _annotation_text

    text, problem = _annotation_text(
        annotation,
        {},
        frozenset(),
        frozenset({"int", "str", "list", "tuple", "dict"}),
        frozenset(),
        "Any",
    )
    if problem is not None:
        assert text == "Any"
        assert "\n" not in problem
    else:
        ast.parse(f"x: {text}")


def test_safe_annotation_direct_types_and_unreadable():
    from pyxsd.introspection import _annotation_text

    class CustomLocal:
        pass

    args = (frozenset({"int", "complex"}), frozenset({"SchemaBase"}), "Any")
    assert _annotation_text(None, {}, frozenset(), *args) == ("None", None)
    assert _annotation_text(type(None), {}, frozenset(), *args) == ("None", None)
    assert _annotation_text(int, {id(int): "Int"}, frozenset(), *args) == ("Int", None)
    assert _annotation_text(complex, {}, frozenset(), *args) == ("complex", None)
    text, problem = _annotation_text(CustomLocal, {}, frozenset(), *args)
    assert text == "Any" and problem is not None and "CustomLocal" in problem

    class BadStr:
        def __str__(self):
            raise RuntimeError("no string for you")

    text, problem = _annotation_text(BadStr(), {}, frozenset(), *args)
    assert text == "Any" and problem is not None

    from pyxsd.introspection import _default_text

    class MultiRepr:
        def __repr__(self):
            return "(1,\n2)"

    assert _default_text(MultiRepr()) == "..."


def test_mixin_callable_exception_fallbacks(monkeypatch):
    from pyxsd.introspection import _MemberShape, _mixin_callable
    from pyxsd.operations import ExtensionMember, ExtensionSelector

    selector = ExtensionSelector("for_type", ("Rect",), False, "direct")
    member = ExtensionMember("m", "m", "method", 0, selector)

    def raising(*args, **kwargs):
        raise ValueError("boom")

    def fn(self, a: int = 3):
        return a

    shape = _MemberShape(member, fn)
    monkeypatch.setattr("pyxsd.introspection._raw_signature", raising)
    parts, returns, note = _mixin_callable(shape, {}, frozenset(), builtin_names=frozenset({"int"}))
    assert returns == "Any" and note == "signature unavailable; annotated Any"
    assert parts

    monkeypatch.undo()
    monkeypatch.setattr("pyxsd._operation_types._function_annotations", raising)
    parts, returns, note = _mixin_callable(shape, {}, frozenset(), builtin_names=frozenset({"int"}))
    assert returns == "Any"
    assert len(parts) == 2  # self and a; defaults preserved even without annotations


def test_unextended_render_helper_defaults():
    from pyxsd import stubs as stub_mod
    from pyxsd.relaxng import stubs as rng_stub_mod

    _, schema, _, _ = _xsd_fixture()
    text_full = stub_mod._render_full(schema, [], extra_members=None)
    assert "class " not in text_full
    text_compact = stub_mod._render_compact(schema, [], extra_members=None)
    assert "class " not in text_compact

    _, rschema, _, _ = _rng_fixture()
    names = rng_stub_mod._full_names(rschema.projection, (), {}, {})
    rng_full = rng_stub_mod._render_full(rschema, (), [], (), None, names, {})
    assert isinstance(rng_full, str)


def test_lexical_attribute_cold_schema_base_and_subprocess():
    import subprocess
    import sys

    from pyxsd import lexical_attribute

    # Cold interpreter path: schemaless parse plus lexical_attribute works
    # before pyxsd.schema_base has ever been imported.
    script = (
        "from io import StringIO\n"
        "from pyxsd.schemaless import parse_xml\n"
        "from pyxsd import lexical_attribute\n"
        "import sys\n"
        "assert 'pyxsd.schema_base' not in sys.modules\n"
        "doc = parse_xml(StringIO('<r w=\"3\"/>'))\n"
        "assert lexical_attribute(doc.root, 'w') == '3'\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)

    # Non-LexicalElement branch without schema_base loaded also refuses cleanly.
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.delitem(sys.modules, "pyxsd.schema_base", raising=False)
        with pytest.raises(TypeError, match="lexical_attribute requires"):
            lexical_attribute(object(), "w")
    finally:
        monkeypatch.undo()
