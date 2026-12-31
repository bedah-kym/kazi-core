from datetime import timedelta
from django.db import models
from django.contrib.auth import get_user_model
from base64 import b64encode
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from users.encryption import TokenEncryption

user = get_user_model()

VOICE_STATUS_MARKER = "Transcribing..."
VOICE_TRANSCRIPTION_FAILED_MARKER = "Transcription failed"
VOICE_MESSAGE_PLACEHOLDER = "[Voice Message]"
PINNED_NOTE_LABEL = "Pinned message"

LEGACY_PINNED_NOTE_PREFIX = "Pinned message: "
LEGACY_PINNED_NOTE_MAX_TEXT = 100
LEGACY_PINNED_NOTE_SUFFIX = "..."


def legacy_pinned_preview(source_message_content):
    if not source_message_content:
        return ""
    return (
        f"{LEGACY_PINNED_NOTE_PREFIX}"
        f"{source_message_content[:LEGACY_PINNED_NOTE_MAX_TEXT]}"
        f"{LEGACY_PINNED_NOTE_SUFFIX}"
    )


def is_legacy_pinned_preview(content, source_message_content):
    preview = legacy_pinned_preview(source_message_content)
    return bool(preview) and content == preview


class Member(models.Model):
    User = models.ForeignKey(user, on_delete=models.CASCADE)
    # persisted last seen timestamp (updated on disconnect)
    last_seen = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.User.username


class Message(models.Model):
    member = models.ForeignKey(Member, null=True, on_delete=models.CASCADE)
    content = models.TextField()
    timestamp = models.DateTimeField(null=False)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='replies')
    turn = models.ForeignKey(
        'orchestration.Turn', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='messages',
    )

    # Voice features
    is_voice = models.BooleanField(default=False)
    audio_url = models.CharField(max_length=500, blank=True, null=True)
    voice_transcript = models.TextField(blank=True, null=True)
    has_ai_voice = models.BooleanField(default=False)  # For AI-synthesized responses

    def __str__(self):
        return f"{self.member}: {self.content[:30]}..."


class Chatroom(models.Model):
    participants = models.ManyToManyField(Member)
    chats = models.ManyToManyField(Message, blank=True)
    encryption_key = models.TextField(blank=True)
    model_pref = models.CharField(
        max_length=255, blank=True, null=True, default=None,
        help_text="Selected provider/model for this room; empty or null means Auto.",
    )
    # Two people have been in it at once. Never cleared: such a room may get people again when one is left.
    has_been_shared = models.BooleanField(db_default=False, default=False)

    def save(self, *args, **kwargs):
        # Generate a key for the room when it's first created
        if not self.encryption_key:
            key = AESGCM.generate_key(bit_length=256)
            raw_key = b64encode(key).decode('utf-8')
            self.encryption_key = f"enc:{TokenEncryption.encrypt(raw_key)}"
        elif self.encryption_key and not self.encryption_key.startswith("enc:"):
            try:
                self.encryption_key = f"enc:{TokenEncryption.encrypt(self.encryption_key)}"
            except Exception:
                pass
        super().save(*args, **kwargs)

    def __str__(self):
        return "{}".format(self.pk)


class RoomReadState(models.Model):
    """
    Track last-read position per user per room for unread counts.
    """
    user = models.ForeignKey(user, on_delete=models.CASCADE, related_name='room_reads')
    room = models.ForeignKey(Chatroom, on_delete=models.CASCADE, related_name='read_states')
    last_read_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['user', 'room']
        indexes = [
            models.Index(fields=['user', 'room']),
            models.Index(fields=['user', 'last_read_at']),
        ]

    def __str__(self):
        return f"{self.user.username} read {self.room.id} @ {self.last_read_at}"


