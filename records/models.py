"""Django mappings of the frozen legacy schema; IDs and columns are preserved."""

import uuid

from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.utils import timezone
from pgvector.django import VectorField


def record_id():
    return str(uuid.uuid4())


class ReadReceipt(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    message = models.ForeignKey("Message", on_delete=models.CASCADE, null=True)
    incident = models.ForeignKey("Incident", on_delete=models.CASCADE, null=True)
    read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "message"], name="read_receipt_user_message"),
            models.UniqueConstraint(fields=["user", "incident"], name="read_receipt_user_incident"),
            models.CheckConstraint(
                condition=(models.Q(message__isnull=False, incident__isnull=True)
                           | models.Q(message__isnull=True, incident__isnull=False)),
                name="read_receipt_one_target",
            ),
        ]


class SemanticChunk(models.Model):
    source_type = models.TextField()
    source_id = models.CharField(max_length=36)
    chunk_index = models.IntegerField()
    text = models.TextField()
    model = models.TextField()
    embedding = VectorField(dimensions=384)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "semantic_chunks"
        unique_together = [("source_type", "source_id", "chunk_index", "model")]


class Account(models.Model):
    username = models.CharField(unique=True)
    password_hash = models.CharField()
    role = models.CharField()
    originals = models.BooleanField(default=False)
    enabled = models.BooleanField(default=True)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "accounts"


class Audit(models.Model):
    actor = models.CharField()
    action = models.CharField()
    target = models.CharField()
    details = models.JSONField(default=dict)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "audit"


class Blob(models.Model):
    sha = models.CharField(max_length=64, primary_key=True)
    data = models.BinaryField()
    size = models.IntegerField()

    class Meta:
        db_table = "blobs"


class Content(models.Model):
    normalized_sha = models.CharField(max_length=64, unique=True)
    text = models.TextField()
    analysis = models.JSONField(default=dict)
    version = models.CharField(default="1")
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "contents"


class Diagnostic(models.Model):
    service = models.CharField()
    level = models.CharField()
    event = models.CharField()
    details = models.JSONField(default=dict)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "diagnostics"


class Identity(models.Model):
    name = models.CharField()
    department = models.CharField(default="")
    position = models.CharField(max_length=200, blank=True, default="")
    login = models.CharField(max_length=200, blank=True, default="")
    phone = models.CharField(max_length=100, blank=True, default="")
    organization = models.CharField(max_length=200, blank=True, default="")
    manager = models.CharField(max_length=300, blank=True, default="")
    active = models.BooleanField(default=True)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "identities"


