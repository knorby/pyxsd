<pattern xmlns="http://purl.oclc.org/dsdl/schematron" id="readiness">
  <rule context="/root">
    <assert id="ready" test="@mode = $mode and count(item) ge $minimum">Add enough items for the selected mode.</assert>
  </rule>
</pattern>
