{# The schema a model sets is the schema it gets (not target schema + "_" + it), as in the Fabric items. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ custom_schema_name if custom_schema_name else target.schema }}
{%- endmacro %}
