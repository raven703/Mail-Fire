from django.urls import path

from identity import pages, views
from identity.accounts import accounts
from mice.health import health
from pipeline import views as pipeline_views
from pipeline.uploads import upload_message
from policy_engine.catalog_views import policies
from policy_engine.category_pages import categories, category_picker_add
from policy_engine.group_pages import group_editor, group_trial
from policy_engine.pages import catalog
from policy_engine.rulepacks import page as rulepacks_page
from policy_engine.views import reevaluate
from records import mail_exclusions, workspace, ueba_views
from records.ad_directory import page as ad_directory_page
from records.analytics import overview
from records.attachments import attachment
from records.catalogs import catalog as identity_catalog, employee_search
from records.datasets import datasets
from records.bulk_training import bulk_training
from records.detectors import detectors
from records.llm_configuration import configuration as llm_page
from records.messages import imports, message_statuses, messages
from records.model_management import models as models_page
from records.ocr_settings import page as ocr_page
from records.smtp_settings import page as smtp_page
from records.ocr_settings import preview as ocr_preview
from records.operations import audit, configuration
from records.incident_email import page as incident_email_page
from records.performance import performance, appearance
from records.reanalysis import bulk_reanalyze, complete_attachment_ocr
from records.references import references
from records import visual_references
from records.retention import legal_hold, retention
from records.semantic import page as semantic_page
from records.trainer_views import trainer_import, trainer_import_status
from records.detection_settings import page as detection_settings_page

