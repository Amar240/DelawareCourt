# Requirements Document

## Introduction

This document specifies version 2 of the Delaware Courts Self-Help Assistant. The feature extends the PRD 1.0 assistant with three prioritized capabilities: **F2 PII redaction first**, **F3 internal audit dashboard second**, and **F1 practical and ADA basics third**. The Assistant remains an informational, corpus-grounded service and does not provide legal advice.

The existing `kb-ingestion-pipeline` spec remains the authoritative upstream context for source-page ingestion, chunk metadata, glossary entries, broken-link detection, soft-404 detection, crawl timestamps, and `content_sha1` change detection. This feature consumes those outputs without changing the ingestion pipeline.

## Priority and Scope

1. **F2 — PII redaction:** A fail-closed privacy boundary before guardrail evaluation, retrieval, generation, logging, or storage.
2. **F3 — Internal audit dashboard:** Source search, corpus-health review, and privacy-preserving question-log analysis.
3. **F1 — Practical and ADA basics:** Strictly grounded answers about courthouse visits, accommodations, interpreters, access, and preparation.

Implementation design and code are outside the scope of this requirements phase.

## Glossary

- **Assistant**: The Delaware Courts Self-Help Assistant presented to public users.
- **Raw_Query**: User-submitted text before PII redaction.
- **Redacted_Query**: The single query text output produced by replacing every complete, non-overlapping Detected_PII_Span with the corresponding Typed_Placeholder while preserving all other text values and order.
- **PII**: Personally identifiable information covered by this feature, including Personal_Name, Case_Number, Street_Address, Phone_Number, Email_Address, Date_of_Birth, SSN_Shaped_String, and Docket_Number.
- **Detected_PII_Span**: A contiguous range of Raw_Query characters classified as one supported PII type by the Privacy_Gateway.
- **Personal_Name**: Text detected as the name of a natural person.
- **Case_Number**: An identifier detected as a court case number.
- **Street_Address**: Text detected as a physical or mailing address.
- **Phone_Number**: Text detected as a telephone number.
- **Email_Address**: Text detected as an email address.
- **Date_of_Birth**: A date detected in a context indicating a person's birth date.
- **SSN_Shaped_String**: A nine-digit string detected in a Social Security number format, regardless of whether the string is a valid Social Security number.
- **Docket_Number**: An identifier detected as a docket number.
- **Typed_Placeholder**: A replacement token identifying the PII type without retaining the detected value: `[PERSON_NAME]`, `[CASE_NUMBER]`, `[ADDRESS]`, `[PHONE]`, `[EMAIL]`, `[DOB]`, `[SSN]`, or `[DOCKET_NUMBER]`.
- **Privacy_Gateway**: The fail-closed component that accepts Raw_Query text and emits exactly one Redacted_Query or emits no query text and returns a privacy-safe error.
- **Redaction_Timeout**: The 5-second maximum interval from Privacy_Gateway receipt of a Raw_Query to successful Redacted_Query emission.
- **Fail_Closed**: A behavior that emits no Redacted_Query and blocks all downstream processing when the Privacy_Gateway cannot complete redaction successfully.
- **Non_Text_Privacy_Signal**: A signal that identifies a detected PII type without containing the detected value or any other Raw_Query text.
- **Prohibited_Event_Content**: Raw_Query text, a detected raw PII value, or a Person_Linkable_Session_Identifier.
- **Guardrail_Service**: The component that evaluates a Redacted_Query for safety and policy compliance.
- **AOC_Router**: The PRD 1.0 routing component that assigns exactly one of Small_Talk, Category_A, Category_B, Category_C, or Unassigned.
- **Small_Talk**: A greeting, thanks, farewell, or other non-substantive conversational request.
- **Category_A**: A general informational question eligible for a corpus-grounded answer.
- **Category_B**: A request for legal advice, a case-specific conclusion, or information about a Named_Third_Party.
- **Category_C**: A privacy-sensitive request containing detected PII or a Sensitive_Domestic_Violence_Query; Category_C takes precedence over Category_A, Category_B, and Small_Talk.
- **Unassigned**: The explicit routing result used when no Small_Talk, Category_A, Category_B, or Category_C condition matches.
- **Named_Third_Party**: A person other than the user who is identified or described in a user question.
- **Case_Specific_Request**: A request to interpret facts, predict an outcome, assess legal rights, or recommend an action for a particular matter.
- **Sensitive_Domestic_Violence_Query**: A query concerning domestic violence, abuse, stalking, coercive control, protection-from-abuse matters, victim safety, or a potentially unsafe household situation.
- **Response_Orchestrator**: The component that applies routing, retrieval, abstention, citation, and response rules.
- **Gap_Reporter**: The component that creates privacy-safe Content_Gap records from unsupported or abstained questions.
- **Operational_Failure_Signal**: A non-query-text signal identifying a service operation that did not complete successfully.
- **User_Interface**: The public-facing Assistant interface and the internal Audit_Dashboard interface, as applicable to each requirement.
- **Neutral_Destination**: A non-court web page selected by the system owner as the Quick_Exit destination.
- **Retrieval_Service**: The component that searches the Source_Corpus and returns relevant Source_Records with Confidence_Scores.
- **Source_Corpus**: The court-source content represented by a versioned, row-aligned `data/corpus.jsonl` and `data/vectors.npy` artifact pair produced under the `kb-ingestion-pipeline` spec.
- **Ingestion_Version**: One completed ingestion output version that identifies a mutually consistent set of corpus, vector, glossary, broken-link, and run-metadata artifacts.
- **Source_Record**: A source page or corpus chunk with URL, title, heading or section, court, topic, page type, language, excerpt text, and crawl metadata.
- **Source_Page_Count**: The count of distinct source URLs represented for a topic in the selected Ingestion_Version.
- **Confidence_Score**: A retrieval relevance value from 0.00 through 1.00, inclusive.
- **Abstention**: A response that states the Assistant lacks sufficient grounded information and does not generate an unsupported answer.
- **Citation**: A reference containing the full source URL, full page title, and governing heading or section supporting a response claim.
- **Source_Conflict**: Mutually exclusive facts from Source_Records that apply to the same jurisdiction and time period.
- **Practical_Basics**: Corpus-supported information about courtroom dress, courtroom conduct, parking, building access, items to bring, security screening, and courthouse hours.
- **ADA_Basics**: Corpus-supported information about ADA accommodations and accommodation-request procedures.
- **Interpreter_Basics**: Corpus-supported information about interpreter availability and interpreter-request procedures.
- **Content_Gap**: A redacted, non-person-linkable record showing that the Source_Corpus lacked source support for a requested topic or question.
- **Content_Gap_Report**: An internal, exportable deliverable containing grouped Content_Gap records.
- **Gap_Reason**: Exactly one value describing an abstention cause: `confidence_below_0.40`, `confidence_unavailable`, `no_source_support`, `conflicting_sources`, `undefined_legalese`, or `source_corpus_unavailable`.
- **Audit_Dashboard**: An authenticated internal interface for corpus review, content-gap review, and redacted question-log analysis.
- **Authorized_Auditor**: An authenticated internal user granted permission to access the Audit_Dashboard.
- **Audit_Log_Service**: The component that stores Question_Event records allowed by Requirements 5 and 6 for the Audit_Dashboard.
- **Redacted_Question_Log**: The set of retained Question_Event records containing no Raw_Query, detected raw PII, or Person_Linkable_Session_Identifier.
- **Question_Event**: A single interaction record containing an Event_ID, timestamp, exactly one of Redacted_Query or Sensitive_Text_Withheld_Marker, Broad_Topic, route category, response outcome, Confidence_Score or Retrieval_Not_Run_Value, and Content_Gap status.
- **Broad_Topic**: One of `domestic_violence`, `family`, `housing`, `fees`, `court_visit`, `accessibility`, `interpreter`, or `other`, recorded without case details.
- **Retrieval_Not_Run_Value**: The fixed value `not_applicable`, used in the Confidence_Score field when retrieval did not run.
- **Event_ID**: An identifier generated independently for one Question_Event and unique among retained Question_Events.
- **Person_Linkable_Session_Identifier**: An account identifier, IP address, device identifier, persistent cookie identifier, or session identifier that can associate multiple Question_Events with a person.
- **Retention_Window**: The 720-hour rolling period beginning at an individual Question_Event timestamp.
- **Sensitive_Text_Withheld_Marker**: The fixed value `[SENSITIVE_QUERY_WITHHELD]` stored instead of query text for a Sensitive_Domestic_Violence_Query.
- **UTC_Timestamp**: An ISO 8601 timestamp expressed in Coordinated Universal Time with the `Z` UTC offset.
- **Source_Search**: Topic-based search over Source_Records in the Audit_Dashboard.
- **Normalized_Search_Term**: A whitespace-delimited search term after trimming surrounding whitespace and applying case-insensitive comparison.
- **Source_Search_Match_Rule**: A Source_Record matches when every Normalized_Search_Term occurs as a literal substring in at least one of the title, governing heading, topic, or source content; results are ordered by descending matched-term occurrence count and then ascending full source URL.
- **Broken_Link**: A source URL recorded as a hard fetch failure by the ingestion pipeline.
- **Soft_404**: An HTTP 200 source page whose body indicates that the requested content is unavailable.
- **Changed_Page**: A source page with both prior and current `content_sha1` values where the current value differs from the value in the immediately preceding completed Ingestion_Version for the same URL.
- **Unchanged_Page**: A source page with both prior and current `content_sha1` values where both values are equal for the same URL.
- **Unavailable_Source_Status**: The source status used when either the required prior or current `content_sha1` is missing.
- **Thin_Coverage**: A topic represented by one or two Source_Page_Count values in the Source_Corpus.
- **No_Coverage**: A topic represented by zero Source_Page_Count values in the Source_Corpus.
- **Undefined_Legalese**: A legal term found in a Redacted_Query that has no exact whole-term, case-insensitive, trimmed match in `data/glossary.jsonl` from the selected Ingestion_Version.
- **Last_Crawled**: The exact `fetched_at` timestamp stored on a Source_Record.
- **Quick_Exit**: A persistent user control that clears visible assistant content and navigates to a Neutral_Destination.
- **Supported_Breakpoints**: The UI layouts for viewport widths 320–767 px, 768–1023 px, 1024–1439 px, and 1440 px or greater.
- **Privacy_Notice**: UI text explaining redaction limitations, storage contents, retention, and sensitive-query handling.

