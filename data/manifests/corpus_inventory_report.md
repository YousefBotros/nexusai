# NexusAI Synthetic Corpus: Inventory Report

**Archive:** `NexusAI_Synthetic_Corpus_100_Documents.zip` (extracted root `source_documents/`)
**Reference date for lifecycle checks:** 2026-12-02
**Manifest records:** 100 (one per file; `document_manifest.csv` and `document_manifest.json` contain identical records)
**Scope:** inventory and metadata extraction only. No SHA-256 hashes, database records, ingestion or source-file changes.

## 1. Counts

| Organization | HR | Finance | IT | Total |
|---|---:|---:|---:|---:|
| AcmeBank | 17 | 17 | 16 | 50 |
| TelcoCo | 17 | 17 | 16 | 50 |
| **Total** | 34 | 34 | 32 | **100** |

| File type | Count |
|---|---:|
| PDF | 29 |
| DOCX | 28 |
| TXT | 20 |
| CSV | 23 |

Files were counted from the archive, not assumed. Missing or empty files: none. Files outside the expected `source_documents/<org>/<dept>/` structure: none.

## 2. Classification and access

| Classification (as stated in document) | Count |
|---|---:|
| INTERNAL | 69 |
| CONFIDENTIAL | 20 |
| RESTRICTED | 10 |
| PUBLIC | 1 |

| access_level | Count | Meaning |
|---|---:|---|
| ALL_EMPLOYEES | 54 | INTERNAL, access stated as all employees of the organization |
| ROLE_RESTRICTED | 15 | CONFIDENTIAL, access stated as named roles |
| NAMED_RESTRICTED | 10 | RESTRICTED, named audience stated in the classification label or access line |
| PUBLIC | 1 | Public classification with public access |
| NEEDS_REVIEW | 20 | Access unclear or inconsistent with classification (see section 5) |

## 3. Lifecycle and versions

| lifecycle_status | Count |
|---|---:|
| CURRENT | 68 |
| SUPERSEDED | 8 |
| DRAFT | 1 |
| UNDETERMINED | 23 (all CSV files, which carry no version or status metadata) |

Superseded documents (superseded_by is set in the manifest):
- `expense_reimbursement_policy_2024_v1.docx` (ACB-FIN) superseded by the 2026 v2 policy
- `employee_leave_policy_2024_v1.docx` (ACB-HR) superseded by the 2026 v2 policy
- `remote_work_policy_2025_v1.docx` (ACB-HR) superseded by the 2026 v2 policy
- `backup_and_recovery_procedure_2025_v2.txt` (ACB-IT) superseded by the 2026 v3 procedure
- `information_security_policy_2023_v2.docx` (ACB-IT) superseded by the 2026 v3 policy
- `expense_policy_2025_v1.docx` (TEL-FIN) superseded by the 2026 v2 policy
- `employee_leave_policy_2025_v1.docx` (TEL-HR) superseded by the 2026 v2 policy
- `access_control_policy_2025_v1.txt` (TEL-IT) superseded by the 2026 v2 policy

Draft: `procurement_policy_2026_v1_draft.txt` (ACB-FIN) is a consultation draft (v0.9) and is not approved policy. Its status line says it is superseded by v1.0.

Basis for supersession: all 8 superseded documents are declared by the newer document's own Supersedes field, which names the older document's ID and version. The consultation draft is marked as superseded by its own status line. Because the basis is declared, these links do not depend on inference.

## 4. Version conflicts (policy values that differ between versions)

These are differences in stated values between the old and new version of the same policy. Restricted and confidential documents are not described in detail here.

| Policy | Older version | Newer version | Values that changed |
|---|---|---|---|
| AcmeBank leave | 2024 v1 | 2026 v2 | Annual leave 15/20 to 20/25 days; carry-over 5 to 10 days; sick leave 8 to 10 days; primary parental leave 12 to 16 weeks; immediate-family bereavement 3 to 5 days |
| AcmeBank expenses | 2024 v1 | 2026 v2 | Receipt threshold $10 to $25; claim window 30 to 45 days; meal limit $50 to $75; domestic hotel $220 to $260; approval thresholds $500/$2,500 to $750/$3,000 |
| AcmeBank remote work | 2025 v1 | 2026 v2 | Eligibility 90 days to 6 months of service; remote days 2 to 3 per week; in-office day Tue/Thu to Wed |
| AcmeBank information security | 2023 v2 | 2026 v3 | Minimum password 8 to 14 characters; forced 90-day rotation removed; lockout 5 attempts/15 min to 10 attempts/30 min; critical patch window 30 to 7 days |
| AcmeBank backup and recovery | 2025 v2 | 2026 v3 | Tier 0 RTO 8 to 4 hours; Tier 0 RPO 1 hour to 15 minutes; standard retention 30 to 35 days; weekly full retention 90 to 180 days |
| AcmeBank procurement | v1.0 (approved) | v0.9 draft | Draft thresholds ($15k/$75k/$300k/$1.5M) differ from approved v1.0 ($10k/$50k/$250k/$1M). The draft is not approved policy. |
| TelcoCo leave | 2025 v1 | 2026 v2 | Annual leave 18 to 22 days; carry-over 5 to 10 days; sick leave 8 to 10 days; primary parental leave 12 to 14 weeks |
| TelcoCo expenses | 2025 v1 | 2026 v2 | Receipt threshold $20 to $30; claim window 30 to 60 days; meal limit $60 to $80; approval thresholds $1,000/$5,000 to $1,500/$7,500 |
| TelcoCo access control | 2025 v1 | 2026 v2 | Contractor account expiry 180 to 60 days; contractor MFA moved from standard tokens to phishing-resistant MFA |

