<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform" xmlns:bar="urn:demo:bar" exclude-result-prefixes="bar">
  <xsl:template match="/bar:bar">
    <foo xmlns="urn:demo:foo"><xsl:value-of select="bar:id"/></foo>
  </xsl:template>
</xsl:stylesheet>
