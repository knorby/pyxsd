<?xml version="1.0" encoding="UTF-8"?>
<!-- Maps a synthetic ingredient publication to strict XHTML. -->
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
        <title><xsl:value-of select="i:Title"/></title>
      </head>
      <body>
        <h1><xsl:value-of select="i:Title"/></h1>
        <p class="summary"><xsl:value-of select="i:Summary"/></p>
        <h2>Functions</h2>
        <ul class="functions">
          <xsl:for-each select="i:Functions/i:Function">
            <li><xsl:value-of select="."/></li>
          </xsl:for-each>
        </ul>
        <p class="description"><xsl:value-of select="i:Description"/></p>
      </body>
    </html>
  </xsl:template>
</xsl:stylesheet>