urlpatterns = [
    path('models/detection-settings/', detection_settings_page, name='detection-settings'),
    path("models/import/", trainer_import, name="trainer-import"),
    path("models/import/<uuid:job_id>/status/", trainer_import_status, name="trainer-import-status"),
    path("messages/exclusions/", mail_exclusions.from_messages, name="mail-exclusions-from-messages"),
    path("messages/reanalyze/", bulk_reanalyze, name="messages-reanalyze"),
    path("semantic/", semantic_page, name="semantic-page"),
    path("models/", models_page, name="models-page"),
    path("training/bulk/<str:source>/", bulk_training, name="bulk-training"),
    path("llm/", llm_page, name="llm-page"),
    path("rulepacks/", rulepacks_page, name="rulepacks-page"),
    path("overview/", overview, name="overview-page"),
    path("analytics/", overview, {"analytics": True}, name="analytics-page"),
    path("ueba/", ueba_views.dashboard, name="ueba-page"),
    path("ueba/profiles/<int:profile_id>/", ueba_views.profile_page, name="ueba-profile"),
    path("ueba/signals/<int:signal_id>/review/", ueba_views.feedback, name="ueba-feedback"),
    path("settings/ueba/", ueba_views.settings_page, name="ueba-settings"),
    path("messages/", messages, name="messages-page"),
    path("api/messages/statuses/", message_statuses, name="message-statuses"),
    path("imports/", imports, name="imports-page"),
    path("retention/", retention, name="retention-page"),
    path("messages/<str:message_id>/hold/", legal_hold, name="message-hold"),
    path("departments/", identity_catalog, {"kind": "departments"}, name="departments-page"),
    path("employees/", identity_catalog, {"kind": "employees"}, name="employees-page"),
    path("api/employees/search/", employee_search, name="employee-search"),
    path("employees/<str:object_id>/", identity_catalog, {"kind": "employees"}, name="employee-edit"),
    path("addresses/", identity_catalog, {"kind": "addresses"}, name="addresses-page"),
    path("addresses/<str:object_id>/", identity_catalog, {"kind": "addresses"}, name="address-edit"),
    path("references/", references, name="references-page"),
    path("visual-references/", visual_references.page, name="visual-references"),
    path("visual-references/preview/", visual_references.preview, name="visual-preview"),
    path("visual-references/image/<str:reference_id>/", visual_references.image, name="visual-reference-image"),
    path("visual-attachment/<str:attachment_id>/", visual_references.image, name="visual-attachment-image"),
    path("references/<str:reference_id>/", references, name="reference-detail"),
    path("attachments/<str:attachment_id>/", attachment, name="attachment-detail"),
    path("attachments/<str:attachment_id>/page/", attachment, {"action": "page"}, name="attachment-page"),
    path("attachments/<str:attachment_id>/ocr/", complete_attachment_ocr, name="attachment-ocr"),
    path("attachments/<str:attachment_id>/download/", attachment, {"action": "download"}, name="attachment-download"),
    path("settings/", configuration, name="configuration-page"),
    path("settings/incident-email/", incident_email_page, name="incident-email-page"),
    path("settings/performance/", performance, name="performance-page"),
    path("settings/active-directory/", ad_directory_page, name="ad-directory-page"),
    path("settings/appearance/", appearance, name="appearance-page"),
    path("settings/ocr/", ocr_page, name="ocr-page"),
    path("settings/exclusions/", mail_exclusions.page, name="mail-exclusions-page"),
    path("settings/mail-intake/", smtp_page, name="smtp-settings-page"),
    path("settings/ocr/preview/", ocr_preview, name="ocr-preview"),
    path("detectors/", detectors, name="detectors-page"),
    path("audit/", audit, name="audit-page"),
    path("datasets/", datasets, name="datasets-page"),
    path("datasets/<str:dataset_id>/", datasets, name="dataset-detail"),
    path("categories/", categories, name="categories-page"),
    path("categories/picker-add/", category_picker_add, name="category-picker-add"),
    path("categories/<str:category_id>/groups/", group_editor, name="category-groups"),
    path("categories/<str:category_id>/groups/trial/<uuid:job_id>/", group_trial, name="category-group-trial"),
    path("categories/<str:category_id>/", categories, name="category-detail"),
    path("categories/<str:category_id>/rules/<str:rule_id>/", categories, name="category-rule"),
    path("incidents/", workspace.incidents, name="incidents-page"),
    path("incidents/claim/", workspace.claim_incidents, name="incidents-claim"),
    path("incidents/my-work-count/", workspace.my_work_count, name="my-work-count"),
    path("incidents/<str:incident_id>/", workspace.incident_detail, name="incident-detail"),
    path("messages/<str:message_id>/original/", workspace.original_message, name="message-original"),
    path("messages/upload/", upload_message, name="message-upload"),
    path("messages/<str:message_id>/", workspace.message_detail, name="message-detail"),
    path("policies/", catalog, name="policies-page"),
    path("api/catalog/policies", policies, name="policy-list"),
    path("api/workspace/policies", policies, name="policy-create"),
    path("api/workspace/policies/<str:policy_id>", policies, name="policy-update"),
    path("api/workspace/policies/<str:policy_id>/<str:action>", policies, name="policy-action"),
    path(
        "api/catalog/policies/<str:policy_id>/enabled", policies, {"action": "enabled"}, name="policy-toggle"
    ),
    path("operations/", pipeline_views.operations, name="operations"),
    path("api/monitor/queues", pipeline_views.monitor_api, name="queue-monitor"),
    path("api/jobs/retry-dead", pipeline_views.retry_dead, name="jobs-retry-dead"),
    path("api/jobs/<uuid:job_id>/<str:action>", pipeline_views.control, name="job-control"),
    path("api/health", health, name="health"),
    path("", pages.login_page, name="login-page"),
    path("users/", pages.users_page, name="users-page"),
    path("logout/", pages.logout_page, name="logout-page"),
    path("api/accounts", accounts, name="accounts"),
    path("api/accounts/<str:account_id>", accounts, name="account"),
    path("api/messages/<str:message_id>/reevaluate", reevaluate, name="policy-reevaluate"),
    path("api/login", views.login_view, name="login"),
    path("api/logout", views.logout_view, name="logout"),
    path("api/me", views.me, name="me"),
    path("api/workspace/preferences", pages.preferences, name="preferences"),
    path("api/csrf", views.csrf, name="csrf"),
]
