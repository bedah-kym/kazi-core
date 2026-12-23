"""
Payment app URL configuration
"""
from functools import wraps

from django.conf import settings
from django.http import Http404
from django.urls import path
from . import views

app_name = 'payments'


def _page(view):
    """Not found while payments are off, before the sign-in check."""
    @wraps(view)
    def page(request, *args, **kwargs):
        if not settings.PAYMENTS_ENABLED:
            raise Http404
        return view(request, *args, **kwargs)
    return page


urlpatterns = [
    # Wallet views
    path('wallet/', _page(views.wallet_dashboard), name='wallet_dashboard'),
    path('transactions/', _page(views.transactions_view), name='transactions'),
    path('wallet/deposit/', _page(views.initiate_deposit), name='initiate_deposit'),
    path('wallet/deposit/status/', _page(views.deposit_status), name='deposit_status'),
    # Stays open while payments are off: a message about real money must not be lost.
    path('wallet/callback/', views.payment_callback, name='payment_callback'),

    # Invoice views
    path('invoice/create/', _page(views.create_invoice_view), name='create_invoice'),
    path('invoice/<uuid:reference_id>/', _page(views.invoice_detail), name='invoice_detail'),

    # API endpoints
    path('api/balance/', _page(views.get_balance_api), name='api_balance'),
    path('api/transactions/', _page(views.list_transactions_api), name='api_transactions'),
]
