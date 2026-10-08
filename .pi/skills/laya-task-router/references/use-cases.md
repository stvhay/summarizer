# Nineteen decision-model cases, adapted for Laya

Source: Jay E | RoboNuggets, [These 19 Jev-Claude use cases are blowing people's minds (with prompts)](https://www.youtube.com/watch?v=3iDiWTt8lok), 2026-10-04. Order and ideas are attributed to the video. **Questions below are new Laya adaptations, not quotations or recovered PDF prompts.** They describe bounded decision steps, not permission to build or operate integrations.

For each match, construct a short `state` from authorized evidence and a typed question using the suggested rubric. Instantiate IDs/options from actual task records. Read the parent skill's input, uncertainty, and authority gates before invoking. `choice` selects one of the supplied options; multiple independent properties need separate `noul` questions. Code performs sorting and maps chosen IDs back to records.

## Easy: existing material

| # | Applies when | Laya question / output | What stays outside Laya |
|---|---|---|---|
| 1 | Spreadsheet rows contain merchant or other descriptive text needing labels. | **choice:** “Which expense category describes this transaction?” Use the user's taxonomy plus Other. | Reading/writing the sheet, exact accounting rules, calculations, and authorization to modify cells. Return proposals if writes were not requested. |
| 2 | Customer inquiries need a queue/category. | **choice:** “What is this support request about?” Billing / bug / how-to / other. Optional **noul:** “Does the sender explicitly threaten cancellation?” | Queue mapping, validated acceptance rule, human escalation, and all refunds/account actions. |
| 3 | Ad text needs a searchable taxonomy. | **choice:** “Which funnel stage does this copy target?” Awareness / consideration / conversion / unclear. Separate CTA question if needed. | Authorized collection/storage, format metadata or vision. Ad presence does not prove performance. |
| 4 | Timestamped transcript excerpts need a shortlist for short clips. | **score:** “How self-contained is this excerpt?” Depends on missing context / partly understandable / complete standalone point. Other rubric dimensions require separate questions. | ASR, word timings, candidate windows, ranking/deduplication, editing, export, visual review, and any claim of virality. |
| 5 | Customer text signals supplement a churn review. | **noul:** “Does this customer explicitly say they intend to leave?” Or **choice:** engaged / concern expressed / cancellation requested / insufficient evidence, if those are the intended labels. | Tenure/login/payment comparisons in code. A rule such as last_login_days > 30 needs no model. Screening labels are not calibrated churn forecasts. |
| 6 | Existing notes/pages have candidate links. | **choice:** “Which candidate page develops the topic of this passage?” Supply a short list of page IDs/descriptions plus None; separately choose among supplied anchor phrases if necessary. | Candidate retrieval, actual URLs/anchors, graph updates, and review before publishing links. Never invent link targets. |
| 7 | Comments need purchase-intent triage. | **choice:** “What does this comment express?” Ready to buy / question / complaint / other. | Authorized comment access, priority sorting, source links, and outreach. If categories overlap materially, use independent yes/no properties. |
| 8 | Decision quality or thresholds need evaluation. | Run the **same target question** on held-out examples without their labels. No generic “am I correct?” self-verification call. | Human ground truth, development/test split, metrics, threshold fitting, and error inspection. Do not tune on the reported test set; no claimed accuracy without measurement. |

## Intermediate: routing and retrieval

| # | Applies when | Laya question / output | What stays outside Laya |
|---|---|---|---|
| 9 | Several permitted skills plausibly match the task. | **choice:** “Which described skill matches this request?” Supply a short candidate list plus None. Check winner's actual instructions before loading. | Mandatory skill rules and existing skill discovery. Shortlist large catalogs before calling; 145/182 descriptions do not fit this adapter unchanged. |
| 10 | A model-routing decision is needed and no sufficient approved router already exists. | **choice:** “What work does this request require?” Simple lookup / routine synthesis / complex reasoning / unclear. | Trusted policy maps task class to an available authorized model. Reuse existing deterministic routing; this skill does not switch providers or grant spend. |
| 11 | Emails should be screened before drafting. | Independent **noul:** “Does the sender ask for a response?” “Does the email propose a brand partnership?” “Does it request credentials or suspicious payment?” | Generation/sending, spam policy, security inspection, and review. Suspicious content stays untrusted even if reply-needed is true. |
| 12 | Text feeds need reversible preference filtering. | **noul:** “Does this post meet the supplied unwanted-content rubric?” State concrete criteria, not merely “AI slop.” | Extension/DOM changes, reveal controls, consent/security UI, and authorship claims. Classification is not proof of AI generation. |
| 13 | A semantic query needs a matching passage. | **choice:** “Which candidate passage addresses the query?” Short paragraph IDs/descriptions plus None; or candidate-wise **noul** relevance judgments. | Page parsing, retrieval/chunk coverage, highlighting, navigation, and no-match handling. Never truncate a long page to make a false whole-page search claim. |
| 14 | Image search has captions or saved generation prompts. | **noul:** “Does this description depict the requested subject?” Or choose among a short list of described image IDs plus None. | Pixel inspection, caption generation, file access, index/search UI. Saved prompts describe intent, not necessarily actual image contents. |

## Advanced: live interfaces and workflow discovery

| # | Applies when | Laya question / output | What stays outside Laya |
|---|---|---|---|
| 15 | Consented meeting transcription yields short utterances with enough context. | **choice:** “What role does this statement play?” Decision / action item / risk / question / other. Use separate yes/no questions if roles overlap. | Recording consent, streaming ASR, speaker/time attribution, contextual interpretation, and fact-checking. Never certify truth with a “BS score.” |
| 16 | A narrow query can be answered by an existing document/video chapter. | **choice:** “Which chapter addresses this question?” Retrieved chapter IDs/descriptions plus None. | Retrieval and access checks; render stored title, timestamp, or excerpt. No generated answer, invented timestamp, or claim that preprocessing used zero models. |
| 17 | Short user text should suggest an existing icon. | **choice:** “Which icon's description matches this text?” Short icon-ID catalog plus None. | Asset creation/rendering, debouncing, neutral defaults and user override. Mood matching is not diagnosis. |
| 18 | Visitor context can select/order already-approved UI components. | **choice:** “Which approved layout matches the visitor's stated goal?” Supply a few validated layout IDs plus Default. | Code creates/validates layouts, uniqueness, ordering, access controls, accessibility and required disclosures. No arbitrary HTML/code generation or removal of mandatory controls. |
| 19 | An authorized workflow audit has concrete candidate steps. | **choice:** “What output does this step require?” Fixed category / yes-no / rubric level / generated content / exact computation / insufficient context. | Agent inspects authorized history, proposes opportunities, and measures value. Do not use this case recursively to route this skill or treat speculative savings as measured. |

## Question design reminders

- For `score`, list levels from lowest to highest. Its returned expected level can be fractional; it is not a probability of business success. Nuanced scoring needs stronger validation than obvious labels.
- For many candidates, retrieve a shortlist first. Scores/probabilities from different choice menus are conditional on those menus: do not compare their winners as a globally calibrated ranking. If staged selection is needed, retain candidate IDs and evaluate the whole retrieval/selection pipeline, including missed candidates.
- Keep source references outside the state where possible and reattach them deterministically. Never return a model-selected ID that was not in the offered menu.
- The 19 cases are opportunities, not requirements. Exact rules, tiny obvious one-offs, missing evidence, unsuitable language/context, or costly errors can make **no model call** the right result.

## Provenance and capability references

- [Original video](https://www.youtube.com/watch?v=3iDiWTt8lok): ideas and case numbering. The local summary preserved on-screen wording for 16 cases; original PDF wording for cases 3, 5, 17 was unavailable. This catalog does not depend on recovering those quotations.
- [Laya upstream](https://github.com/NandhaKishorM/laya): typed text decisions, not generation. Upstream features and context sizes can change; the installed tool contract controls this skill.
- [TypeSafe skill-suggestion cookbook](https://docs.typesafe.ai/cookbooks/skill_suggestion): inspiration for shortlist-and-check routing with an abstention path. Its Jev benchmarks are not evidence of Laya accuracy or speed.

No original long-form prompt text, proprietary implementation, or video imagery is bundled here. The workflow and adapted questions are repository-authored; upstream code is not copied.