## Requirements

### Requirement 1: Fail-Closed Privacy Boundary (F2)

**User Story:** As a public user, I want personal information removed before assistant processing, so that downstream services do not receive raw PII.

#### Acceptance Criteria

1. WHEN the Assistant receives a Raw_Query, THE Privacy_Gateway SHALL prevent the Guardrail_Service, AOC_Router, Retrieval_Service, Response_Orchestrator, Audit_Log_Service, telemetry services, and storage destinations from receiving Raw_Query text before successful redaction.
2. WHEN redaction succeeds within the Redaction_Timeout, THE Privacy_Gateway SHALL emit exactly one Redacted_Query containing none of the raw values from every Detected_PII_Span.
3. IF redaction does not succeed within 5 seconds, THEN THE Privacy_Gateway SHALL emit no Redacted_Query.
4. IF redaction returns an error, THEN THE Privacy_Gateway SHALL emit no Redacted_Query.
5. IF the Privacy_Gateway emits no Redacted_Query, THEN THE Privacy_Gateway SHALL block guardrail evaluation, routing, retrieval, generation, logging, telemetry, and storage for the affected Raw_Query.
6. IF redaction times out or returns an error, THEN THE Assistant SHALL present a privacy-safe error without echoing or transmitting any Raw_Query text.
7. WHEN Privacy_Gateway processing completes or terminates, THE Privacy_Gateway SHALL remove the Raw_Query from application-controlled memory within 1 second.
8. THE Privacy_Gateway SHALL exclude Raw_Query text from persistent storage.

