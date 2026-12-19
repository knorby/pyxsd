<?xml version="1.0" encoding="UTF-8"?>
<!-- Editorial mapping of a synthetic ingredient publication to strict XHTML. -->
<xsl:stylesheet version="1.0"
    xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
    xmlns:i="urn:example:ingredients"
    xmlns="http://www.w3.org/1999/xhtml"
    exclude-result-prefixes="i">
  <xsl:output method="xml" encoding="UTF-8" indent="no"/>
  <xsl:strip-space elements="*"/>

  <xsl:template match="/i:Publication">
    <html>
      <head>
        <title><xsl:value-of select="i:Title"/> (ingredient editorial)</title>
      </head>
      <body>
        <h1 class="editorial"><xsl:value-of select="i:Title"/></h1>
        <p class="summary"><xsl:value-of select="i:Summary"/></p>
        <h2>Declared functions</h2>
        <p class="functions">
          <xsl:for-each select="i:Functions/i:Function">
            <xsl:if test="position() &gt; 1">, </xsl:if>
            <xsl:value-of select="."/>
          </xsl:for-each>
        </p>
        <h2>Description</h2>
        <p><xsl:value-of select="i:Description"/></p>
      </body>
    </html>
  </xsl:template>
</xsl:stylesheet>
