from django.urls import path
from django.contrib.auth import views as auth_views
from django.views.generic import RedirectView
from . import views
from . import dashboard_views
from . import frontend_views
from . import feature_views
from . import auth_views as custom_auth
from . import integrations_views
from . import avatar_views
from . import dashboard_api
from . import personas_views

app_name = 'users'
urlpatterns = [
    # Authentication
    path('login/', views.CustomLoginView.as_view(), name="login"),
    path('logout/', auth_views.LogoutView.as_view(), name="logout"),
    path('active/', views.active, name="active"),
    path('register/', custom_auth.register, name='register'),
    path('onboarding/', custom_auth.onboarding, name='onboarding'),

    # Frontend Pages (with workspace guards)
    path('dashboard/', dashboard_views.dashboard, name='dashboard'),
    path('api/dashboard/', dashboard_api.dashboard_overview, name='dashboard_overview'),
    path('reminders/', feature_views.reminders, name='reminders'),
    path('reminders/create/', frontend_views.create_reminder, name='create_reminder'),
    path('settings/', feature_views.settings, name='settings'),
    path('settings/profile/', RedirectView.as_view(url='/accounts/settings/#profile', permanent=False), name='profile_settings'),
    path('settings/goals/', RedirectView.as_view(url='/accounts/settings/#ai', permanent=False), name='goals_settings'),
    path('rooms/list/', dashboard_views.list_rooms, name='list_rooms'),

    # Personas & skills
    path('personas/', personas_views.personas, name='personas'),
    path('personas/<int:persona_id>/edit/', personas_views.persona_edit, name='persona_edit'),
    path('skills/', personas_views.skills, name='skills'),

    # Integrations
    path('integrations/whatsapp/connect/', integrations_views.connect_whatsapp, name='connect_whatsapp'),
    path('integrations/mailgun/connect/', integrations_views.connect_mailgun, name='connect_mailgun'),
    path('integrations/intasend/connect/', integrations_views.connect_intasend, name='connect_intasend'),
    path('integrations/gmail/connect/', integrations_views.connect_gmail, name='connect_gmail'),
    path('integrations/gmail/callback/', integrations_views.gmail_callback, name='gmail_callback'),
    path('integrations/gmail/disconnect/', integrations_views.disconnect_gmail, name='disconnect_gmail'),
    path('integrations/disconnect/<str:integration_type>/', integrations_views.disconnect_integration, name='disconnect_integration'),

    # Avatar
    path('avatar/upload/', avatar_views.avatar_upload, name='avatar_upload'),

    # Marketing / value pages
    path('why/', views.why_Kazi, name='why_Kazi'),
    path('playbooks/', views.playbooks, name='playbooks'),
    path('pricing/', views.pricing, name='pricing'),
    path('trust/', views.trust, name='trust'),
    path('how-it-works/', views.how_it_works, name='how_it_works'),
    path('workflows/', views.workflows_library, name='workflows_library'),
    path('updates/', views.updates, name='updates'),
    path('ui-kit/', views.ui_kit, name='ui_kit'),

    # Platform invites
    path('invites/send/', views.send_platform_invite, name='send_platform_invite'),

    # Trial funnel
    path('trial/apply/', views.trial_apply, name='trial_apply'),
    path('trial/applications/', views.trial_applications, name='trial_applications'),
    path('trial/applications/<int:pk>/send/', views.send_trial_invite, name='send_trial_invite'),
    path('trial/applications/<int:pk>/reject/', views.reject_trial_application, name='reject_trial_application'),
    path('trial/activate/<str:token>/', views.activate_trial, name='activate_trial'),
]
