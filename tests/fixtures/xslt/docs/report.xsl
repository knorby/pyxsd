<xsl:stylesheet version="3.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
    xmlns:ex="urn:example" exclude-result-prefixes="ex">
  <xsl:include href="shared/common.xsl"/>
  <xsl:output method="xml" omit-xml-declaration="yes"/>
  <xsl:param name="mode" select="'brief'"/>
  <xsl:param name="ex:mode" select="'brief'"/>
  <xsl:param name="ex:debug" static="yes" select="'false'"/>
  <xsl:template name="main">
    <summary><xsl:value-of select="$mode"/></summary>
  </xsl:template>
  <xsl:template name="ready">
    <xsl:text>ready</xsl:text>
  </xsl:template>
  <xsl:template match="/">
    <summary><xsl:value-of select="count(/orders/order)"/></summary>
    <xsl:call-template name="detail">
      <xsl:with-param name="mode" select="$ex:mode"/>
    </xsl:call-template>
    <xsl:message use-when="$ex:debug = 'true'">Debug output</xsl:message>
  </xsl:template>
</xsl:stylesheet>
