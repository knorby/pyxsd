<schema xmlns="http://purl.oclc.org/dsdl/schematron" schematronEdition="2025"
    queryBinding="xslt2">
  <param name="mode" value="'draft'"/>
  <param name="minimum" value="1"/>
  <phase id="checked" when="/root/@mode = $mode">
    <active pattern="readiness"/>
  </phase>
  <include href="readiness.sch"/>
</schema>
