"""
Wallet, Reminders, and Settings views with workspace guards
"""
from django.conf import settings as django_settings
from django.shortcuts import render, redirect
from django.contrib import messages
from django.utils import timezone
from datetime import timedelta
from users.dashboard_views import _room_display_name
from users.decorators import workspace_required
from users.models import PlatformInvite
from users.forms import UserForm, UserProfileForm
from users.invites import invite_link
from orchestration.action_catalog import requires_confirmation
from orchestration.preference_mining import ask_again, get_learned_overrides
from orchestration.shell.profile_store import change_preferences
from chatbot.models import Chatroom, Reminder


# Wallet view moved to payments app
# @workspace_required
# def wallet(request):
#     ...


@workspace_required
def reminders(request):
    """
    Reminders management page
    """
    user_reminders = Reminder.objects.filter(
        user=request.user
    ).order_by('-created_at')

    context = {
        'reminders': user_reminders,
        'workspace': request.user.workspace,
    }

    return render(request, 'users/reminders.html', context)


def _hidden_event(event_type) -> bool:
    """A payment notice is not on the page while payments are off, and its saved choice is kept."""
    return not django_settings.PAYMENTS_ENABLED and str(event_type).startswith("payment.")


def _learned_rules(user) -> list:
    """What Kazi no longer asks this person about, by chat. Rules that change nothing are left out."""
    learned = get_learned_overrides(user.id)
    rooms = {
        str(room.pk): _room_display_name(room, list(room.participants.all()), user)
        for room in Chatroom.objects.filter(
            participants__User=user, pk__in=[room for room in learned if room.isdigit()],
        ).prefetch_related("participants__User")
    }
    return [
        {"room_id": room_id, "room": rooms.get(room_id, "A chat you are not in any more"), "action": action,
         "label": action.replace("_", " ").capitalize()}
        for room_id, actions in learned.items() for action, policy in sorted(actions.items())
        # A command is judged by what it does, never by a learned rule.
        if policy == "auto" and action != "run_command" and requires_confirmation(action)
    ]


