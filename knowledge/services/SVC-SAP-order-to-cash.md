---
id: SVC-SAP-order-to-cash
type: service
title: SAP S/4HANA Order-to-Cash (with Salesforce order integration)
services: [sap-order-to-cash, salesforce-sap-order-integration]
cis: [sap-s4-prd, sap-s4-db-prd, sap-job-zbill-monthend, cpi-iflow-sfdc-order-to-s4, sfdc-org-prod]
lob: ERP
owner_group: ERP-SAP-Basis
symptoms: []
related: [RB-SAP-002, KE-SAP-0021]
last_reviewed: 2026-11-02
---
# SAP S/4HANA Order-to-Cash

Revenue-critical. ~640 sales users book orders in SAP (Fiori/OData) and ~1 order/s arrives from Salesforce
through the SAP Integration Suite iFlow `SFDC_Order_to_S4`. Month-end (last 3 business days) is the critical
window: any outage delays month-end close. Impact statement for comms: "Order entry in SAP is unavailable;
Salesforce orders are queued and will be replayed; no orders are lost."
