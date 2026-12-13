<?xml version="1.0" encoding="UTF-8"?>
<!--
  UBL Invoice to XHTML presentation.

  Amounts, quantities, and percentages are copied with value-of, so the
  document's exact lexical values reach the page unchanged (for example a
  payable amount written as 336.9 is never reformatted). The structure
  mirrors the business facts extracted by the XRechnung example renderer:
  header metadata, supplier and customer parties, invoice lines,
  allowances and charges, VAT subtotals, monetary totals, and notes.
-->
<xsl:stylesheet version="1.0"
    xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
    xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
    xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
    xmlns:inv="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
    xmlns="http://www.w3.org/1999/xhtml"
    exclude-result-prefixes="cbc cac inv">
  <xsl:output method="xml" encoding="UTF-8" indent="no"/>
  <xsl:strip-space elements="*"/>

  <xsl:variable name="currency" select="string(/inv:Invoice/cbc:DocumentCurrencyCode)"/>

  <xsl:template name="currency-suffix">
    <xsl:if test="$currency != ''">
      <xsl:text> </xsl:text>
      <xsl:value-of select="$currency"/>
    </xsl:if>
  </xsl:template>

  <xsl:template name="party">
    <xsl:param name="title"/>
    <section class="party">
      <h2><xsl:value-of select="$title"/></h2>
      <p class="name">
        <xsl:choose>
          <xsl:when test="cac:Party/cac:PartyName/cbc:Name">
            <xsl:value-of select="cac:Party/cac:PartyName/cbc:Name"/>
          </xsl:when>
          <xsl:when test="cac:Party/cac:PartyLegalEntity/cbc:RegistrationName">
            <xsl:value-of select="cac:Party/cac:PartyLegalEntity/cbc:RegistrationName"/>
          </xsl:when>
          <xsl:otherwise>—</xsl:otherwise>
        </xsl:choose>
      </p>
      <xsl:if test="cac:Party/cac:PostalAddress/cbc:StreetName or cac:Party/cac:PostalAddress/cbc:CityName or cac:Party/cac:PostalAddress/cbc:PostalZone or cac:Party/cac:PostalAddress/cac:Country/cbc:IdentificationCode">
        <p class="address">
          <xsl:if test="cac:Party/cac:PostalAddress/cbc:StreetName">
            <xsl:value-of select="cac:Party/cac:PostalAddress/cbc:StreetName"/>
            <xsl:if test="cac:Party/cac:PostalAddress/cbc:CityName or cac:Party/cac:PostalAddress/cbc:PostalZone or cac:Party/cac:PostalAddress/cac:Country/cbc:IdentificationCode"><br/></xsl:if>
          </xsl:if>
          <xsl:if test="cac:Party/cac:PostalAddress/cbc:PostalZone or cac:Party/cac:PostalAddress/cbc:CityName">
            <xsl:value-of select="cac:Party/cac:PostalAddress/cbc:PostalZone"/>
            <xsl:if test="cac:Party/cac:PostalAddress/cbc:PostalZone and cac:Party/cac:PostalAddress/cbc:CityName"><xsl:text> </xsl:text></xsl:if>
            <xsl:value-of select="cac:Party/cac:PostalAddress/cbc:CityName"/>
            <xsl:if test="cac:Party/cac:PostalAddress/cac:Country/cbc:IdentificationCode"><br/></xsl:if>
          </xsl:if>
          <xsl:if test="cac:Party/cac:PostalAddress/cac:Country/cbc:IdentificationCode">
            <xsl:value-of select="cac:Party/cac:PostalAddress/cac:Country/cbc:IdentificationCode"/>
          </xsl:if>
        </p>
      </xsl:if>
      <xsl:if test="cac:Party/cac:PartyTaxScheme/cbc:CompanyID">
        <p class="meta">Tax ID: <xsl:value-of select="cac:Party/cac:PartyTaxScheme/cbc:CompanyID"/></p>
      </xsl:if>
      <xsl:if test="cac:Party/cbc:EndpointID">
        <p class="meta">E-invoicing endpoint: <xsl:value-of select="cac:Party/cbc:EndpointID"/><xsl:if test="cac:Party/cbc:EndpointID/@schemeID"> (<xsl:value-of select="cac:Party/cbc:EndpointID/@schemeID"/>)</xsl:if></p>
      </xsl:if>
    </section>
  </xsl:template>

  <xsl:template match="/inv:Invoice">
    <html lang="en">
      <head>
        <meta charset="utf-8"/>
        <title><xsl:choose><xsl:when test="cbc:ID">Invoice <xsl:value-of select="cbc:ID"/></xsl:when><xsl:otherwise>Invoice</xsl:otherwise></xsl:choose></title>
        <link rel="stylesheet" type="text/css" href="styles/invoice.css"/>
      </head>
      <body>
        <main>
          <header>
            <div class="title-block">
              <p class="eyebrow">Electronic invoice</p>
              <h1><xsl:choose><xsl:when test="cbc:ID"><xsl:value-of select="cbc:ID"/></xsl:when><xsl:otherwise>Invoice</xsl:otherwise></xsl:choose></h1>
            </div>
            <dl class="meta">
              <xsl:if test="cbc:IssueDate">
                <div><dt>Issue date</dt><dd><xsl:value-of select="cbc:IssueDate"/></dd></div>
              </xsl:if>
              <xsl:if test="cbc:DueDate">
                <div><dt>Due date</dt><dd><xsl:value-of select="cbc:DueDate"/></dd></div>
              </xsl:if>
              <xsl:if test="cbc:InvoiceTypeCode">
                <div><dt>Invoice type</dt><dd><xsl:value-of select="cbc:InvoiceTypeCode"/></dd></div>
              </xsl:if>
              <xsl:if test="cbc:BuyerReference">
                <div><dt>Buyer reference</dt><dd><xsl:value-of select="cbc:BuyerReference"/></dd></div>
              </xsl:if>
              <xsl:if test="cbc:DocumentCurrencyCode">
                <div><dt>Currency</dt><dd><xsl:value-of select="cbc:DocumentCurrencyCode"/></dd></div>
              </xsl:if>
            </dl>
          </header>

          <section class="parties">
            <xsl:for-each select="cac:AccountingSupplierParty">
              <xsl:call-template name="party">
                <xsl:with-param name="title">Supplier</xsl:with-param>
              </xsl:call-template>
            </xsl:for-each>
            <xsl:for-each select="cac:AccountingCustomerParty">
              <xsl:call-template name="party">
                <xsl:with-param name="title">Customer</xsl:with-param>
              </xsl:call-template>
            </xsl:for-each>
          </section>

          <section class="lines">
            <h2>Invoice lines</h2>
            <table>
              <thead>
                <tr>
                  <th>Line</th>
                  <th>Description</th>
                  <th class="num">Quantity</th>
                  <th class="num">Unit price</th>
                  <th class="num">Line total</th>
                </tr>
              </thead>
              <tbody>
                <xsl:for-each select="cac:InvoiceLine">
                  <tr>
                    <td><xsl:choose><xsl:when test="cbc:ID"><xsl:value-of select="cbc:ID"/></xsl:when><xsl:otherwise><xsl:value-of select="position()"/></xsl:otherwise></xsl:choose></td>
                    <td class="item"><xsl:choose><xsl:when test="cac:Item/cbc:Description"><xsl:value-of select="cac:Item/cbc:Description"/></xsl:when><xsl:when test="cac:Item/cbc:Name"><xsl:value-of select="cac:Item/cbc:Name"/></xsl:when><xsl:otherwise>—</xsl:otherwise></xsl:choose></td>
                    <td class="num"><xsl:value-of select="cbc:InvoicedQuantity"/><xsl:if test="cbc:InvoicedQuantity/@unitCode"><xsl:text> </xsl:text><xsl:value-of select="cbc:InvoicedQuantity/@unitCode"/></xsl:if></td>
                    <td class="num"><xsl:value-of select="cac:Price/cbc:PriceAmount"/><xsl:call-template name="currency-suffix"/></td>
                    <td class="num"><xsl:value-of select="cbc:LineExtensionAmount"/><xsl:call-template name="currency-suffix"/></td>
                  </tr>
                </xsl:for-each>
                <xsl:if test="not(cac:InvoiceLine)">
                  <tr><td colspan="5">No invoice lines in this document.</td></tr>
                </xsl:if>
              </tbody>
            </table>
          </section>

          <xsl:if test="cac:AllowanceCharge">
            <section class="grid">
              <h2>Allowances and charges</h2>
              <table>
                <thead>
                  <tr><th>Kind</th><th>Reason</th><th class="num">Amount</th></tr>
                </thead>
                <tbody>
                  <xsl:for-each select="cac:AllowanceCharge">
                    <tr>
                      <th><xsl:choose><xsl:when test="cbc:ChargeIndicator = 'true'">Charge</xsl:when><xsl:otherwise>Allowance</xsl:otherwise></xsl:choose></th>
                      <td><xsl:choose><xsl:when test="cbc:AllowanceChargeReason"><xsl:value-of select="cbc:AllowanceChargeReason"/></xsl:when><xsl:otherwise>—</xsl:otherwise></xsl:choose></td>
                      <td class="num"><xsl:value-of select="cbc:Amount"/><xsl:call-template name="currency-suffix"/></td>
                    </tr>
                  </xsl:for-each>
                </tbody>
              </table>
            </section>
          </xsl:if>

          <xsl:if test="cac:TaxTotal/cac:TaxSubtotal">
            <section class="grid">
              <h2>Tax breakdown</h2>
              <table>
                <thead>
                  <tr><th>Category</th><th class="num">Rate</th><th class="num">Taxable amount</th><th class="num">Tax amount</th></tr>
                </thead>
                <tbody>
                  <xsl:for-each select="cac:TaxTotal/cac:TaxSubtotal">
                    <tr>
                      <td><xsl:choose><xsl:when test="cac:TaxCategory/cbc:ID"><xsl:value-of select="cac:TaxCategory/cbc:ID"/></xsl:when><xsl:otherwise>—</xsl:otherwise></xsl:choose></td>
                      <td class="num"><xsl:if test="cac:TaxCategory/cbc:Percent"><xsl:value-of select="cac:TaxCategory/cbc:Percent"/><xsl:text> %</xsl:text></xsl:if></td>
                      <td class="num"><xsl:value-of select="cbc:TaxableAmount"/><xsl:call-template name="currency-suffix"/></td>
                      <td class="num"><xsl:value-of select="cbc:TaxAmount"/><xsl:call-template name="currency-suffix"/></td>
                    </tr>
                  </xsl:for-each>
                </tbody>
              </table>
            </section>
          </xsl:if>

          <section class="totals">
            <table>
              <tbody>
                <xsl:if test="cac:LegalMonetaryTotal/cbc:LineExtensionAmount">
                  <tr><th>Line extension</th><td><xsl:value-of select="cac:LegalMonetaryTotal/cbc:LineExtensionAmount"/><xsl:call-template name="currency-suffix"/></td></tr>
                </xsl:if>
                <xsl:if test="cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount">
                  <tr><th>Tax exclusive</th><td><xsl:value-of select="cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount"/><xsl:call-template name="currency-suffix"/></td></tr>
                </xsl:if>
                <xsl:if test="cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount">
                  <tr><th>Tax inclusive</th><td><xsl:value-of select="cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount"/><xsl:call-template name="currency-suffix"/></td></tr>
                </xsl:if>
                <tr class="grand">
                  <th>Payable</th>
                  <td><xsl:value-of select="cac:LegalMonetaryTotal/cbc:PayableAmount"/><xsl:call-template name="currency-suffix"/></td>
                </tr>
              </tbody>
            </table>
          </section>

          <xsl:if test="cbc:Note">
            <section class="notes">
              <h2>Notes</h2>
              <p>
                <xsl:for-each select="cbc:Note">
                  <xsl:value-of select="."/>
                  <xsl:if test="position() != last()"><br/></xsl:if>
                </xsl:for-each>
              </p>
            </section>
          </xsl:if>
        </main>
      </body>
    </html>
  </xsl:template>
</xsl:stylesheet>
