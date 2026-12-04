<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">
  <xsl:output method="xml" omit-xml-declaration="yes"/>
  <xsl:template match="/">
    <summary><xsl:value-of select="count(/orders/order)"/></summary>
  </xsl:template>
</xsl:stylesheet>