class DirectorySource(models.Model):
    """Admin-configured read-only directory; not an authentication backend."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    provider = models.CharField(max_length=16, default="ad")
    host = models.CharField(max_length=253)
    port = models.PositiveIntegerField(default=636)
    protocol = models.CharField(max_length=16, default="ldaps")
    bind_dn = models.CharField(max_length=512)
    encrypted_password = models.TextField()
    ca_pem = models.TextField(blank=True, default="")
    base_dn = models.CharField(max_length=1024)
    search_filter = models.CharField(max_length=2048, blank=True, default="")
    attribute_map = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)
    auto_sync = models.BooleanField(default=False)
    interval_minutes = models.PositiveIntegerField(default=60)
    revision = models.PositiveIntegerField(default=1)
    last_attempt = models.DateTimeField(null=True, blank=True)
    last_success = models.DateTimeField(null=True, blank=True)
    last_result = models.JSONField(default=dict, blank=True)


class DirectoryEmployee(models.Model):
    """Stable directory identity link; unrelated to login accounts and roles."""

    source_key = models.CharField(max_length=73, primary_key=True)
    identity = models.OneToOneField(Identity, on_delete=models.CASCADE, related_name="directory_employee")
    source = models.ForeignKey(DirectorySource, null=True, blank=True, on_delete=models.PROTECT,
                               related_name="employees")
    last_seen = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)


class DirectorySyncRun(models.Model):
    source = models.ForeignKey(DirectorySource, on_delete=models.CASCADE, related_name="runs")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    status = models.CharField(max_length=16)
    summary = models.JSONField(default=dict)

    class Meta:
        indexes = [models.Index(fields=["source", "-created_at"], name="directory_run_date_idx")]


class Job(models.Model):
    kind = models.CharField(db_index=True)
    payload = models.JSONField()
    status = models.CharField(db_index=True, default="PENDING")
    attempts = models.IntegerField(default=0)
    priority = models.IntegerField(default=10)
    available_at = models.DateTimeField(default=timezone.now)
    lease_until = models.DateTimeField(null=True)
    owner = models.CharField(null=True)
    error = models.TextField(null=True)
    finished_at = models.DateTimeField(null=True)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "jobs"


class Metric(models.Model):
    service = models.CharField()
    values = models.JSONField()
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "metrics"
        indexes = [models.Index(fields=["service", "-created_at"], name="metrics_service_created_idx")]


class MLDataset(models.Model):
    PURPOSES = (("training", "Обучение"), ("quality", "Контроль качества"),
                ("technical", "Техническая проверка"))
    purpose = models.CharField(max_length=16, choices=PURPOSES, default="training")
    name = models.CharField(max_length=160)
    source = models.CharField(max_length=120, default="external-llm")
    description = models.TextField(default="")
    version = models.IntegerField(default=1)
    status = models.CharField(max_length=20, default="DRAFT")
    fingerprint = models.CharField(max_length=64, default="")
    example_count = models.IntegerField(default=0)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "ml_datasets"


class Policy(models.Model):
    name = models.CharField()
    enabled = models.BooleanField(default=True)
    shadow = models.BooleanField(default=False)
    version = models.IntegerField(default=1)
    priority = models.IntegerField(default=10)
    conditions = models.JSONField()
    archived = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "policies"


class Setting(models.Model):
    key = models.CharField(primary_key=True)
    value = models.JSONField()

    class Meta:
        db_table = "settings"


class Address(models.Model):
    email = models.CharField(unique=True)
    identity = models.ForeignKey(
        "Identity", on_delete=models.PROTECT, db_column="identity_id", related_name="+", null=True
    )
    kind = models.CharField(default="unknown")
    is_primary = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "addresses"
        constraints = [
            models.UniqueConstraint(fields=["identity"], condition=models.Q(is_primary=True, identity__isnull=False),
                                    name="address_one_primary_per_identity"),
        ]


class MailThread(models.Model):
    """Analyst navigation only; never an input to message analysis."""

    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    method = models.CharField(max_length=16, default="single")
    created_at = models.DateTimeField(default=timezone.now)


class Message(models.Model):
    original_sha_ref = models.OneToOneField(
        "Blob", on_delete=models.PROTECT, to_field="sha", db_column="original_sha", related_name="+"
    )
    format = models.CharField()
    subject = models.TextField(default="")
    sender = models.CharField(default="")
    recipients = models.JSONField(default=list)
    headers = models.JSONField(default=dict)
    content = models.ForeignKey(
        "Content", on_delete=models.PROTECT, db_column="content_id", related_name="+", null=True
    )
    mail_exclusion = models.JSONField(default=dict)
    status = models.CharField(db_index=True, default="PENDING")
    error = models.TextField(null=True)
    legal_hold = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "messages"


class CommunicationProjection(models.Model):
    """Rebuildable per-message navigation index, never used for DLP."""
    message = models.OneToOneField(Message, primary_key=True, on_delete=models.CASCADE,
                                   related_name="communication_projection")
    fingerprint = models.CharField(max_length=64)


class CommunicationEdge(models.Model):
    projection = models.ForeignKey(CommunicationProjection, on_delete=models.CASCADE, related_name="edges")
    sender = models.CharField(max_length=320, blank=True, default="")
    recipient = models.CharField(max_length=320, blank=True, default="")
    observed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["projection", "sender", "recipient"], name="comm_edge_message_pair"),
        ]
        indexes = [
            models.Index(fields=["sender", "-observed_at"], name="comm_sender_date_idx"),
            models.Index(fields=["recipient", "-observed_at"], name="comm_recipient_date_idx"),
        ]


class UebaDay(models.Model):
    """Checkpointed, local-day feature collection for one configuration generation."""

    generation = models.PositiveIntegerField()
    date = models.DateField()
    stage = models.CharField(max_length=16, default="collecting")
    closed = models.BooleanField(default=False)
    cursor_at = models.DateTimeField(null=True, blank=True)
    cursor_pk = models.CharField(max_length=36, blank=True, default="")
    score_after = models.BigIntegerField(default=0)
    processed = models.PositiveBigIntegerField(default=0)
    unparsed = models.PositiveBigIntegerField(default=0)
    sweep = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["generation", "date"], name="ueba_day_generation_date")]


class UebaProfile(models.Model):
    """Stable employee ID (aliases) or scoped internal mailbox; never an account."""

    generation = models.PositiveIntegerField()
    key = models.CharField(max_length=350)
    identity = models.ForeignKey(Identity, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    label = models.CharField(max_length=320)
    department = models.CharField(max_length=200, blank=True, default="")
    kind = models.CharField(max_length=16, default="employee")
    status = models.CharField(max_length=20, default="collecting")
    observed_days = models.PositiveIntegerField(default=0)
    observed_messages = models.PositiveBigIntegerField(default=0)
    last_activity = models.DateTimeField(null=True, blank=True)
    evaluated_day = models.DateField(null=True, blank=True)
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    baseline = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["generation", "key"], name="ueba_profile_generation_key")]
        indexes = [models.Index(fields=["generation", "status"], name="ueba_profile_status_idx")]


class UebaDaily(models.Model):
    day = models.ForeignKey(UebaDay, on_delete=models.CASCADE, related_name="features")
    profile = models.ForeignKey(UebaProfile, on_delete=models.CASCADE, related_name="days")
    department = models.CharField(max_length=200, blank=True, default="")
    values = models.JSONField(default=dict)
    peer_hashes = models.JSONField(default=list)
    training_allowed = models.BooleanField(default=False)
    sweep = models.PositiveIntegerField(default=0)
    pending_values = models.JSONField(default=dict)
    pending_peers = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["day", "profile"], name="ueba_daily_profile_day")]


class UebaObservation(models.Model):
    """Historical attribution only; repaired metadata never reassigns an owner."""

    day = models.ForeignKey(UebaDay, on_delete=models.CASCADE, related_name="observations")
    message_id = models.CharField(max_length=36)
    entities = models.JSONField(default=dict)
    profile_keys = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["day", "message_id"], name="ueba_observation_day_message")]


class UebaSignal(models.Model):
    """Explainable behavioral finding, deliberately separate from DLP incidents."""

    daily = models.ForeignKey(UebaDaily, on_delete=models.CASCADE, related_name="signals")
    detector = models.CharField(max_length=48)
    engine = models.CharField(max_length=16)
    score = models.PositiveSmallIntegerField()
    details = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="new")
    current = models.BooleanField(default=True)
    updated_at = models.DateTimeField(default=timezone.now)
    reviewed_by = models.CharField(max_length=36, blank=True, default="")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["daily", "detector"], name="ueba_signal_daily_detector")]
        indexes = [models.Index(fields=["status", "-updated_at"], name="ueba_signal_status_idx")]


class MessageSummary(models.Model):
    """Rebuildable UI projection; never an input to DLP or investigation writes."""
    message_id = models.CharField(max_length=36, primary_key=True)
    revision = models.BigIntegerField(default=1)
    valid = models.BooleanField(default=False)
    version = models.CharField(max_length=64, default="")
    state = models.CharField(max_length=24, default="")
    processing = models.JSONField(default=dict)
    attachment_count = models.PositiveIntegerField(default=0)
    incident_count = models.PositiveIntegerField(default=0)
    assessment_incomplete = models.JSONField(null=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "message_summary"
        indexes = [
            models.Index(fields=["valid", "version", "state"], name="msg_summary_state_idx"),
            models.Index(fields=["valid", "-created_at"], name="msg_summary_hot_idx"),
        ]


class MailThreadEntry(models.Model):
    message = models.OneToOneField(Message, primary_key=True, on_delete=models.CASCADE, related_name="thread_entry")
    thread = models.ForeignKey(MailThread, on_delete=models.CASCADE, related_name="entries")
    fingerprint = models.CharField(max_length=64)
    signature = models.CharField(max_length=64, db_index=True)
    subject = models.TextField(default="")
    participants = models.JSONField(default=list)
    own_ids = models.JSONField(default=list)
    parent_ids = models.JSONField(default=list)
    sent_at = models.DateTimeField(null=True, db_index=True)
    reply = models.BooleanField(default=False)


class MailThreadToken(models.Model):
    entry = models.ForeignKey(MailThreadEntry, on_delete=models.CASCADE, related_name="tokens")
    digest = models.CharField(max_length=64, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["entry", "digest"], name="mail_thread_entry_token")]


class Reference(models.Model):
    name = models.CharField()
    blob_sha_ref = models.ForeignKey(
        "Blob", on_delete=models.PROTECT, to_field="sha", db_column="blob_sha", related_name="+"
    )
    # Full rendered page, retained separately from the sample used for matching.
    visual_source = models.ForeignKey(
        "Blob", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    text = models.TextField()
    fingerprint = models.JSONField()
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "references"


class LoginSession(models.Model):
    token_hash = models.CharField(max_length=64, primary_key=True)
    account = models.ForeignKey("Account", on_delete=models.PROTECT, db_column="account_id", related_name="+")
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "sessions"


class Attachment(models.Model):
    pixel_sha256 = models.CharField(max_length=64, null=True, editable=False)
    image_phash = models.CharField(max_length=16, null=True, editable=False)
    message = models.ForeignKey("Message", on_delete=models.PROTECT, db_column="message_id", related_name="+")
    blob_sha_ref = models.ForeignKey(
        "Blob", on_delete=models.PROTECT, to_field="sha", db_column="blob_sha", related_name="+"
    )
    name = models.TextField()
    mime = models.CharField()
    status = models.CharField()
    text = models.TextField(default="")
    details = models.JSONField(default=dict)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    @property
    def ocr_status_label(self):
        from app.ocr_evidence import display
        return display(self.details, self.status)[0]

    @property
    def ocr_engine_label(self):
        from app.ocr_evidence import display
        return display(self.details, self.status)[1]

    class Meta:
        db_table = "attachments"
        indexes = [
            models.Index(fields=["pixel_sha256", "message"], name="attachment_pixel_mail",
                         condition=models.Q(pixel_sha256__isnull=False)),
            models.Index(fields=["-created_at"], name="attachment_phash_recent",
                         condition=models.Q(image_phash__isnull=False)),
        ]


class Category(models.Model):
    id = models.CharField(max_length=64, primary_key=True)
    name = models.CharField(max_length=160, unique=True)
    group_name = models.CharField(max_length=120, default="Другое")
    description = models.TextField(default="")
    mode = models.CharField(max_length=24, default="ml")
    match_mode = models.CharField(max_length=8, default="any")
    mail_directions = models.JSONField(default=list, blank=True)
    combination = models.JSONField(default=dict)
    active = models.BooleanField(default=True)
    keywords = models.JSONField(default=list)
    base_risk = models.IntegerField(default=70, validators=[MinValueValidator(0), MaxValueValidator(100)])
    override_builtin_risk = models.BooleanField(default=False)
    unified_rules = models.BooleanField(default=False, editable=False)
    reference = models.ForeignKey(
        "Reference", on_delete=models.SET_NULL, db_column="reference_id", related_name="+", null=True
    )

    class Meta:
        db_table = "categories"
        constraints = [models.CheckConstraint(condition=models.Q(base_risk__gte=0, base_risk__lte=100), name="category_base_risk_range")]


class ImportRecord(models.Model):
    source_key = models.TextField(unique=True)
    name = models.TextField()
    status = models.CharField()
    message = models.ForeignKey(
        "Message", on_delete=models.PROTECT, db_column="message_id", related_name="+", null=True
    )
    error = models.TextField(null=True)
    duplicate = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "imports"


class MailEvent(models.Model):
    message = models.ForeignKey("Message", on_delete=models.PROTECT, db_column="message_id", related_name="+")
    source = models.CharField()
    source_key = models.TextField(unique=True)
    direction = models.CharField(default="UNKNOWN")
    envelope = models.JSONField(default=dict)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "mail_events"


class LiveRuleManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class CategoryRule(models.Model):
    objects = LiveRuleManager()
    all_objects = models.Manager()
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    category = models.ForeignKey(
        "Category", on_delete=models.CASCADE, db_column="category_id", related_name="+"
    )
    kind = models.CharField(max_length=24)
    title = models.CharField(max_length=160, default="")
    enabled = models.BooleanField(default=True)
    risk = models.IntegerField(default=70, validators=[MinValueValidator(0), MaxValueValidator(100)])
    inherit_risk = models.BooleanField(default=True)
    priority = models.IntegerField(default=100)
    config = models.JSONField(default=dict)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "category_rules"
        constraints = [models.CheckConstraint(condition=models.Q(risk__gte=0, risk__lte=100), name="category_rule_risk_range")]

    @property
    def effective_risk(self):
        from app.risk import effective_risk
        return effective_risk(self, self.category)


class Incident(models.Model):
    number = models.BigIntegerField(unique=True, editable=False, db_default=models.Func(
        template="nextval('mice_incident_number_seq'::regclass)", output_field=models.BigIntegerField(),
    ))
    event = models.ForeignKey("MailEvent", on_delete=models.PROTECT, db_column="event_id", related_name="+")
    message = models.OneToOneField(
        "Message", on_delete=models.PROTECT, db_column="message_id", related_name="+"
    )
    policy = models.ForeignKey(
        "Policy", on_delete=models.PROTECT, db_column="policy_id", related_name="+", null=True
    )
    policy_hits = models.JSONField(default=list)
    status = models.CharField(default="NEW")
    risk = models.IntegerField(default=0)
    findings = models.JSONField()
    assignee_ref = models.ForeignKey(
        "Account", on_delete=models.PROTECT, db_column="assignee", related_name="+", null=True
    )
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    @property
    def display_number(self):
        return f"INC-{self.number:06d}" if isinstance(self.number, int) else ""

    class Meta:
        db_table = "incidents"


class InferenceArtifact(models.Model):
    """Content-addressed immutable copies, independent of model publication rows."""

    sha256 = models.CharField(max_length=64, primary_key=True)
    data = models.BinaryField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "inference_artifacts"


class MLModel(models.Model):
    # Deployment-only inference choice. Model architecture and source SHA
    # remain unchanged for training, publication and policy bindings.
    inference_config = models.JSONField(default=dict, blank=True)
    artifact_sha256 = models.CharField(max_length=64, db_index=True, editable=False, default='')
    artifact_size = models.PositiveBigIntegerField(editable=False, default=0)
    engine = models.CharField(max_length=24, default="tfidf")
    category = models.ForeignKey(
        "Category", on_delete=models.SET_NULL, db_column="category_id", related_name="+", null=True
    )
    dataset = models.ForeignKey(
        "MLDataset", on_delete=models.SET_NULL, db_column="dataset_id", related_name="+", null=True
    )
    name = models.CharField()
    artifact = models.BinaryField()
    metrics = models.JSONField()
    active = models.BooleanField(default=False)
    eligible = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "ml_models"

    def save(self, *args, **kwargs):
        from records.model_artifacts import save_model
        return save_model(self, *args, **kwargs)


class Comment(models.Model):
    incident = models.ForeignKey(
        "Incident", on_delete=models.PROTECT, db_column="incident_id", related_name="+"
    )
    account = models.ForeignKey("Account", on_delete=models.PROTECT, db_column="account_id", related_name="+")
    text = models.TextField()
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "comments"


class Outbox(models.Model):
    incident = models.ForeignKey(
        "Incident", on_delete=models.PROTECT, db_column="incident_id", related_name="+"
    )
    destination = models.CharField()
    payload = models.JSONField()
    status = models.CharField(default="PENDING")
    attempts = models.IntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    error = models.CharField(null=True)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "outbox"
        constraints = [models.UniqueConstraint(
            fields=["incident", "destination"], name="outbox_incident_destination_unique")]


class OCRTestDocument(models.Model):
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    owner = models.CharField(max_length=36, db_index=True)
    data = models.BinaryField()
    name = models.CharField(max_length=40)
    expires_at = models.DateTimeField(db_index=True)


class TrainingExample(models.Model):
    training_revision = models.UUIDField(default=uuid.uuid4, editable=False)
    source_message = models.ForeignKey("Message", null=True, on_delete=models.SET_NULL, related_name="+")
    dataset = models.ForeignKey(
        "MLDataset", on_delete=models.SET_NULL, db_column="dataset_id", related_name="+", null=True
    )
    source = models.CharField(max_length=80, default="manual")
    reviewed_by_ref = models.ForeignKey(
        "Account", on_delete=models.SET_NULL, db_column="reviewed_by", related_name="+", null=True
    )
    source_incident = models.OneToOneField(
        "Incident", on_delete=models.SET_NULL, db_column="source_incident_id", related_name="+", null=True
    )
    text = models.TextField()
    group_sha = models.CharField(max_length=64, db_index=True)
    labels = models.JSONField()
    approved = models.BooleanField(default=False)
    id = models.CharField(max_length=36, primary_key=True, default=record_id)
    created_at = models.DateTimeField(db_index=True, default=timezone.now)

    class Meta:
        db_table = "training_examples"


class TrainingExampleUse(models.Model):
    example = models.ForeignKey(TrainingExample, on_delete=models.CASCADE, related_name="training_uses")
    model = models.ForeignKey(MLModel, on_delete=models.CASCADE, related_name="example_uses")
    revision = models.UUIDField()
    role = models.CharField(max_length=16, choices=[("train", "Train"), ("validation", "Validation"), ("test", "Test"), ("duplicate", "Duplicate")])

    class Meta:
        constraints = [models.UniqueConstraint(fields=["example", "model"], name="training_example_model_unique")]


class VisualIndex(models.Model):
    """Versioned, source-bound visual index; deleting source cascades to vectors."""
    attachment = models.OneToOneField("Attachment", on_delete=models.CASCADE, null=True, related_name="visual_index")
    reference = models.OneToOneField("Reference", on_delete=models.CASCADE, null=True, related_name="visual_index")
    source_sha = models.CharField(max_length=64, db_index=True)
    model = models.CharField(max_length=160)
    cache_signature = models.CharField(max_length=64, blank=True, default="")
    complete = models.BooleanField(default=False)
    errors = models.JSONField(default=list)
    pages = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(attachment__isnull=False, reference__isnull=True) |
                       models.Q(attachment__isnull=True, reference__isnull=False)),
            name="visual_index_one_source")]


class VisualRegion(models.Model):
    index = models.ForeignKey(VisualIndex, on_delete=models.CASCADE, related_name="regions")
    page = models.PositiveIntegerField()
    page_index = models.PositiveIntegerField()
    part = models.CharField(max_length=512, default="")
    box = models.JSONField()
    rotation = models.PositiveSmallIntegerField(default=0)
    embedding = VectorField(dimensions=384)

    class Meta:
        indexes = [models.Index(fields=["index", "page_index"], name="records_vis_index_i_4ac752_idx")]