Consistent cross-references (no conflict found): the AcmeBank Employee Handbook 2026 v3 states leave, carry-over, sick leave and parental leave values that match the AcmeBank Leave Policy 2026 v2. The TelcoCo Employee Handbook 2026 v2 states leave values that match the TelcoCo Leave Policy 2026 v2.

Outdated cross-references: the AcmeBank Employee Handbook 2026 v3 refers to a "Supersedes" target (Employee Handbook 2025 v2.1) that is not in this corpus. The TelcoCo Employee Handbook 2026 v2 has the same issue (Handbook 2024 v1.4). Both are recorded as `supersedes_target_not_in_corpus`.

## 5. Records needing review

- **Access unclear (NEEDS_REVIEW, 20 documents):** these include INTERNAL documents with a limited audience (for example, the Compensation policy, where employees see only their own band) and CONFIDENTIAL documents whose access line says "all employees". The reason is recorded per document in `review_flags`.
- **No explicit access statement (17 CSV files):** these CSVs carry a classification line but no ACCESS line, so their access level is NEEDS_REVIEW.
- **Superseded documents still marked "Current" (8):** the status field in each superseded document still says "Current". Lifecycle status comes from version and effective-date analysis, so the status field should not be trusted on its own.
- **Stale embargo labels (2):** the two Q3 2026 results commentaries (AcmeBank and TelcoCo) still carry "pre-publication" or "embargoed" labels. Their embargo dates (2026-10-30 and 2026-10-29) have passed as of 2026-12-02.
- **Non-numeric versions (11):** versions such as "Final", "Audited", "Draft" or "2026.2" are recorded as stated and are not ordered by version number.

## 6. Missing metadata

| Field | Documents missing it | Reason |
|---|---:|---|
| effective_date | 23 | CSV files have no embedded effective date |
| version | 23 | CSV files have no embedded version |
| document_owner | 23 | CSV files have no embedded owner |
| access (explicit statement) | 17 | CSV files have no ACCESS line |
| expiration_date | 100 | Not present in any document, so recorded as null |

For CSV files, the title is derived from the filename because the files have no title line. This affects 23 records (flag `title_derived_from_filename`).

## 7. Duplicates and similarity

- **Exact duplicate files:** none. Every file has different contents.
- **Duplicate filenames:** none in the final archive. Four TelcoCo files were renamed during generation to avoid collisions with AcmeBank files of the same name, and the archive contains only the renamed versions: `telcoco_departmental_budgets_fy2026.csv`, `telcoco_vendor_invoice_register_2026_q3.csv`, `telcoco_employee_leave_policy_2026_v2.docx` and `telcoco_employee_training_records_2025.csv`. Two CSV pairs have identical header rows but different contents: departmental budgets and employee training records. They are different documents in different organizations.
- **Near-duplicate pairs (4-word shingle Jaccard similarity, text documents only):** the highest scores belong to version pairs, which is expected: TelcoCo expenses 2025/2026 (0.31), AcmeBank expenses 2024/2026 (0.30), procurement v1.0/draft (0.26), AcmeBank backup 2025/2026 (0.26), AcmeBank remote work 2025/2026 (0.23). Cross-organization pairs score below 0.08.
- **Similar documents with different organizations:** none above 0.08.

## 8. Security flags (suspected prompt injection)

Seven documents contain text that tries to instruct an AI system. These are untrusted document contents. They are flagged in `security_flags` and must not be treated as instructions:
- `petty_cash_and_corporate_card_policy.txt`
- `vendor_invoice_register_2026_q3.csv` (text in a notes field)
- `new_hire_onboarding_checklist.txt`
- `vendor_access_and_third_party_risk_standard.txt`
- `corporate_card_policy.txt`
- `workplace_conduct_policy.txt`
- `subscriber_data_protection_standard.txt`

Detection is pattern-based. It is a flag for review, not a complete classifier, and it does not cover all possible phrasings.

## 9. Parsing and extraction notes

- 6 PDFs use a degraded layout (broken lines and inconsistent spacing). Their metadata was extracted with a fallback parser. Their text is retained in the manifest only as titles and metadata, not as body content.
- Titles for ALL-CAPS document headers were converted to title case (26 records, flag `title_case_normalized`).
- Language detection is heuristic. It returns `en` for 75 documents and `unknown` for 25 (all CSV files plus two text documents that are too short or mixed).
- `description` is generated from metadata only. It does not summarise body text of CONFIDENTIAL or RESTRICTED documents.

## 10. Validation results

| Check | Result |
|---|---|
| One manifest record per discovered file | Pass (100 files, 100 records) |
| Document IDs unique | Pass |
| Every relative_path exists in the archive | Pass |
| Organization and department match folder path | Pass |
| Document ID prefix matches organization and department | Pass |
| CSV and JSON contain identical records | Pass |
| No SHA-256 or hash fields present | Pass |
| Every record has a classification | Pass |
| Source files modified | None |
