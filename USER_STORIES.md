# User Story Division

The 108 user stories of the product backlog (final report, Sections 3.2.1 to 3.2.17), divided among the four team members.

- **Sprint 1 and 2 tasks** are the assignments recorded in the report (Sections 4.4.2 and 4.5.2).
- **Story owners** are a proposed split: whole epics, following those assignments and each member's model work where possible, balanced by story points. The report does not name an owner per story.
- An owner is responsible for the story from here on. This is not a record of who wrote the existing code; the Git history is.
- **Status** is copied from the report (Sprint 2 review, 4 December 2026) and may be behind the code.

## Summary

| Member | Stories | Story points | Epics | Sprint 1 tasks | Sprint 2 tasks |
|---|---|---|---|---|---|
| Ahmad Ramzan | 28 | 126 | F-4, F-8, F-12, F-14, GA-01 to GA-04 | S1-1, S1-2, S1-3 | S2-4, S2-5, S2-9, S2-10, S2-13 |
| Ali Haider | 30 | 124 | F-5, F-7, F-11, F-15, AW-01, AW-02, NFR-3, NFR-5, NFR-8, NFR-9, NFR-11 | S1-6, S1-7 | S2-7, S2-15, S2-17 |
| Muhammad Ibrahim | 26 | 125 | F-1, F-2, F-6, F-9, NFR-1, NFR-2, NFR-4, NFR-6, NFR-7, NFR-10 | S1-8 | S2-1, S2-3, S2-6, S2-8, S2-11 |
| Moiz Nafees | 24 | 126 | F-3, F-10, F-13, GA-05, GA-06 | S1-4, S1-5 | S2-2, S2-12, S2-14, S2-16 |
| **Total** | **108** | **501** | | | |

Some Sprint 2 tasks support a story owned by someone else. For example, the APIs for GA-01, GA-02 and GA-04 are Muhammad Ibrahim's tasks, and the call screen for GA-05 is Ahmad Ramzan's.

## Ahmad Ramzan

### F-4 AI Weapon Detection