### Requirement 2: Typed PII Redaction (F2)

**User Story:** As a privacy officer, I want supported PII types replaced with explicit placeholders, so that downstream behavior remains interpretable without retaining personal values.

#### Acceptance Criteria

1. WHEN the Privacy_Gateway detects a complete Personal_Name span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[PERSON_NAME]` placeholder.
2. WHEN the Privacy_Gateway detects a complete Case_Number span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[CASE_NUMBER]` placeholder.
3. WHEN the Privacy_Gateway detects a complete Street_Address span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[ADDRESS]` placeholder.
4. WHEN the Privacy_Gateway detects a complete Phone_Number span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[PHONE]` placeholder.
5. WHEN the Privacy_Gateway detects a complete Email_Address span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[EMAIL]` placeholder.
6. WHEN the Privacy_Gateway detects a complete Date_of_Birth span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[DOB]` placeholder.
7. WHEN the Privacy_Gateway detects a complete SSN_Shaped_String span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[SSN]` placeholder.
8. WHEN the Privacy_Gateway detects a complete Docket_Number span, THE Privacy_Gateway SHALL replace the complete Detected_PII_Span with exactly one `[DOCKET_NUMBER]` placeholder.
9. WHEN a Raw_Query contains multiple non-overlapping Detected_PII_Spans, THE Privacy_Gateway SHALL replace every Detected_PII_Span occurrence with exactly one corresponding Typed_Placeholder.
10. WHEN the Privacy_Gateway constructs a Redacted_Query, THE Privacy_Gateway SHALL preserve every character outside Detected_PII_Spans in the original value and order.
11. IF any Detected_PII_Spans overlap, THEN THE Privacy_Gateway SHALL fail closed without emitting a Redacted_Query.

### Requirement 3: Redacted-Only Downstream Processing and Privacy Routing (F2)

**User Story:** As a system owner, I want every downstream service to use redacted text, so that privacy handling is consistent across the request lifecycle.

#### Acceptance Criteria

1. WHEN the Privacy_Gateway emits a Redacted_Query, THE Guardrail_Service SHALL accept only the Redacted_Query as query text.
2. WHEN the Privacy_Gateway emits a Redacted_Query, THE AOC_Router SHALL accept only the Redacted_Query and Non_Text_Privacy_Signal values as query inputs.
3. WHEN the Privacy_Gateway emits a Redacted_Query, THE Retrieval_Service SHALL accept only the Redacted_Query as search text.
4. WHEN the Privacy_Gateway emits a Redacted_Query, THE Response_Orchestrator SHALL accept only the Redacted_Query and retrieved Source_Records as user-query and source inputs.
5. IF the Guardrail_Service receives Raw_Query text or a detected raw PII value, THEN THE Guardrail_Service SHALL reject the prohibited input without producing an evaluation result.
6. IF the AOC_Router receives Raw_Query text or a detected raw PII value, THEN THE AOC_Router SHALL reject the prohibited input without producing a route result.
7. IF the Retrieval_Service receives Raw_Query text or a detected raw PII value, THEN THE Retrieval_Service SHALL reject the prohibited input without producing a retrieval result.
8. IF the Response_Orchestrator receives Raw_Query text or a detected raw PII value, THEN THE Response_Orchestrator SHALL reject the prohibited input without producing a response result.
9. WHEN the Privacy_Gateway detects a supported PII type, THE Privacy_Gateway SHALL provide the AOC_Router only the corresponding Non_Text_Privacy_Signal.
10. WHEN the Privacy_Gateway detects any supported PII type, THE AOC_Router SHALL assign Category_C to the Question_Event.
11. WHEN Category_C is assigned, THE Response_Orchestrator SHALL provide only privacy-safe general information and human-support routing that excludes detected raw PII values.
12. WHEN a downstream telemetry event references an interaction, THE Assistant SHALL include only Event_ID, route category, response outcome, Content_Gap status, and Operational_Failure_Signal values.
13. THE Assistant SHALL exclude query text, response text, and source text from downstream telemetry events.
14. IF the Privacy_Gateway emits no Redacted_Query, THEN THE Assistant SHALL initiate no downstream query processing.

### Requirement 4: Redaction Limitations and Safe Input Guidance (F2)

**User Story:** As a public user, I want clear notice of automated redaction limitations, so that I can avoid submitting sensitive information.

#### Acceptance Criteria

1. THE Privacy_Notice SHALL state that automated and regular-expression detection can miss PII and can misclassify non-PII as PII.
2. THE Privacy_Notice SHALL instruct users not to enter names, case numbers, addresses, phone numbers, email addresses, dates of birth, Social Security numbers, or docket numbers.
3. THE Privacy_Notice SHALL state that an eligible Question_Event may be retained for no more than 720 hours from the individual Question_Event timestamp.
4. THE Privacy_Notice SHALL state that Raw_Query text, detected raw PII, and Person_Linkable_Session_Identifiers are not stored.
5. THE Privacy_Notice SHALL state that Sensitive_Domestic_Violence_Query text is replaced by the Sensitive_Text_Withheld_Marker in the Redacted_Question_Log.
6. WHEN the Assistant displays a query-entry control, THE User_Interface SHALL display a visible link to the Privacy_Notice within the same query-entry container.
7. WHEN the Privacy_Gateway detects an SSN_Shaped_String, THE Assistant SHALL warn the user to remove the Social Security number before submitting another query.
8. IF the Privacy_Gateway cannot distinguish a detected Case_Number from a Docket_Number, THEN THE Privacy_Gateway SHALL replace the complete detected value with exactly one `[CASE_NUMBER]` placeholder.
9. IF the Privacy_Gateway cannot distinguish a detected Case_Number from a Docket_Number, THEN THE Privacy_Gateway SHALL exclude the original detected value from the Redacted_Query.

### Requirement 5: Redacted Storage, Retention, and Unlinkability (F2)

**User Story:** As a privacy officer, I want short-lived, unlinkable audit records, so that product review does not create a repository of user identities.

#### Acceptance Criteria

1. WHEN the Audit_Log_Service stores a Question_Event, THE Audit_Log_Service SHALL store exactly one of Redacted_Query or Sensitive_Text_Withheld_Marker in the question-text field.
2. THE Audit_Log_Service SHALL exclude Raw_Query text from persistent storage.
3. THE Audit_Log_Service SHALL exclude detected raw PII characters except characters that legitimately remain outside Detected_PII_Spans in a Redacted_Query.
4. WHEN the Audit_Log_Service creates a Question_Event, THE Audit_Log_Service SHALL assign an Event_ID unique among all retained Question_Events.
5. THE Audit_Log_Service SHALL exclude Person_Linkable_Session_Identifiers from every Question_Event.
6. WHEN a Question_Event reaches 720 hours from the Question_Event timestamp, THE Audit_Log_Service SHALL delete the Question_Event.
7. THE Audit_Log_Service SHALL retain no Question_Event beyond the Retention_Window.
8. WHEN the Audit_Log_Service records metrics beyond the Retention_Window, THE Audit_Log_Service SHALL persist counts only.
9. WHEN the Audit_Log_Service records metrics beyond the Retention_Window, THE Audit_Log_Service SHALL exclude query text, Event_ID, and Person_Linkable_Session_Identifiers from the aggregate record.
10. WHEN an aggregate metric reaches 365 days from creation, THE Audit_Log_Service SHALL delete the aggregate metric.
11. IF a proposed Question_Event contains Prohibited_Event_Content, THEN THE Audit_Log_Service SHALL reject the entire Question_Event without persisting any field from the proposed Question_Event.

### Requirement 6: Sensitive Domestic-Violence Privacy Handling (F2)

**User Story:** As a user asking about domestic violence, I want stronger privacy controls and immediate exit access, so that use of the Assistant does not increase personal risk.

#### Acceptance Criteria

1. WHEN the AOC_Router identifies a Sensitive_Domestic_Violence_Query, THE AOC_Router SHALL assign Category_C to the Question_Event.
2. WHEN the Audit_Log_Service records a Sensitive_Domestic_Violence_Query, THE Audit_Log_Service SHALL store the Sensitive_Text_Withheld_Marker instead of Raw_Query or Redacted_Query text.
3. WHEN the Audit_Log_Service records a Sensitive_Domestic_Violence_Query, THE Audit_Log_Service SHALL retain only Event_ID, UTC_Timestamp, Broad_Topic, Category_C, response outcome, Confidence_Score or Retrieval_Not_Run_Value, and Content_Gap status.
4. WHEN retrieval runs for a Sensitive_Domestic_Violence_Query, THE Audit_Log_Service SHALL store the resulting Confidence_Score.
5. IF retrieval does not run for a Sensitive_Domestic_Violence_Query, THEN THE Audit_Log_Service SHALL store the Retrieval_Not_Run_Value in the Confidence_Score field.
6. WHILE the Assistant handles a Sensitive_Domestic_Violence_Query, THE User_Interface SHALL keep the entire Quick_Exit enabled, unobscured, and within the current viewport.
7. WHEN a user activates the Quick_Exit during a Sensitive_Domestic_Violence_Query, THE User_Interface SHALL clear or replace visible query and response content within 1 second without requesting confirmation.
8. WHEN the Response_Orchestrator suggests calling, printing, downloading, or saving information for a Sensitive_Domestic_Violence_Query, THE Response_Orchestrator SHALL label each suggestion as optional and conditional on the user's determination that the action is safe.
9. WHEN the Assistant presents domestic-violence resources, THE Response_Orchestrator SHALL present only resources directly supported by retrieved Source_Records.
10. IF logging a Sensitive_Domestic_Violence_Query fails, THEN THE Audit_Log_Service SHALL persist no question text for the affected interaction.
11. IF logging a Sensitive_Domestic_Violence_Query fails, THEN THE Audit_Log_Service SHALL emit an Operational_Failure_Signal containing no query text.

### Requirement 7: Internal Dashboard Access (F3)

**User Story:** As an internal auditor, I want controlled access to corpus and interaction audits, so that public data and privacy-sensitive operational data remain protected.

#### Acceptance Criteria

1. WHEN an authenticated and Authorized_Auditor requests the Audit_Dashboard, THE Audit_Dashboard SHALL display dashboard data permitted by this specification.
2. WHEN an unauthenticated user requests the Audit_Dashboard, THE Audit_Dashboard SHALL display an authentication-required denial without displaying dashboard data.
3. WHEN a user's authentication has expired, THE Audit_Dashboard SHALL display a session-expired denial without displaying dashboard data.
4. WHEN an authenticated user lacks dashboard authorization, THE Audit_Dashboard SHALL display an authorization-required denial distinct from authentication-required and session-expired denials without displaying dashboard data.
5. WHILE an Authorized_Auditor uses the Audit_Dashboard, THE Audit_Dashboard SHALL display only permitted redacted, withheld, aggregate, ingestion, and public-source fields.
6. WHEN an Authorized_Auditor exports dashboard data, THE Audit_Dashboard SHALL apply the same field restrictions as the corresponding on-screen view.
7. WHEN an Authorized_Auditor exports dashboard data, THE Audit_Dashboard SHALL apply the same retention restrictions as the corresponding on-screen view.

### Requirement 8: Topic Search Over Source Pages (F3)

**User Story:** As an internal content reviewer, I want topic search over court source pages, so that I can verify what information supports assistant answers.

#### Acceptance Criteria

1. WHEN an Authorized_Auditor submits search text containing 1 through 200 non-whitespace characters after trimming, THE Source_Search SHALL evaluate the search using the Source_Search_Match_Rule.
2. WHEN Source_Search finds more than 50 matching Source_Records, THE Source_Search SHALL return the first 50 Source_Records in Source_Search_Match_Rule order.
3. WHEN Source_Search returns 50 or fewer matching Source_Records, THE Source_Search SHALL return every matching Source_Record in Source_Search_Match_Rule order.
4. WHEN Source_Search returns a Source_Record, THE Audit_Dashboard SHALL display the full source URL, full source title, governing heading or section, Last_Crawled, and a matching excerpt no longer than 500 characters.
5. WHEN Source_Search returns a Source_Record, THE Audit_Dashboard SHALL include at least one Normalized_Search_Term in the displayed excerpt.
6. IF Source_Search finds no matching Source_Record for valid search text, THEN THE Audit_Dashboard SHALL display an explicit No_Coverage result for the submitted search.
7. IF submitted search text contains fewer than 1 or more than 200 non-whitespace characters after trimming, THEN THE Audit_Dashboard SHALL display an invalid-search error.
8. IF submitted search text is invalid, THEN THE Audit_Dashboard SHALL preserve the currently displayed search results without labeling the invalid search as No_Coverage.
9. IF the selected Source_Corpus cannot be searched, THEN THE Audit_Dashboard SHALL display a corpus-search error.
10. IF the selected Source_Corpus cannot be searched, THEN THE Audit_Dashboard SHALL preserve the currently displayed search results without labeling the failed search as No_Coverage.

### Requirement 9: Source Integrity and Change Monitoring (F3)

**User Story:** As an internal content reviewer, I want broken, unavailable, and changed pages identified, so that stale assistant content can be investigated.

#### Acceptance Criteria

1. WHEN the selected Ingestion_Version contains a Broken_Link record, THE Audit_Dashboard SHALL display exactly one row for the Broken_Link record containing the full source URL, failure reason, and detection timestamp.
2. WHEN the selected Ingestion_Version contains a Soft_404 record, THE Audit_Dashboard SHALL display exactly one row for the Soft_404 record containing the full source URL, matched marker, and detection timestamp.
3. WHEN both prior and current `content_sha1` values exist for the same source URL and differ, THE Audit_Dashboard SHALL classify the source page as Changed_Page.
4. WHEN the Audit_Dashboard displays a Changed_Page, THE Audit_Dashboard SHALL display the prior `content_sha1`, current `content_sha1`, and Last_Crawled.
5. WHEN both prior and current `content_sha1` values exist for the same source URL and are equal, THE Audit_Dashboard SHALL classify the source page as Unchanged_Page.
6. IF either the prior or current `content_sha1` is missing for a source URL, THEN THE Audit_Dashboard SHALL classify the source page as Unavailable_Source_Status.
7. WHEN an Authorized_Auditor selects one source-status filter, THE Audit_Dashboard SHALL return only records with the selected Broken_Link, Soft_404, Changed_Page, Unchanged_Page, or Unavailable_Source_Status value.

### Requirement 10: Coverage and Legalese Auditing (F3)

**User Story:** As an internal content strategist, I want weak coverage and unexplained legal terms identified, so that source improvements can be prioritized.

#### Acceptance Criteria

1. WHEN a topic has a Source_Page_Count of zero, THE Audit_Dashboard SHALL classify the topic as No_Coverage.
2. WHEN a topic has a Source_Page_Count of one or two, THE Audit_Dashboard SHALL classify the topic as Thin_Coverage.
3. WHEN a topic has a Source_Page_Count of three or greater, THE Audit_Dashboard SHALL classify the topic as covered.
4. WHEN a trimmed legal term in a Redacted_Query lacks an exact whole-term case-insensitive match in `data/glossary.jsonl` from the selected Ingestion_Version, THE Audit_Dashboard SHALL classify the term as Undefined_Legalese.
5. WHEN the Audit_Dashboard counts retained Question_Events containing an Undefined_Legalese term, THE Audit_Dashboard SHALL count each retained Question_Event no more than once for that term.
6. WHEN an Authorized_Auditor applies valid topic, court, page type, language, and coverage-classification filters together, THE Audit_Dashboard SHALL combine the selected filters using logical AND.
7. IF valid combined coverage filters match no records, THEN THE Audit_Dashboard SHALL display an explicit empty-results state.

### Requirement 11: Filterable Redacted Question Log (F3)

**User Story:** As an internal product reviewer, I want a filterable privacy-preserving question log, so that I can understand failures without seeing raw personal information.

#### Acceptance Criteria

1. WHEN an Authorized_Auditor opens the Redacted_Question_Log, THE Audit_Dashboard SHALL default the response-outcome filter to Abstention only.
2. WHEN the Audit_Dashboard displays a Question_Event, THE Audit_Dashboard SHALL display Event_ID, timestamp with UTC offset, Broad_Topic, route category, response outcome, Confidence_Score or Retrieval_Not_Run_Value, and Content_Gap status.
3. WHEN the Audit_Dashboard displays a Question_Event, THE Audit_Dashboard SHALL display exactly one of Redacted_Query or Sensitive_Text_Withheld_Marker.
4. WHEN the Audit_Dashboard displays a Question_Event for which retrieval ran, THE Audit_Dashboard SHALL display the Confidence_Score as a value from 0.00 through 1.00, inclusive.
5. WHEN the Audit_Dashboard displays a Question_Event for which retrieval did not run, THE Audit_Dashboard SHALL display the Retrieval_Not_Run_Value.
6. WHEN an Authorized_Auditor applies valid date-range, Broad_Topic, route-category, response-outcome, confidence-range, Content_Gap-status, and sensitive-text-withheld-status filters together, THE Audit_Dashboard SHALL combine the selected filters using logical AND.
7. WHEN the Audit_Dashboard displays an Abstention, THE Audit_Dashboard SHALL display a distinct `Abstention` text label that does not rely on color alone.
8. WHEN a retained Question_Event expires, THE Audit_Dashboard SHALL cease displaying the Question_Event within 24 hours.
9. THE Audit_Dashboard SHALL provide no search or filter based on Person_Linkable_Session_Identifiers.
10. IF a confidence filter contains a bound below 0.00 or above 1.00, THEN THE Audit_Dashboard SHALL reject the filter as invalid.
11. IF a date range or confidence range has a lower bound greater than its upper bound, THEN THE Audit_Dashboard SHALL reject the filter as invalid.
12. IF the Audit_Dashboard rejects an invalid filter, THEN THE Audit_Dashboard SHALL preserve the previously displayed results.
13. IF valid Redacted_Question_Log filters match no Question_Events, THEN THE Audit_Dashboard SHALL display an explicit empty-results state.

### Requirement 12: Dashboard Privacy and Retention Transparency (F3)

**User Story:** As an authorized auditor, I want the dashboard to state its privacy policy, so that operational review follows the approved data-handling limits.

#### Acceptance Criteria

1. WHILE an Authorized_Auditor views the Redacted_Question_Log, THE Audit_Dashboard SHALL display within the same log view that query text is redacted before storage.
2. WHILE an Authorized_Auditor views the Redacted_Question_Log, THE Audit_Dashboard SHALL display within the same log view that Raw_Query text and detected raw PII are not stored.
3. WHILE an Authorized_Auditor views the Redacted_Question_Log, THE Audit_Dashboard SHALL display within the same log view that each Question_Event has an individual 720-hour rolling Retention_Window equivalent to 30 days.
4. WHILE an Authorized_Auditor views the Redacted_Question_Log, THE Audit_Dashboard SHALL display within the same log view that Person_Linkable_Session_Identifiers are excluded.
5. WHILE an Authorized_Auditor views the Redacted_Question_Log, THE Audit_Dashboard SHALL display within the same log view that Sensitive_Domestic_Violence_Query text is withheld to reduce privacy and personal-safety risk.

### Requirement 13: Practical Courthouse Basics (F1)

**User Story:** As a courthouse visitor, I want practical visit information, so that I can prepare for a courthouse visit.

#### Acceptance Criteria

1. WHEN the Response_Orchestrator provides a Practical_Basics factual claim, THE Response_Orchestrator SHALL use a retrieved Source_Record that directly supports the claim and applies to the identified courthouse.
2. WHEN a Category_A query asks about courtroom dress, courtroom conduct, parking, building access, items to bring, security screening, or courthouse hours for an identified courthouse, THE Response_Orchestrator SHALL answer only the supported requested topic.
3. IF the Source_Corpus does not support requested Practical_Basics information for the identified courthouse, THEN THE Response_Orchestrator SHALL return an Abstention containing no unsupported practical claim.
4. IF a query omits the courthouse and retrieved Practical_Basics information varies by courthouse, THEN THE Response_Orchestrator SHALL ask the user to identify the courthouse.
5. IF retrieved Source_Records contain a Source_Conflict about Practical_Basics for the same courthouse, THEN THE Response_Orchestrator SHALL return an Abstention instead of selecting one conflicting claim.

### Requirement 14: ADA and Interpreter Basics (F1)

**User Story:** As a court user who needs an accommodation or interpreter, I want source-backed request information, so that I can identify the official next step.

#### Acceptance Criteria

1. WHEN the Response_Orchestrator provides ADA_Basics or Interpreter_Basics information, THE Response_Orchestrator SHALL provide only information explicitly supported by retrieved Source_Records.
2. WHEN a Category_A query asks how to request an ADA accommodation, THE Response_Orchestrator SHALL identify the first supported action before any additional supported steps or contact channels.
3. WHEN a Category_A query asks how to request an interpreter, THE Response_Orchestrator SHALL identify the first supported action before any additional supported steps or contact channels.
4. WHEN retrieved ADA_Basics or Interpreter_Basics information applies to a specific court, THE Response_Orchestrator SHALL label the applicable court in the answer.
5. IF the Source_Corpus does not support requested ADA_Basics or Interpreter_Basics information, THEN THE Response_Orchestrator SHALL return an Abstention containing no unsupported accommodation or interpreter claim.
6. IF retrieved Source_Records contain conflicting ADA_Basics or Interpreter_Basics instructions, THEN THE Response_Orchestrator SHALL return an Abstention that identifies the conflicting instructions without choosing one instruction.

### Requirement 15: Practical-Content Abstention and Gap Deliverable (F1)

**User Story:** As a content owner, I want unsupported practical questions captured as gaps, so that the Assistant does not invent operational guidance.

#### Acceptance Criteria

1. IF the Source_Corpus lacks support for a Practical_Basics, ADA_Basics, or Interpreter_Basics question, THEN THE Response_Orchestrator SHALL state that the Source_Corpus has insufficient support without providing invented guidance.
2. WHEN the Response_Orchestrator abstains from a Practical_Basics, ADA_Basics, or Interpreter_Basics question, THE Gap_Reporter SHALL create exactly one Content_Gap for the Event_ID.
3. WHEN the Gap_Reporter creates a practical Content_Gap, THE Gap_Reporter SHALL include Event_ID, UTC_Timestamp, Broad_Topic, exactly one of Redacted_Query or Sensitive_Text_Withheld_Marker, Gap_Reason, route category, and searched source filters.
4. WHEN the Gap_Reporter creates a Content_Gap, THE Gap_Reporter SHALL exclude Raw_Query text, detected raw PII, and Person_Linkable_Session_Identifiers.
5. WHEN the Audit_Dashboard groups Content_Gaps, THE Audit_Dashboard SHALL group records by Broad_Topic, Gap_Reason, safe question-text value, and searched source filters.
6. WHEN the Audit_Dashboard displays the Content_Gap_Report, THE Audit_Dashboard SHALL sort groups by descending occurrence count and then ascending normalized grouping-key value.
7. WHEN an Authorized_Auditor exports the Content_Gap_Report, THE Audit_Dashboard SHALL export the same safe fields in the same order as the displayed report.
8. WHEN a Content_Gap originates from a Sensitive_Domestic_Violence_Query, THE Gap_Reporter SHALL store only the Sensitive_Text_Withheld_Marker in the question-text field.
9. IF Content_Gap reporting fails, THEN THE Response_Orchestrator SHALL preserve the Abstention response without changing the response content.
10. IF Content_Gap reporting fails, THEN THE Gap_Reporter SHALL emit an Operational_Failure_Signal containing no query text.

### Requirement 16: AOC Routing (PRD 1.0)

**User Story:** As a system owner, I want deterministic routing for conversational, informational, advisory, and privacy-sensitive requests, so that each request receives policy-appropriate handling.

#### Acceptance Criteria

1. WHEN a Redacted_Query satisfies only the Small_Talk condition and no Category_A, Category_B, or Category_C condition, THE AOC_Router SHALL assign Small_Talk.
2. WHEN a Redacted_Query requests general court information without a Category_B or Category_C condition, THE AOC_Router SHALL assign Category_A.
3. WHEN a Redacted_Query requests legal advice, a case-specific conclusion, or Named_Third_Party information without a Category_C condition, THE AOC_Router SHALL assign Category_B.
4. WHEN the Privacy_Gateway detects PII or the AOC_Router identifies a Sensitive_Domestic_Violence_Query, THE AOC_Router SHALL assign Category_C.
5. WHERE a query satisfies multiple route-category conditions, THE AOC_Router SHALL assign exactly one route using the precedence order Category_C, Category_B, Category_A, then Small_Talk.
6. WHEN the AOC_Router assigns a route, THE Audit_Log_Service SHALL record the assigned route in the Question_Event.
7. IF no Small_Talk, Category_A, Category_B, or Category_C condition matches, THEN THE AOC_Router SHALL assign Unassigned.
8. WHEN the AOC_Router assigns Unassigned, THE AOC_Router SHALL emit an Operational_Failure_Signal instead of assigning an arbitrary route category.

### Requirement 17: Small Talk, Legal Advice, Case-Specific, and Third-Party Handling (PRD 1.0)

**User Story:** As a public user, I want clear boundaries around the Assistant's role, so that informational responses are not mistaken for legal advice.

#### Acceptance Criteria

1. WHEN the AOC_Router assigns Small_Talk, THE Response_Orchestrator SHALL provide a response of no more than two sentences that invites a Delaware Courts self-help question.
2. WHEN the AOC_Router assigns Category_B for a legal-advice request, THE Response_Orchestrator SHALL explicitly decline to provide legal advice.
3. WHEN the AOC_Router assigns Category_B for a Case_Specific_Request, THE Response_Orchestrator SHALL explicitly decline to interpret case facts, predict an outcome, or recommend a case action.
4. WHEN the AOC_Router assigns Category_B for a Named_Third_Party request, THE Response_Orchestrator SHALL explicitly decline to provide person-specific or case-specific information about the Named_Third_Party.
5. IF retrieved Source_Records support general procedural information without applying law to case facts, THEN THE Response_Orchestrator SHALL provide only the supported general procedural information.
6. IF retrieved Source_Records contain an official court, clerk, legal-aid, or lawyer-referral channel, THEN THE Response_Orchestrator SHALL provide only the supported official channel details.
7. WHILE the public User_Interface is displayed, THE User_Interface SHALL display a persistent notice that the Assistant provides legal information and does not provide legal advice.

### Requirement 18: Grounding, Confidence, Citations, and Abstention (PRD 1.0)

**User Story:** As a public user, I want answers tied to official court sources, so that I can verify the information and recognize uncertainty.

#### Acceptance Criteria

1. WHEN the Response_Orchestrator produces a factual claim, THE Response_Orchestrator SHALL use a retrieved Source_Record that directly supports the factual claim.
2. WHEN the highest Confidence_Score is below 0.40, THE Response_Orchestrator SHALL return an Abstention identifying low retrieval confidence as the reason.
3. IF no Source_Record supports the requested information, THEN THE Response_Orchestrator SHALL return an Abstention identifying absent source support as the reason.
4. IF retrieved Source_Records contain a Source_Conflict, THEN THE Response_Orchestrator SHALL return an Abstention identifying conflicting sources as the reason.
5. IF a required Confidence_Score is unavailable, THEN THE Response_Orchestrator SHALL return an Abstention identifying unavailable confidence as the reason.
6. WHEN the Response_Orchestrator returns an Abstention, THE Response_Orchestrator SHALL exclude factual claims not directly supported by retrieved Source_Records.
7. WHEN the Response_Orchestrator provides a substantive answer, THE Response_Orchestrator SHALL provide Citations that collectively support every factual sentence in the answer.
8. WHEN the Response_Orchestrator displays a Citation, THE Response_Orchestrator SHALL display the full source URL, full page title, and governing heading or section.
9. WHEN the Response_Orchestrator identifies a Source_Conflict, THE Response_Orchestrator SHALL identify the titles and full URLs of the mutually exclusive same-jurisdiction and same-time-period Source_Records.
10. WHEN retrieved Source_Records support only part of a multi-part request, THE Response_Orchestrator SHALL answer only the supported subparts.
11. WHEN retrieved Source_Records support only part of a multi-part request, THE Response_Orchestrator SHALL identify each unsupported subpart as lacking source support.
12. WHEN the Retrieval_Service loads the Source_Corpus, THE Retrieval_Service SHALL pair corpus line N with vector row N for every available index N.
13. IF corpus line count differs from vector row count, THEN THE Retrieval_Service SHALL block retrieval without modifying either artifact.

### Requirement 19: Content-Gap Capture for Abstentions (PRD 1.0 and F3)

**User Story:** As a content owner, I want abstentions translated into privacy-safe improvement signals, so that missing court information can be prioritized.

#### Acceptance Criteria

1. WHEN the Response_Orchestrator abstains because the highest Confidence_Score is below 0.40, THE Gap_Reporter SHALL identify `confidence_below_0.40` as an applicable Gap_Reason.
2. WHEN the Response_Orchestrator abstains because a required Confidence_Score is unavailable, THE Gap_Reporter SHALL identify `confidence_unavailable` as an applicable Gap_Reason.
3. WHEN the Response_Orchestrator abstains because no Source_Record supports the request, THE Gap_Reporter SHALL identify `no_source_support` as an applicable Gap_Reason.
4. WHEN the Response_Orchestrator abstains because Source_Records contain a Source_Conflict, THE Gap_Reporter SHALL identify `conflicting_sources` as an applicable Gap_Reason.
5. WHEN the Response_Orchestrator abstains because a requested legal term is Undefined_Legalese, THE Gap_Reporter SHALL identify `undefined_legalese` as an applicable Gap_Reason.
6. WHEN the Response_Orchestrator abstains because the Source_Corpus is unavailable, THE Gap_Reporter SHALL identify `source_corpus_unavailable` as an applicable Gap_Reason.
7. WHEN one or more Gap_Reason values apply to an abstention, THE Gap_Reporter SHALL create exactly one Content_Gap for the Event_ID using the first applicable Gap_Reason in the precedence order `source_corpus_unavailable`, `confidence_unavailable`, `conflicting_sources`, `confidence_below_0.40`, `undefined_legalese`, then `no_source_support`.
8. WHEN the Gap_Reporter creates a Content_Gap, THE Gap_Reporter SHALL exclude Raw_Query text, detected raw PII, Case_Number values, Docket_Number values, and Person_Linkable_Session_Identifiers.
9. IF the Gap_Reporter cannot produce safe question text no longer than 500 characters, THEN THE Gap_Reporter SHALL create the Content_Gap without a question-text field and with Event_ID, UTC_Timestamp, Broad_Topic, Gap_Reason, route category, and searched source filters.
10. WHEN Redacted_Query text in a Content_Gap reaches the end of the Retention_Window, THE Gap_Reporter SHALL delete the Redacted_Query text.
11. WHEN a Content_Gap reaches the end of the Retention_Window, THE Gap_Reporter SHALL retain the Gap_Reason beyond the Retention_Window only as a count-only aggregate permitted by Requirement 5.

### Requirement 20: Mobile-First and Accessible Public UI (PRD 1.0)

**User Story:** As a mobile or assistive-technology user, I want an accessible assistant interface, so that I can use self-help information across devices.

#### Acceptance Criteria

1. WHILE the public User_Interface is displayed at a viewport width of 320 CSS pixels, THE User_Interface SHALL keep query entry, response text, Citations, Privacy_Notice access, and the entire Quick_Exit within the viewport without page-level horizontal scrolling.
2. WHILE the public User_Interface is displayed at any Supported_Breakpoint, THE User_Interface SHALL keep the entire Quick_Exit enabled, unobscured, and within the current viewport.
3. WHEN a user activates the Quick_Exit, THE User_Interface SHALL clear or replace visible query and response content before navigation.
4. WHEN a user activates the Quick_Exit, THE User_Interface SHALL navigate to the Neutral_Destination within 1 second without requesting confirmation.
5. WHEN a user activates the Quick_Exit, THE User_Interface SHALL exclude visible query and response content from browser-controlled persistent application storage.
6. THE User_Interface SHALL provide each pointer target with a width of at least 44 CSS pixels and a height of at least 44 CSS pixels.
7. THE User_Interface SHALL conform to every applicable WCAG 2.1 Level AA success criterion.
8. WHEN information is communicated by color, THE User_Interface SHALL provide a text, shape, or icon indicator conveying the same information.
9. WHEN keyboard focus is visible on an interactive control, THE User_Interface SHALL display an unobscured focus indicator at least 2 CSS pixels thick with a contrast ratio of at least 3:1 against adjacent colors.
10. WHEN the User_Interface displays a Citation, THE User_Interface SHALL expose a descriptive accessible name containing the full source title.

### Requirement 21: Ingestion Output Compatibility and Freshness (F3 Context)

**User Story:** As a system operator, I want the Assistant to consume the established ingestion artifacts, so that source traceability and audit status remain consistent.

#### Acceptance Criteria

1. WHEN the Assistant activates a Source_Corpus, THE Assistant SHALL load `data/corpus.jsonl` and `data/vectors.npy` from the same completed Ingestion_Version.
2. WHEN the Assistant activates a Source_Corpus, THE Assistant SHALL pair corpus line N with vector row N for every available index N.
3. WHEN the Audit_Dashboard displays glossary, broken-link, or ingestion-run data, THE Audit_Dashboard SHALL use `data/glossary.jsonl`, `data/broken_links.csv`, and run metadata from the same displayed Ingestion_Version.
4. WHEN the Audit_Dashboard displays Last_Crawled, THE Audit_Dashboard SHALL display the exact `fetched_at` value from the applicable Source_Record.
5. WHEN the Audit_Dashboard evaluates Changed_Page or Unchanged_Page status, THE Audit_Dashboard SHALL compare the current `content_sha1` with the `content_sha1` for the same URL in the immediately preceding completed Ingestion_Version.
6. IF the corpus or vector artifact is missing, unreadable, or row-count mismatched, THEN THE Assistant SHALL block retrieval for the invalid artifact pair.
7. IF a candidate corpus and vector artifact pair is missing, unreadable, or row-count mismatched, THEN THE Assistant SHALL leave the previously active valid artifact pair unchanged.
8. IF the immediately preceding completed Ingestion_Version has no matching source URL, THEN THE Audit_Dashboard SHALL classify change status for the current URL as Unavailable_Source_Status.
9. IF a glossary, broken-link, or run-metadata artifact is missing or unreadable, THEN THE Audit_Dashboard SHALL mark only the affected dashboard data as unavailable.
10. IF a glossary, broken-link, or run-metadata artifact is missing or unreadable for the displayed Ingestion_Version, THEN THE Audit_Dashboard SHALL refrain from substituting an artifact from another Ingestion_Version.
