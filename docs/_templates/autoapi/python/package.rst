{% extends "python/module.rst" %}

{% block content %}
{{ super() }}
{% if obj.id in lazy_exports %}
Public exports
--------------

{% for name, kind in lazy_exports[obj.id] if name not in obj.children|map(attribute="short_name")|list %}
.. auto{{ kind }}:: {{ obj.id }}.{{ name }}
{% if kind == "class" %}
   :members:
   :undoc-members:
{% endif %}

{% endfor %}
{% endif %}
{% endblock %}