Main code: [`backend/services/cv_inference/src/detectors/weapon_detector.py`](../backend/services/cv_inference/src/detectors/weapon_detector.py), [`backend/ml_training/training_scripts/train_weapon_detector.py`](../backend/ml_training/training_scripts/train_weapon_detector.py), [`backend/ml_training/data_utils/weapon_dataset.py`](../backend/ml_training/data_utils/weapon_dataset.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-4 | As a Supervisor, I receive a high-priority alert when a possible weapon is detected, so that I can check the footage quickly. | High | 8 | Pending |
| F-4.2 | As a Supervisor, I can mark a weapon alert as confirmed or false alarm, so that the results can be used to evaluate the model. | Medium | 3 | Pending |
| F-4.3 | As a Supervisor, I can see a high-priority badge on a live feed when a weapon may be present, so that I notice it immediately. | High | 3 | Pending |
| F-4.4 | As a Supervisor, I can see a prominent banner on the dashboard when a weapon or fight detection occurs, so that I can respond at once. | High | 3 | Pending |

### F-8 Intelligent Alert Prioritization

Main code: [`backend/services/alert_notification/src/priority_evaluator.py`](../backend/services/alert_notification/src/priority_evaluator.py), [`backend/services/core_api/src/application/use_cases/alert_use_cases.py`](../backend/services/core_api/src/application/use_cases/alert_use_cases.py), [`backend/services/core_api/src/application/use_cases/analytics_use_cases.py`](../backend/services/core_api/src/application/use_cases/analytics_use_cases.py), [`website/src/features/alerts`](../website/src/features/alerts), [`website/src/features/analytics`](../website/src/features/analytics)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-8 | As a Supervisor, I can see alerts ordered by priority and time, so that the most urgent alerts are handled first. | High | 5 | Pending |
| F-8.2 | As a Supervisor, I can move an alert through its statuses (New, Acknowledged, Responding, Resolved, Escalated, Dismissed), so that the team knows which alerts are handled. | Medium | 3 | Pending |
| F-8.3 | As a Supervisor, I can see a chronological history of acknowledgements, status changes and Guard assessments for each alert, so that I know what happened. | Medium | 3 | Pending |
| F-8.4 | As a Guard, I can see my alerts in Active/New, My Responding and Resolved/History tabs, so that I can find the right alerts quickly. | Medium | 3 | Pending |
| F-8.5 | As an Organization Admin, I can see the average time to acknowledge, respond to and resolve alerts, so that I can measure response performance. | Medium | 5 | Pending |

### F-12 Evidence & Recording Management

Main code: [`backend/services/core_api/src/application/use_cases/evidence_use_cases.py`](../backend/services/core_api/src/application/use_cases/evidence_use_cases.py), [`backend/services/core_api/src/application/use_cases/recording_use_cases.py`](../backend/services/core_api/src/application/use_cases/recording_use_cases.py), [`backend/services/storage_retention_daemon/src`](../backend/services/storage_retention_daemon/src), [`website/src/features/video`](../website/src/features/video)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-12 | As a Supervisor, I can view and export recorded clips linked to an alert, so that evidence can be reviewed. | High | 8 | Pending |
| F-12.2 | As an Organization Admin, I can set a recording retention period, so that footage is kept only as long as the policy allows. | Medium | 3 | Pending |
| F-12.3 | As a Supervisor, I can play recorded footage with pause, rewind, fast-forward and timeline controls, so that I can find the exact moment of an event. | Medium | 8 | Pending |
| F-12.4 | As a Supervisor, I can save a clip or snapshot as evidence, so that important footage is not lost when normal footage expires. | High | 5 | Pending |
| F-12.5 | As a Supervisor, I can add a description, tags and notes to evidence and link it to one or more incidents, so that the evidence is useful in the case. | Medium | 3 | Pending |

### F-14 Role-Based Access Control

Main code: [`backend/services/core_api/src/application/use_cases/auth_use_cases.py`](../backend/services/core_api/src/application/use_cases/auth_use_cases.py), [`backend/services/core_api/src/application/use_cases/otp_flow.py`](../backend/services/core_api/src/application/use_cases/otp_flow.py), [`backend/services/core_api/src/application/use_cases/password_reset_use_cases.py`](../backend/services/core_api/src/application/use_cases/password_reset_use_cases.py), [`backend/services/core_api/src/application/use_cases/account_lifecycle_use_cases.py`](../backend/services/core_api/src/application/use_cases/account_lifecycle_use_cases.py), [`website/src/features/staff`](../website/src/features/staff), [`website/src/features/account`](../website/src/features/account)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-14 | As a user, I sign in with my identifiers and password and then a one-time code sent to my email, so that only authorized staff access the system. | High | 8 | In Progress |
| F-14.2 | As an Organization Admin, I can create Supervisors and Guards through a verified wizard, so that each user sees only what the role allows. | High | 5 | Pending |
| F-14.3 | As an Organization Admin, I can deactivate a user, so that a user who leaves the organization can no longer sign in. | High | 3 | Pending |
| F-14.4 | As an Organization Admin or Supervisor, I can reset a forgotten password with my ID and email, so that I can regain access without waiting for another Admin. | High | 5 | Pending |
| F-14.5 | As a guard, I can reset a forgotten password from the mobile app using my Guard ID and email, so that a forgotten password never locks me out. | Medium | 3 | Pending |
| F-14.6 | As a user, I want my account locked for 15 minutes after 5 wrong passwords, so that guessing attacks are stopped. | High | 3 | Pending |
| F-14.7 | As a Guard, I choose Standby or Stationed mode at sign-in, so that I open the dashboard that matches my assignment. | High | 5 | Pending |
| F-14.8 | As an Organization Admin, I can bring back a former user by entering their existing ID. This restores the old profile instead of creating a duplicate. | Medium | 5 | Pending |
| F-14.9 | As the Main Admin, I can transfer ownership of the organization to another Admin, so that ownership can change hands safely. | Medium | 5 | Pending |
| F-14.10 | As a user, I can change my password from my profile, so that I can keep my account secure. | Medium | 3 | Pending |

### Guard App: sign-in, dashboards, alarm, response buttons

Main code: [`mobile/src/features/auth`](../mobile/src/features/auth), [`mobile/src/features/alerts`](../mobile/src/features/alerts), [`mobile/src/alarm`](../mobile/src/alarm), [`mobile/src/components/ModeSelector.tsx`](../mobile/src/components/ModeSelector.tsx)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| GA-01 | As a guard, I can sign in by choosing my operational mode (Standby or Stationed / Standalone) with my Guard ID, email, password and an email code, so that I land on the screen of my duty type. | High | 5 | Pending |
| GA-02 | As a guard, I see the Standby Emergency Dashboard or the Stationed Monitoring Dashboard according to my assignment, so that I only see the alerts meant for me. | High | 3 | Pending |
| GA-03 | As a guard, I hear a loud ringtone for a new alert that keeps ringing until I acknowledge it, even when I open the app, so that I never miss an alert. | High | 5 | Pending |
| GA-04 | As a guard, I can respond to an alert with predefined buttons (Acknowledge, Under Control, Additional Guards Required, I'm Responding), so that I do not have to type anything. | High | 5 | Pending |

## Ali Haider

### F-5 Fight & Violence Detection

Main code: [`backend/services/cv_inference/src/detectors/fight_detector.py`](../backend/services/cv_inference/src/detectors/fight_detector.py), [`backend/services/cv_inference/src/clip_extractor.py`](../backend/services/cv_inference/src/clip_extractor.py), [`backend/ml_training/training_scripts/train_fight_detector.py`](../backend/ml_training/training_scripts/train_fight_detector.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-5 | As a Supervisor, I receive an alert when possible fighting or violent activity is detected, so that I can review it. | High | 13 | Pending |
| F-5.2 | As a Supervisor, I can view the short clip linked to a fight alert, so that I can confirm the event. | Medium | 5 | Pending |
| F-5.3 | As a Supervisor, I can mark a fight alert as confirmed or false alarm, so that the results can be used to evaluate the model. | Medium | 3 | Pending |
| F-5.4 | As a Supervisor, I can see an indicator on a live feed when possible fighting is detected, so that I can respond quickly. | High | 3 | Pending |

### F-7 AI-Based Alert Generation

Main code: [`backend/services/cv_inference/src/rules.py`](../backend/services/cv_inference/src/rules.py), [`backend/services/alert_notification/src/detection_consumer.py`](../backend/services/alert_notification/src/detection_consumer.py), [`backend/services/core_api/src/application/use_cases/ai_config_use_cases.py`](../backend/services/core_api/src/application/use_cases/ai_config_use_cases.py), [`website/src/features/ai-config`](../website/src/features/ai-config)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-7 | As a Supervisor, I receive an alert when an AI detection matches the configured rule, so that important events are not missed. | High | 8 | Pending |
| F-7.2 | As an Organization Admin, I can set the alert rules for each camera, so that alerts match the area. | Medium | 5 | Pending |
| F-7.3 | As a Supervisor, I can open an alert detail view with its ID, type, camera, location path, time, confidence and snapshot, so that I can assess the alert. | High | 5 | Pending |
| F-7.4 | As a Supervisor, I can see the escalation requests linked to an alert, so that the chain of events stays clear. | Medium | 3 | Pending |
| F-7.5 | As a Supervisor, I can search alerts by ID, type, camera or location and filter them by status, priority or date, so that I can find the right alerts quickly. | Medium | 3 | Pending |

### F-11 Incident & Manual Reporting

Main code: [`backend/services/core_api/src/application/use_cases/incident_use_cases.py`](../backend/services/core_api/src/application/use_cases/incident_use_cases.py), [`backend/services/core_api/src/application/use_cases/manual_report_use_cases.py`](../backend/services/core_api/src/application/use_cases/manual_report_use_cases.py), [`website/src/features/incidents`](../website/src/features/incidents), [`website/src/features/manual-reports`](../website/src/features/manual-reports), [`mobile/src/features/reports`](../mobile/src/features/reports), [`mobile/src/offline`](../mobile/src/offline)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-11 | As a Guard, I can submit a manual report from the mobile app, so that what I observe is recorded. | Medium | 5 | In Progress |
| F-11.2 | As a Supervisor, I can open an incident from related alerts and reports, so that the related records are kept together. | Medium | 3 | Pending |
| F-11.3 | As a Guard, I can save a manual report on my phone when I have no internet, so that it is sent automatically when the connection returns. | High | 5 | Pending |
| F-11.4 | As a Guard, I can see my submitted reports and the outbox with Synced, Pending and Retrying labels, so that I know which reports are not sent yet. | Medium | 3 | Pending |
| F-11.5 | As a Guard, I can choose the building, floor and area from dropdowns and attach a photo to a report, so that the location and evidence are recorded correctly. | Medium | 3 | Pending |
| F-11.6 | As a Supervisor, I can review manual reports separately from AI alerts and filter them by Guard, type, location or date, so that I can find what I need. | Medium | 3 | Pending |
| F-11.7 | As a Supervisor, I can change an incident's status and see its timeline, so that the progress of the case is recorded. | Medium | 3 | Pending |

### F-15 Camera Health & Security Monitoring

Main code: [`backend/services/video_ingestion/src/camera_health_monitor.py`](../backend/services/video_ingestion/src/camera_health_monitor.py), [`backend/services/core_api/src/application/use_cases/audit_log_use_cases.py`](../backend/services/core_api/src/application/use_cases/audit_log_use_cases.py), [`backend/services/core_api/src/application/use_cases/platform_health_use_cases.py`](../backend/services/core_api/src/application/use_cases/platform_health_use_cases.py), [`website/src/features/audit-logs`](../website/src/features/audit-logs), [`super_admin/src/features/health`](../super_admin/src/features/health)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-15 | As an Organization Admin, I receive an alert when a camera goes offline, so that I can restore it. | High | 5 | Pending |
| F-15.2 | As an Organization Admin, I receive a warning when video storage is running low, so that recordings are not lost. | Medium | 5 | Pending |
| F-15.3 | As an Organization Admin, I can see failed login attempts and camera configuration changes, so that unauthorized activity is noticed. | Medium | 3 | Pending |
| F-15.4 | As an Organization Admin, I can view the audit log of my organization and filter it by category, role, user and date range, so that I can investigate activity. | High | 5 | Pending |
| F-15.5 | As a Supervisor, I can view the operational audit log of my campus, so that I can review Guard and security activity. | Medium | 3 | Pending |
| F-15.6 | As the Platform Super Admin, I can see the status, uptime and response time of each platform service, so that I can judge the health of the system. | Medium | 5 | Pending |
| F-15.7 | As a Supervisor, I can test the RTSP or ONVIF connection of a camera, so that I can find the cause of a feed problem. | Medium | 3 | Pending |

### Web controls for guard response

Main code: [`website/src/features/staff`](../website/src/features/staff), [`website/src/features/alerts`](../website/src/features/alerts), [`website/src/features/calls`](../website/src/features/calls), [`backend/services/core_api/src/application/use_cases/guard_use_cases.py`](../backend/services/core_api/src/application/use_cases/guard_use_cases.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| AW-01 | As an Admin or Supervisor, I can post a guard at a building, floor or area, or move the guard back to Standby, so that alerts reach the right guards. | High | 3 | Pending |
| AW-02 | As a Supervisor or Admin, I can follow the guards' responses on an alert and join its voice call from the web app, so that I can direct the response. | Medium | 3 | Pending |

### Non-Functional Requirements

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| NFR-3 | As an Organization Admin, I want every sensitive action recorded, so that changes and evidence access can be audited. | High | 5 | Pending |
| NFR-5 | As a Security Guard, I want status and priority shown with text labels, so that the information is clear without relying on colour. | Medium | 2 | Pending |
| NFR-8 | As a user, I want passwords, codes and tokens never shown in logs, notifications or screens, so that secrets stay protected. | High | 3 | Pending |
| NFR-9 | As an Organization Admin, I want audit records to be insert-only, so that the audit trail can be trusted. | High | 3 | Pending |
| NFR-11 | As a Supervisor, I want history kept when a user account is removed, so that alerts, incidents and investigations stay complete. | High | 3 | Pending |

## Muhammad Ibrahim

### F-1 Human Detection

Main code: [`backend/services/cv_inference/src/detectors/human_detector.py`](../backend/services/cv_inference/src/detectors/human_detector.py), [`backend/ml_training/training_scripts/train_human_detector.py`](../backend/ml_training/training_scripts/train_human_detector.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-1 | As a Supervisor, I can see persons detected in a camera's video, with the camera and time of each detection, so that I can check who was present in an area and when. | High | 13 | In Progress |
| F-1.2 | As a Supervisor, I can filter detections by camera and time range, so that I can review a specific period. | Medium | 3 | Pending |
| F-1.3 | As a Supervisor, I can see detection boxes and confidence scores drawn on the frames of a camera, so that I can see what the AI detected. | Medium | 5 | Pending |
| F-1.4 | As a Supervisor, I can see a summary of active AI detections by type on the dashboard, so that I know what the AI is currently finding. | Medium | 3 | Pending |

### F-2 Single-Camera Person Tracking

Main code: [`backend/services/cv_inference/src/tracking/single_tracker.py`](../backend/services/cv_inference/src/tracking/single_tracker.py), [`backend/ml_training/evaluation/evaluate_tracking.py`](../backend/ml_training/evaluation/evaluate_tracking.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-2 | As a Supervisor, I can follow a tracked person within one camera's view on the live view, so that I can see where the person moved. | High | 8 | Pending |
| F-2.2 | As a Supervisor, I can review the path of a track after an event, so that I can see the movement before an alert. | Medium | 3 | Pending |
| F-2.3 | As a Supervisor, I can open the tracks linked to an alert, so that I can see which tracked persons were in view when the alert was created. | Medium | 3 | Pending |

### F-6 Restricted-Area Face Recognition

Main code: [`backend/services/cv_inference/src/face`](../backend/services/cv_inference/src/face), [`backend/services/core_api/src/application/use_cases/personnel_use_cases.py`](../backend/services/core_api/src/application/use_cases/personnel_use_cases.py), [`backend/services/core_api/src/application/use_cases/area_access_use_cases.py`](../backend/services/core_api/src/application/use_cases/area_access_use_cases.py), [`website/src/features/personnel`](../website/src/features/personnel), [`website/src/features/restricted-access`](../website/src/features/restricted-access)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-6 | As an Organization Admin, I can enable face recognition for authorized persons in a restricted area, so that access to that area can be checked. | Low | 8 | Pending |
| F-6.2 | As an Organization Admin, I can register an authorized person with an ID, name, department and access schedule, so that the person can be given access to restricted areas. | Medium | 5 | Pending |
| F-6.3 | As an Organization Admin, I can link an authorized person to specific restricted areas, so that the person's access is limited to where it is needed. | Medium | 3 | Pending |
| F-6.4 | As an Organization Admin, I can edit or remove an authorized person's record, so that people who should no longer enter lose their access. | Medium | 3 | Pending |
| F-6.5 | As a Supervisor, I can review uncertain or unknown entry events and verify, dismiss or escalate them, so that every uncertain entry gets a human decision. | Low | 5 | Pending |

### F-9 Location-Based Alert Routing

Main code: [`backend/services/alert_notification/src/location_matcher.py`](../backend/services/alert_notification/src/location_matcher.py), [`backend/services/alert_notification/src/escalation_handler.py`](../backend/services/alert_notification/src/escalation_handler.py), [`backend/services/alert_notification/src/fcm_notifier.py`](../backend/services/alert_notification/src/fcm_notifier.py), [`backend/services/incident_chat/src`](../backend/services/incident_chat/src), [`backend/services/core_api/src/application/use_cases/notification_use_cases.py`](../backend/services/core_api/src/application/use_cases/notification_use_cases.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-9 | As a Guard, I receive alerts for my assigned area, so that I can respond to incidents in my location. | High | 5 | Pending |
| F-9.2 | As a Guard, I can acknowledge an alert, mark that I am responding, and give my assessment ("Under Control" or "Additional Guards Required"), so that the Supervisor knows the situation. | High | 3 | Pending |
| F-9.3 | As a Supervisor, I can escalate an alert to all eligible Guards of my campus, so that a wider team can respond. | High | 5 | Pending |
| F-9.4 | As a Supervisor, I can send an assistance request to one Guard or to all Guards of a building or area, so that the right people are called. | High | 5 | Pending |
| F-9.5 | As a Guard, I can tap "I'm Responding" on an escalated alert and see which other Guards are responding, so that the team knows who is coming. | Medium | 3 | Pending |
| F-9.6 | As a Supervisor, I can open the incident group chat from an alert, so that I can coordinate with the Guards and the Admin in one place. | High | 8 | Pending |
| F-9.7 | As a Supervisor, I receive in-app notifications for weapon and fight alerts, requests for more guards, Guard responses and manual reports, so that I do not miss important events. | High | 5 | Pending |
| F-9.8 | As a Guard, I receive a push alarm for high-priority alerts on my phone, so that I notice an emergency even when the app is closed. | Medium | 5 | Pending |

### Non-Functional Requirements

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| NFR-1 | As an Organization Admin, I want all connections to the system to be encrypted, so that footage and account data are protected in transit. | High | 5 | Pending |
| NFR-2 | As a Supervisor, I want campus data to be isolated, so that I see only the data of my own campus. | High | 5 | Pending |
| NFR-4 | As a Supervisor, I want AI results labelled as possible events, so that I do not treat them as confirmed facts. | High | 3 | Pending |
| NFR-6 | As a Security Guard, I want repeated requests to be handled safely, so that a retry does not create duplicate records. | Medium | 3 | Pending |
| NFR-7 | As a Supervisor, I want alerts to appear quickly on the dashboard, so that I can respond in time. | High | 5 | Pending |
| NFR-10 | As an Organization Admin, I want the Platform Super Admin to have no access to our footage, chat or evidence, so that our organization's data stays private. | High | 3 | Pending |

## Moiz Nafees

### F-3 Cross-Camera Person Re-Identification

Main code: [`backend/services/cv_inference/src/reid`](../backend/services/cv_inference/src/reid), [`backend/services/core_api/src/application/use_cases/person_search_use_cases.py`](../backend/services/core_api/src/application/use_cases/person_search_use_cases.py), [`backend/services/core_api/src/presentation/api/v1/person_search_router.py`](../backend/services/core_api/src/presentation/api/v1/person_search_router.py), [`website/src/features/person-search`](../website/src/features/person-search), [`backend/ml_training/training_scripts/train_reid_extractor.py`](../backend/ml_training/training_scripts/train_reid_extractor.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-3 | As a Supervisor, I can search for a person across cameras on my campus, so that I can find where else the person was seen. | High | 13 | Pending |
| F-3.2 | As a Supervisor, I can review a suggested match and record it as likely or uncertain, so that the decision is recorded. | Medium | 5 | Pending |
| F-3.3 | As a Supervisor, I can upload a reference photo of a person to start a search, so that I can look for a person who is not in a current track. | High | 5 | Pending |
| F-3.4 | As a Supervisor, I can search retained footage within the retention period, so that I can find where the person was seen earlier. | Medium | 8 | Pending |
| F-3.5 | As a Supervisor, I can see the camera, location, time, cropped image and short clip of each candidate, so that I can compare the candidates. | Medium | 5 | Pending |
| F-3.6 | As a Supervisor, I can link a reviewed match to an open incident, so that it becomes part of the case. | Medium | 3 | Pending |
| F-3.7 | As a Supervisor, I can see when cameras were offline or footage is missing in the search window, so that I do not treat the result as complete. | Medium | 3 | Pending |

### F-10 AI Investigation Assistant

Main code: [`backend/services/ai_rag_and_agent`](../backend/services/ai_rag_and_agent), [`backend/services/core_api/src/application/use_cases/assistant_use_cases.py`](../backend/services/core_api/src/application/use_cases/assistant_use_cases.py), [`backend/services/core_api/src/presentation/api/v1/assistant_router.py`](../backend/services/core_api/src/presentation/api/v1/assistant_router.py), [`website/src/features/assistant`](../website/src/features/assistant), [`backend/ml_training/chatbot`](../backend/ml_training/chatbot)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-10 | As a Supervisor, I can ask the assistant about recent alerts and incidents, so that I can investigate faster. | Medium | 8 | Pending |
| F-10.2 | As a Supervisor, I can approve or reject any action proposed by the assistant, so that a person makes the final decision. | High | 5 | Pending |
| F-10.3 | As an Organization Admin, I can upload and remove approved security manuals and policy documents, so that the assistant answers from our own procedures. | Medium | 5 | Pending |
| F-10.4 | As a Supervisor, I can start a guided investigation for an alert and see each workflow stage, so that the analysis is structured. | Medium | 8 | Pending |
| F-10.5 | As a Supervisor, I can inspect the tool calls of the investigation agent with their inputs and outputs, so that I can check what the agent did. | Low | 3 | Pending |

### F-13 Organization, Building, Floor, Area & Camera Management

Main code: [`backend/services/core_api/src/application/use_cases/location_use_cases.py`](../backend/services/core_api/src/application/use_cases/location_use_cases.py), [`backend/services/core_api/src/application/use_cases/camera_use_cases.py`](../backend/services/core_api/src/application/use_cases/camera_use_cases.py), [`backend/services/core_api/src/application/use_cases/organization_registration_use_cases.py`](../backend/services/core_api/src/application/use_cases/organization_registration_use_cases.py), [`website/src/features/locations`](../website/src/features/locations), [`website/src/features/cameras`](../website/src/features/cameras), [`website/src/features/campus-requests`](../website/src/features/campus-requests), [`website/src/features/registration`](../website/src/features/registration), [`super_admin/src/features/organizations`](../super_admin/src/features/organizations)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| F-13 | As an Organization Admin, I can add buildings, floors, areas and cameras to a campus, so that each camera has a known location. | High | 8 | In Progress |
| F-13.2 | As an Organization Admin, I can enter the RTSP and ONVIF settings of a camera, so that the system can connect to it. | High | 5 | Pending |
| F-13.3 | As an Organization Admin, I can see each camera with its area and online or offline status, so that I know which cameras are working. | Medium | 3 | Pending |
| F-13.4 | As an Organization Admin, I can see an overview of my campus with its buildings and cameras, so that I understand the layout. | Low | 2 | Pending |
| F-13.5 | As a new Organization Admin, I can register my organization with my official email verified by a code, so that the organization, its first campus and my Main Admin account are created. | High | 8 | Pending |
| F-13.6 | As an Admin of an already registered organization, I can request a new campus with the organization name, Organization ID and campus name, so that my campus can be added. | Medium | 5 | Pending |
| F-13.7 | As the Main Admin, I can approve or reject pending campus requests, so that only valid campuses are created. | Medium | 5 | Pending |
| F-13.8 | As a Supervisor, I can add, edit and remove floors and areas of my own campus, so that the layout stays accurate. | Medium | 3 | Pending |
| F-13.9 | As the Platform Super Admin, I can view, search, filter and export the list of registered organizations, so that I can manage the platform. | Medium | 5 | Pending |
| F-13.10 | As the Platform Super Admin, I can activate, deactivate or suspend an organization after re-entering my password, so that I can control its access to the platform. | High | 3 | Pending |

### Guard App: voice call and group chat

Main code: [`mobile/src/calls`](../mobile/src/calls), [`mobile/src/features/chat`](../mobile/src/features/chat), [`backend/services/core_api/src/application/use_cases/call_use_cases.py`](../backend/services/core_api/src/application/use_cases/call_use_cases.py), [`backend/services/core_api/src/presentation/api/v1/call_router.py`](../backend/services/core_api/src/presentation/api/v1/call_router.py), [`backend/services/core_api/migrations/versions/0030_realtime_calls_push.py`](../backend/services/core_api/migrations/versions/0030_realtime_calls_push.py)

| ID | User story | Priority | Points | Status |
|---|---|---|---|---|
| GA-05 | As a guard, I can start or join an in-app voice call about an alert with the Supervisor or Admin, so that I can explain an emergency by speaking. | High | 5 | Pending |
| GA-06 | As a guard, I can send messages in the alert group chat after the situation is handled, so that I can share the details with the team. | Medium | 3 | Pending |