@workspace_required
def settings(request):
    """Unified settings page with profile, AI, capabilities, integrations, workspace."""
    workspace = request.user.workspace
    profile = request.user.profile

    capability_defaults = {
        "capability_mode": "custom",
        "proactive_assistant_enabled": True,
        "nudge_frequency": "low",
        "proactive_snooze_until": None,
        "ai_voice_enabled": False,
        "allow_web_search": True,
        "allow_travel": True,
        "allow_payments": True,
        "allow_reminders": True,
        "allow_whatsapp": True,
        "allow_email": True,
        "allow_calendar": True,
    }

    capability_presets = {
        "conserve": {
            "proactive_assistant_enabled": False,
            "nudge_frequency": "low",
            "proactive_snooze_until": None,
            "ai_voice_enabled": False,
            "allow_web_search": False,
            "allow_travel": True,
            "allow_payments": True,
            "allow_reminders": True,
            "allow_whatsapp": True,
            "allow_email": True,
            "allow_calendar": True,
        },
        "balanced": {
            "proactive_assistant_enabled": True,
            "nudge_frequency": "low",
            "proactive_snooze_until": None,
            "ai_voice_enabled": False,
            "allow_web_search": True,
            "allow_travel": True,
            "allow_payments": True,
            "allow_reminders": True,
            "allow_whatsapp": True,
            "allow_email": True,
            "allow_calendar": True,
        },
        "max": {
            "proactive_assistant_enabled": True,
            "nudge_frequency": "high",
            "proactive_snooze_until": None,
            "ai_voice_enabled": False,
            "allow_web_search": True,
            "allow_travel": True,
            "allow_payments": True,
            "allow_reminders": True,
            "allow_whatsapp": True,
            "allow_email": True,
            "allow_calendar": True,
        },
    }

    def _build_settings_context(user_form, profile_form):
        """Build a full template context for settings page rendering."""
        from .models import UserIntegration, CalendlyProfile

        try:
            calendly_connected = request.user.calendly.is_connected
        except (CalendlyProfile.DoesNotExist, AttributeError):
            calendly_connected = False

        integrations = UserIntegration.objects.filter(
            user=request.user, is_connected=True
        ).values_list('integration_type', flat=True)
        gmail_integration = UserIntegration.objects.filter(
            user=request.user, integration_type='gmail', is_connected=True
        ).first()
        gmail_address = (gmail_integration.metadata or {}).get('gmail_address') if gmail_integration else None

        # Invite chain context
        can_send_invites = profile.invite_depth == 0
        sent_invites = []
        invites_remaining = 0
        if can_send_invites:
            sent_invites = PlatformInvite.objects.filter(invited_by=request.user).order_by('-sent_at')
            used_count = sent_invites.holding_a_place().count()
            invites_remaining = max(0, 3 - used_count)
            for invite in sent_invites:
                invite.link = invite_link(request, invite) if invite.status == 'sent' and not invite.is_expired else ''

        # Build normalized notify_matrix for template
        from orchestration.user_preferences import _DEFAULT_NOTIFY_MATRIX, _NOTIFY_CHANNELS
        raw_matrix = (profile.notification_preferences or {}).get('notify_matrix', {})
        notify_matrix = {}
        for event_type, defaults in _DEFAULT_NOTIFY_MATRIX.items():
            if _hidden_event(event_type):
                continue
            user_event = raw_matrix.get(event_type, {}) if isinstance(raw_matrix.get(event_type), dict) else {}
            notify_matrix[event_type] = {
                ch: user_event.get(ch, defaults[ch]) for ch in _NOTIFY_CHANNELS
            }
            if not (profile.notification_preferences or {}).get('whatsapp_opt_in'):
                notify_matrix[event_type]['whatsapp'] = False

        # Build human-readable labels for event types
        notify_event_labels = {
            'payment.deposit': 'Deposit Received',
            'payment.withdrawal': 'Withdrawal Processed',
            'payment.invoice': 'Invoice Paid',
            'payment.error': 'Payment Error',
            'reminder.due': 'Reminder Due',
            'message.unread': 'Unread Message',
            'message.mention': 'Mentioned in Chat',
            'system.info': 'System Info',
            'system.warning': 'System Warning',
            'workflow.approval': 'Workflow Needs Approval',
            'workflow.failed': 'Workflow Failed',
            'workflow.deferred': 'Workflow Deferred',
            'workflow.routine_checkin': 'Routine Check-in',
            'workflow.routine_paused': 'Routine Paused',
            'workflow.health': 'Workflow Health',
            'initiative.digest': 'Initiative Digest',
        }

        return {
            'workspace': workspace,
            'user_form': user_form,
            'profile_form': profile_form,
            'calendly_connected': calendly_connected,
            'whatsapp_connected': 'whatsapp' in integrations,
            'intasend_connected': 'intasend' in integrations,
            'gmail_connected': 'gmail' in integrations,
            'gmail_address': gmail_address,
            'capability_prefs': {**capability_defaults, **(profile.notification_preferences or {})},
            'ai_personalization_enabled': profile.ai_personalization_enabled,
            'learned_rules': _learned_rules(request.user),
            'can_send_invites': can_send_invites,
            'sent_invites': sent_invites,
            'invites_remaining': invites_remaining,
            'notify_matrix': notify_matrix,
            # Preserve table column order: In-App, Email, WhatsApp.
            'notify_channels': ['in_app', 'email', 'whatsapp'],
            'notify_event_labels': {
                event: label for event, label in notify_event_labels.items() if not _hidden_event(event)
            },
        }

    if request.method == 'POST':
        section = request.POST.get('section', '')

        if section == 'profile':
            user_form = UserForm(request.POST, instance=request.user)
            profile_form = UserProfileForm(request.POST, request.FILES, instance=profile)
            if user_form.is_valid() and profile_form.is_valid():
                user_form.save()
                profile_form.save()
                messages.success(request, 'Profile updated successfully!')
                return redirect('/accounts/settings/#profile')
            else:
                for form in (user_form, profile_form):
                    for field, errors in form.errors.items():
                        for error in errors:
                            messages.error(request, f'{field}: {error}')
                context = _build_settings_context(user_form, profile_form)
                return render(request, 'users/settings.html', context)

        elif section == 'ai':
            profile.ai_personalization_enabled = request.POST.get('ai_personalization_enabled') == 'on'
            profile.save(update_fields=['ai_personalization_enabled'])
            messages.success(request, 'AI settings updated.')
            return redirect('/accounts/settings/#ai')

        elif section == 'capabilities':
            def set_capabilities(prefs):
                mode = request.POST.get('capability_mode', prefs.get('capability_mode', 'custom'))
                mode = mode if mode in capability_presets or mode == 'custom' else 'custom'
                hidden = {key: prefs[key] for key in ("allow_payments",) if key in prefs}
                prefs.update(capability_defaults)
                prefs["capability_mode"] = mode

                if mode in capability_presets:
                    prefs.update(capability_presets[mode])
                else:
                    prefs["proactive_assistant_enabled"] = request.POST.get('proactive_assistant_enabled') == 'on'
                    prefs["ai_voice_enabled"] = request.POST.get('ai_voice_enabled') == 'on'
                    prefs["allow_web_search"] = request.POST.get('allow_web_search') == 'on'
                    prefs["allow_travel"] = request.POST.get('allow_travel') == 'on'
                    prefs["allow_payments"] = request.POST.get('allow_payments') == 'on'
                    prefs["allow_reminders"] = request.POST.get('allow_reminders') == 'on'
                    prefs["allow_whatsapp"] = request.POST.get('allow_whatsapp') == 'on'
                    prefs["allow_email"] = request.POST.get('allow_email') == 'on'
                    prefs["allow_calendar"] = request.POST.get('allow_calendar') == 'on'
                    prefs["nudge_frequency"] = request.POST.get('nudge_frequency', prefs.get('nudge_frequency', 'low'))

                if not django_settings.PAYMENTS_ENABLED:
                    # The form has no payments switch, so its absence says nothing.
                    prefs.pop("allow_payments", None)
                    prefs.update(hidden)

                snooze_hours_raw = request.POST.get('proactive_snooze_hours', '0')
                try:
                    snooze_hours = int(snooze_hours_raw)
                except (TypeError, ValueError):
                    snooze_hours = 0
                if snooze_hours > 0:
                    prefs["proactive_snooze_until"] = (timezone.now() + timedelta(hours=snooze_hours)).isoformat()
                else:
                    prefs.pop("proactive_snooze_until", None)

                # T-F3: the old all-or-nothing caps switch is gone; the per-turn
                # bound is now an install setting (AGENT_TURN_TOKEN_BUDGET). A
                # legacy stored value is deliberately left untouched so an install
                # that once turned caps off still maps to the largest bound.

            change_preferences(request.user.id, set_capabilities)
            from django.core.cache import cache
            cache.delete(f"agent_caps_enforced:{request.user.id}")
            messages.success(request, 'Capability settings updated.')
            return redirect('/accounts/settings/#capabilities')

        elif section == 'asks':
            if ask_again(request.user.id, request.POST.get('room', ''), request.POST.get('action', '')):
                messages.success(request, 'Kazi will ask you about that again.')
            return redirect('/accounts/settings/#asks')

        elif section == 'notifications':
            # Build notify_matrix from form checkboxes:
            # Each checkbox name is like "notif__payment.deposit__email"
            from orchestration.user_preferences import _DEFAULT_NOTIFY_MATRIX, _NOTIFY_CHANNELS

            def set_notifications(prefs):
                stored = prefs.get("notify_matrix")
                stored = stored if isinstance(stored, dict) else {}
                matrix = {event: channels for event, channels in stored.items() if _hidden_event(event)}
                if not prefs.get("whatsapp_opt_in"):
                    # An older tick was not a choice, and this save cannot show the hidden ones.
                    matrix = {event: {**channels, "whatsapp": False} for event, channels in matrix.items()}
                prefs["whatsapp_opt_in"] = True
                for event_type in _DEFAULT_NOTIFY_MATRIX:
                    if _hidden_event(event_type):
                        continue
                    matrix[event_type] = {}
                    for channel in _NOTIFY_CHANNELS:
                        key = f"notif__{event_type}__{channel}"
                        matrix[event_type][channel] = request.POST.get(key) == 'on'
                prefs["notify_matrix"] = matrix

            change_preferences(request.user.id, set_notifications)
            messages.success(request, 'Notification preferences updated.')
            return redirect('/accounts/settings/#notifications')

        elif section == 'workspace':
            ws_name = request.POST.get('workspace_name', '').strip()
            if ws_name:
                workspace.name = ws_name
                workspace.save(update_fields=['name'])
                messages.success(request, 'Workspace updated.')
            return redirect('/accounts/settings/#workspace')

        return redirect('users:settings')

    # GET: prepare forms and context
    user_form = UserForm(instance=request.user)
    profile_form = UserProfileForm(instance=profile)
    context = _build_settings_context(user_form, profile_form)
    return render(request, 'users/settings.html', context)
