<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">
  <xsl:template name="detail">
    <xsl:param name="mode"/>
    <xsl:result-document href="detail.txt" method="text">
      <xsl:value-of select="$mode"/>
    </xsl:result-document>
  </xsl:template>
</xsl:stylesheet>