class ModerationBatch(models.Model):
    """Batch of messages queued for moderation"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('processed', 'Processed'),
        ('failed', 'Failed'),
    ]

    room = models.ForeignKey(Chatroom, on_delete=models.CASCADE)
    message_ids = models.TextField()  # JSON array of message IDs
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    flagged_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = "Moderation Batches"

    def __str__(self):
        return f"Batch {self.id} - Room {self.room.id} - {self.status}"


class UserModerationStatus(models.Model):
    """Track user moderation flags and mute status per room"""
    user = models.ForeignKey(user, on_delete=models.CASCADE)
    room = models.ForeignKey(Chatroom, on_delete=models.CASCADE)
    flag_count = models.IntegerField(default=0)
    is_muted = models.BooleanField(default=False)
    last_flagged = models.DateTimeField(auto_now=True)
    muted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ['user', 'room']
        ordering = ['-last_flagged']
        verbose_name = "User Moderation Status"
        verbose_name_plural = "User Moderation Statuses"

    def __str__(self):
        status = "MUTED" if self.is_muted else f"Flags: {self.flag_count}"
        return f"{self.user.username} - Room {self.room.id} - {status}"


class AIConversation(models.Model):
    """Store AI conversation context for continuity"""
    user = models.ForeignKey(user, on_delete=models.CASCADE)
    room = models.ForeignKey(Chatroom, on_delete=models.CASCADE)
    context = models.TextField(default='[]')  # JSON array of message exchanges
    last_interaction = models.DateTimeField(auto_now=True)
    message_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'room']
        ordering = ['-last_interaction']
        verbose_name = "AI Conversation"
        verbose_name_plural = "AI Conversations"

    def __str__(self):
        return f"AI Conv - {self.user.username} - Room {self.room.id} ({self.message_count} msgs)"


class Reminder(models.Model):
    """
    Scheduled reminders/notifications for users.
    Processable via Celery beat or scheduled tasks.
    """
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ]
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
        ('missed', 'Missed'),
    ]

    user = models.ForeignKey(user, on_delete=models.CASCADE, related_name='reminders')
    room = models.ForeignKey(Chatroom, on_delete=models.SET_NULL, null=True, blank=True)
    content = models.TextField()  # "Remind me to call John"
    scheduled_time = models.DateTimeField()
    timezone = models.CharField(max_length=50, default='UTC', help_text="IANA timezone identifier (e.g., 'Africa/Nairobi', 'America/New_York')")
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # Delivery channels
    via_email = models.BooleanField(default=True)
    via_whatsapp = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    missed_reported_at = models.DateTimeField(null=True, blank=True)
    error_log = models.TextField(blank=True)

    class Meta:
        ordering = ['scheduled_time']

    def clean(self):
        """Validate reminder scheduled_time.

        Ensures the scheduled time is not in the past, not too far in the future
        (max 1 year), and not too soon (min 1 minute from now).

        Raises:
            ValidationError: If scheduled_time violates any validation rules.
        """
        from django.core.exceptions import ValidationError
        from django.utils import timezone

        if self.scheduled_time:
            # Prevent past dates
            if self.scheduled_time < timezone.now():
                raise ValidationError("Cannot schedule a reminder for a past time.")

            # Prevent unreasonably far future (e.g., more than 1 year)
            max_future = timezone.now() + timedelta(days=365)
            if self.scheduled_time > max_future:
                raise ValidationError("Cannot schedule a reminder more than 1 year in the future.")

            # Warn if scheduled very soon (less than 1 minute)
            if self.scheduled_time < timezone.now() + timedelta(minutes=1):
                raise ValidationError("Cannot schedule a reminder for less than 1 minute from now.")

    def save(self, *args, **kwargs):
        """Save the reminder after running full validation.

        Ensures all model validators (including clean()) are run before saving.

        Args:
            *args: Positional arguments passed to parent save method.
            **kwargs: Keyword arguments passed to parent save method.
        """
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Reminder for {self.user.username}: {self.content[:30]}..."


class RoomContext(models.Model):
    """
    3-Tier Context Storage for AI Memory
    Tier 1: Hot storage (recent messages, active notes)
    """
    chatroom = models.OneToOneField(Chatroom, on_delete=models.CASCADE, related_name='context')

    # Compressed context summary (LLM-generated)
    summary = models.TextField(blank=True, help_text="AI-generated summary of conversation")

    # Key participants and entities mentioned
    participants = models.JSONField(default=list)  # ["John", "Sarah", "@mike"]
    entities = models.JSONField(default=dict)  # {"people": [...], "companies": [...], "projects": [...]}

    # Active topics/themes
    active_topics = models.JSONField(default=list)  # ["project_launch", "budget_discussion"]

    # Layered memory (facts, preferences, episodes)
    memory_facts = models.JSONField(default=list)  # [{"key": "...", "value": "...", "confidence": 0.7, "updated_at": "..."}]
    memory_preferences = models.JSONField(default=list)  # [{"key": "...", "value": "...", "confidence": 0.7, "updated_at": "..."}]
    memory_episodes = models.JSONField(default=list)  # [{"summary": "...", "date": "YYYY-MM-DD", "importance": "medium", "updated_at": "..."}]
    memory_updated_at = models.DateTimeField(null=True, blank=True)

    # Link to related rooms (cross-room context)
    related_rooms = models.ManyToManyField('self', blank=True, symmetrical=False)

    # Metadata
    message_count = models.IntegerField(default=0)
    last_compressed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Context for Room {self.chatroom.id}"


class RoomNote(models.Model):
    """
    Tier 2: Important notes/decisions extracted by AI or created by users
    """
    NOTE_TYPES = [
        ('decision', 'Decision'),
        ('action_item', 'Action Item'),
        ('insight', 'Insight'),
        ('reference', 'Reference'),
        ('reminder', 'Reminder'),
        ('written', 'Written Note'),
    ]

    room_context = models.ForeignKey(RoomContext, on_delete=models.CASCADE, related_name='notes')
    note_type = models.CharField(max_length=20, choices=NOTE_TYPES)
    content = models.TextField()

    # Who created it (AI or User)
    created_by = models.ForeignKey(user, on_delete=models.SET_NULL, null=True, blank=True)
    is_ai_generated = models.BooleanField(default=False)

    # Importance/priority
    priority = models.CharField(max_length=10, choices=[
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ], default='medium')

    # Tags for searchability
    tags = models.JSONField(default=list)  # ["budget", "deadline", "client_meeting"]

    # Linked message (if extracted from conversation)
    source_message_id = models.IntegerField(null=True, blank=True)
    source_message_content = models.TextField(blank=True, help_text="Full content of the pinned message")

    # Status tracking
    is_completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)
    is_private = models.BooleanField(default=False, help_text="Private notes are not shared across linked rooms")
    last_accessed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['room_context', '-created_at']),
            models.Index(fields=['note_type', 'is_completed']),
            models.Index(fields=['is_archived', 'priority', 'note_type']),
        ]

    def __str__(self):
        return f"{self.get_note_type_display()}: {self.content[:50]}..."


class DailySummary(models.Model):
    """
    Tier 3: Cold storage - Daily/weekly compressed summaries
    """
    room_context = models.ForeignKey(RoomContext, on_delete=models.CASCADE, related_name='daily_summaries')
    date = models.DateField()

    # AI-generated summary
    summary = models.TextField(help_text="What happened today in this room")

    # Key highlights
    highlights = models.JSONField(default=list)  # ["Decided on Q1 budget", "John joined team"]

    # Statistics
    message_count = models.IntegerField(default=0)
    participant_count = models.IntegerField(default=0)
    notes_created = models.IntegerField(default=0)

    # Sentiment/tone (optional, AI-analyzed)
    sentiment = models.CharField(max_length=20, blank=True, choices=[
        ('positive', 'Positive'),
        ('neutral', 'Neutral'),
        ('negative', 'Negative'),
    ])

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['room_context', 'date']
        ordering = ['-date']
        indexes = [
            models.Index(fields=['room_context', '-date']),
        ]

    def __str__(self):
        return f"Summary for Room {self.room_context.chatroom.id} on {self.date}"


class Contact(models.Model):
    SOURCE_CHOICES = [
        ('manual', 'Manual'),
        ('ai_extracted', 'AI Extracted'),
    ]
    user = models.ForeignKey(user, on_delete=models.CASCADE, related_name='contacts')
    room = models.ForeignKey(Chatroom, on_delete=models.CASCADE, null=True, blank=True,
                             related_name='contacts', help_text="Null = global contact")
    name = models.CharField(max_length=200)
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    label = models.CharField(max_length=100, blank=True, default='',
                             help_text="E.g. 'colleague', 'client', 'friend'")
    source = models.CharField(max_length=15, choices=SOURCE_CHOICES, default='manual')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['user', 'name']),
            models.Index(fields=['user', 'email']),
            models.Index(fields=['user', 'phone']),
        ]

    def __str__(self):
        return f"{self.name} ({self.email or self.phone or 'no info'})"


class DocumentUpload(models.Model):
    """
    Track document uploads for rate limiting and quota management
    """
    FILE_TYPE_CHOICES = [
        ('pdf', 'PDF'),
        ('image', 'Image'),
    ]

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    ]

    user = models.ForeignKey(user, on_delete=models.CASCADE, related_name='document_uploads')
    chatroom = models.ForeignKey(Chatroom, on_delete=models.CASCADE, related_name='document_uploads')
    file_type = models.CharField(max_length=10, choices=FILE_TYPE_CHOICES)
    file_path = models.CharField(max_length=500)
    file_size = models.IntegerField(help_text="File size in bytes")

    # AI Processing fields
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    processed_text = models.TextField(blank=True, help_text="Extracted text content from the document")
    extracted_metadata = models.JSONField(default=dict, blank=True, help_text="Metadata found during processing")

    quota_window_start = models.DateTimeField(help_text="Start of the 10-hour quota window")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']
        indexes = [
            models.Index(fields=['user', 'quota_window_start']),
            models.Index(fields=['chatroom', '-uploaded_at']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.file_type} - {self.status} - {self.uploaded_at}"
